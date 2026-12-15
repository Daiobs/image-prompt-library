"""Native results obtained before job insertion survive portable restore."""
import json
from pathlib import Path
import runpy
import tarfile

import pytest
from fastapi.testclient import TestClient

from backend.main import create_app
from backend.db import connect
from backend.services import agent_execution as execution
from backend.services import agent_native_result_recovery as native
from backend.services.generation_jobs import GenerationJobConflict
from backend.services.agent_repository import AgentRepository
from backend.services.library_archives import LibraryArchiveError, backup_library, restore_library, verify_backup
from test_agent_image_selection import repo
from test_agent_execution_correctness import start, transport, image_result
from test_agent_native_result_recovery import fail_job_inserts, allow_job_inserts
from test_agent_workspaces import image_bytes


def pending_native(repo,monkeypatch):
    start(repo,native=True)
    calls=transport(monkeypatch,payload={'status':'completed','output':[image_result()]})
    fail_job_inserts(repo)
    execution.run_request(repo.library,'request')
    assert len(calls)==1
    receipt=next((repo.library/'generation-results').glob('*/native-final.json'))
    allow_job_inserts(repo)
    return calls,receipt


def test_native_pre_job_receipt_and_pixels_restore_without_any_post(repo,monkeypatch,tmp_path):
    calls,receipt=pending_native(repo,monkeypatch)
    archive=backup_library(repo.library,tmp_path/'native.tar.gz')
    manifest=verify_backup(archive)
    assert any(entry['path'].endswith('/native-final.json') for entry in manifest['files'])
    with tarfile.open(archive,'r:gz') as tar:
        payload=b''.join(tar.extractfile(member).read() for member in tar.getmembers() if member.isfile())
    assert b'test-secret' not in payload and b'b64_json' not in payload
    restored=tmp_path/'restored-native'
    restore_library(archive,restored,confirm=True)
    reopened=AgentRepository(restored)
    report=reopened.jobs.recover_local_results()
    assert len(report['recovered'])==1 and not report['blocked']
    snapshot=reopened.snapshot('conversation','request')
    assert len(snapshot['jobs'])==1 and snapshot['jobs'][0]['status']=='succeeded'
    job=reopened.jobs.get_job(snapshot['jobs'][0]['id'])
    assert (restored/job.result_path).read_bytes()==image_bytes()
    assert reopened.request('request')['round']['outputTaskIds']==[job.id]
    assert reopened.jobs.recover_local_results()['recovered']==[]
    assert len(calls)==1


def test_backup_rejects_extra_secret_in_native_recovery_envelope(repo,monkeypatch,tmp_path):
    calls,receipt=pending_native(repo,monkeypatch)
    data=json.loads(receipt.read_bytes())
    data['raw_response']={'authorization':'Bearer private-canary'}
    receipt.write_text(json.dumps(data),encoding='utf8')
    with pytest.raises(LibraryArchiveError,match='recovery'):
        backup_library(repo.library,tmp_path/'must-not-publish-native.tar.gz')
    assert receipt.is_file() and len(calls)==1


@pytest.mark.parametrize('location', ['canonical', 'relative', 'environment'])
def test_native_receipt_repair_before_first_job_only_restores_the_marker(repo, monkeypatch, tmp_path, location):

    calls, marker = pending_native(repo, monkeypatch)
    job_id = marker.parent.name
    original = marker.read_bytes()
    backup = backup_library(repo.library, tmp_path / 'trusted.tar.gz')
    marker.write_bytes(b'{broken')
    with pytest.raises(LibraryArchiveError) as caught:
        backup_library(repo.library, tmp_path / 'blocked.tar.gz')
    assert job_id in str(caught.value) and 'native-final.json' in str(caught.value)
    assert not (tmp_path / 'blocked.tar.gz').exists()
    command = runpy.run_path(str(Path(__file__).parents[1] / 'scripts/library-archive.py'))['main']
    args = ['repair-receipt', str(backup), '--job', job_id, '--kind', 'native']
    if location == 'relative':
        monkeypatch.chdir(repo.library / 'generation-results')
        args.extend(['--library', '..'])
    elif location == 'environment':
        monkeypatch.setenv('IMAGE_PROMPT_LIBRARY_PATH', str(repo.library / 'generation-results' / '..'))
    else:
        args.extend(['--library', str(repo.library)])
    assert command(args) == 0 and marker.read_bytes() == b'{broken'
    assert command([*args, '--yes']) == 0
    assert marker.read_bytes() == original and not repo.request('request')['round']['outputTaskIds']
    saved, = tmp_path.glob('.receipt-original-*')
    assert saved.read_bytes() == b'{broken' and not list(repo.library.rglob('.receipt-original-*'))
    verified = backup_library(repo.library, tmp_path / 'valid.tar.gz')
    assert verify_backup(verified)
    with tarfile.open(verified, 'r:gz') as tar:
        assert not any('.receipt-original-' in m.name for m in tar.getmembers())
        assert not any(b'{broken' in tar.extractfile(m).read() for m in tar.getmembers() if m.isfile())
    result = repo.jobs.recover_local_result(job_id)
    assert result.id == job_id and (repo.library / result.result_path).read_bytes() == image_bytes()
    assert repo.request('request')['round']['outputTaskIds'] == [job_id]
    assert len(calls) == 1


def interrupt_after_native_insert(repo, monkeypatch, job_id):
    def fail_local_receipt(*args):
        raise OSError('interrupted after materialization')

    with monkeypatch.context() as patch:
        patch.setattr(native, 'write_receipt', fail_local_receipt)
        with pytest.raises(OSError, match='interrupted'):
            native.ensure_native_job(repo.jobs, job_id)
    request = repo.request('request')
    assert request['round']['outputTaskIds'] == [job_id]
    assert request['usage']['imageJobsCreated'] == 1


@pytest.mark.parametrize('change', ['progress', 'name', 'lost'])
def test_native_repair_accepts_only_proven_progress_since_backup(repo, monkeypatch, tmp_path, change):
    from backend.services.library_archives import repair_receipt

    calls, marker = pending_native(repo, monkeypatch)
    job_id = marker.parent.name
    original = marker.read_bytes()
    archive = backup_library(repo.library, tmp_path / 'before.tar.gz')

    interrupt_after_native_insert(repo, monkeypatch, job_id)
    if change == 'lost':
        archive = backup_library(repo.library, tmp_path / 'after.tar.gz')
        with connect(repo.library) as conn:
            conn.execute('DELETE FROM agent_tool_jobs WHERE job_id=?', (job_id,))
            conn.execute('DELETE FROM generation_jobs WHERE id=?', (job_id,))
    if change == 'name':
        with connect(repo.library) as conn:
            conn.execute("UPDATE agent_tool_jobs SET name='other' WHERE job_id=?", (job_id,))
    marker.write_bytes(b'{broken')
    if change == 'progress':
        repair_receipt(archive, repo.library, job_id, 'native')
        assert marker.read_bytes() == b'{broken'
        repair_receipt(archive, repo.library, job_id, 'native', confirm=True)
        assert marker.read_bytes() == original
        result = repo.jobs.recover_local_result(job_id)
        assert (repo.library / result.result_path).read_bytes() == image_bytes()
    else:
        for confirm in (False, True):
            with pytest.raises(LibraryArchiveError):
                repair_receipt(archive, repo.library, job_id, 'native', confirm=confirm)
        assert marker.read_bytes() == b'{broken' and not list(tmp_path.glob('.receipt-original-*'))
    assert len(calls) == 1


@pytest.mark.parametrize('limit,conflict,action', [
    (1, 'lost', 'repair'), (2, 'lost', 'repair'), (2, 'lost', 'register'),
    (2, 'counter', 'register'), (2, 'list', 'register'), (1, 'exhausted', 'repair'),
    (2, 'terminal', 'register'), (2, 'terminal', 'repair'),
    (2, 'none', 'repair'), (1, 'none', 'register'),
])
def test_preinsert_proof_cannot_recount_existing_output(repo, monkeypatch, tmp_path, limit, conflict, action):
    from backend.services.library_archives import repair_receipt
    from test_agent_image_selection import set_mode, body

    set_mode(repo, 'native')
    payload = body(repo)
    payload.authorization.maxImageJobs = limit
    repo.create_round('conversation', payload)
    calls = transport(monkeypatch, payload={'status': 'completed', 'output': [image_result()]})
    fail_job_inserts(repo)
    execution.run_request(repo.library, 'request')
    allow_job_inserts(repo)
    marker, = (repo.library / 'generation-results').glob('*/native-final.json')
    job_id, original = marker.parent.name, marker.read_bytes()
    photo, = marker.parent.glob('result-*')
    archive = backup_library(repo.library, tmp_path / 'pre-insert.tar.gz')
    if conflict not in {'none', 'exhausted'}:
        interrupt_after_native_insert(repo, monkeypatch, job_id)
    with connect(repo.library) as conn:
        if conflict in {'lost', 'counter', 'list'}:
            conn.execute('DELETE FROM agent_tool_jobs WHERE job_id=?', (job_id,))
            conn.execute('DELETE FROM generation_jobs WHERE id=?', (job_id,))
        if conflict == 'counter':
            conn.execute("UPDATE agent_rounds SET data=json_set(data,'$.outputTaskIds',json('[]'))")
        if conflict in {'list', 'exhausted'}:
            conn.execute("UPDATE agent_requests SET usage=json_set(usage,'$.imageJobsCreated',?)",
                         (0 if conflict == 'list' else limit,))
        if conflict == 'terminal':
            conn.execute("UPDATE generation_jobs SET metadata=json_set(metadata,'$.agent.nativeTerminalStatus','incomplete')")
    before = repo.request('request')
    if action == 'repair':
        marker.write_bytes(b'{broken')
        if conflict == 'none':
            repair_receipt(archive, repo.library, job_id, 'native', confirm=True)
            assert marker.read_bytes() == original
        else:
            for confirm in (False, True):
                with pytest.raises(LibraryArchiveError):
                    repair_receipt(archive, repo.library, job_id, 'native', confirm=confirm)
                assert marker.read_bytes() == b'{broken' and not list(tmp_path.glob('.receipt-original-*'))
    if conflict == 'none':
        for _ in range(2):
            assert repo.jobs.recover_local_result(job_id).status == 'succeeded'
        current = repo.request('request')
        assert current['usage']['imageJobsCreated'] == 1 and current['round']['outputTaskIds'] == [job_id]
    else:
        if action == 'register':
            with pytest.raises(GenerationJobConflict):
                repo.jobs.recover_local_result(job_id)
            assert marker.read_bytes() == original and not (marker.parent / 'local-result.json').exists()
            assert repo.local_result_recovery_status('request')['state'] == 'blocked'
        assert repo.request('request') == before
        with connect(repo.library) as conn:
            for table in ('generation_jobs', 'agent_tool_jobs'):
                assert conn.execute(f'SELECT count(*) FROM {table}').fetchone()[0] == int(conflict == 'terminal')
    assert photo.read_bytes() == image_bytes() and len(calls) == 1


def test_conflicting_archived_count_cannot_authorize_marker_repair(repo, monkeypatch, tmp_path):
    from backend.services.library_archives import repair_receipt

    calls, marker = pending_native(repo, monkeypatch)
    job_id = marker.parent.name
    with connect(repo.library) as conn:
        conn.execute("UPDATE agent_requests SET usage=json_set(usage,'$.imageJobsCreated',1)")
    # A portable backup may preserve a conflict. It cannot prove a fresh slot.
    archive = backup_library(repo.library, tmp_path / 'conflict.tar.gz')
    with connect(repo.library) as conn:
        conn.execute("UPDATE agent_requests SET usage=json_set(usage,'$.imageJobsCreated',0)")
    marker.write_bytes(b'{broken')
    for confirm in (False, True):
        with pytest.raises(LibraryArchiveError):
            repair_receipt(archive, repo.library, job_id, 'native', confirm=confirm)
        assert marker.read_bytes() == b'{broken' and not list(tmp_path.glob('.receipt-original-*'))
    assert len(calls) == 1 and repo.request('request')['usage']['imageJobsCreated'] == 0


def test_over_limit_native_snapshot_retains_all_references_during_repair(repo, monkeypatch, tmp_path):
    from backend.agent_schemas import AgentRef
    from backend.services.library_archives import repair_receipt
    from test_agent_image_selection import set_mode, body

    set_mode(repo, 'native')
    parent, assets = None, []
    for index, colors in enumerate((('red', 'green', 'blue'), ('orange', 'purple'))):
        ids = [repo.store_asset(image_bytes(color), None)['id'] for color in colors]
        assets.extend(ids)
        rid = f'history-{index}'
        repo.create_round('conversation', body(repo, rid, images=False).model_copy(update={
            'prompt': 'Describe these colors', 'parentRoundId': parent,
            'refs': [AgentRef(kind='upload', uploadId=aid) for aid in ids]}))
        parent = repo.request(rid)['round_id']
        repo.update(rid, state='completed', outcome='known')
    repo.create_round('conversation', body(repo).model_copy(update={'parentRoundId': parent, 'contextScope': 'branch'}))
    calls = transport(monkeypatch, payload={'status': 'completed', 'output': [image_result()]})
    fail_job_inserts(repo)
    execution.run_request(repo.library, 'request')
    allow_job_inserts(repo)
    marker, = (repo.library / 'generation-results').glob('*/native-final.json')
    original = marker.read_bytes()
    archive = backup_library(repo.library, tmp_path / 'references.tar.gz')
    marker.write_bytes(b'{broken')
    repair_receipt(archive, repo.library, marker.parent.name, 'native', confirm=True)
    assert marker.read_bytes() == original
    job = repo.jobs.recover_local_result(marker.parent.name)
    snapshot = job.metadata['agent']['nativeReferenceSnapshot']
    assert snapshot['reason'] == 'input_limit_exceeded' and snapshot['complete'] is False
    assert [ref['assetId'] for ref in snapshot['references']] == assets
    assert job.parameters['input_images'] == [] and job.status == 'succeeded' and len(calls) == 1


@pytest.mark.parametrize('change', ['extra', 'unknown', 'complete_reason', 'inconsistent', 'unavailable'])
def test_native_snapshot_envelope_is_closed(repo, monkeypatch, tmp_path, change):
    from backend.services.library_archives import repair_receipt

    calls, marker = pending_native(repo, monkeypatch)
    job_id = marker.parent.name
    value = json.loads(marker.read_bytes())
    snapshot = value['nativeReferenceSnapshot']
    if change == 'extra':
        snapshot['unknown'] = 'private-test-canary'
    elif change == 'complete_reason':
        snapshot['reason'] = 'context_unavailable'
    else:
        snapshot.update(complete=False, reason={'unknown': 'unknown', 'inconsistent': 'input_limit_exceeded',
                                               'unavailable': 'context_unavailable'}[change])
    raw = json.dumps(value).encode()
    marker.write_bytes(raw)
    archive = tmp_path / 'original.tar.gz'
    if change == 'unavailable':
        backup_library(repo.library, archive)
        assert verify_backup(archive)
        marker.write_bytes(b'{broken')
        repair_receipt(archive, repo.library, job_id, 'native', confirm=True)
        assert marker.read_bytes() == raw
        assert repo.jobs.recover_local_result(job_id).status == 'succeeded'
    else:
        with pytest.raises(LibraryArchiveError):
            backup_library(repo.library, archive)
        with pytest.raises(GenerationJobConflict):
            repo.jobs.recover_local_result(job_id)
        assert not archive.exists() and marker.read_bytes() == raw
    assert len(calls) == 1


@pytest.mark.parametrize('field', ['version', 'width'])
def test_native_repair_rejects_nested_type_conflicts(repo, monkeypatch, tmp_path, field):
    from backend.services.library_archives import repair_receipt
    calls, marker = pending_native(repo, monkeypatch)
    backup = backup_library(repo.library, tmp_path / 'trusted.tar.gz')
    value = json.loads(marker.read_bytes())
    if field == 'version':
        value['nativeReferenceSnapshot']['version'] = True
    else:
        value['result']['width'] = float(value['result']['width'])
    modified = json.dumps(value).encode()
    marker.write_bytes(modified)
    for confirm in [False, True]:
        with pytest.raises(LibraryArchiveError):
            repair_receipt(backup, repo.library, marker.parent.name, 'native', confirm=confirm)
    with pytest.raises(LibraryArchiveError):
        backup_library(repo.library, tmp_path / 'invalid.tar.gz')
    assert marker.read_bytes() == modified and len(calls) == 1


@pytest.mark.parametrize("terminal", ["failed", "incomplete"])
def test_native_repair_never_replaces_a_conflicting_terminal(repo, monkeypatch, tmp_path, terminal):
    from backend.services import library_archives as archives

    calls, marker = pending_native(repo, monkeypatch)
    backup = backup_library(repo.library, tmp_path / 'trusted.tar.gz')
    changed = json.dumps({**json.loads(marker.read_bytes()), 'terminal': terminal}).encode()
    marker.write_bytes(changed)
    with pytest.raises(LibraryArchiveError):
        archives.repair_receipt(backup, repo.library, marker.parent.name, 'native', confirm=True)
    assert marker.read_bytes() == changed and not list(tmp_path.glob('.receipt-original-*'))
    assert not repo.request('request')['round']['outputTaskIds'] and len(calls) == 1


def test_native_repair_respects_stop(repo, monkeypatch, tmp_path):
    from backend.db import connect
    from backend.services import library_archives as archives

    calls, marker = pending_native(repo, monkeypatch)
    backup = backup_library(repo.library, tmp_path / 'trusted.tar.gz')
    marker.write_bytes(b'{broken')
    with connect(repo.library) as conn:
        conn.execute("UPDATE agent_requests SET stop_requested=1 WHERE id='request'")
    with pytest.raises(LibraryArchiveError):
        archives.repair_receipt(backup, repo.library, marker.parent.name, 'native', confirm=True)
    assert marker.read_bytes() == b'{broken' and len(calls) == 1
    assert not repo.request('request')['round']['outputTaskIds']


def test_native_original_request_http_recovery_is_visible_and_idempotent(repo,monkeypatch):
    calls,_=pending_native(repo,monkeypatch)
    before=repo.request('request')
    client=TestClient(create_app(library_path=repo.library))
    for _ in range(2):
        response=client.post('/api/agent/requests/request/recover-results')
        assert response.status_code==200,response.text
        snapshot=response.json()
        assert snapshot['conversation']['id']=='conversation'
        assert len(snapshot['jobs'])==1 and snapshot['jobs'][0]['status']=='succeeded'
    after=repo.request('request')
    assert after['id']==before['id'] and after['round_id']==before['round_id']
    assert after['usage']['responseStepsStarted']==before['usage']['responseStepsStarted']
    assert len(calls)==1
