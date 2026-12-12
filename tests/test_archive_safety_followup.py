"""An offline restore may observe the past, but cannot authorize new external work."""
import hashlib
import json
from pathlib import Path
import time

import pytest
from fastapi.testclient import TestClient

from backend.db import connect
from backend.main import create_app
from backend.agent_schemas import AgentRoundCreate
from backend.schemas import GenerationJobCreate, GenerationJobAcceptAsNewItemRequest
from backend.services import agent_execution, capture_organizer, generation_queue
from backend.services.agent_repository import AgentRepository
from backend.services.generation_jobs import GenerationJobConflict, GenerationJobRepository
from backend.services.generation_submissions import Submission, perform
from backend.services.library_archives import LibraryArchiveError, backup_library, restore_library, verify_backup
from test_agent_execution_correctness import image_result, start, transport
from test_agent_image_selection import body, repo
from test_agent_workspaces import image_bytes
from test_generation_result_recovery import provider_case
from test_library_archives import _rewrite_archive


def test_snapshot_then_paid_completion_then_restore_never_replays(provider_case, monkeypatch, tmp_path):
    library, jobs, job, provider, calls = provider_case
    action = {'prompt_text': 'Manual work'}
    manual, created = perform(jobs, 'manual-action', 'job', action, lambda submission:
                              jobs.create_job(GenerationJobCreate(**action), submission=submission))
    assert created
    archive = backup_library(library, tmp_path / 'before.tar.gz')
    monkeypatch.setattr(generation_queue, '_provider_for', lambda _: provider)
    # A normal application start still drains its live queue.
    with TestClient(create_app(library)):
        deadline = time.monotonic() + 5
        while jobs.get_job(job.id).status in {'queued', 'running'} and time.monotonic() < deadline:
            time.sleep(0.01)
        assert jobs.get_job(job.id).status == 'succeeded'
    assert len(calls) == 1 and calls[0].method == 'POST'
    destination = tmp_path / 'restored'
    restore_library(archive, destination, confirm=True)
    restored = GenerationJobRepository(destination)
    previous, created = perform(restored, 'manual-action', 'job', action, lambda _: pytest.fail("Lost submission"))
    assert not created and previous.id == manual.id
    for _ in range(2):
        with TestClient(create_app(destination)):
            assert restored.get_job(manual.id).status == 'queued'
        assert len(calls) == 1
        snapshot = restored.get_job(job.id)
        assert snapshot.status == 'failed'
        assert snapshot.metadata['failure']['outcomeUnknown']
        assert snapshot.metadata['restored_outcome_unknown']
        assert '备份' in snapshot.error
        with pytest.raises(GenerationJobConflict):
            restored.retry_failed_job(job.id)
    assert restored.list_jobs().total == 2
    assert jobs.get_job(job.id).status == 'succeeded'


def test_legacy_interrupted_jobs_are_not_replayed_after_restore(tmp_path):
    jobs = GenerationJobRepository(tmp_path / "source")
    old_ids = []
    for stale in (False, True):
        job = jobs.create_job(GenerationJobCreate(provider="openai_codex_oauth_native", prompt_text="Synthetic"))
        jobs.mark_running(job.id)
        jobs.mark_failed(job.id, "stale running" if stale else
                         "Generation job was interrupted by backend restart. Retry to run it again.")
        if stale:
            with connect(jobs.library_path) as conn:
                conn.execute("""UPDATE generation_jobs SET metadata=json_set(metadata,
                             '$.stale_running_marked_failed',json('true')) WHERE id=?""", (job.id,))
        old_ids.append(job.id)
    archive = backup_library(jobs.library_path, tmp_path / "original.tar.gz")
    restored = tmp_path / "restored"
    restore_library(archive, restored, confirm=True)
    jobs = GenerationJobRepository(restored)
    for job_id in old_ids:
        assert jobs.get_job(job_id).metadata["failure"]["outcomeUnknown"] is True
        with pytest.raises(GenerationJobConflict):
            jobs.retry_failed_job(job_id)
        with pytest.raises(GenerationJobConflict):
            jobs.mark_running(job_id)
    assert jobs.list_jobs().total == 2


def test_manual_metadata_labels_do_not_break_archive(tmp_path):
    jobs = GenerationJobRepository(tmp_path / "source")
    job = jobs.create_job(GenerationJobCreate(prompt_text="Synthetic"))
    result = jobs.stage_result(job.id, image_bytes(), "local.png", {"agent": "Synthetic", "agentRetry": "Label"})
    archive = backup_library(jobs.library_path, tmp_path / "manual.tar.gz")
    restored = tmp_path / "restored"
    restore_library(archive, restored, confirm=True)
    assert GenerationJobRepository(restored).get_job(job.id).metadata["agent"] == "Synthetic"
    assert (restored / result.result_path).read_bytes() == image_bytes()


def test_hybrid_discard_retry_checks_agent_reference_before_discard(repo):
    asset = repo.store_asset(image_bytes("green"), None)
    payload = body(repo).model_dump(by_alias=True)
    payload["refs"] = [{"kind": "upload", "uploadId": asset["id"]}]
    repo.create_round("conversation", AgentRoundCreate.model_validate(payload))
    job = agent_execution.create_image_job(repo, "request", 1, "call", "single",
                                           'Synthetic <ref id="round-1-reference-1" />',
                                           {"round-1-reference-1": asset["id"]})
    repo.jobs.mark_running(job.id)
    result = repo.jobs.stage_result(job.id, image_bytes("blue"), "receipt.png", job_snapshot=job)
    repo.update("request", state="completed", outcome="known")
    (repo.library / result.parameters["input_images"][0]["result_path"]).write_bytes(image_bytes("orange"))
    with pytest.raises(GenerationJobConflict):
        repo.jobs.discard_and_retry_job(job.id)
    assert repo.jobs.get_job(job.id).status == "succeeded"
    assert (repo.library / result.result_path).read_bytes() == image_bytes("blue")
    assert repo.jobs.list_jobs().total == 1


def test_rejected_upload_cannot_mint_recovery_evidence_after_restore(provider_case, tmp_path):
    library, _, job, _, calls = provider_case
    archive = backup_library(library, tmp_path / "snapshot.tar.gz")
    restored = tmp_path / "restored"
    restore_library(archive, restored, confirm=True)
    repo = GenerationJobRepository(restored)
    original = repo.get_job(job.id)
    assert original.metadata["restored_outcome_unknown"]
    url = "/api/generation-jobs/" + job.id
    with TestClient(create_app(restored)) as client:
        assert client.post(url + "/result", files={"file": ("local.png", image_bytes(), "image/png")}).status_code == 409
        assert client.post(url + "/recover-result").status_code == 409
        assert repo.local_result_recovery(job.id) is None
        assert not list((restored / "generation-results" / job.id).glob("*"))
    assert repo.get_job(job.id) == original
    assert not calls


@pytest.mark.parametrize('phase', ['pending', 'running'])
def test_restored_agent_and_organizer_work_is_held_before_startup(repo, monkeypatch, tmp_path, phase):
    start(repo)
    job = agent_execution.create_image_job(repo, 'request', 1, 'test', 'single', 'synthetic', {})
    if phase == 'running':
        repo.update('request', state='running', outcome='unknown')
        repo.jobs.mark_running(job.id)
    with connect(repo.library) as connection:
        connection.execute("INSERT INTO items(id,title,slug,created_at,updated_at) VALUES ('i','Synthetic','i','now','now')")
        connection.execute("INSERT INTO capture_requests VALUES ('capture','hash','i','now')")
        connection.execute("INSERT INTO capture_organizer_jobs(request_id,item_id,status,created_at) VALUES ('capture','i',?,'now')", (phase,))
        connection.execute("INSERT INTO gallery_title_jobs(item_id,status,created_at) VALUES ('i',?,'now')", (phase,))
    archive = backup_library(repo.library, tmp_path / 'before.tar.gz')
    destination = tmp_path / 'restored'
    restore_library(archive, destination, confirm=True)
    dispatched = []
    monkeypatch.setattr(agent_execution, 'schedule_request', lambda *a: dispatched.append('agent'))
    monkeypatch.setattr(capture_organizer, 'run_job', lambda *a: dispatched.append('capture'))
    monkeypatch.setattr(capture_organizer, 'run_gallery_title', lambda *a: dispatched.append('gallery'))
    monkeypatch.setattr(generation_queue, '_run_provider_job', lambda *a: dispatched.append('image'))
    restored = AgentRepository(destination)
    with connect(destination) as connection:
        for table in ('capture_organizer_jobs', 'gallery_title_jobs'):
            assert connection.execute(f'SELECT status FROM {table}').fetchone()[0] == 'uncertain'
    with TestClient(create_app(destination)):
        request = restored.request('request')
        assert request['state'] == request['upstream_outcome'] == 'unknown'
        assert '备份' in request['round']['error']
        assert request['round']['status'] == 'error'
        assert restored.jobs.get_job(job.id).metadata['restored_outcome_unknown']
    assert not dispatched


def successful_native(repo, monkeypatch):
    start(repo, native=True)
    calls = transport(monkeypatch, payload={'status':'completed', 'output':[image_result()]})
    agent_execution.run_request(repo.library, 'request')
    job = repo.jobs.get_job(repo.request('request')['round']['outputTaskIds'][0])
    assert job.status == 'succeeded' and len(calls) == 1
    return calls, job


def test_native_discard_before_restart_does_not_break_backup(repo, monkeypatch, tmp_path):
    calls, job = successful_native(repo, monkeypatch)
    path = repo.library / job.result_path
    assert path.read_bytes() == image_bytes()
    verify_backup(backup_library(repo.library, tmp_path / 'before.tar.gz'))
    assert not (path.parent / 'native-final.json').exists()
    assert repo.jobs.discard_job(job.id).status == 'discarded'
    assert not path.exists()
    archive = backup_library(repo.library, tmp_path / 'after.tar.gz')
    verify_backup(archive)
    destination = tmp_path / 'restored'
    restore_library(archive, destination, confirm=True)
    with TestClient(create_app(destination)):
        assert GenerationJobRepository(destination).get_job(job.id).status == 'discarded'
    assert len(calls) == 1


@pytest.mark.parametrize('damage', [None, 'hash', 'link', 'unwritable'])
def test_legacy_native_markers_require_exact_proof_before_discard(repo, monkeypatch, tmp_path, damage):
    original = Path.unlink
    def deny_marker(path, *a, **k):
        if path.name == 'native-final.json':
            raise PermissionError('Synthetic cleanup interruption')
        return original(path, *a, **k)
    with monkeypatch.context() as patch:
        patch.setattr(Path, 'unlink', deny_marker)
        calls, job = successful_native(repo, monkeypatch)
    image = repo.library / job.result_path
    marker = image.parent / 'native-final.json'
    assert marker.exists()
    if damage == 'hash':
        image.write_bytes(image_bytes('blue'))
    elif damage == 'link':
        with connect(repo.library) as conn:
            conn.execute("DELETE FROM agent_tool_jobs WHERE job_id=?", (job.id,))
    elif damage == 'unwritable':
        monkeypatch.setattr(Path, 'unlink', deny_marker)
    if damage:
        with pytest.raises(GenerationJobConflict):
            repo.jobs.discard_job(job.id)
        assert repo.jobs.get_job(job.id).status == 'succeeded'
        assert marker.is_file() and image.is_file()
    else:
        repo.jobs.discard_job(job.id)
        assert not marker.exists() and not image.exists()
        verify_backup(backup_library(repo.library, tmp_path / 'discarded.tar.gz'))
    assert len(calls) == 1


def accepted_image(jobs):
    job = jobs.create_job(GenerationJobCreate(prompt_text='A geometric shape'))
    jobs.stage_result(job.id, image_bytes(), 'original.png')
    saved = jobs.accept_result_as_new_item(job.id, GenerationJobAcceptAsNewItemRequest(title='Shape', auto_title=False))
    return saved.item.images[0]


def test_missing_submission_ledger_cannot_be_published(repo, tmp_path):
    with connect(repo.library) as conn:
        conn.execute("DROP TABLE generation_submissions")
    with pytest.raises(LibraryArchiveError, match="generation_submissions"):
        backup_library(repo.library, tmp_path / 'missing.tar.gz')
    assert not (tmp_path / 'missing.tar.gz').exists()


def test_interrupted_save_preserves_hashed_claim_and_can_finish_after_restore(repo, tmp_path):
    job = repo.jobs.create_job(GenerationJobCreate(prompt_text='Keep this result'))
    repo.jobs.stage_result(job.id, image_bytes(), 'result.png')
    key = 'synthetic_action'
    payload = [job.id, 'new', {'title': 'Recovered'}]
    submission = Submission.for_action(key, 'accept', payload)
    repo.jobs._claim_acceptance(job.id, require_source_item=False, submission=submission)
    # Crash before registration. Only a stale lease can be reclaimed.
    with connect(repo.library) as conn:
        conn.execute("UPDATE generation_jobs SET metadata=json_set(metadata, "
                     "'$._generation_accept_claim_at','2020-01-01T00:00:00+00:00') WHERE id=?", (job.id,))
    archive = backup_library(repo.library, tmp_path / 'interrupted.tar.gz')
    verify_backup(archive)
    restored = tmp_path / 'restore'
    restore_library(archive, restored, confirm=True)
    jobs = GenerationJobRepository(restored)
    claim = jobs.get_job(job.id).metadata['_generation_accept_claim']
    assert claim['submission'] == [hashlib.sha256(key.encode()).hexdigest(), submission.fingerprint]
    recovered, fresh = perform(jobs, key, 'accept', payload, lambda action: jobs.accept_result_as_new_item(
        job.id, GenerationJobAcceptAsNewItemRequest(title='Recovered', auto_title=False), submission=action))
    assert fresh and recovered.job.status == 'accepted'
    again, fresh = perform(jobs, key, 'accept', payload, lambda _: pytest.fail("Duplicate acceptance"))
    assert not fresh and again.job.id == job.id and again.item.id == recovered.item.id
    verify_backup(backup_library(restored, tmp_path / 'completed.tar.gz'))


@pytest.mark.parametrize('evidence', [
    None, [], ['a' * 64], ['a' * 64, 'b' * 64, 'extra'], ['a' * 64, 'B' * 64],
    ['sk-' + 'a' * 61, 'b' * 64], ['a' * 64, 'access_token=credential-canary'],
    {'a' * 64: '', 'b' * 64: ''}, [None, 'b' * 64],
])
def test_interrupted_save_rejects_invalid_submission_claim(repo, tmp_path, evidence):
    job = repo.jobs.create_job(GenerationJobCreate(prompt_text='Synthetic'))
    claim = {'token': 'accept_0123456789abcdef', 'mode': 'new_item', 'submission': evidence}
    with connect(repo.library) as conn:
        conn.execute('UPDATE generation_jobs SET metadata=? WHERE id=?',
                     (json.dumps({'_generation_accept_claim': claim}), job.id))
    with pytest.raises(LibraryArchiveError, match='invalid internal generation acceptance claim'):
        backup_library(repo.library, tmp_path / 'invalid-claim.tar.gz')


@pytest.mark.parametrize('column', ['request_id', 'fingerprint'])
def test_backup_rejects_non_digest_submission_ledger(repo, tmp_path, column):
    with connect(repo.library) as conn:
        conn.execute('PRAGMA ignore_check_constraints=ON')
        conn.execute("INSERT INTO generation_submissions(request_id,fingerprint,kind,resource_id,created_at) "
                     "VALUES (?,?,'job','gen_deleted','now')", ('a' * 64, 'b' * 64))
        conn.execute(f"UPDATE generation_submissions SET {column}=?", ('sk-' + 'x' * 61,))
    with pytest.raises(LibraryArchiveError):
        backup_library(repo.library, tmp_path / 'invalid-ledger.tar.gz')
    assert not (tmp_path / 'invalid-ledger.tar.gz').exists()


@pytest.mark.parametrize('raise_clause', ["RAISE(ABORT, 'Cannot secure old work')", "RAISE(IGNORE)"])
def test_restore_failure_securing_old_queue_preserves_active_library(provider_case, tmp_path, raise_clause):
    source, jobs, job, _, calls = provider_case
    with connect(source) as conn:
        conn.execute("CREATE TRIGGER fail_hold BEFORE UPDATE OF status ON generation_jobs "
                     f"BEGIN SELECT {raise_clause}; END")
    archive = backup_library(source, tmp_path / 'queue.tar.gz')
    target = tmp_path / 'active'
    active = GenerationJobRepository(target)
    original = accepted_image(active)
    with pytest.raises(LibraryArchiveError, match='secure outstanding work'):
        restore_library(archive, target, confirm=True)
    assert (target / original.original_path).read_bytes() == image_bytes()
    assert jobs.get_job(job.id).status == 'queued'
    assert not calls


@pytest.mark.parametrize('retained', [False, True])
def test_library_copy_uses_actual_frozen_bytes_after_source_deletion(repo, tmp_path, retained):
    image = accepted_image(repo.jobs)
    ref = {'source': 'library', 'image_id': image.id, 'frozen_sha256': 'b' * 64}
    edit = repo.jobs.create_job(GenerationJobCreate(prompt_text='Edit', parameters={'input_images': [ref]}))
    frozen = edit.parameters['input_images'][0]
    path = repo.library / frozen['result_path']
    repo.jobs.items.delete_item(image.item_id)
    repo.jobs.items.purge_item(image.item_id)
    if retained:
        ref['result_path'] = frozen['result_path']
        edit = repo.jobs.create_job(GenerationJobCreate(prompt_text='Edit again', parameters={'input_images': [ref]}))
        frozen = edit.parameters['input_images'][0]
    assert frozen['frozen_sha256'] == hashlib.sha256(path.read_bytes()).hexdigest()
    verify_backup(backup_library(repo.library, tmp_path / 'good.tar.gz'))
    path.write_bytes(image_bytes('blue'))
    with pytest.raises(LibraryArchiveError, match='SHA-256'):
        backup_library(repo.library, tmp_path / 'bad.tar.gz')


@pytest.mark.parametrize('kind', ['original', 'result', 'agent', 'clone', 'missing_clone'])
def test_backup_requires_owned_original_and_frozen_inputs(repo, tmp_path, kind):
    jobs = repo.jobs
    job = jobs.create_job(GenerationJobCreate(prompt_text='Synthetic'))
    staged = jobs.stage_result(job.id, image_bytes(), 'source.png')
    if kind == 'original':
        path = accepted_image(jobs).original_path
    elif kind == 'result':
        path = staged.result_path
    elif kind == 'agent':
        path = repo.asset(repo.store_asset(image_bytes(), None)['id'])['path']
    else:
        edit = jobs.create_job(GenerationJobCreate(prompt_text='Edit',
            parameters={'input_images': [{'result_path': staged.result_path}]}))
        path = edit.parameters['input_images'][0]['result_path']
        assert path != staged.result_path
        jobs.discard_job(job.id)
    verify_backup(backup_library(repo.library, tmp_path / 'valid.tar.gz'))
    if kind == 'missing_clone':
        (repo.library / path).unlink()
    else:
        (repo.library / path).write_bytes(image_bytes('blue'))
    with pytest.raises(LibraryArchiveError, match='SHA-256|missing'):
        backup_library(repo.library, tmp_path / 'invalid.tar.gz')
    assert not (tmp_path / 'invalid.tar.gz').exists()


def test_matching_archive_manifest_cannot_hide_unmatched_original(repo, tmp_path):
    path = accepted_image(repo.jobs).original_path
    archive = backup_library(repo.library, tmp_path / 'original.tar.gz')
    changed = image_bytes('blue')
    name = f'library/{path}'
    def forge(manifest):
        entry = next(item for item in manifest['files'] if item['path'] == name)
        manifest['total_size'] += len(changed) - entry['size']
        entry.update(size=len(changed), sha256=hashlib.sha256(changed).hexdigest())
    archive = _rewrite_archive(archive, tmp_path / 'modified.tar.gz',
                               manifest_update=forge, replace={name: changed})
    with pytest.raises(LibraryArchiveError, match='SHA-256'):
        verify_backup(archive)
    with pytest.raises(LibraryArchiveError, match='SHA-256'):
        restore_library(archive, repo.library, confirm=True)
    assert (repo.library / path).read_bytes() == image_bytes()
