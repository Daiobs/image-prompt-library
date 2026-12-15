"""Native finality and direct-recipe recovery with isolated HTTP transports."""
import json

import httpx
import pytest
from fastapi.testclient import TestClient

from backend.agent_schemas import AgentPromptExecutionCreate
from backend.db import connect
from backend.main import create_app
from backend.services import agent_execution as execution, generation_queue as queue
from test_agent_image_selection import body, repo, set_mode
from test_agent_paid_outcomes import regenerate
from test_agent_recipe_execution import mock_provider, prepare
from test_agent_workspaces import image_bytes


@pytest.mark.parametrize('wire', ['queued', 'in_progress', 'accepted', 'missing_status', 'sse_timeout', 'sse_unknown'])
def test_native_unconfirmed_receipt_blocks_paid_regeneration(repo, monkeypatch, wire):
    set_mode(repo, 'native')
    calls = []

    def respond(request):
        calls.append(request.url.path)
        assert any(tool['type'] == 'image_generation' for tool in json.loads(request.content)['tools'])
        if wire.startswith('sse_'):
            events = [
                {'type': 'response.created', 'response': {'id': 'resp', 'status': 'in_progress'}},
                {'type': 'error', 'error': {'code': 'timeout' if wire == 'sse_timeout' else 'unrecognized'}},
            ]
            return httpx.Response(200, headers={'content-type': 'text/event-stream'},
                                  text=''.join(f'data: {json.dumps(event)}\n\n' for event in events))
        if wire == 'accepted':
            return httpx.Response(202, json={'id': 'resp'})
        if wire == 'missing_status':
            return httpx.Response(200, json={'id': 'resp', 'output': [
                {'type': 'image_generation_call', 'id': 'img', 'status': 'completed'}]})
        output = [{'type': 'image_generation_call', 'id': 'img', 'status': wire}] if wire == 'in_progress' else []
        return httpx.Response(202 if wire == 'queued' else 200, json={'id': 'resp', 'status': wire, 'output': output})

    monkeypatch.setattr(httpx, 'HTTPTransport', lambda **kw: httpx.MockTransport(respond))
    repo.create_round('conversation', body(repo))
    execution.run_request(repo.library, 'request')
    request = repo.request('request')
    assert request['state'] == request['upstream_outcome'] == 'unknown'
    assert not request['round']['outputTaskIds']
    turn = repo.snapshot('conversation')['conversation']['rounds'][0]
    assert turn['resultSummary']['outcomeUnknown'] and turn['failure']['outcomeUnknown']
    regenerate(repo, monkeypatch, 'request')
    assert calls == ['/v1/responses']


@pytest.mark.parametrize('mode,images,proof,blocked', [
    ('native', True, 'headers', True),
    ('off', True, 'response_id', True),
    ('native', True, 'stream', True),
    ('native', True, 'stream_no_timing', True),
    ('native', True, 'earlier_completed', True),
    ('native', True, 'no_receipt', True),
    ('native', True, 'upload_only', True),
    ('native', True, 'bytes_only', True),
    ('native', True, 'request_id_only', True),
    ('native', True, 'usage_only', True),
    ('native', True, 'durable_completed', False),
    ('native', True, 'preflight', False),
    ('native', True, 'completed', False),
    ('native', True, 'rejected', False),
    ('hybrid', True, 'headers', False),
    ('native', False, 'headers', False),
])
def test_old_native_receipt_uses_original_authorization_and_last_step(repo, monkeypatch, mode, images, proof, blocked):
    set_mode(repo, mode)
    repo.create_round('conversation', body(repo, images=images))
    # Historical releases wrote failed/known, without a response terminal.
    step = 2 if proof == 'earlier_completed' else 1
    with connect(repo.library) as conn:
        conn.execute("UPDATE agent_requests SET usage=json_set(usage,'$.responseStepsStarted',?)", (step,))
        if step > 1:
            conn.execute("INSERT INTO agent_steps(request_id,step,state) VALUES ('request',1,'completed')")
        conn.execute("INSERT INTO agent_steps(request_id,step,state) VALUES ('request',?,'sending')", (step,))
    if step > 1:
        repo.record_execution('request', step=1, state='completed', responseMs=1)
    repo.record_response_details('request', step, {'id': 'resp_test'} if proof == 'response_id' else {})
    fields = {'stream': {'firstEventMs': 0}, 'preflight': {'preparationMs': 1}, 'response_id': {}}
    if proof == 'durable_completed':
        with connect(repo.library) as conn:
            conn.execute("UPDATE agent_steps SET state='completed' WHERE request_id='request' AND step=?", (step,))
    if proof == 'usage_only':
        repo.record_response_details('request', step, {'usage': {'output_tokens': 0}})
    fields.update(upload_only={'preparationMs': 1, 'uploadMs': 0}, usage_only={'preparationMs': 1},
                  bytes_only={'preparationMs': 1, 'requestBytes': 1024}, request_id_only={'preparationMs': 1})
    if proof not in ('stream_no_timing', 'no_receipt', 'durable_completed'):
        repo.record_execution('request', step=step, state='completed' if proof == 'completed' else 'interrupted',
                              **fields.get(proof, {'headersMs': 0}))
    diagnostics = {'category': 'unknown'}
    if proof in ('stream', 'stream_no_timing'):
        diagnostics['error'] = {'code': 'unrecognized'}
    if proof == 'request_id_only':
        diagnostics['request_id'] = 'synthetic-provider-id'
    if proof == 'rejected':
        diagnostics['error'] = {'code': 'moderation_blocked'}
    repo.update('request', state='failed', outcome='known', error={
        'code': 'upstream_error', 'message': 'Unrelated localized wording', 'diagnostics': diagnostics})
    before = repo.request('request')
    set_mode(repo, 'hybrid' if mode != 'hybrid' else 'native')
    complete = repo.snapshot('conversation')
    progress = repo.progress_view('request')
    for view, turn in [(complete, complete['conversation']['rounds'][0]), (progress, progress['round'])]:
        assert view['request']['upstreamOutcome'] == ('unknown' if blocked else 'known')
        assert turn['resultSummary']['outcomeUnknown'] is blocked
        assert turn['failure']['outcomeUnknown'] is blocked
    regenerate(repo, monkeypatch, 'request', allowed=not blocked)
    assert repo.request('request') == before


def test_native_failed_measurement_before_http_is_known_without_step_timings(repo, monkeypatch):
    set_mode(repo, 'native')
    repo.create_round('conversation', body(repo))
    calls = []
    monkeypatch.setattr(httpx, 'HTTPTransport', lambda **kw: httpx.MockTransport(lambda req: calls.append(req)))

    def fail_before_http(*args):
        raise OSError('Synthetic local instrumentation failure')

    monkeypatch.setattr(execution.timing, 'ModelTiming', fail_before_http)
    execution.run_request(repo.library, 'request')
    assert not calls
    assert repo.request('request')['error']['diagnostics']['category'] == 'local_validation'
    assert repo.snapshot('conversation')['request']['upstreamOutcome'] == 'known'
    regenerate(repo, monkeypatch, 'request', allowed=True)


@pytest.mark.parametrize('wire', ['failed', 'incomplete', 'cancelled', 'response.failed', 'response.incomplete'])
def test_explicit_native_terminal_survives_reopen_without_diagnostics(repo, monkeypatch, wire):
    set_mode(repo, 'native')
    calls = []

    def respond(request):
        calls.append(request.url.path)
        if wire.startswith('response.'):
            event = {'type': wire, 'response': {'id': 'resp_test'}}
            return httpx.Response(200, headers={'content-type': 'text/event-stream'},
                                  text=f'data: {json.dumps(event)}\n\n')
        return httpx.Response(200, json={'id': 'resp_test', 'status': wire, 'output': []})

    monkeypatch.setattr(httpx, 'HTTPTransport', lambda **kw: httpx.MockTransport(respond))
    repo.create_round('conversation', body(repo))
    execution.run_request(repo.library, 'request')
    reopened = type(repo)(repo.library)
    assert reopened.request('request')['state'] == 'failed'
    assert reopened.snapshot('conversation')['request']['upstreamOutcome'] == 'known'
    regenerate(reopened, monkeypatch, 'request', allowed=True)
    assert calls == ['/v1/responses']


def interrupted_recipe(repo, monkeypatch, native, count):
    value, _ = prepare(repo, native=native, refs=0, count=count, exact='Synthetic blue square')
    repo.create_prompt_execution('conversation', AgentPromptExecutionCreate.model_validate(value))
    ids = repo.request('direct')['round']['outputTaskIds']
    calls = mock_provider(monkeypatch, native=native)

    class Interruption(BaseException):
        pass

    def dispatch(library, provider):
        for jid in ids:
            queue._run_provider_job(library, jid, provider)
            assert repo.jobs.get_job(jid).status == 'succeeded'
        raise Interruption()

    with monkeypatch.context() as patch:
        patch.setattr(queue, 'enqueue_generation_jobs', dispatch)
        with pytest.raises(Interruption):
            execution.run_request(repo.library, 'direct')
    assert repo.request('direct')['state'] == 'waiting_for_jobs'
    assert len(calls) == count
    return ids, calls


@pytest.mark.parametrize('native', [False, True])
@pytest.mark.parametrize('count', [1, 3])
def test_restart_verifies_complete_direct_batch_before_finalizing_parent(repo, monkeypatch, native, count):
    ids, calls = interrupted_recipe(repo, monkeypatch, native, count)
    with TestClient(create_app(repo.library)) as client:
        restarted = repo.request('direct')
        assert restarted['state'] == 'completed' and restarted['upstream_outcome'] == 'known'
        assert restarted['error'] is None and restarted['round']['execution']['phase'] == 'completed'
        revision = repo.snapshot('conversation')['revision']
        status = client.get('/api/agent/requests/direct/local-result-recovery').json()
        assert status['state'] == 'recovered' and set(status['registeredJobIds']) == set(ids)
        for _ in range(2):
            reply = client.post('/api/agent/requests/direct/recover-results')
            assert reply.status_code == 200 and reply.json()['revision'] == revision
            summary = reply.json()['conversation']['rounds'][0]['resultSummary']
            assert summary['outcome'] == 'images_succeeded' and not summary['outcomeUnknown']
            assert summary['imageJobsSucceeded'] == count
    assert len(calls) == count


@pytest.mark.parametrize('damage', [
    'result', 'missing', 'link', 'fingerprint', 'recipe', 'count',
    'branch_digest', 'request', 'prompt', 'dispatch', 'path',
])
def test_inconsistent_restart_evidence_cannot_close_direct_parent(repo, monkeypatch, damage):
    count = 3 if damage in {'result', 'link', 'count'} else 1
    ids, calls = interrupted_recipe(repo, monkeypatch, False, count)
    job = repo.jobs.get_job(ids[0])
    with connect(repo.library) as conn:
        if damage == 'result':
            (repo.library / job.result_path).write_bytes(image_bytes('blue'))
        elif damage == 'missing':
            (repo.library / job.result_path).rename(repo.library / 'moved.png')
        elif damage == 'path':
            conn.execute("UPDATE generation_jobs SET result_path='../moved.png' WHERE id=?", (job.id,))
        elif damage == 'link':
            conn.execute('DELETE FROM agent_tool_jobs WHERE job_id=?', (job.id,))
        elif damage == 'fingerprint':
            conn.execute("UPDATE generation_jobs SET metadata=json_set(metadata,'$.agent.recipeFingerprint','other') WHERE id=?",
                         (job.id,))
        elif damage == 'recipe':
            conn.execute("UPDATE agent_rounds SET data=json_set(data,'$.directRecipe.prompt','altered')")
        elif damage == 'branch_digest':
            conn.execute("UPDATE agent_requests SET frozen=json_remove(frozen,'$._recipeBranch.recipe')")
        elif damage == 'request':
            conn.execute("UPDATE generation_jobs SET metadata=json_set(metadata,'$.agent.requestId','other')")
        elif damage == 'dispatch':
            conn.execute("UPDATE generation_jobs SET metadata=json_set(metadata,'$.recipeDispatch.recipeFingerprint','other')")
        elif damage == 'prompt':
            conn.execute("UPDATE generation_jobs SET prompt_text='different prompt'")
        else:
            conn.execute("UPDATE agent_rounds SET data=json_set(data,'$.imageCount',1)")
    with TestClient(create_app(repo.library)) as client:
        assert repo.request('direct')['state'] == 'unknown'
        check = client.get('/api/agent/requests/direct/local-result-recovery').json()
        assert check['state'] == 'blocked' and not check['canRecover']
        reply = client.post('/api/agent/requests/direct/recover-results')
        assert reply.status_code == 409
        assert repo.request('direct')['upstream_outcome'] == 'unknown'
    regenerate(repo, monkeypatch, 'direct')
    assert len(calls) == count


@pytest.mark.parametrize('action', ['stop', 'delete', 'shutdown', 'legacy'])
def test_restart_respects_prior_parent_actions_and_legacy_recipe(repo, monkeypatch, action):
    ids, calls = interrupted_recipe(repo, monkeypatch, False, 1)
    if action == 'stop':
        repo.stop('direct')
    else:
        repo.update('direct', state='unknown', outcome='unknown',
                    error={'code': 'interrupted', 'message': 'Synthetic shutdown'})
        if action == 'delete':
            repo.delete('conversation', repo.request('direct')['round_id'])
        elif action == 'legacy':
            with connect(repo.library) as conn:
                conn.execute("UPDATE agent_requests SET frozen=json_remove(frozen,'$._recipeBranch')")
    with TestClient(create_app(repo.library)) as client:
        request = repo.request('direct')
        if action in {'stop', 'delete'}:
            assert request['state'] == ('stopped' if action == 'stop' else 'unknown')
            assert 'localResultRecovery' not in request['round']
            reply = client.post('/api/agent/requests/direct/recover-results')
            assert reply.status_code == (409 if action == 'stop' else 404)
        else:
            assert request['state'] == 'completed' and request['upstream_outcome'] == 'known'
            assert request['round']['localResultRecovery']['jobIds'] == ids
    assert len(calls) == 1
