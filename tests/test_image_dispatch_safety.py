"""Synthetic Gallery and Agent jobs exercise dispatch and paid-retry boundaries."""
import base64
import hashlib
import json
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from backend.db import connect
from backend.main import create_app
from backend.schemas import GenerationJobCreate, GenerationJobAcceptAsNewItemRequest
from backend.services.generation_jobs import GenerationJobConflict, GenerationJobRepository
from backend.services.generation_queue import _run_provider_job
from backend.services.openai_compatible import OpenAICompatibleProvider, OpenAICompatibleError, OpenAICompatibleConfig
from backend.services.providers.registry import image_provider_for_profile
from test_native_image_protocols import native_case, gemini_result
from test_agent_image_retry import source, post
from test_agent_workspaces import isolated, image_bytes
from test_compatible_profiles import profiles


@pytest.mark.parametrize('diagnostics', [
    {'category': 'read_timeout', 'http_status': 504}, {'category': 'unknown'},
    {'category': 'incomplete_stream'}, {'category': 'connection_error'},
])
def test_gallery_cannot_bypass_unknown_hybrid_receipt(source, diagnostics, monkeypatch):
    client, repo, job, _, calls = source
    enqueue = []
    monkeypatch.setattr('backend.routers.generation_jobs.enqueue_generation_jobs',
                        lambda *args, **kw: enqueue.append(args))
    repo.jobs.mark_failed(job.id, 'Synthetic timeout', diagnostics=diagnostics)
    assert post(source).status_code == 409
    response = client.post(f'/api/generation-jobs/{job.id}/retry')
    assert response.status_code == 409
    assert repo.jobs.get_job(job.id).metadata['failure']['outcomeUnknown'] is True
    assert not enqueue and not calls and repo.jobs.list_jobs().total == 1


@pytest.mark.parametrize("status, as_json", [
    (408, True), (502, False), (503, False), (502, True), (503, True), (504, True), (504, False), (429, True),
])
def test_gateway_timeout_cannot_authorize_a_new_paid_job(profiles, status, as_json):
    library, config, repo = profiles
    job = repo.create_job(GenerationJobCreate(provider="openai_compatible", prompt_text="Synthetic"))
    sent = []

    def upstream(request):
        sent.append(request.method)
        if as_json:
            return httpx.Response(status, json={"error": {"message": "Synthetic gateway response"}})
        return httpx.Response(status, text="Gateway Timeout")

    with httpx.Client(transport=httpx.MockTransport(upstream)) as client:
        with pytest.raises(OpenAICompatibleError):
            OpenAICompatibleProvider(config, client).run_job(library, job.id)
    failed = repo.get_job(job.id)
    assert failed.metadata["error_diagnostics"]["http_status"] == status
    assert failed.metadata["failure"]["outcomeUnknown"] is (status != 429)
    if status == 429:
        assert repo.retry_failed_job(job.id).status == "queued"
    else:
        with pytest.raises(GenerationJobConflict):
            repo.retry_failed_job(job.id)
        assert repo.list_jobs().total == 1
    assert sent == ["POST"]


@pytest.mark.parametrize('preset', ['generic', 'muse'])
@pytest.mark.parametrize('change', ['account', 'address', 'network'])
def test_queued_batch_never_sends_to_a_different_target(profiles, preset, change):
    library, config, repo = profiles
    if preset == 'muse':
        config.save({'model': 'muse-image', 'service_preset': 'muse'}, profile_id='second')
    group = repo.create_job_set(GenerationJobCreate(provider='openai_compatible', prompt_text='Synthetic',
        parameters={'compatible_profile_id': 'second'}), 3)
    response = TestClient(create_app(library)).get('/api/generation-jobs')
    assert response.status_code == 200 and '_queued_target' not in response.text
    config.save({'api_key': 'rotated-fixture-key' if change == 'account' else 'test-second',
        'service_preset': preset, 'service_preset_mode': 'manual',
        **({'network_mode': 'environment'} if change == 'network' else {}),
        **({'base_url': 'https://different.invalid'} if change == 'address' else {})}, profile_id='second')
    calls = []
    with httpx.Client(transport=httpx.MockTransport(lambda request: calls.append(request))) as client:
        for job in group.jobs:
            with pytest.raises(OpenAICompatibleError, match='connection changed'):
                OpenAICompatibleProvider(config, client).run_job(library, job.id)
            assert repo.get_job(job.id).status == 'failed'
            with pytest.raises(GenerationJobConflict):
                repo.retry_failed_job(job.id)
    assert not calls and repo.list_jobs().total == 3


@pytest.mark.parametrize('provider', ['openai_compatible', 'openai_codex_oauth_native', 'xai_grok_oauth'])
def test_started_gallery_job_with_missing_receipt_is_not_paid_again(profiles, monkeypatch, provider):
    library, _, repo = profiles
    job = repo.create_job(GenerationJobCreate(provider=provider, prompt_text='Synthetic'))
    repo.mark_running(job.id)
    # Old rows only saved the error text. Even a rejection-like string is not a receipt.
    repo.mark_failed(job.id, '429 too many requests')
    with connect(library) as conn:
        before = conn.execute('SELECT metadata FROM generation_jobs WHERE id=?', (job.id,)).fetchone()[0]
    enqueued = []
    monkeypatch.setattr('backend.routers.generation_jobs.enqueue_generation_jobs',
                        lambda *args, **kw: enqueued.append(args))
    client = TestClient(create_app(library))
    path = f'/api/generation-jobs/{job.id}'
    for view in (client.get(path).json(), client.get('/api/generation-jobs').json()['jobs'][0]):
        assert view['metadata']['failure']['outcomeUnknown'] is True
        assert '回执' in view['metadata']['failure']['detail']
    assert client.post(path + '/retry').status_code == 409
    with pytest.raises(GenerationJobConflict):
        repo.mark_running(job.id)
    assert not enqueued and repo.list_jobs().total == 1
    with connect(library) as conn:
        assert conn.execute('SELECT metadata FROM generation_jobs WHERE id=?', (job.id,)).fetchone()[0] == before


def test_old_gallery_provider_timing_without_start_time_is_dispatch_evidence(profiles):
    library, _, repo = profiles
    job = repo.create_job(GenerationJobCreate(provider='openai_compatible', prompt_text='Synthetic'))
    repo.record_execution(job.id, 'failed', providerMs=0)
    repo.mark_failed(job.id, 'Missing receipt')
    missing = repo.get_job(job.id)
    assert missing.started_at is None and missing.metadata['failure']['outcomeUnknown'] is True
    with pytest.raises(GenerationJobConflict):
        repo.retry_failed_job(job.id)


def test_retry_rechecks_latest_failure_under_writer_lock(profiles, monkeypatch):
    _, _, repo = profiles
    job = repo.create_job(GenerationJobCreate(provider='openai_compatible', prompt_text='Synthetic'))
    repo.mark_failed(job.id, 'known', diagnostics={'http_status': 429})
    original = repo._prepare_reference_input_clones
    def concurrent_timeout(*args, **kwargs):
        value = original(*args, **kwargs)
        repo.mark_failed(job.id, 'unknown', diagnostics={'category': 'read_timeout'})
        return value
    monkeypatch.setattr(repo, '_prepare_reference_input_clones', concurrent_timeout)
    with pytest.raises(GenerationJobConflict):
        repo.retry_failed_job(job.id)
    assert repo.list_jobs().total == 1


def test_restored_unknown_overrides_earlier_known_diagnostics(source):
    _, repo, job, _, calls = source
    with connect(repo.library) as conn:
        metadata = {**repo.jobs.get_job(job.id).metadata, 'restored_outcome_unknown': True}
        conn.execute('UPDATE generation_jobs SET metadata=? WHERE id=?', (json.dumps(metadata), job.id))
    assert post(source).status_code == 409
    with pytest.raises(GenerationJobConflict):
        repo.jobs.mark_running(job.id)
    assert repo.jobs.get_job(job.id).metadata['failure']['outcomeUnknown'] is True
    assert '历史备份' in repo.jobs.get_job(job.id).error
    assert not calls


def test_frozen_library_input_is_verified_before_any_paid_request(profiles):
    library, config, repo = profiles
    first = repo.create_job(GenerationJobCreate(prompt_text='Synthetic'))
    repo.stage_result(first.id, image_bytes(), 'original.png')
    item = repo.accept_result_as_new_item(first.id, GenerationJobAcceptAsNewItemRequest(
        title='Synthetic', auto_title=False)).item
    job = repo.create_job(GenerationJobCreate(provider='openai_compatible', prompt_text='Edit',
        parameters={'input_images': [{'source': 'library', 'image_id': item.images[0].id}]}))
    (library / job.parameters['input_images'][0]['result_path']).write_bytes(image_bytes('blue'))
    with httpx.Client(transport=httpx.MockTransport(lambda _: pytest.fail('A replaced image must not be sent'))) as client:
        with pytest.raises(OpenAICompatibleError, match='frozen library reference'):
            OpenAICompatibleProvider(config, client).run_job(library, job.id)
    assert repo.get_job(job.id).metadata['failure']['kind'] == 'reference_missing'


@pytest.mark.parametrize("source", ["edit", "copy"])
def test_gallery_edit_never_dispatches_replaced_frozen_pixels(profiles, source):
    library, config, repo = profiles
    original = repo.create_job(GenerationJobCreate(prompt_text='Synthetic original'))
    data = image_bytes('red')
    parent = repo.stage_result(original.id, data, 'original.png')
    image = ({'source': 'uploaded', 'edit_parent_id': parent.id,
              'data_url': 'data:image/png;base64,' + base64.b64encode(data).decode()}
             if source == "edit" else {'source': 'generated_result', 'result_path': parent.result_path})
    job = repo.create_job(GenerationJobCreate(provider='openai_compatible', mode='image_edit',
        prompt_text='Edit', parameters={'input_images': [image]}))
    (library / job.parameters['input_images'][0]['result_path']).write_bytes(image_bytes('blue'))
    calls = []
    def respond(request):
        calls.append(request.method)
        return httpx.Response(400, json={'error': {'message': 'unexpected dispatch'}})
    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        with pytest.raises(OpenAICompatibleError):
            OpenAICompatibleProvider(config, client).run_job(library, job.id)
    assert calls == []
    assert repo.get_job(job.id).metadata['failure']['kind'] == 'reference_missing'
    assert (library / parent.result_path).read_bytes() == data


def test_replaced_reference_blocks_library_acceptance_until_restored(profiles):
    library, _, repo = profiles
    data = image_bytes('red')
    image = {'source': 'uploaded', 'data_url': 'data:image/png;base64,' + base64.b64encode(data).decode()}
    job = repo.create_job(GenerationJobCreate(provider='openai_compatible', mode='image_edit',
        prompt_text='Edit', parameters={'input_images': [image]}))
    result = repo.stage_result(job.id, image_bytes('green'), 'output.png')
    snapshot = library / job.parameters['input_images'][0]['result_path']
    snapshot.write_bytes(image_bytes('blue'))
    body = GenerationJobAcceptAsNewItemRequest(title='Synthetic', auto_title=False)
    with pytest.raises(GenerationJobConflict, match='Frozen reference image changed'):
        repo.accept_result_as_new_item(job.id, body)
    assert repo.get_job(job.id).status == result.status
    snapshot.write_bytes(data)
    saved = repo.accept_result_as_new_item(job.id, body)
    assert saved.item.title == 'Synthetic'


def test_creation_of_results_root_cannot_mark_an_unrelated_job_pending(profiles, monkeypatch):
    library, _, repo = profiles
    job = repo.create_job(GenerationJobCreate(provider='openai_compatible', prompt_text='Synthetic'))
    target = library.resolve() / 'generation-results' / job.id
    assert not target.exists()
    original = Path.resolve

    def concurrent_creation(path, strict=False):
        # Python 3.10 on Windows can leave a long-path prefix on a missing
        # child if another worker creates the parent (WinError 3 -> 2).
        if path == target and not strict and not path.exists():
            path.parent.mkdir(exist_ok=True)
            return path.parent / 'different-spelling-of-missing-path'
        return original(path, strict=strict)

    monkeypatch.setattr(Path, 'resolve', concurrent_creation)
    assert not repo.get_job(job.id).metadata.get('local_result_recovery')
    assert repo.mark_running(job.id).status == 'running'
    repo.stage_result(job.id, image_bytes(), 'synthetic.png')
    assert repo.get_job(job.id).status == 'succeeded'


@pytest.mark.parametrize("provider", ["openai_codex_oauth_native", "xai_grok_oauth"])
@pytest.mark.parametrize("interruption", ["restart", "stale"])
def test_oauth_interruption_never_confirms_failure_or_allows_resubmission(profiles, provider, interruption):
    library, _, repo = profiles
    job = repo.create_job(GenerationJobCreate(provider=provider, prompt_text="A single image"))
    repo.mark_running(job.id)
    if interruption == "restart":
        repo.mark_running_provider_jobs_failed(provider, "Interrupted")
    else:
        with connect(library) as db:
            db.execute("UPDATE generation_jobs SET started_at=? WHERE id=?", ("2020-01-01T00:00:00Z", job.id))
        repo.mark_stale_running_failed(job.id)
    failed = repo.get_job(job.id)
    assert failed.status == "failed"
    assert failed.metadata["failure"]["outcomeUnknown"] is True
    for action in [repo.retry_failed_job, repo.mark_running]:
        with pytest.raises(GenerationJobConflict):
            action(job.id)
    assert repo.list_jobs().total == 1


@pytest.mark.parametrize("kind", ["generated", "copied", "inline"])
def test_changed_pixels_cannot_be_reauthenticated_when_a_recipe_is_reused(profiles, kind):
    library, _, repo = profiles
    data = image_bytes('red')
    parent = repo.create_job(GenerationJobCreate(prompt_text="Synthetic original"))
    parent = repo.stage_result(parent.id, data, "original.png")
    image = {'source': 'generated_result', 'result_path': parent.result_path}
    if kind != "generated":
        if kind == "inline":
            image = {'source':'uploaded', 'data_url':'data:image/png;base64,' + base64.b64encode(data).decode()}
        previous = repo.create_job(GenerationJobCreate(provider='openai_compatible', mode='image_edit',
            prompt_text="Edit", parameters={'input_images': [image]}))
        image = previous.parameters['input_images'][0]
    # Metadata carried back from a browser cannot vouch for a different image.
    (library / image["result_path"]).write_bytes(image_bytes('blue'))
    image = {**image, "frozen_sha256": hashlib.sha256(image_bytes('blue')).hexdigest()}
    total = repo.list_jobs().total
    with pytest.raises(GenerationJobConflict):
        repo.create_job(GenerationJobCreate(provider='openai_compatible', mode='image_edit',
            prompt_text="Reuse", parameters={'input_images': [image]}))
    assert repo.list_jobs().total == total


def test_reused_copy_must_be_checked_after_queueing_before_dispatch_and_acceptance(profiles):
    library, config, repo = profiles
    data = image_bytes('red')
    parent = repo.create_job(GenerationJobCreate(prompt_text='Parent'))
    parent = repo.stage_result(parent.id, data, 'original.png')
    previous = repo.create_job(GenerationJobCreate(provider='openai_compatible', mode='image_edit',
        prompt_text="Edit", parameters={'input_images':[{'result_path':parent.result_path}]}))
    spec = previous.parameters['input_images'][0]
    request = GenerationJobCreate(provider='openai_compatible', mode='image_edit',
        prompt_text="Reuse", parameters={'input_images':[spec]})
    queued, ready = repo.create_job(request), repo.create_job(request)
    repo.stage_result(ready.id, image_bytes('green'), 'confirmed.png')
    for job in (queued, ready):
        (library / job.parameters['input_images'][0]['result_path']).write_bytes(image_bytes('blue'))
    with httpx.Client(transport=httpx.MockTransport(lambda _: pytest.fail('A replaced copy was sent'))) as client:
        with pytest.raises(OpenAICompatibleError):
            OpenAICompatibleProvider(config, client).run_job(library, queued.id)
    with pytest.raises(GenerationJobConflict):
        repo.accept_result_as_new_item(ready.id)
    assert repo.get_job(ready.id).status == 'succeeded' and repo.items.list_items(limit=1).total == 0


def test_restart_marks_paid_running_job_unknown_and_blocks_ordinary_retry(profiles):
    _, _, repo = profiles
    job = repo.create_job(GenerationJobCreate(provider='openai_compatible', prompt_text='Synthetic'))
    repo.mark_running(job.id)
    repo.mark_running_provider_jobs_failed(job.provider, 'Synthetic interruption')
    assert repo.get_job(job.id).metadata['failure']['outcomeUnknown']
    with pytest.raises(GenerationJobConflict):
        repo.retry_failed_job(job.id)
    assert repo.list_jobs().total == 1


@pytest.mark.parametrize('payload,stage', [
    ({'promptFeedback': {'blockReason': 'SAFETY'}}, 'input'),
    ({'candidates': [{'finishReason': 'IMAGE_SAFETY'}]}, 'output'),
    (gemini_result(data=b'not an image'), None),
])
def test_gemini_rejection_or_bad_result_after_single_post(native_case, payload, stage):
    library, config, save = native_case
    settings = save()
    repo = GenerationJobRepository(library)
    job = repo.create_job(GenerationJobCreate(provider='openai_compatible', prompt_text='Synthetic',
        parameters={'compatible_profile_id': 'native', 'size': 'auto', 'quality': 'auto', 'output_format': 'auto'}))
    calls = []
    def respond(request):
        calls.append(request.method)
        return httpx.Response(200, json=payload)
    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        with pytest.raises(OpenAICompatibleError):
            image_provider_for_profile(settings, config=config, http_client=client).run_job(library, job.id)
    failed = repo.get_job(job.id)
    assert failed.status == 'failed'
    diagnostics = failed.metadata['error_diagnostics']
    assert diagnostics['http_status'] == 200
    failure = failed.metadata['failure']
    if stage:
        assert diagnostics['category'] == 'moderation'
        assert diagnostics['error']['moderation_details']['moderation_stage'] == stage
        assert failure['kind'] == 'moderation' and not failure['outcomeUnknown']
    else:
        assert diagnostics['category'] == 'image_decode'
        assert failure['kind'] != 'configuration' and failure['outcomeUnknown']
        with pytest.raises(GenerationJobConflict):
            repo.retry_failed_job(job.id)
    assert calls == ['POST'] and repo.list_jobs().total == 1


def test_muse_current_retry_binds_ratio_and_replays_receipt_without_second_post(source):
    _, repo, _, body, calls = source
    store = OpenAICompatibleConfig(library_path=repo.library)
    store.save({'model': 'muse-image', 'service_preset': 'muse', 'service_preset_mode': 'manual'}, profile_id='mock-b')
    body = {**body, 'imageConfig': {'profileId': 'mock-b', 'model': 'muse-image'},
            'params': {'service_preset': 'muse', 'requested_aspect_ratio': '9:16',
                       'size': 'auto', 'quality': 'auto', 'output_format': 'auto'}}
    created = post(source, body)
    assert created.status_code == 202, created.text
    job = created.json()['job']
    assert job['parameters']['requested_aspect_ratio'] == '9:16'
    assert '_queued_target' not in created.text
    result = _run_provider_job(repo.library, job['id'], 'openai_compatible')
    assert result.status == 'succeeded'
    assert post(source, body).json()['job']['id'] == job['id']
    assert len(calls) == 1 and calls[0][0].endswith('/images/edits')
    assert b'muse-image' in calls[0][1] and b'aspect_ratio' in calls[0][1] and b'9:16' in calls[0][1]
