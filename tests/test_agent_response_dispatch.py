"""Paid Agent request boundaries, using synthetic HTTP and isolated libraries."""
import json
import sqlite3

import httpx
import pytest

from backend.db import connect
from backend.services import agent_execution as execution
from backend.services.agent_repository import AgentError, AgentRepository
from backend.services.generation_jobs import GenerationJobConflict
from test_agent_execution_correctness import (
    ScriptedStream, delta, image_result, new_child, repo, start, terminal, text_result, transport,
)


@pytest.mark.parametrize("streaming", [False, True])
def test_receiving_a_response_never_reloads_request_history(repo, monkeypatch, streaming):
    start(repo)
    parts = ["First", " 好", "🙂", " final"]
    events = [*(delta(text, sequence=i) for i, text in enumerate(parts, 1)), terminal()]
    body = terminal([text_result("".join(parts))])["response"]
    calls = transport(monkeypatch, events=events if streaming else None, payload=body)
    original_connect = sqlite3.connect
    original_iter = ScriptedStream.__iter__
    selected = []
    checks = []
    started = False

    def observe(action, table, column, *_):
        if started and action == sqlite3.SQLITE_READ and table == "agent_requests":
            selected.append(column)
        return sqlite3.SQLITE_OK

    def traced(*args, **kwargs):
        connection = original_connect(*args, **kwargs)
        connection.set_authorizer(observe)
        return connection

    def stream(data):
        nonlocal started
        started = True
        yield from original_iter(data)

    require = execution._require_active
    def active(*args):
        if started:
            checks.append(True)
        return require(*args)

    with monkeypatch.context() as patch:
        patch.setattr(sqlite3, "connect", traced)
        patch.setattr(ScriptedStream, "__iter__", stream)
        patch.setattr(execution, "_require_active", active)
        execution.call_responses(repo, "request", 1, {})
    assert len(calls) == 1
    assert repo.request("request")["round"]["assistantContent"] == "".join(parts)
    assert len(checks) >= (len(parts) if streaming else 1) + 1
    assert "state" in selected and "stop_requested" in selected and "history" not in selected


def test_stream_status_reader_releases_each_snapshot_and_closes_after_interrupt(repo, monkeypatch):
    start(repo)
    parts = [delta(str(n), n) for n in range(1, 6)]
    calls = transport(monkeypatch, events=parts + [terminal()])
    original = ScriptedStream.__iter__
    readers = []
    active = False

    def tracked_connect(library):
        conn = connect(library)
        def traced(statement):
            if active and statement.lstrip().startswith('SELECT state,stop_requested FROM agent_requests'):
                readers.append(conn)
        conn.set_trace_callback(traced)
        return conn

    def stream(data):
        nonlocal active
        active = True
        for index, chunk in enumerate(original(data)):
            if index:
                with connect(repo.library) as writer:
                    # No active read snapshot may survive a wait for the next event.
                    assert writer.execute('PRAGMA wal_checkpoint(TRUNCATE)').fetchone()[0] == 0
            if index == 4:
                repo.stop("request")
            yield chunk

    monkeypatch.setattr(execution, 'connect', tracked_connect)
    monkeypatch.setattr(ScriptedStream, '__iter__', stream)
    with pytest.raises(AgentError) as error:
        execution.call_responses(repo, "request", 1, {})
    assert error.value.code == "stopped"
    assert len(calls) == 1 and repo.request("request")["round"]["assistantContent"] == "1234"
    assert len(readers) == 5 and all(conn is readers[0] for conn in readers)
    with pytest.raises(sqlite3.ProgrammingError):
        readers[0].execute("SELECT 1")


def test_stop_between_stream_chunks_prevents_late_output_and_terminal_overwrite(repo, monkeypatch):
    start(repo)
    calls = transport(monkeypatch, events=[delta("First", 1), delta(" late", 2), terminal()])
    original_iter = ScriptedStream.__iter__

    def stream(data):
        for index, chunk in enumerate(original_iter(data)):
            if index == 1:
                repo.stop("request")
            yield chunk

    monkeypatch.setattr(ScriptedStream, "__iter__", stream)
    with pytest.raises(AgentError) as stopped:
        execution.call_responses(repo, "request", 1, {})
    assert stopped.value.code == "stopped"
    saved = repo.request("request")
    assert saved["state"] == "stopped" and saved["stop_requested"]
    assert saved["round"]["assistantContent"] == "First"
    assert not saved["round"].get("responseId")
    assert len(calls) == 1


@pytest.mark.parametrize('shutdown', [False, True])
def test_stop_during_context_preparation_sends_no_post(repo, monkeypatch, shutdown):
    start(repo)
    calls = transport(monkeypatch, payload=terminal([text_result()])['response'])
    prepare = execution.prepare_context

    def prepare_then_stop(*args):
        result = prepare(*args)
        if shutdown:
            execution.drain_agent_requests(repo.library)
        else:
            execution.stop_request(repo.library, 'request')
        return result

    monkeypatch.setattr(execution, 'prepare_context', prepare_then_stop)
    execution.run_request(repo.library, 'request')
    if shutdown:
        execution.recover_agent_requests(repo.library)
    else:
        assert repo.request('request')['state'] == 'stopped'
    assert execution.key_for(repo.library, 'request') not in execution._clients
    assert calls == []


@pytest.mark.parametrize('mode,child_only', [
    ('responses', False), ('native_batch', False), ('hybrid', False),
    ('native_batch', True), ('hybrid', True),
])
def test_stop_after_request_encoding_prevents_transport(repo, monkeypatch, mode, child_only):
    start(repo, native=mode == 'native_batch')
    calls = []

    def send(request):
        calls.append(request.url.path)
        return httpx.Response(200, json=terminal([image_result()])['response'])

    monkeypatch.setattr(httpx, 'HTTPTransport', lambda **kw: httpx.MockTransport(send))
    build = httpx.Client.build_request

    def build_then_stop(*args, **kwargs):
        encoded = build(*args, **kwargs)
        if child_only:
            repo.jobs.cancel_job(job.id)
        else:
            repo.stop('request')
        return encoded

    monkeypatch.setattr(httpx.Client, 'build_request', build_then_stop)
    if mode == 'responses':
        execution.run_request(repo.library, 'request')
    else:
        if mode == 'native_batch':
            job = new_child(repo)
            run = execution.NativeAgentImageProvider().run_job
        else:
            job = execution.create_image_job(repo, 'request', 1, 'generate', 'single', 'Synthetic orange', {})
            run = execution.run_compatible_agent_job
        with pytest.raises((AgentError, GenerationJobConflict)):
            run(repo.library, job.id)
        assert repo.jobs.get_job(job.id).status == 'cancelled'
    assert (repo.request('request')['state'] == 'stopped') is not child_only
    assert calls == []


@pytest.mark.parametrize("final", [False, True])
def test_untrusted_tool_receipt_only_has_known_outcome_at_terminal(repo, monkeypatch, final):
    start(repo, native=True)
    receipt = {"type": "function_call_output", "call_id": "untrusted", "output": "not a local result"}
    events = [terminal([receipt])] if final else [{"type": "response.output_item.done", "item": receipt}]
    calls = transport(monkeypatch, events=events)
    execution.run_request(repo.library, "request")
    result = repo.request("request")
    assert result["state"] == ("failed" if final else "unknown")
    assert result["upstream_outcome"] == ("known" if final else "unknown")
    assert result["error"].get("responseTerminal", False) is final
    assert not result["round"]["responseOutput"] and not result["round"]["outputTaskIds"]
    assert not repo.snapshot("conversation")["request"]["canResume"]
    assert len(calls) == 1


class WorkerExit(BaseException):
    """Simulate a process exit, bypassing normal failure reporting."""


@pytest.mark.parametrize('wire', ['json', 'sparse_sse'])
def test_crash_after_paid_response_resumes_from_saved_step(repo, monkeypatch, wire):
    start(repo)
    if wire == 'json':
        calls = transport(monkeypatch, payload=terminal([text_result()])['response'])
    else:
        calls = transport(monkeypatch, events=[delta(), terminal()])
    call = execution.call_responses

    def exit_after_response(*args, **kwargs):
        call(*args, **kwargs)
        raise WorkerExit()

    with monkeypatch.context() as patch:
        patch.setattr(execution, 'call_responses', exit_after_response)
        with pytest.raises(WorkerExit):
            execution.run_request(repo.library, 'request')
    assert len(calls) == 1
    execution.recover_agent_requests(repo.library)
    reopened = AgentRepository(repo.library)
    assert reopened.snapshot('conversation')['request']['canResume']
    assert reopened.resume('request', 'resume-once')
    execution.run_request(repo.library, 'request')
    assert len(calls) == 1
    saved = reopened.request('request')
    assert saved['state'] == 'completed' and saved['usage']['responseStepsStarted'] == 1
    assert saved['round']['responseId'] == saved['steps'][0]['response_id'] == 'response'
    assert saved['round']['assistantContent'] == 'hello'
    assert json.loads(saved['steps'][0]['output']) == saved['round']['responseOutput']


@pytest.mark.parametrize('missing', [False, True])
def test_legacy_known_without_latest_completed_step_blocks_resume(repo, monkeypatch, missing):
    start(repo)
    calls = transport(monkeypatch, payload=terminal([text_result()])['response'])
    with connect(repo.library) as conn:
        conn.execute("UPDATE agent_requests SET state='running',upstream_outcome='known',"
                     "usage=json_set(usage,'$.responseStepsStarted',2)")
        conn.execute("INSERT INTO agent_steps(request_id,step,state) VALUES ('request',1,'completed')")
        if not missing:
            conn.execute("INSERT INTO agent_steps(request_id,step,state) VALUES ('request',2,'sending')")
    repo.record_response_details('request', 2, {'id': 'already-paid'})
    execution.recover_agent_requests(repo.library)
    assert not repo.snapshot('conversation')['request']['canResume']
    assert not repo.progress_view('request')['request']['canResume']
    with pytest.raises(AgentError) as exc:
        repo.resume('request', 'unsafe')
    assert exc.value.code == 'resume_not_safe'
    assert not calls


@pytest.mark.parametrize('target', ['step', 'round'])
def test_failed_step_commit_cannot_publish_known_or_enable_replay(repo, monkeypatch, target):
    start(repo)
    calls = transport(monkeypatch, payload=terminal([text_result()])['response'])
    with connect(repo.library) as conn:
        if target == 'step':
            conn.execute("""CREATE TRIGGER fail_step BEFORE UPDATE ON agent_steps
                            WHEN NEW.state='completed' BEGIN SELECT RAISE(ABORT,'synthetic step failure'); END""")
        else:
            conn.execute("""CREATE TRIGGER fail_round BEFORE UPDATE ON agent_rounds
                            WHEN json_extract(NEW.data,'$.responseId')='response'
                            BEGIN SELECT RAISE(ABORT,'synthetic round failure'); END""")
    execution.run_request(repo.library, 'request')
    saved = repo.request('request')
    assert saved['upstream_outcome'] == 'unknown' and saved['steps'][0]['state'] == 'sending'
    assert not saved['round'].get('responseId') and not saved['round']['responseOutput']
    assert not repo.snapshot('conversation')['request']['canResume']
    assert len(calls) == 1
