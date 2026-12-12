"""Connections created before destination binding must not acquire new credentials by accident."""
import base64
import json

import httpx
import pytest

from backend.db import connect
from backend.schemas import GenerationJobCreate
from backend.services import agent_execution, openai_compatible
from backend.services.agent_repository import AgentError
from backend.services.generation_jobs import GenerationJobConflict
from backend.services.generation_queue import _run_provider_job
from backend.services.openai_compatible import OpenAICompatibleError
from backend.services.providers.adapters import native_images
from backend.services.providers.profiles import queued_target_identity
from test_agent_image_retry import post, source
from test_agent_image_selection import body, repo
from test_agent_workspaces import image_bytes, isolated
from test_compatible_profiles import profiles
from test_native_image_protocols import gemini_result


@pytest.fixture
def calls(monkeypatch):
    sent = []

    def respond(request):
        sent.append((request.method, request.url.host))
        if request.url.path.endswith(':generateContent'):
            return httpx.Response(200, json=gemini_result())
        return httpx.Response(200, json={'data': [{'b64_json': base64.b64encode(image_bytes()).decode()}]})

    def client(*args, **kwargs):
        return httpx.Client(transport=httpx.MockTransport(respond))

    for module in (openai_compatible, native_images, agent_execution):
        monkeypatch.setattr(module, 'create_api_client', client)
    return sent


def without_binding(library, job_id, *, remove_id=False):
    with connect(library) as conn:
        conn.execute("""UPDATE generation_jobs SET metadata=json_remove(metadata, '$._queued_target'),
            parameters=json_remove(parameters, '$.protocol_profile_fingerprint') WHERE id=?""", (job_id,))
        if remove_id:
            conn.execute("""UPDATE generation_jobs SET parameters=json_remove(parameters,
                '$.compatible_profile_id', '$.compatible_profile_name') WHERE id=?""", (job_id,))


def create(profiles, profile='second'):
    return profiles[2].create_job(GenerationJobCreate(provider='openai_compatible', prompt_text='Synthetic',
        parameters={'compatible_profile_id': profile}))


@pytest.mark.parametrize('profile', ['second', 'legacy'])
@pytest.mark.parametrize('change', ['address', 'account', 'none'])
def test_unbound_profile_cannot_use_the_current_connection(profiles, calls, profile, change):
    library, config, jobs = profiles
    job = create(profiles, profile)
    without_binding(library, job.id)
    if change != 'none':
        config.save({'api_key': 'fixture-changed', **({'base_url': 'https://new.invalid'} if change == 'address' else {})},
                    profile_id=profile)
    # Even a matching value in user-supplied parameters is not a server receipt.
    with connect(library) as conn:
        conn.execute("UPDATE generation_jobs SET parameters=json_set(parameters, '$._queued_target', ?) WHERE id=?",
                     (queued_target_identity(config.read(profile)), job.id))
    with pytest.raises(OpenAICompatibleError):
        _run_provider_job(library, job.id, job.provider)
    current = jobs.get_job(job.id)
    assert current.status == 'failed'
    assert current.metadata['failure']['kind'] == 'configuration'
    assert current.metadata['failure']['outcomeUnknown'] is False
    assert '草稿' in current.error and 'fixture-changed' not in json.dumps(current.model_dump())
    with pytest.raises(GenerationJobConflict, match='草稿'):
        jobs.retry_failed_job(job.id)
    assert calls == [] and jobs.list_jobs().total == 1


@pytest.mark.parametrize('discard', [False, True])
@pytest.mark.parametrize('requested_only', [False, True])
def test_retry_never_rebinds_an_old_named_profile_or_discards_a_paid_result(profiles, calls, discard, requested_only):
    library, config, jobs = profiles
    job = create(profiles)
    if discard:
        ready = jobs.stage_result(job.id, image_bytes(), 'synthetic.png')
    else:
        jobs.mark_failed(job.id, 'Limited', diagnostics={'http_status': 429})
    without_binding(library, job.id, remove_id=requested_only)
    if requested_only:
        with connect(library) as conn:
            conn.execute("UPDATE generation_jobs SET metadata=json_set(metadata, '$.requested.compatible_profile_id', ?) WHERE id=?",
                         ('second', job.id))
    config.save({'base_url': 'https://new.invalid', 'api_key': 'fixture-changed'}, profile_id='second')
    with pytest.raises(GenerationJobConflict, match='草稿'):
        (jobs.discard_and_retry_job if discard else jobs.retry_failed_job)(job.id)
    current = jobs.get_job(job.id)
    if discard:
        assert current.status == 'succeeded' and current.result_path == ready.result_path
        assert (library / current.result_path).read_bytes() == image_bytes()
    else:
        assert current.status == 'failed'
    assert not current.metadata.get('retried_by_generation_job_id')
    assert calls == [] and jobs.list_jobs().total == 1


@pytest.mark.parametrize('retry', [False, True])
def test_true_single_provider_legacy_record_stays_on_legacy_after_default_changes(profiles, calls, retry):
    library, config, jobs = profiles
    job = create(profiles, 'legacy')
    without_binding(library, job.id, remove_id=True)
    config.set_default('second')
    if retry:
        jobs.mark_failed(job.id, 'Limited', diagnostics={'http_status': 429})
        job = jobs.retry_failed_job(job.id)
    assert _run_provider_job(library, job.id, job.provider).status == 'succeeded'
    assert calls == [('POST', 'first.example')]


def test_pre_profile_receipt_cannot_redirect_an_explicit_profile_to_legacy(profiles, calls):
    library, _, jobs = profiles
    job = create(profiles)
    jobs.mark_failed(job.id, 'Limited', diagnostics={'http_status': 429})
    without_binding(library, job.id)
    with connect(library) as conn:
        conn.execute("""UPDATE generation_jobs SET metadata=json_set(metadata,
            '$.requested.compatible_profile_id', 'legacy') WHERE id=?""", (job.id,))
    with pytest.raises(GenerationJobConflict, match='草稿'):
        jobs.retry_failed_job(job.id)
    assert not calls and jobs.list_jobs().total == 1


def test_native_fingerprint_does_not_authorize_switching_protocol_on_discard(profiles, calls):
    library, config, jobs = profiles
    config.save({'protocol': 'gemini_native', 'model': 'gemini-3.1-flash-image',
                 'api_key': 'fixture-native'}, profile_id='second')
    ready = jobs.stage_result(create(profiles).id, image_bytes(), 'synthetic.png',
                              {'requested': {'protocol': 'openai_compatible'}})
    config.save({'protocol': 'openai_compatible', 'api_key': 'fixture-changed'}, profile_id='second')
    with pytest.raises(GenerationJobConflict):
        jobs.discard_and_retry_job(ready.id)
    assert (library / ready.result_path).read_bytes() == image_bytes()
    assert not calls and jobs.list_jobs().total == 1


@pytest.mark.parametrize('state', ['same', 'missing', 'changed'])
def test_native_jobs_retain_their_own_fingerprint_before_retry_or_dispatch(profiles, calls, state):
    library, config, jobs = profiles
    config.save({'protocol': 'gemini_native', 'model': 'gemini-3.1-flash-image',
                 'base_url': 'https://original.invalid', 'api_key': 'fixture-native'}, profile_id='second')
    queued = create(profiles)
    ready = jobs.stage_result(create(profiles).id, image_bytes(), 'synthetic.png')
    if state == 'missing':
        for job in (queued, ready):
            without_binding(library, job.id)
    if state != 'same':
        config.save({'api_key': 'fixture-changed'}, profile_id='second')
        with pytest.raises(OpenAICompatibleError):
            _run_provider_job(library, queued.id, queued.provider)
        with pytest.raises(GenerationJobConflict):
            jobs.discard_and_retry_job(ready.id)
        assert (library / ready.result_path).read_bytes() == image_bytes()
        assert jobs.get_job(ready.id).status == 'succeeded' and not calls
    else:
        assert _run_provider_job(library, queued.id, queued.provider).status == 'succeeded'
        retry = jobs.discard_and_retry_job(ready.id).retry_job
        assert _run_provider_job(library, retry.id, retry.provider).status == 'succeeded'
        assert calls == [('POST', 'original.invalid')] * 2


@pytest.mark.parametrize('changed', [False, True])
def test_historical_hybrid_task_uses_the_independently_verified_agent_profile(repo, calls, changed):
    repo.create_round('conversation', body(repo))
    job = agent_execution.create_image_job(repo, 'request', 1, 'call', 'single', 'Synthetic', {})
    without_binding(repo.library, job.id)
    if changed:
        openai_compatible.OpenAICompatibleConfig(library_path=repo.library).save(
            {'api_key': 'fixture-changed'}, profile_id='image_a')
        with pytest.raises(AgentError) as exc:
            _run_provider_job(repo.library, job.id, job.provider)
        assert exc.value.code == 'profile_changed' and calls == []
    else:
        assert _run_provider_job(repo.library, job.id, job.provider).status == 'succeeded'
        assert len(calls) == 1


@pytest.mark.parametrize('drop_digest', [False, True])
def test_historical_agent_retry_still_verifies_its_own_digest(source, drop_digest):
    _, repo, _, _, calls = source
    job = post(source).json()['job']
    without_binding(repo.library, job['id'])
    if drop_digest:
        with connect(repo.library) as conn:
            conn.execute("UPDATE generation_jobs SET metadata=json_remove(metadata, '$.agentRetry.profileDigest') WHERE id=?",
                         (job['id'],))
        with pytest.raises(AgentError) as exc:
            _run_provider_job(repo.library, job['id'], job['provider'])
        assert exc.value.code == 'profile_changed' and calls == []
    else:
        assert _run_provider_job(repo.library, job['id'], job['provider']).status == 'succeeded'
        assert len(calls) == 1
