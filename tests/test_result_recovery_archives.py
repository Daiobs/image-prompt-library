"""Portable backups retain proven paid bytes and only safe local receipts."""
import base64
import hashlib
from io import BytesIO
import json
import os
from pathlib import Path
import runpy
import sqlite3
import tarfile

from fastapi.testclient import TestClient
import httpx
from PIL import Image
import pytest

from backend.main import create_app
from backend.db import connect
from backend.schemas import GenerationJobCreate
from backend.services.generation_jobs import GenerationJobRepository
from backend.services.library_archives import LibraryArchiveError, backup_library, restore_library, verify_backup
from backend.services.openai_compatible import OpenAICompatibleConfig, OpenAICompatibleProvider
from test_agent_image_selection import repo as agent_repo
from test_agent_image_retry import source as retry_source, post as retry_post
from test_agent_workspaces import isolated, image_bytes
from test_generation_result_recovery import fail_result_database


@pytest.fixture
def obtained_result(tmp_path, monkeypatch):
    library = tmp_path/'library'
    config = OpenAICompatibleConfig(tmp_path/'provider-private.json', library)
    monkeypatch.setenv('IMAGE_PROMPT_LIBRARY_OPENAI_COMPATIBLE_CONFIG_PATH', str(config.path))
    config.save({'base_url':'https://images.example/v1','api_key':'sk-test-private-archive-canary',
                 'model':'synthetic-image-model'}, profile_id='test')
    repository = GenerationJobRepository(library)
    job = repository.create_job(GenerationJobCreate(provider='openai_compatible',
        prompt_text='  Synthetic archive image.\n Preserve whitespace. ',
        parameters={'compatible_profile_id':'test'}))
    stream = BytesIO()
    Image.new('RGB',(18,12),'blue').save(stream,'PNG')
    data = stream.getvalue()
    calls = []
    def respond(request):
        calls.append(request)
        return httpx.Response(200,json={'data':[{'b64_json':base64.b64encode(data).decode()}]})
    def unavailable(*args,**kwargs):
        raise sqlite3.OperationalError('Synthetic local registration failure')
    with monkeypatch.context() as patch, httpx.Client(transport=httpx.MockTransport(respond)) as client:
        patch.setattr(GenerationJobRepository,'_register_local_result',unavailable)
        OpenAICompatibleProvider(config,client).run_job(library,job.id)
    assert len(calls)==1
    return library,repository,job,data,calls


@pytest.mark.parametrize('in_flight', [False, True])
def test_pending_result_round_trip_restores_locally_on_same_job(obtained_result,tmp_path,monkeypatch,in_flight):
    library,repository,job,data,calls=obtained_result
    if in_flight:
        # The process exited before the provider could mark the failed write.
        with connect(library) as conn:
            conn.execute("UPDATE generation_jobs SET status='running',completed_at=NULL WHERE id=?", (job.id,))
    archive=backup_library(library,tmp_path/'recoverable.tar.gz')
    manifest=verify_backup(archive)
    paths={entry['path'] for entry in manifest['files']}
    assert f'library/generation-results/{job.id}/local-result.json' in paths
    assert not any(path.endswith(('-wal','-shm')) for path in paths)
    with tarfile.open(archive,'r:gz') as tar:
        contents=b''.join(tar.extractfile(member).read() for member in tar.getmembers() if member.isfile())
    assert b'sk-test-private-archive-canary' not in contents
    assert b'b64_json' not in contents
    restored=tmp_path/'restored'
    restore_library(archive,restored,confirm=True)
    def forbidden(*args,**kwargs): raise AssertionError('Local recovery cannot contact a supplier')
    monkeypatch.setattr(OpenAICompatibleProvider,'run_job',forbidden)
    reopened=GenerationJobRepository(restored)
    before=reopened.get_job(job.id)
    if in_flight:
        assert before.metadata['restored_outcome_unknown']
    assert before.metadata['local_result_recovery']['state']=='pending'
    with TestClient(create_app(library_path=restored)) as client:
        # Startup may already have recovered it. Explicit replay remains local.
        result=client.post(f'/api/generation-jobs/{job.id}/recover-result')
        assert result.status_code==200,result.text
        assert result.json()['id']==job.id and result.json()['status']=='succeeded'
        again=client.post(f'/api/generation-jobs/{job.id}/recover-result')
        assert again.status_code==200 and again.json()['id']==job.id
    final=reopened.get_job(job.id)
    assert not final.metadata.get('restored_outcome_unknown')
    assert final.prompt_text==job.prompt_text
    assert final.result_sha256==hashlib.sha256(data).hexdigest()
    assert (restored/final.result_path).read_bytes()==data
    assert reopened.list_jobs().total==1 and len(calls)==1


def test_recover_http_action_and_lost_response_replay_never_enqueue(obtained_result,monkeypatch):
    from backend.services import generation_queue
    library,repository,job,data,calls=obtained_result
    def forbidden(*args,**kwargs): raise AssertionError('Recovery must not enqueue generation')
    monkeypatch.setattr(generation_queue,'enqueue_generation_jobs',forbidden)
    # Avoid startup recovery so this exercises the production HTTP action itself.
    client=TestClient(create_app(library_path=library))
    for _ in range(2):
        result=client.post(f'/api/generation-jobs/{job.id}/recover-result')
        assert result.status_code==200,result.text
        assert result.json()['id']==job.id and result.json()['status']=='succeeded'
    assert repository.list_jobs().total==1
    assert (library/repository.get_job(job.id).result_path).read_bytes()==data
    assert len(calls)==1


def test_invalid_receipt_blocks_recover_and_both_paid_retry_endpoints(obtained_result):
    library,repository,job,_,calls=obtained_result
    receipt=library/'generation-results'/job.id/'local-result.json'
    receipt.write_bytes(b'{bad receipt')
    client=TestClient(create_app(library_path=library))
    for action in ('recover-result','retry','discard-and-retry'):
        response=client.post(f'/api/generation-jobs/{job.id}/{action}')
        assert response.status_code==409,response.text
    assert repository.list_jobs().total==1 and len(calls)==1
    assert receipt.read_bytes()==b'{bad receipt'


@pytest.mark.parametrize('change',['secret','wrong_job','wrong_hash'])
def test_backup_does_not_copy_invalid_or_secret_recovery_records(obtained_result,tmp_path,change):
    library,_,job,_,_=obtained_result
    path=library/'generation-results'/job.id/'local-result.json'
    record=json.loads(path.read_bytes())
    if change=='secret': record['api_key']='private-canary-not-allowed'
    elif change=='wrong_job': record['job_id']='gen_unrelated'
    else: record['result']['sha256']='0'*64
    path.write_text(json.dumps(record),encoding='utf8')
    with pytest.raises(LibraryArchiveError,match='recovery'):
        backup_library(library,tmp_path/'must-not-publish.tar.gz')
    assert path.is_file()
    assert not (tmp_path/'must-not-publish.tar.gz').exists()


def test_cancelled_result_is_archived_without_silent_revival(obtained_result,tmp_path):
    library,repository,job,data,calls=obtained_result
    repository.cancel_job(job.id)
    archive=backup_library(library,tmp_path/'cancelled.tar.gz')
    restored=tmp_path/'cancelled-restored'
    restore_library(archive,restored,confirm=True)
    reopened=GenerationJobRepository(restored)
    report=reopened.recover_local_results()
    assert job.id in report['blocked']
    assert reopened.get_job(job.id).status=='cancelled'
    assert (restored/'generation-results'/job.id/'local-result.json').is_file()
    assert len(calls)==1


@pytest.mark.parametrize('location', ['canonical', 'relative', 'environment'])
def test_receipt_repair_cli_checks_first_preserves_evidence_and_recovers_locally(
        obtained_result, tmp_path, capsys, monkeypatch, location):

    library, repository, job, data, calls = obtained_result
    command = runpy.run_path(str(Path(__file__).parents[1] / 'scripts/library-archive.py'))['main']
    archive = backup_library(library, tmp_path / 'original.tar.gz')
    marker = library / 'generation-results' / job.id / 'local-result.json'
    original = marker.read_bytes()
    broken = b'{"token":"private-canary"'
    marker.write_bytes(broken)
    with pytest.raises(LibraryArchiveError) as caught:
        backup_library(library, tmp_path / 'blocked.tar.gz')
    message = str(caught.value)
    assert job.id in message and 'local-result.json' in message and 'repair-receipt' in message
    assert str(library) not in message and 'private-canary' not in message
    assert not (tmp_path / 'blocked.tar.gz').exists()
    args = ['repair-receipt', str(archive), '--job', job.id, '--kind', 'local']
    if location == 'environment':
        monkeypatch.setenv('IMAGE_PROMPT_LIBRARY_PATH', str(library / 'generation-results' / '..'))
    elif location == 'relative':
        monkeypatch.chdir(library / 'generation-results')
        args.extend(['--library', '..'])
    else:
        args.extend(['--library', str(library)])
    assert command(args) == 0
    assert marker.read_bytes() == broken and not list(tmp_path.glob('.receipt-original-*'))
    assert command([*args, '--yes']) == 0
    assert 'private-canary' not in str(capsys.readouterr())
    assert marker.read_bytes() == original
    assert not list(library.rglob('.receipt-original-*'))
    saved, = tmp_path.glob('.receipt-original-*')
    assert saved.read_bytes() == broken
    assert command([*args, '--yes']) == 0
    assert list(tmp_path.glob('.receipt-original-*')) == [saved]
    assert not repository.get_job(job.id).result_path
    repaired = backup_library(library, tmp_path / 'repaired.tar.gz')
    assert verify_backup(repaired)
    with tarfile.open(repaired, 'r:gz') as tar:
        assert not any('.receipt-original-' in m.name for m in tar.getmembers())
        assert not any(b'private-canary' in tar.extractfile(m).read() for m in tar.getmembers() if m.isfile())
    result = repository.recover_local_result(job.id)
    assert result.status == 'succeeded' and (library / result.result_path).read_bytes() == data
    assert len(calls) == repository.list_jobs().total == 1


@pytest.fixture
def pending_hybrid(agent_repo, monkeypatch, tmp_path):
    from backend.services import agent_execution
    from test_agent_execution_correctness import start

    repo = agent_repo
    start(repo)
    job = agent_execution.create_image_job(repo, 'request', 1, 'create', 'single', 'Synthetic square', {})
    calls = []
    def respond(request):
        calls.append(request.url.path)
        return httpx.Response(200, json={'data': [{'b64_json': base64.b64encode(image_bytes()).decode()}]})
    monkeypatch.setattr(httpx, 'HTTPTransport', lambda **kwargs: httpx.MockTransport(respond))
    with fail_result_database(monkeypatch, 'update'):
        agent_execution.run_compatible_agent_job(repo.library, job.id)
    marker = repo.library / 'generation-results' / job.id / 'local-result.json'
    assert marker.is_file() and calls == ['/v1/images/generations']
    archive = backup_library(repo.library, tmp_path / 'trusted.tar.gz')
    return repo, job, marker, archive, calls


@pytest.mark.parametrize('change', ['stop', 'stop-missing', 'missing', 'step', 'item_id', 'call_id',
                                    'name', 'rebound', 'fingerprint', 'none'])
def test_repair_verifies_the_archived_hybrid_owner(pending_hybrid, tmp_path, change):
    from backend.services.library_archives import repair_receipt
    repo, job, marker, archive, calls = pending_hybrid
    original = marker.read_bytes()
    marker.write_bytes(b'{truncated')
    with connect(repo.library) as conn:
        if change.startswith('stop'):
            conn.execute("UPDATE agent_requests SET state='stopped',stop_requested=1 WHERE id='request'")
        if change.endswith('missing'):
            conn.execute("DELETE FROM agent_tool_jobs WHERE job_id=?", (job.id,))
        elif change in ('step', 'item_id', 'call_id', 'name'):
            conn.execute(f"UPDATE agent_tool_jobs SET {change}=? WHERE job_id=?", (2 if change == 'step' else 'other', job.id))
        elif change == 'rebound':
            # Neither step nor batch item contributes to the existing local receipt hash.
            conn.execute("UPDATE agent_tool_jobs SET step=2, item_id='other' WHERE job_id=?", (job.id,))
            conn.execute("UPDATE generation_jobs SET metadata=json_set(metadata,'$.agent.step',2,'$.agent.batchItemId','other') WHERE id=?", (job.id,))
        elif change == 'fingerprint':
            conn.execute("UPDATE agent_requests SET fingerprint='different' WHERE id='request'")
    prior = repo.request('request')
    if change != 'none':
        for confirm in (False, True):
            with pytest.raises(LibraryArchiveError):
                repair_receipt(archive, repo.library, job.id, 'local', confirm=confirm)
            assert marker.read_bytes() == b'{truncated' and not list(tmp_path.glob('.receipt-original-*'))
        assert not repo.jobs.get_job(job.id).result_path and repo.request('request') == prior
    else:
        repair_receipt(archive, repo.library, job.id, 'local', confirm=True)
        assert marker.read_bytes() == original
        assert repo.jobs.recover_local_result(job.id).status == 'succeeded'
    assert next(marker.parent.glob('result-*')).read_bytes() == image_bytes()
    assert calls == ['/v1/images/generations']


def test_recheck_parent_after_saving_original(pending_hybrid, tmp_path, monkeypatch):
    from backend.services import library_archives as archives

    repo, job, marker, archive, calls = pending_hybrid
    marker.write_bytes(b'{broken')
    sync = archives._sync_directory

    def stop_after_save(path):
        sync(path)
        if path == tmp_path and list(tmp_path.glob('.receipt-original-*')):
            with connect(repo.library) as conn:
                conn.execute("UPDATE agent_requests SET state='stopped',stop_requested=1 WHERE id='request'")

    monkeypatch.setattr(archives, '_sync_directory', stop_after_save)
    with pytest.raises(LibraryArchiveError):
        archives.repair_receipt(archive, repo.library, job.id, 'local', confirm=True)
    saved, = tmp_path.glob('.receipt-original-*')
    assert saved.read_bytes() == marker.read_bytes() == b'{broken'
    assert not repo.jobs.get_job(job.id).result_path and repo.request('request')['state'] == 'stopped'
    assert len(calls) == 1


def test_mapping_lost_after_marker_repair_cannot_revive_stopped_child(pending_hybrid):
    from backend.services.generation_jobs import GenerationJobConflict
    from backend.services.library_archives import repair_receipt
    repo, job, marker, archive, calls = pending_hybrid
    original = marker.read_bytes()
    marker.write_bytes(b'{broken')
    repair_receipt(archive, repo.library, job.id, 'local', confirm=True)
    with connect(repo.library) as conn:
        conn.execute("UPDATE agent_requests SET state='stopped',stop_requested=1 WHERE id='request'")
        conn.execute("DELETE FROM agent_tool_jobs WHERE job_id=?", (job.id,))
    with pytest.raises(GenerationJobConflict):
        repo.jobs.recover_local_result(job.id)
    assert marker.read_bytes() == original and not repo.jobs.get_job(job.id).result_path
    assert len(calls) == 1 and repo.request('request')['state'] == 'stopped'


@pytest.mark.parametrize('change', ['stopped', 'deleted', 'root-moved'])
def test_repair_independent_retry_observes_root_ownership(retry_source, tmp_path, monkeypatch, change):
    from backend.services.generation_queue import _run_provider_job
    from backend.services.library_archives import repair_receipt
    _, repo, original, _, calls = retry_source
    job_id = retry_post(retry_source).json()['job']['id']
    with fail_result_database(monkeypatch, 'update'):
        _run_provider_job(repo.library, job_id, 'openai_compatible')
    marker = repo.library / 'generation-results' / job_id / 'local-result.json'
    assert marker.is_file() and len(calls) == 1
    archive = backup_library(repo.library, tmp_path / 'trusted.tar.gz')
    marker.write_bytes(b'{broken')
    with connect(repo.library) as conn:
        if change == 'stopped':
            conn.execute("UPDATE agent_requests SET stop_requested=1,state='stopped' WHERE id='req_1'")
        elif change == 'deleted':
            conn.execute("UPDATE agent_conversations SET deleted=1 WHERE id='conv'")
        else:
            conn.execute("UPDATE agent_tool_jobs SET step=5 WHERE job_id=?", (original.id,))
    if change == 'stopped':
        repair_receipt(archive, repo.library, job_id, 'local', confirm=True)
        assert repo.jobs.recover_local_result(job_id).status == 'succeeded'
    else:
        with pytest.raises(LibraryArchiveError):
            repair_receipt(archive, repo.library, job_id, 'local', confirm=True)
        assert marker.read_bytes() == b'{broken' and not repo.jobs.get_job(job_id).result_path
    assert len(calls) == 1 and repo.jobs.get_job(original.id).status == 'failed'


def check_native_local_receipt(repo, job_id, field, tmp_path, terminal, action):
    from backend.services.generation_jobs import GenerationJobConflict
    from backend.services.library_archives import repair_receipt

    marker = repo.library / 'generation-results' / job_id / 'local-result.json'
    intact = marker.read_bytes()
    photo = next(marker.parent.glob('result-*'))
    assert photo.read_bytes() == image_bytes()
    backup = backup_library(repo.library, tmp_path / 'source.tar.gz')
    if terminal in ('failed', 'incomplete'):
        with connect(repo.library) as conn:
            conn.execute("UPDATE generation_jobs SET metadata=json_set(metadata,?,?) WHERE id=?",
                         (f'$.{field}.nativeTerminalStatus', terminal, job_id))
    if action == 'repair':
        marker.write_bytes(b'{broken')
        for confirm in (False, True):
            with pytest.raises(LibraryArchiveError):
                repair_receipt(backup, repo.library, job_id, 'local', confirm=confirm)
            assert marker.read_bytes() == b'{broken' and not list(tmp_path.glob('.receipt-original-*'))
    elif action == 'late':
        marker.write_bytes(b'{broken')
        repair_receipt(backup, repo.library, job_id, 'local', confirm=True)
        assert marker.read_bytes() == intact
        with connect(repo.library) as conn:
            conn.execute("UPDATE generation_jobs SET metadata=json_set(metadata,?,'failed') WHERE id=?",
                         (f'$.{field}.nativeTerminalStatus', job_id))
    if action == 'allow':
        # A timeout/local write failure is not an explicit image-tool terminal.
        with connect(repo.library) as conn:
            conn.execute("UPDATE generation_jobs SET status='failed',error='timeout' WHERE id=?", (job_id,))
        marker.write_bytes(b'{broken')
        repair_receipt(backup, repo.library, job_id, 'local', confirm=True)
        assert repo.jobs.recover_local_result(job_id).status == 'succeeded'
        assert repo.jobs.recover_local_result(job_id).status == 'succeeded'
    else:
        before = repo.jobs.get_job(job_id)
        with pytest.raises(GenerationJobConflict):
            repo.jobs.recover_local_result(job_id)
        assert not repo.jobs.local_result_recovery(job_id)['can_recover']
        assert before.metadata['local_result_recovery']['state'] == 'blocked'
        assert repo.jobs.get_job(job_id) == before and not before.result_path
        assert marker.read_bytes() == (b'{broken' if action == 'repair' else intact)
    assert photo.read_bytes() == image_bytes()


@pytest.mark.parametrize('terminal,action', [('failed', 'repair'), ('incomplete', 'register'),
                                             ('failed', 'register'),
                                             ('after', 'late'), (None, 'allow')])
def test_native_batch_explicit_terminal_conflict(agent_repo, monkeypatch, tmp_path, terminal, action):
    from backend.services.agent_execution import NativeAgentImageProvider
    from test_agent_execution_correctness import start, new_child, transport, image_result

    start(agent_repo, native=True)
    job = new_child(agent_repo)
    calls = transport(monkeypatch, payload={'status': 'completed', 'output': [image_result()]})
    with fail_result_database(monkeypatch, 'update'):
        NativeAgentImageProvider().run_job(agent_repo.library, job.id)
    check_native_local_receipt(agent_repo, job.id, 'agent', tmp_path, terminal, action)
    assert len(calls) == 1


@pytest.mark.parametrize('retry_source', ['native'], indirect=True)
@pytest.mark.parametrize('terminal,action', [('failed', 'repair'), ('incomplete', 'register'),
                                             ('failed', 'register'),
                                             ('after', 'late'), (None, 'allow')])
def test_native_retry_must_check_own_terminal_only(retry_source, monkeypatch, tmp_path, terminal, action):
    from backend.services.agent_execution import record_native_failed_terminal
    from backend.services.generation_queue import _run_provider_job
    from test_agent_execution_correctness import image_result
    from test_agent_image_retry import mock_native_client

    _, repo, original, _, compatible_calls = retry_source
    record_native_failed_terminal(repo, original.id)
    calls = []

    def handler(request):
        calls.append(request.url.path)
        return httpx.Response(200, json={'status': 'completed', 'output': [image_result()]})

    mock_native_client(monkeypatch, handler)
    created = retry_post(retry_source).json()['job']
    with fail_result_database(monkeypatch, 'update'):
        _run_provider_job(repo.library, created['id'], created['provider'])
    check_native_local_receipt(repo, created['id'], 'agentRetry', tmp_path, terminal, action)
    assert repo.jobs.get_job(original.id).status == 'failed'
    assert calls == ['/v1/responses'] and not compatible_calls


def test_repair_requires_full_confirmation(obtained_result, tmp_path):
    library, _, job, _, calls = obtained_result
    archive = backup_library(library, tmp_path / 'trusted.tar.gz')
    marker = library / 'generation-results' / job.id / 'local-result.json'
    marker.write_bytes(b'{truncated')
    main = runpy.run_path(str(Path(__file__).parents[1] / 'scripts/library-archive.py'))['main']
    args = ['repair-receipt', str(archive), '--library', str(library), '--job', job.id, '--kind', 'local']
    for option in ['--y', '--ye']:
        with pytest.raises(SystemExit) as exc:
            main([*args, option])
        assert exc.value.code == 2
        assert marker.read_bytes() == b'{truncated' and not list(tmp_path.glob('.receipt-original-*'))
    assert main(args) == 0 and marker.read_bytes() == b'{truncated'
    assert main([*args, '--yes']) == 0 and len(calls) == 1


@pytest.mark.parametrize('case', ['float', 'boolean', 'formatted', 'missing-field'])
def test_repair_compares_exact_json_types(obtained_result, tmp_path, case):
    from backend.services.library_archives import repair_receipt
    library, _, job, _, calls = obtained_result
    archive = backup_library(library, tmp_path / 'trusted.tar.gz')
    marker = library / 'generation-results' / job.id / 'local-result.json'
    original = marker.read_bytes()
    value = json.loads(original)
    if case == 'float':
        value['result']['width'] = float(value['result']['width'])
    elif case == 'boolean':
        value['schema'] = True
    elif case == 'missing-field':
        del value['provider']
    modified = json.dumps(value, indent=2).encode()
    marker.write_bytes(modified)
    for confirm in [False, True]:
        if case in ('float', 'boolean'):
            with pytest.raises(LibraryArchiveError):
                repair_receipt(archive, library, job.id, 'local', confirm=confirm)
        else:
            message = repair_receipt(archive, library, job.id, 'local', confirm=confirm)
            assert ('Matching' in message) == (case == 'formatted')
        replaced = case == 'missing-field' and confirm
        assert marker.read_bytes() == (original if replaced else modified)
        assert len(list(tmp_path.glob('.receipt-original-*'))) == int(replaced)
    if case in ('formatted', 'missing-field'):
        assert verify_backup(backup_library(library, tmp_path / 'again.tar.gz'))
    else:
        with pytest.raises(LibraryArchiveError):
            backup_library(library, tmp_path / 'blocked.tar.gz')
    assert len(calls) == 1


def test_backup_refuses_legacy_repair_artifacts_without_discarding_them(obtained_result, tmp_path):
    library, _, job, _, calls = obtained_result
    old = library / 'generation-results' / f'.receipt-original-{job.id}-{"a" * 32}'
    old.write_bytes(b'synthetic-private-original')
    target = tmp_path / 'blocked.tar.gz'
    with pytest.raises(LibraryArchiveError, match='repair'):
        backup_library(library, target)
    assert not target.exists() and old.read_bytes() == b'synthetic-private-original' and len(calls) == 1


def test_repair_rejects_linked_library_even_with_parent_segments(obtained_result, tmp_path):
    import subprocess
    from backend.services.library_archives import repair_receipt

    library, _, job, _, calls = obtained_result
    archive = backup_library(library, tmp_path / 'trusted.tar.gz')
    marker = library / 'generation-results' / job.id / 'local-result.json'
    marker.write_bytes(b'{truncated')
    alias = tmp_path / 'alias'
    if os.name == 'nt':
        subprocess.run(['cmd', '/c', 'mklink', '/J', str(alias), str(library)], check=True, capture_output=True)
    else:
        alias.symlink_to(library, target_is_directory=True)
    for path in (alias, alias / 'generation-results' / '..'):
        with pytest.raises(LibraryArchiveError):
            repair_receipt(archive, path, job.id, 'local', confirm=True)
    assert marker.read_bytes() == b'{truncated' and not list(tmp_path.rglob('.receipt-original-*'))
    assert len(calls) == 1


@pytest.mark.parametrize('case', ['changed-image', 'wrong-task', 'cancelled', 'missing', 'another-image',
                                 'conflicting-marker', 'duplicate-key',
                                 'invalid-backup', 'traversal', 'busy', 'publish-failed'])
def test_repair_fails_closed_without_touching_paid_result(obtained_result, tmp_path, monkeypatch, case):
    from contextlib import nullcontext
    from backend.services import library_archives as archives
    from backend.services import image_store

    library, repository, job, data, calls = obtained_result
    archive = backup_library(library, tmp_path / 'original.tar.gz')
    marker = library / 'generation-results' / job.id / 'local-result.json'
    image = next(marker.parent.glob('result-*'))
    broken = b'{cannot-parse'
    if case == 'conflicting-marker':
        broken = json.dumps({**json.loads(marker.read_bytes()), 'terminal': 'failed'}).encode()
    if case == 'duplicate-key':
        broken = b'{"provider":"private-canary",' + marker.read_bytes()[1:]
    marker.write_bytes(broken)
    if case == 'duplicate-key':
        with pytest.raises(LibraryArchiveError) as caught:
            backup_library(library, tmp_path / 'untrusted.tar.gz')
        assert 'private-canary' not in str(caught.value)
    if case == 'changed-image':
        image.write_bytes(data + b'changed')
    elif case == 'wrong-task':
        with connect(library) as conn:
            conn.execute("UPDATE generation_jobs SET prompt_text='Other request' WHERE id=?", (job.id,))
    elif case == 'cancelled':
        repository.cancel_job(job.id)
    elif case == 'missing':
        marker.unlink()
    elif case == 'another-image':
        (marker.parent / 'result-aaaaaaaaaaaa.png').write_bytes(data)
    elif case == 'invalid-backup':
        archive.write_bytes(b'not a portable archive')
    elif case == 'publish-failed':
        def fail_publish(*args):
            raise OSError('simulated write failure')
        monkeypatch.setattr(image_store, '_atomic_write_bytes', fail_publish)
    before = image.read_bytes()
    identity = '../' + job.id if case == 'traversal' else job.id
    with archives.LibraryOperationLock(library) if case == 'busy' else nullcontext():
        with pytest.raises(LibraryArchiveError):
            archives.repair_receipt(archive, library, identity, 'local', confirm=True)
    assert (not marker.exists()) if case == 'missing' else marker.read_bytes() == broken
    assert image.read_bytes() == before and not repository.get_job(job.id).result_path
    assert len(calls) == repository.list_jobs().total == 1


def test_wal_checkpoint_during_enumeration_uses_consistent_sqlite_snapshot(obtained_result,tmp_path,monkeypatch):
    from backend.services import library_archives as archives
    library,_,job,data,calls=obtained_result
    database=library/'db.sqlite'
    holder=sqlite3.connect(database)
    try:
        holder.execute('PRAGMA wal_checkpoint(TRUNCATE)')
        holder.execute('PRAGMA wal_autocheckpoint=0')
        holder.execute('CREATE TABLE checkpoint_sentinel(value BLOB)')
        holder.execute('INSERT INTO checkpoint_sentinel VALUES (?)',(b'x'*128000,))
        holder.commit()
        original=archives._open_regular_source
        triggered=[]
        def checkpoint_after_open(path):
            handle,info=original(path)
            if path==database and not triggered:
                triggered.append(True)
                holder.execute('PRAGMA wal_checkpoint(TRUNCATE)')
            return handle,info
        monkeypatch.setattr(archives,'_open_regular_source',checkpoint_after_open)
        archive=backup_library(library,tmp_path/'checkpoint.tar.gz')
        assert triggered
        verify_backup(archive)
        restored=tmp_path/'checkpoint-restored'
        restore_library(archive,restored,confirm=True)
        connection=sqlite3.connect(restored/'db.sqlite')
        try:
            assert connection.execute('SELECT length(value) FROM checkpoint_sentinel').fetchone()[0]==128000
        finally: connection.close()
        assert len(calls)==1
    finally: holder.close()
