"""Agent image waits must stay bounded and observe changes outside SQLite."""
import json
import sqlite3
from types import SimpleNamespace

import pytest

from backend import db
from backend.agent_schemas import AgentPromptExecutionCreate
from backend.services import agent_execution as execution, agent_recipe_execution, generation_queue
from backend.services.agent_repository import AgentError
from test_agent_image_selection import body, repo
from test_agent_recipe_execution import prepare
from test_agent_workspaces import image_bytes


@pytest.mark.parametrize("direct", [False, True])
def test_wait_reads_only_live_flags_and_one_batch_then_preserves_mixed_results(repo, monkeypatch, direct):
    request_id = "direct" if direct else "request"
    if direct:
        value, _ = prepare(repo, native=True, count=3, refs=0, exact="Synthetic batch")
        repo.create_prompt_execution("conversation", AgentPromptExecutionCreate.model_validate(value))
    else:
        repo.create_round("conversation", body(repo))
        # Force call order to differ from a primary-key lookup's order.
        ids = iter(["f" * 32, "a" * 32])
        monkeypatch.setattr(execution, "uuid4", lambda: SimpleNamespace(hex=next(ids)))
        call = {"type": "function_call", "call_id": "batch", "name": "generate_image_batch",
                "arguments": json.dumps({"images": [{"id": k, "prompt": k} for k in ("one", "two")]})}

    children, selects, reads, ticks = [], [], set(), []

    def enqueue(library, *, provider):
        assert not children and provider == ("agent_native_batch" if direct else "openai_compatible")
        children.extend(repo.request(request_id)["round"]["outputTaskIds"])
        for jid in children:
            repo.jobs.mark_running(jid)

    def observe(action, table, column, database, trigger):
        if action == sqlite3.SQLITE_READ:
            reads.add((table, column))
        return sqlite3.SQLITE_OK

    class MeasuredConnection(db._ClosingConnection):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            # Observe one steady-state tick, outside phase changes and writes.
            if len(ticks) == 1:
                self.set_authorizer(observe)
                self.set_trace_callback(lambda sql: selects.append(sql) if sql.lstrip().upper().startswith("SELECT") else None)

    def advance(seconds):
        ticks.append(seconds)
        assert len(ticks) <= 2
        if len(ticks) == 2:
            for jid in children[:-1]:
                repo.jobs.stage_result(jid, image_bytes(), "synthetic.png")
            repo.jobs.mark_failed(children[-1], "Unconfirmed submission", diagnostics={"category": "read_timeout"})

    monkeypatch.setattr(db, "_ClosingConnection", MeasuredConnection)
    monkeypatch.setattr(generation_queue, "enqueue_generation_jobs", enqueue)
    monkeypatch.setattr(execution, "time", SimpleNamespace(sleep=advance))
    if direct:
        agent_recipe_execution.run_execution(repo, request_id)
        assert repo.request(request_id)["state"] == "unknown"
    else:
        with pytest.raises(AgentError) as error:
            execution.execute_calls(repo, request_id, 1, [call], {})
        assert error.value.code == "upstream_outcome_unknown"
        output = repo.request(request_id)["round"]["responseOutput"][-1]["output"]
        assert [(r["id"], r["status"]) for r in json.loads(output)["images"]] == [("one", "done"), ("two", "unknown")]
    assert ticks == [0.05, 0.05]
    assert 0 < len(selects) <= 2
    assert not any(table in {"agent_rounds", "agent_steps"} for table, _ in reads)
    assert not any(table == "agent_requests" and column in {"body", "history", "frozen"} for table, column in reads)
    assert repo.request(request_id)["upstream_outcome"] == "unknown"
    assert (repo.library / repo.jobs.get_job(children[0]).result_path).read_bytes() == image_bytes()


@pytest.mark.parametrize("change", ["stop", "completed", "unknown", "interrupted", "shutdown"])
def test_wait_rechecks_request_between_ticks(repo, monkeypatch, change):
    repo.create_round("conversation", body(repo))
    job = execution.create_image_job(repo, "request", 1, "call", "single", "Synthetic", {})
    ticks = []

    def advance(seconds):
        ticks.append(seconds)
        assert len(ticks) == 1
        if change == "stop":
            repo.stop("request")
        elif change == "shutdown":
            monkeypatch.setattr(execution, "_closing", {str(repo.library.resolve())})
        else:
            repo.update("request", state=change, outcome="unknown" if change == "unknown" else "known")

    monkeypatch.setattr(execution, "time", SimpleNamespace(sleep=advance))
    with pytest.raises(AgentError) as error:
        execution._wait_for_image_jobs(repo, "request", [job.id])
    assert error.value.code == ("stopped" if change == "stop" else "interrupted")
    assert repo.request("request")["state"] == {"stop": "stopped", "shutdown": "queued"}.get(change, change)


def test_wait_ignores_provider_recovery_marker_but_observes_late_local_receipt(repo, monkeypatch):
    repo.create_round("conversation", body(repo))
    job = execution.create_image_job(repo, "request", 1, "call", "single", "Synthetic", {})
    repo.jobs.mark_running(job.id)
    with db.connect(repo.library) as conn:
        conn.execute("UPDATE generation_jobs SET metadata=json_set(metadata,'$.local_result_recovery',1) WHERE id=?", (job.id,))

    def fail_registration(*args, **kwargs):
        raise OSError("simulated registration failure")

    ticks = []

    def advance(seconds):
        ticks.append(seconds)
        assert len(ticks) == 1
        with pytest.raises(OSError, match="simulated registration failure"):
            repo.jobs.stage_result(job.id, image_bytes(), "synthetic.png")

    monkeypatch.setattr(repo.jobs, "_register_local_result", fail_registration)
    monkeypatch.setattr(execution, "time", SimpleNamespace(sleep=advance))
    with pytest.raises(AgentError) as error:
        execution._wait_for_image_jobs(repo, "request", [job.id])
    assert ticks == [0.05] and error.value.code == "local_result_pending"
    current = repo.jobs.get_job(job.id)
    assert current.status == "running" and current.metadata["local_result_recovery"]["state"] == "pending"
