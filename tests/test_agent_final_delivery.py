"""A stop must never acknowledge, replay or throw away a received paid result."""
import hashlib
import json
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import suppress

import httpx
import pytest

from backend.agent_schemas import AgentPromptExecutionCreate
from backend.services import agent_execution as execution, generation_queue
from backend.services.agent_native_result_recovery import native_job_id
from backend.services.agent_repository import AgentError
from backend.services.generation_jobs import GenerationJobConflict
from backend.services.generation_queue import _run_provider_job
from backend.services.generation_result_recovery import validate_receipt
from test_agent_execution_correctness import (
    ScriptedStream, image_bytes, image_result, job_count, new_child, repo, start, terminal,
)
from test_agent_image_selection import body, set_mode
from test_agent_recipe_execution import prepare


def raced_delivery(monkeypatch, event, interrupt, *, wire="json", split=False, first=False,
                   headers=None, status=200, teardown_error=None, close_error=None, frames=None):
    data = (json.dumps(event["response"]) if wire == "json" else "data: " + json.dumps(event) + "\n\n").encode()
    chunks = frames or ([data[:len(data) // 2], data[len(data) // 2:]] if split else [data])
    length = sum(map(len, chunks))
    calls, reads = [], []
    framing = {"content-length": str(length)} if headers is None else headers
    mime = "application/json" if wire == "json" else "text/event-stream"

    def reply(request):
        assert request.method == "POST" and request.url.path.endswith("/responses")
        calls.append(request.url.path)
        return httpx.Response(status, stream=ScriptedStream(chunks, error=teardown_error, close_error=close_error),
                              headers={"content-type": mime, **framing})

    original = httpx.Response.iter_bytes

    def read(response, *args, **kwargs):
        for index, chunk in enumerate(original(response, *args, **kwargs)):
            reads.append(response.num_bytes_downloaded)
            if index == (0 if first else len(chunks) - 1):
                if not first:
                    assert reads[-1] == length
                with ThreadPoolExecutor(max_workers=1) as pool:
                    pool.submit(interrupt).result(timeout=10)
            yield chunk

    monkeypatch.setattr(httpx, "HTTPTransport", lambda *a, **kw: httpx.MockTransport(reply))
    monkeypatch.setattr(httpx.Response, "iter_bytes", read)
    return calls, reads


def run_once(repo, job=None):
    if job is None:
        execution.run_request(repo.library, "request")
    else:
        with suppress(AgentError, GenerationJobConflict):
            _run_provider_job(repo.library, job.id, "agent_native_batch")


@pytest.mark.parametrize("child", [False, True])
@pytest.mark.parametrize("wire,split", [("json", False), ("json", True), ("sse", False)])
def test_exact_terminal_at_stop_keeps_original_bytes_but_never_commits_success(repo, monkeypatch, child, wire, split):
    start(repo, native=True)
    job = new_child(repo) if child else None
    item = {**image_result(), "revised_prompt": "  Synthetic blue square\n"}
    calls, reads = raced_delivery(monkeypatch, terminal([item]),
        lambda: execution.stop_request(repo.library, "request"), wire=wire, split=split)
    run_once(repo, job)
    saved = repo.request("request")
    assert saved["state"] == "stopped" and saved["stop_requested"]
    assert saved["upstream_outcome"] == "unknown"
    assert not saved["round"].get("responseId")
    assert len(reads) == (2 if split else 1)
    jid = job.id if child else native_job_id("request", 1, item["id"])
    folder = repo.library / "generation-results" / jid
    marker = folder / ("local-result.json" if child else "native-final.json")
    assert marker.is_file()
    proof = json.loads(marker.read_bytes())
    assert proof["terminal"] == "completed" and proof["result"]["sha256"] == hashlib.sha256(image_bytes()).hexdigest()
    assert (repo.library / proof["result"]["path"]).read_bytes() == image_bytes()
    if child:
        current = repo.jobs.get_job(jid)
        assert current.status == "cancelled" and not current.result_path
        assert validate_receipt(repo.library, current) == proof
        assert repo.jobs.local_result_recovery(jid)["state"] == "blocked"
    else:
        assert proof["requestId"] == "request" and proof["prompt"] == item["revised_prompt"]
    for _ in range(2):
        result = repo.jobs.recover_local_results()
        assert jid in result["blocked"] and not result["recovered"]
    assert marker.is_file() and job_count(repo) == int(child)
    assert repo.request("request")["state"] == "stopped" and len(calls) == 1
    assert repo.local_result_recovery_status("request")["state"] == "stopped"
    with pytest.raises(AgentError) as stopped:
        repo.recover_request_results("request")
    assert stopped.value.code == "local_result_conflict" and len(calls) == 1


@pytest.mark.parametrize("case", ["split", "missing-length", "ambiguous", "invalid-length", "prefix",
                                  "failed", "incomplete", "failed-image", "corrupt", "missing-status",
                                  "unauthorized", "hybrid"])
def test_interruption_never_promotes_a_prefix_or_untrusted_terminal(repo, monkeypatch, case):
    set_mode(repo, "hybrid" if case == "hybrid" else "native")
    repo.create_round("conversation", body(repo, images=case != "unauthorized"))
    image = image_result("failed" if case == "failed-image" else "completed")
    if case == "corrupt":
        image["result"] = "not an image"
    event = terminal([image], status=case if case in {"failed", "incomplete"} else "completed")
    if case == "missing-status":
        event["response"].pop("status")
    length = len(json.dumps(event["response"]).encode())
    headers = {
        "missing-length": {}, "invalid-length": {"content-length": "1" * 200},
        "ambiguous": {"transfer-encoding": "chunked", "content-length": str(length)},
        "prefix": {"content-length": str(length + 1)},
    }.get(case)
    calls, reads = raced_delivery(monkeypatch, event, lambda: execution.stop_request(repo.library, "request"),
                                  headers=headers,
                                  split=case == "split", first=case == "split")
    run_once(repo)
    assert repo.request("request")["state"] == "stopped"
    assert len(reads) == len(calls) == 1 and job_count(repo) == 0
    assert not list((repo.library / "generation-results").glob("*/*"))


@pytest.mark.parametrize("failure", ["receipt-read", "registration-check", "stream-registration", "transport-end"])
@pytest.mark.parametrize("close_fails", [False, True])
def test_complete_body_survives_interruption_without_a_second_post(repo, monkeypatch, failure, close_fails):
    start(repo, native=True)
    status = execution._read_active_status
    received = []

    def fail_read(*args, **kwargs):
        if (received and failure != "transport-end"
                and (failure == "receipt-read" or len(args) == 3)):
            raise sqlite3.OperationalError("synthetic status read failed")
        return status(*args, **kwargs)

    calls, _ = raced_delivery(monkeypatch, terminal([image_result()]), lambda: received.append(True),
                              wire="sse" if failure == "stream-registration" else "json",
                              close_error=httpx.ReadError("close failure") if close_fails else None,
                              teardown_error=httpx.ReadError("lost EOF") if failure == "transport-end" else None)
    with monkeypatch.context() as fault:
        fault.setattr(execution, "_read_active_status", fail_read)
        run_once(repo)
    jid = native_job_id("request", 1, "image-call")
    assert job_count(repo) == 0 and repo.request("request")["error"]["code"] == "local_result_pending"
    assert repo.snapshot(request_id="request")["conversation"]["rounds"][0]["localRecovery"]["state"] == "check_required"
    assert repo.local_result_recovery_status("request")["canRecover"]
    snapshot = repo.recover_request_results("request")
    # Only a confirmed direct recipe can settle the whole request. Restoring
    # an image must not synthesize a successful model continuation.
    assert snapshot["request"]["state"] == "unknown" and not snapshot["request"]["canResume"]
    assert not snapshot["request"].get("error")
    assert snapshot["conversation"]["rounds"][0]["localResultRecovery"] == {"state": "recovered", "jobIds": [jid]}
    assert snapshot["jobs"][0]["id"] == jid and snapshot["jobs"][0]["status"] == "succeeded"
    assert repo.jobs.recover_local_results()["recovered"] == []
    saved = repo.jobs.get_job(jid)
    assert saved.status == "succeeded" and (repo.library / saved.result_path).read_bytes() == image_bytes()
    assert len(calls) == job_count(repo) == 1


@pytest.mark.parametrize("first", ["item", "preview"])
@pytest.mark.parametrize("end", ["completed", "sparse", "incomplete", "next-chunk"])
def test_stop_during_native_progress_keeps_only_the_terminal_in_hand(repo, monkeypatch, first, end):
    start(repo, native=True)
    item = image_result()
    initial = ({"type": "response.output_item.done", "item": item} if first == "item" else
               {"type": "response.image_generation_call.partial_image", "item_id": item["id"],
                "partial_image_b64": item["result"]})
    last = terminal(None if end == "sparse" else [item], status="incomplete" if end == "incomplete" else "completed")
    frames = [("data: " + json.dumps(e) + "\n\n").encode() for e in (initial, last)]
    calls, reads = raced_delivery(monkeypatch, None, lambda: None, wire="sse",
                                  frames=frames if end == "next-chunk" else [b"".join(frames)])
    original = execution.timing.ModelTiming.event
    stopped = []

    def stop_during_update(*args, **kwargs):
        value = original(*args, **kwargs)
        if not stopped:
            with ThreadPoolExecutor(max_workers=1) as pool:
                pool.submit(execution.stop_request, repo.library, "request").result(timeout=10)
            stopped.append(True)
        return value

    monkeypatch.setattr(execution.timing.ModelTiming, "event", stop_during_update)
    run_once(repo)
    assert stopped and repo.request("request")["state"] == "stopped"
    assert len(reads) == len(calls) == 1 and job_count(repo) == 0
    files = list((repo.library / "generation-results").glob("*/*"))
    if end == "completed" or (end == "sparse" and first == "item"):
        assert len(files) == 2
        assert next(p for p in files if p.name.startswith("result-")).read_bytes() == image_bytes()
        assert next(p for p in files if p.name == "native-final.json").is_file()
        assert repo.local_result_recovery_status("request")["state"] == "stopped"
    else:
        assert not files


@pytest.mark.parametrize("case", ["completed", "next-chunk", "active-conflict"])
def test_native_progress_cancelled_between_creation_and_claim(repo, monkeypatch, case):
    start(repo, native=True)
    item = image_result()
    events = [{"type": "response.output_item.done", "item": item}, terminal([item])]
    frames = [("data: " + json.dumps(event) + "\n\n").encode() for event in events]
    calls, reads = raced_delivery(monkeypatch, None, lambda: None, wire="sse",
                                  frames=frames if case == "next-chunk" else [b"".join(frames)])
    mark_running = type(repo.jobs).mark_running

    def cancel_before_claim(jobs, job_id, **kwargs):
        if case == "active-conflict":
            jobs.cancel_job(job_id)
        else:
            with ThreadPoolExecutor(max_workers=1) as pool:
                pool.submit(execution.stop_request, repo.library, "request").result(timeout=10)
        return mark_running(jobs, job_id, **kwargs)

    monkeypatch.setattr(type(repo.jobs), "mark_running", cancel_before_claim)
    if case == "active-conflict":
        with pytest.raises(GenerationJobConflict):
            execution.call_responses(repo, "request", 1, {})
        assert not repo.request("request")["stop_requested"]
    else:
        run_once(repo)
        assert repo.request("request")["state"] == "stopped"
    assert len(calls) == len(reads) == job_count(repo) == 1
    jid, = repo.request("request")["round"]["outputTaskIds"]
    job = repo.jobs.get_job(jid)
    assert job.status == "cancelled" and not job.result_path
    folder = repo.library / "generation-results" / jid
    if case == "completed":
        assert (folder / "native-final.json").is_file()
        assert next(folder.glob("result-*")).read_bytes() == image_bytes()
        assert jid in repo.jobs.recover_local_results()["blocked"]
    else:
        assert not list(folder.glob("*"))


@pytest.mark.parametrize("child", [False, True])
@pytest.mark.parametrize("case", ["joined", "sparse", "separate", "first", "failed", "unfinished", "prefix", "implicit"])
def test_stop_only_inspects_complete_sse_frames_already_delivered(repo, monkeypatch, child, case):
    start(repo, native=True)
    job = new_child(repo) if child else None

    def frame(event):
        return ("data: " + json.dumps(event) + "\r\n\r\n").encode()

    first = frame({"type": "response.created", "response": {"id": "r", "status": "in_progress"}})
    item = frame({"type": "response.output_item.done", "item": image_result()})
    last = frame(terminal([image_result()]))
    frames = {
        "joined": [first + last],
        "implicit": [first + frame({"type": "response.completed", "response": {"output": [image_result()]}})],
        "sparse": [item + frame(terminal())],
        "separate": [first, last],
        "first": [first, last],
        "prefix": [last[:40], last[40:]],
        "failed": [first + frame(terminal([image_result()], status="failed")) + last],
        "unfinished": [first + last[:-1].rstrip(), b"\r\n\r\n"],
    }[case]
    stop_early = case in ("first", "unfinished", "prefix")
    calls, reads = raced_delivery(monkeypatch, None, lambda: execution.stop_request(repo.library, "request"),
                                   wire="sse", frames=frames, first=stop_early)
    run_once(repo, job)
    assert repo.request("request")["state"] == "stopped"
    assert len(calls) == 1 and len(reads) == (1 if stop_early else len(frames))
    results = list((repo.library / "generation-results").glob("*/result-*"))
    if case in ("joined", "separate", "sparse") or (case == "implicit" and not child):
        assert len(results) == 1 and results[0].read_bytes() == image_bytes()
        assert (results[0].parent / ("local-result.json" if child else "native-final.json")).is_file()
    else:
        assert not results
    assert job_count(repo) == int(child)


@pytest.mark.parametrize("separator", ["\r\n", "\r", "\n"])
def test_split_utf8_multiline_sse_preserves_text_ids_and_clean_eof(repo, monkeypatch, separator):
    from test_agent_execution_correctness import delta

    start(repo)
    raw = json.dumps(delta("好🌿", sequence=None), ensure_ascii=False)
    left, right = raw.split(",", 1)
    fields = [": heartbeat", "id: turn-1", "data: " + left + ",", "data: " + right, "", ""]
    packet = separator.join(fields)
    final = "data: " + json.dumps(terminal())
    data = (packet + packet + packet.replace("turn-1", "turn-2") + final).encode()
    calls, _ = raced_delivery(monkeypatch, None, lambda: None, wire="sse",
                              frames=[data[i:i + 1] for i in range(len(data))])
    run_once(repo)
    request = repo.request("request")
    assert request["state"] == "completed" and request["round"]["assistantContent"] == "好🌿好🌿"
    assert len(calls) == 1


@pytest.mark.parametrize("child", [False, True])
def test_cancelled_sse_cannot_be_overturned_by_a_trailing_success(repo, monkeypatch, child):
    start(repo, native=True)
    job = new_child(repo) if child else None
    data = "".join("data: " + json.dumps(terminal([image_result()], status=state)) + "\n\n"
                   for state in ("cancelled", "completed"))
    calls, _ = raced_delivery(monkeypatch, None, lambda: None, wire="sse", frames=[data.encode()])
    run_once(repo, job)
    assert job_count(repo) == int(child)
    assert len(calls) == 1 and not list((repo.library / "generation-results").glob("*/*"))
    assert (repo.jobs.get_job(job.id).status if child else repo.request("request")["state"]) == "failed"


@pytest.mark.parametrize("child", [False, True])
@pytest.mark.parametrize("wire,status", [("json", 206), ("json", 200), ("sse", 206), ("sse", 200)])
def test_partial_http_envelope_cannot_prove_a_native_final(repo, monkeypatch, child, wire, status):
    start(repo, native=True)
    job = new_child(repo) if child else None
    headers = {"content-range": "bytes 0-268/538"} if status == 200 else {}
    calls, reads = raced_delivery(monkeypatch, terminal([image_result()]), lambda: None, wire=wire,
                              status=status, headers=headers)
    run_once(repo, job)
    if child:
        assert repo.jobs.get_job(job.id).status == "failed"
    else:
        assert repo.request("request")["state"] == "unknown"
    assert len(calls) == 1 and not reads and not list((repo.library / "generation-results").glob("*/*"))


def test_confirmed_native_recipe_stop_in_final_read_preserves_only_the_dispatched_job(repo, monkeypatch):
    value, _ = prepare(repo, native=True)
    repo.create_prompt_execution("conversation", AgentPromptExecutionCreate.model_validate(value))
    jid, = repo.request("direct")["round"]["outputTaskIds"]
    calls, _ = raced_delivery(monkeypatch, terminal([image_result()]),
                              lambda: execution.stop_request(repo.library, "direct"), split=True)
    monkeypatch.setattr(generation_queue, "enqueue_generation_jobs",
                        lambda library, provider: _run_provider_job(library, jid, provider))
    execution.run_request(repo.library, "direct")
    job = repo.jobs.get_job(jid)
    assert job.status == "cancelled" and not job.result_path
    assert job.metadata["recipeDispatch"]["sourceRequestId"] == "direct"
    assert job.metadata["local_result_recovery"]["state"] == "blocked"
    assert (repo.library / validate_receipt(repo.library, job)["result"]["path"]).read_bytes() == image_bytes()
    assert repo.request("direct")["state"] == "stopped"
    with pytest.raises(GenerationJobConflict):
        _run_provider_job(repo.library, jid, job.provider)
    assert len(calls) == job_count(repo) == 1
