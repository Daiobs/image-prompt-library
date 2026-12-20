"""Paid POST uncertainty and verified recipe roles through the real Agent routes."""
import base64
import json
from contextlib import suppress

import httpx
import pytest

from backend.agent_schemas import AgentPromptExecutionCreate, AgentTaskContextPatch
from backend.db import connect
from backend.schemas import GenerationJobCreate
from backend.services import agent_execution as execution, generation_queue as queue
from backend.services.generation_jobs import GenerationJobConflict
from backend.services.generation_result_recovery import validate_receipt
from backend.services.openai_compatible import OpenAICompatibleError, OpenAICompatibleProvider
from test_agent_context_correctness import capture_request, pixels
from test_agent_image_selection import body, repo, set_mode
from test_agent_recipe_edit import submit
from test_agent_recipe_execution import mock_provider, prepare
from test_agent_workspaces import image_bytes
from test_compatible_profiles import profiles
from test_oauth_image_dispatch import oauth_job
from test_generation_result_recovery import fail_result_database


def regenerate(repo, monkeypatch, request_id, *, allowed=False, blocked_code='upstream_outcome_unknown'):
    original = repo.request(request_id)
    payload = dict(body(repo, 'replay').model_dump(mode='json'), origin='regenerate',
                   derivedFromRoundId=original['round_id'], parentRoundId=original['round']['parentRoundId'],
                   taskRevision=original['round']['taskContext']['revision'], prompt=original['round']['prompt'], refs=[])
    scheduled = []
    monkeypatch.setattr('backend.routers.agent.schedule_request', lambda library, rid: scheduled.append(rid))
    reply = submit(repo, payload)
    if allowed:
        assert reply.status_code == 202 and scheduled == ['replay'], reply.text
    else:
        assert reply.status_code == 409 and scheduled == [], reply.text
        assert reply.json()['detail']['code'] == blocked_code


@pytest.mark.parametrize('status', [408, 502, 503, 504, 524, 429])
def test_native_responses_first_post_preserves_paid_uncertainty(repo, monkeypatch, status):
    set_mode(repo, 'native')
    calls = []

    def respond(request):
        calls.append(request.url.path)
        assert 'image_generation' in [tool['type'] for tool in json.loads(request.content)['tools']]
        return httpx.Response(status, json={'error': {'message': 'Synthetic rejection'}})

    monkeypatch.setattr(httpx, 'HTTPTransport', lambda **kw: httpx.MockTransport(respond))
    repo.create_round('conversation', body(repo))
    execution.run_request(repo.library, 'request')
    failed = repo.request('request')
    assert failed['round']['outputTaskIds'] == []
    assert failed['error']['diagnostics']['http_status'] == status
    assert failed['upstream_outcome'] == ('known' if status == 429 else 'unknown')
    regenerate(repo, monkeypatch, 'request', allowed=status == 429)
    assert calls == ['/v1/responses']


def test_native_old_known_timeout_is_projected_without_rewriting_history(repo, monkeypatch):
    set_mode(repo, 'native')
    repo.create_round('conversation', body(repo))
    repo.update('request', state='failed', outcome='known', error={
        'code': 'upstream_error', 'message': 'Synthetic gateway timeout', 'diagnostics': {'http_status': 504}})
    regenerate(repo, monkeypatch, 'request')
    assert repo.snapshot('conversation')['request']['upstreamOutcome'] == 'unknown'
    with connect(repo.library) as conn:
        assert conn.execute("SELECT upstream_outcome FROM agent_requests WHERE id='request'").fetchone()[0] == 'known'


def direct_job(repo):
    value, _ = prepare(repo, refs=0, exact='Synthetic orange square')
    repo.create_prompt_execution('conversation', AgentPromptExecutionCreate.model_validate(value))
    return repo.request('direct')['round']['outputTaskIds'][0]


@pytest.mark.parametrize('claimed', [False, True])
def test_stopped_before_recipe_dispatch_can_be_manually_resubmitted(repo, monkeypatch, claimed):
    jid = direct_job(repo)
    if claimed:
        repo.jobs.mark_running(jid)
    snapshot = repo.stop('direct')
    assert not snapshot['request']['upstreamMayContinue']
    assert repo.jobs.get_job(jid).status == 'cancelled'
    regenerate(repo, monkeypatch, 'direct', allowed=True)


@pytest.mark.parametrize('response', ['timeout', 'late_success', 'already_saved'])
def test_stop_race_respects_dispatch_and_committed_success(repo, monkeypatch, response):
    jid = direct_job(repo)
    calls = []

    def respond(request):
        calls.append(request.url.path)
        if response != 'already_saved':
            repo.stop('direct')
        if response == 'timeout':
            raise httpx.ReadTimeout('No terminal response', request=request)
        return httpx.Response(200, json={'data': [{'b64_json': base64.b64encode(image_bytes('orange')).decode()}]})

    def run_once(library, provider):
        with suppress(OpenAICompatibleError, GenerationJobConflict):
            queue._run_provider_job(library, jid, provider)
        if response == 'already_saved':
            repo.stop('direct')

    monkeypatch.setattr(httpx, 'HTTPTransport', lambda **kw: httpx.MockTransport(respond))
    monkeypatch.setattr(queue, 'enqueue_generation_jobs', run_once)
    execution.run_request(repo.library, 'direct')
    request = repo.request('direct')
    assert request['state'] == 'stopped'
    job = repo.jobs.get_job(jid)
    assert job.metadata['recipeDispatch']['sourceRequestId'] == 'direct'
    if response == 'already_saved':
        assert job.status == 'succeeded' and job.result_path
        assert not repo.snapshot('conversation')['request']['upstreamMayContinue']
    else:
        assert job.status == 'cancelled' and request['upstream_outcome'] == 'unknown'
        assert repo.snapshot('conversation')['request']['upstreamMayContinue']
        # Historical stop receipts did not distinguish queued and dispatched cancellations.
        with connect(repo.library) as conn:
            conn.execute("UPDATE agent_requests SET upstream_outcome='known' WHERE id='direct'")
        legacy = repo.snapshot('conversation')
        assert legacy['request']['upstreamMayContinue']
        assert legacy['conversation']['rounds'][0]['resultSummary']['outcomeUnknown']
        if response == 'late_success':
            # The local recovery guard takes priority once final bytes exist.
            receipt = validate_receipt(repo.library, job)
            assert (repo.library / receipt['result']['path']).read_bytes() == image_bytes('orange')
            assert repo.jobs.local_result_recovery(jid)['state'] == 'blocked'
            regenerate(repo, monkeypatch, 'direct', blocked_code='local_result_pending')
        else:
            regenerate(repo, monkeypatch, 'direct')
    assert calls == ['/v1/images/generations']


@pytest.mark.parametrize('count,partial', [(1, False), (3, False), (3, True)])
def test_direct_local_recovery_requires_all_original_results(repo, monkeypatch, count, partial):
    from backend.services.agent_repository import AgentError

    value, _ = prepare(repo, refs=0, count=count, exact='Synthetic orange square')
    repo.create_prompt_execution('conversation', AgentPromptExecutionCreate.model_validate(value))
    ids = repo.request('direct')['round']['outputTaskIds']
    calls = mock_provider(monkeypatch)

    def dispatch(library, provider):
        with fail_result_database(monkeypatch, 'update'):
            queue._run_provider_job(library, ids[0], provider)
        if partial:
            repo.jobs.mark_failed(ids[1], 'Missing receipt', diagnostics={'category': 'read_timeout'})
        for jid in ids[2 if partial else 1:]:
            queue._run_provider_job(library, jid, provider)

    monkeypatch.setattr(queue, 'enqueue_generation_jobs', dispatch)
    execution.run_request(repo.library, 'direct')
    assert repo.request('direct')['error']['code'] == 'local_result_pending'
    assert repo.jobs.local_result_recovery(ids[0])['can_recover']
    if partial:
        with pytest.raises(AgentError) as error:
            repo.recover_request_results('direct')
        assert error.value.code == 'local_result_pending'
        assert repo.request('direct')['error']['code'] == 'local_result_pending'
        assert repo.snapshot('conversation')['conversation']['rounds'][0]['resultSummary']['outcomeUnknown']
    else:
        recovered = repo.recover_request_results('direct')
        current = repo.request('direct')
        assert current['state'] == 'completed' and current['upstream_outcome'] == 'known'
        assert current['error'] is None and current['round']['status'] == 'done'
        assert current['round']['execution']['phase'] == 'completed'
        summary = recovered['conversation']['rounds'][0]['resultSummary']
        assert not summary['outcomeUnknown'] and summary['outcome'] == 'images_succeeded'
        assert summary['imageJobsSucceeded'] == count
        assert repo.recover_request_results('direct')['revision'] == recovered['revision']
    assert repo.jobs.get_job(ids[0]).status == 'succeeded'
    assert len(calls) == (count - 1 if partial else count)


def test_oauth_http_524_prevents_second_paid_post(oauth_job):
    jobs, jid, worker, error, calls = oauth_job
    worker.reply = httpx.Response(524)
    with pytest.raises(error):
        worker.run_job(jobs.library_path, jid)
    assert jobs.get_job(jid).metadata['failure']['outcomeUnknown']
    with pytest.raises(GenerationJobConflict):
        worker.run_job(jobs.library_path, jid)
    with pytest.raises(GenerationJobConflict):
        jobs.retry_failed_job(jid)
    assert len(calls) == 1 and jobs.list_jobs().total == 1


@pytest.mark.parametrize('status', [504, 524, 429])
def test_compatible_gateway_timeout_vs_explicit_rejection(profiles, status):
    library, config, jobs = profiles
    job = jobs.create_job(GenerationJobCreate(provider='openai_compatible', prompt_text='Synthetic square'))
    calls = []

    def respond(request):
        calls.append(request.url.path)
        return httpx.Response(status, json={'error': {'code': 'rate_limit_exceeded'}})

    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        with pytest.raises(OpenAICompatibleError):
            OpenAICompatibleProvider(config, client).run_job(library, job.id)
    if status == 429:
        assert jobs.retry_failed_job(job.id).status == 'queued'
    else:
        assert jobs.get_job(job.id).metadata['failure']['outcomeUnknown']
        with pytest.raises(GenerationJobConflict):
            jobs.retry_failed_job(job.id)
    assert calls == ['/v1/images/generations']


def test_text_edit_preserves_only_style_reference_on_the_wire(repo, monkeypatch):
    value, _ = prepare(repo, refs=0)
    aid = repo.store_asset(image_bytes('purple'), None)['id']
    ref = {'kind': 'upload', 'uploadId': aid}
    selected = repo.patch_task_context('conversation', AgentTaskContextPatch(
        expectedRevision=value['expectedRevision'], branchRoundId=None, taskRevision=value['taskRevision'],
        operations=[{'op': 'set_auxiliaries', 'auxiliaries': [{'ref': ref, 'role': 'style'}]}]))
    value.update(expectedRevision=selected['revision'], taskRevision=selected['taskContext']['revision'])
    calls = mock_provider(monkeypatch)
    repo.create_prompt_execution('conversation', AgentPromptExecutionCreate.model_validate(value))
    execution.run_request(repo.library, 'direct')
    direct = repo.request('direct')
    assert direct['state'] == 'completed' and len(calls) == 1
    payload = dict(body(repo, 'edit', images=False).model_dump(mode='json'), origin='edit', refs=[ref],
                   parentRoundId=None, derivedFromRoundId=direct['round_id'],
                   taskRevision=direct['round']['taskContext']['revision'], prompt='Change only the wording')
    monkeypatch.setattr('backend.routers.agent.schedule_request', lambda *args: None)
    reply = submit(repo, payload)
    assert reply.status_code == 202, reply.text
    wire = capture_request(repo, monkeypatch, 'edit')
    assert pixels(wire) == [repo.data_url(aid)]
    task, = [json.loads(part['text'].split(': ', 1)[1]) for item in wire['input']
             for part in item.get('content', []) if part.get('text', '').startswith('Current creative task (')]
    assert task['target'] is None
    assert [(aux['assetId'], aux['role'], aux['pixelsAttached']) for aux in task['auxiliaries']] == [(aid, 'style', True)]
