"""Old Gallery retry metadata must not bypass the original Agent authorization."""
import json

import pytest
from fastapi.testclient import TestClient

from backend.db import connect
from backend.main import create_app
from backend.schemas import GenerationJobCreate
from backend.services import generation_queue as queue
from backend.services.agent_execution import create_image_job
from backend.services.agent_repository import AgentError
from backend.services.generation_jobs import GenerationJobConflict, GenerationJobRepository
from backend.services.library_archives import backup_library, restore_library
from test_agent_image_selection import body, repo
from test_agent_paid_outcomes import regenerate
from test_agent_recipe_execution import mock_provider
from test_agent_workspaces import image_bytes


@pytest.fixture
def hybrid(repo, monkeypatch):
    monkeypatch.setattr('backend.routers.generation_jobs.enqueue_generation_jobs', lambda *a, **kw: None)
    monkeypatch.setattr('backend.routers.agent_image_retry.enqueue_generation_jobs', lambda *a, **kw: None)
    calls = mock_provider(monkeypatch)
    repo.create_round('conversation', body(repo))
    job = create_image_job(repo, 'request', 1, 'call', 'single', 'Synthetic square', {})
    assert queue._run_provider_job(repo.library, job.id, job.provider).status == 'succeeded'
    repo.update('request', state='completed', outcome='known')
    assert len(calls) == 1
    return job, calls


def legacy_discard(repo, monkeypatch, job):
    # Reproduce the previously permitted Gallery action on a successful Agent
    # job, using the actual discard transaction and its two persisted links.
    with monkeypatch.context() as old:
        old.setattr(GenerationJobRepository, '_check_gallery_retry', staticmethod(lambda conn, row: None))
        return repo.jobs.discard_and_retry_job(job.id).retry_job


def retry_current(client, repo, job, key):
    return client.post(f'/api/generation-jobs/{job.id}/retry-current', json={
        'retryId': key, 'conversationId': 'conversation', 'configRevision': repo.config()['revision'],
        'imageConfig': {'profileId': 'image_a', 'model': 'gpt-image-agent'},
        'params': {'size': '1024x1024', 'quality': 'auto', 'output_format': 'png'}, 'confirmed': True})


def test_old_gallery_timeout_blocks_regenerate_and_resume(repo, monkeypatch, hybrid):
    job, calls = hybrid
    child = legacy_discard(repo, monkeypatch, job)
    before = repo.progress_token('request')
    repo.jobs.mark_failed(child.id, 'Gateway timeout', diagnostics={'http_status': 504})
    assert repo.progress_token('request') != before
    regenerate(repo, monkeypatch, 'request')
    assert repo.snapshot('conversation')['conversation']['rounds'][0]['retryTaskIds'] == [child.id]
    assert repo.progress_view('request')['round']['retryTaskIds'] == [child.id]
    repo.update('request', state='interrupted', outcome='known')
    assert not repo.snapshot('conversation')['request']['canResume']
    with pytest.raises(AgentError, match='原模型请求'):
        repo.resume('request', 'resume-1')
    assert len(calls) == 1


def test_multihop_legacy_retry_keeps_local_evidence_and_blocks_paid_replay(repo, monkeypatch, hybrid):
    job, calls = hybrid
    first = legacy_discard(repo, monkeypatch, job)
    repo.jobs.mark_failed(first.id, 'Rejection', diagnostics={'http_status': 400})
    with monkeypatch.context() as old:
        old.setattr(GenerationJobRepository, '_check_gallery_retry', staticmethod(lambda conn, row: None))
        last = repo.jobs.retry_failed_job(first.id)
    repo.jobs.mark_failed(last.id, 'Rejection', diagnostics={'http_status': 400})
    directory = repo.library / 'generation-results' / last.id
    directory.mkdir(parents=True, exist_ok=True)
    receipt = directory / 'local-result.json'
    receipt.write_text('incomplete')
    regenerate(repo, monkeypatch, 'request', blocked_code='local_result_pending')
    assert repo.snapshot('conversation')['conversation']['rounds'][0]['retryTaskIds'] == [first.id, last.id]
    assert receipt.read_text() == 'incomplete'
    with pytest.raises(GenerationJobConflict):
        repo.jobs.retry_failed_job(last.id)
    assert len(calls) == 1


def test_legacy_sibling_guards_queued_agent_retry_too(repo, monkeypatch, hybrid):
    job, calls = hybrid
    client = TestClient(create_app(repo.library))
    retry = retry_current(client, repo, job, 'retry').json()['job']
    child = legacy_discard(repo, monkeypatch, job)
    repo.jobs.mark_failed(child.id, 'Gateway timeout', diagnostics={'http_status': 504})
    assert not repo.jobs.next_queued_provider_jobs(job.provider, limit=10)
    with pytest.raises(GenerationJobConflict):
        repo.jobs.mark_running(retry['id'], queued_only=True)
    assert len(calls) == 1


def test_explicit_regenerate_with_known_legacy_failure_remains_available(repo, monkeypatch, hybrid):
    job, calls = hybrid
    child = legacy_discard(repo, monkeypatch, job)
    repo.jobs.mark_failed(child.id, 'Rejection', diagnostics={'http_status': 400})
    regenerate(repo, monkeypatch, 'request', allowed=True)
    assert len(calls) == 1


def test_retry_successful_child_after_discarding_original(repo, hybrid):
    original, calls = hybrid
    client = TestClient(create_app(repo.library))
    first = retry_current(client, repo, original, 'first').json()['job']
    child = queue._run_provider_job(repo.library, first['id'], original.provider)
    assert child.status == 'succeeded'
    assert client.post(f'/api/generation-jobs/{original.id}/discard').status_code == 200
    assert retry_current(client, repo, original, 'invalid').status_code == 409
    second = retry_current(client, repo, child, 'second')
    assert second.status_code == 202, second.text
    assert queue._run_provider_job(repo.library, second.json()['job']['id'], original.provider).status == 'succeeded'
    assert len(calls) == 3


def test_retry_dispatch_verifies_leftover_committed_receipt(repo, monkeypatch, hybrid):
    original, calls = hybrid
    client = TestClient(create_app(repo.library))
    first = retry_current(client, repo, original, 'first').json()['job']
    with monkeypatch.context() as cleanup:
        cleanup.setattr('backend.services.generation_result_recovery.clear_receipt', lambda *_: None)
        child = queue._run_provider_job(repo.library, first['id'], original.provider)
    assert child.status == 'succeeded'
    marker = repo.library / 'generation-results' / child.id / 'local-result.json'
    assert marker.is_file() and repo.jobs.local_result_recovery(child.id) is None
    second = retry_current(client, repo, child, 'second')
    assert second.status_code == 202, second.text
    queued = second.json()['job']['id']
    assert [j.id for j in repo.jobs.next_queued_provider_jobs(original.provider, limit=1)] == [queued]
    assert queue._run_provider_job(repo.library, queued, original.provider).status == 'succeeded'
    assert len(calls) == 3


@pytest.mark.parametrize('state', ['queued', 'rejected'])
def test_legacy_gallery_sibling_of_unknown_agent_retry_cannot_dispatch(repo, monkeypatch, hybrid, state):
    job, calls = hybrid
    client = TestClient(create_app(repo.library))
    retry = retry_current(client, repo, job, 'retry').json()['job']
    repo.jobs.mark_failed(retry['id'], 'Gateway timeout', diagnostics={'http_status': 504})
    child = legacy_discard(repo, monkeypatch, job)
    if state == 'queued':
        ordinary = repo.jobs.create_job(GenerationJobCreate(provider=job.provider, prompt_text='Independent',
            parameters={'compatible_profile_id': 'image_a'}))
        assert [j.id for j in repo.jobs.next_queued_provider_jobs(job.provider, limit=1)] == [ordinary.id]
        with pytest.raises(GenerationJobConflict):
            queue._run_provider_job(repo.library, child.id, job.provider)
        assert len(calls) == 1
        assert queue._run_provider_job(repo.library, ordinary.id, job.provider).status == 'succeeded'
        assert len(calls) == 2
    else:
        repo.jobs.mark_failed(child.id, 'Rejected', diagnostics={'http_status': 400})
        reply = client.post(f'/api/generation-jobs/{child.id}/retry')
        assert reply.status_code == 409
        assert repo.jobs.list_jobs().total == 3 and len(calls) == 1
    assert client.get(f'/api/generation-jobs/{child.id}').json()['metadata']['retry_lineage_blocked']
    page = client.get('/api/generation-jobs?prepare_references=false').json()['jobs']
    assert next(item for item in page if item['id'] == child.id)['metadata']['retry_lineage_blocked']
    assert set(repo.snapshot('conversation')['conversation']['rounds'][0]['retryTaskIds']) == {retry['id'], child.id}


@pytest.mark.parametrize('damage', ['missing', 'cycle', 'wrong_parent'])
def test_incomplete_legacy_chain_never_grants_replay(repo, monkeypatch, hybrid, damage):
    job, calls = hybrid
    child = legacy_discard(repo, monkeypatch, job)
    with connect(repo.library) as conn:
        if damage == 'missing':
            conn.execute('DELETE FROM generation_jobs WHERE id=?', (child.id,))
        elif damage == 'cycle':
            conn.execute("UPDATE generation_jobs SET metadata=json_set(metadata,'$.retried_by_generation_job_id',?) WHERE id=?",
                         (job.id, child.id))
        else:
            conn.execute("UPDATE generation_jobs SET metadata=json_set(metadata,'$.retry_of_generation_job_id','missing') WHERE id=?",
                         (child.id,))
    regenerate(repo, monkeypatch, 'request')
    assert not repo.jobs.next_queued_provider_jobs(job.provider, limit=10)
    assert len(calls) == 1


@pytest.mark.parametrize('label', ['agent', 'agentRetry'])
def test_manual_scalar_labels_allow_gallery_retry_after_restore(repo, tmp_path, label):
    client = TestClient(create_app(repo.library))
    job = repo.jobs.create_job(GenerationJobCreate(prompt_text='Synthetic'))
    result = client.post(f'/api/generation-jobs/{job.id}/result',
                         files={'file': ('local.png', image_bytes(), 'image/png')},
                         data={'metadata': json.dumps({label: 'Synthetic'})})
    assert result.status_code == 200, result.text
    archive = backup_library(repo.library, tmp_path / 'manual.tar.gz')
    restored = tmp_path / 'restored'
    restore_library(archive, restored, confirm=True)
    for folder in (repo.library, restored):
        reply = TestClient(create_app(folder)).post(f'/api/generation-jobs/{job.id}/discard-and-retry')
        assert reply.status_code == 200, reply.text
        assert reply.json()['discarded_job']['metadata'][label] == 'Synthetic'
        assert reply.json()['retry_job']['provider'] == 'manual_upload'


@pytest.mark.parametrize('provider,label', [('manual_upload', {}), ('openai_compatible', 'Synthetic')])
def test_non_scalar_or_automated_markers_still_require_review(repo, provider, label):
    payload = GenerationJobCreate(provider=provider, prompt_text='Test',
        parameters={'compatible_profile_id': 'image_a'} if provider == 'openai_compatible' else {})
    job = repo.jobs.create_job(payload)
    repo.jobs.stage_result(job.id, image_bytes(), 'source.png', {'agent': label})
    with pytest.raises(GenerationJobConflict, match='Agent'):
        repo.jobs.discard_and_retry_job(job.id)
    assert repo.jobs.get_job(job.id).status == 'succeeded'


def test_independent_gallery_retries_still_start_and_complete(repo, monkeypatch):
    calls = mock_provider(monkeypatch)
    job = repo.jobs.create_job(GenerationJobCreate(provider='openai_compatible', prompt_text='Synthetic',
        parameters={'compatible_profile_id': 'image_a'}))
    repo.jobs.mark_failed(job.id, 'Rejected', diagnostics={'http_status': 400})
    child = repo.jobs.retry_failed_job(job.id)
    assert queue._run_provider_job(repo.library, child.id, child.provider).status == 'succeeded'
    final = repo.jobs.discard_and_retry_job(child.id).retry_job
    assert [j.id for j in repo.jobs.next_queued_provider_jobs(job.provider, limit=1)] == [final.id]
    assert queue._run_provider_job(repo.library, final.id, final.provider).status == 'succeeded'
    assert len(calls) == 2
