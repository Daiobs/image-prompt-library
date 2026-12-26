"""Check durable Gallery receipts across the handoff to a paid image request."""
import base64
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

from fastapi.testclient import TestClient
import httpx
import pytest

from backend.db import connect
from backend.main import create_app
from backend.schemas import GenerationJobCreate
from backend.services import generation_queue as queue
from backend.services import generation_result_recovery as recovery
from backend.services.generation_jobs import GenerationJobConflict
from backend.services.openai_codex_native import OpenAICodexNativeProvider
from backend.services.xai_grok_oauth import XaiGrokOAuthProvider
from test_generation_dispatch_boundaries import BASE, HEADERS, gallery
from test_recipe_replay import png


def test_pending_local_result_during_encoding_stops_only_its_own_post(gallery, monkeypatch):
    repo, _, sent = gallery
    client = TestClient(create_app(repo.library_path))
    payload = GenerationJobCreate(provider="openai_compatible", prompt_text="Synthetic image")
    first = repo.create_job(payload)
    other = repo.create_job(payload)
    upload = png("red")
    generated = png("blue")
    build_request = httpx.Client.build_request

    def encode(*args, **kwargs):
        request = build_request(*args, **kwargs)
        if request.url.host == "synthetic.invalid":
            # A user upload reached disk during preparation. Only the SQLite
            # registration failed, so the worker still sees a running row.
            with connect(repo.library_path) as db:
                db.execute("""CREATE TRIGGER fail_upload BEFORE UPDATE OF result_path ON generation_jobs
                              BEGIN SELECT RAISE(ABORT, 'synthetic registration failure'); END""")
            with pytest.raises(sqlite3.IntegrityError, match="synthetic registration failure"):
                client.post(f"{BASE}/{first.id}/result", files={"file": ("local.png", upload, "image/png")})
            with connect(repo.library_path) as db:
                db.execute("DROP TRIGGER fail_upload")
        return request

    def respond(_, request):
        sent.append(request.method)
        return httpx.Response(200, json={"data": [{"b64_json": base64.b64encode(generated).decode()}]})

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", respond)
    with monkeypatch.context() as scoped:
        scoped.setattr(httpx.Client, "build_request", encode)
        pending = queue.run_generation_job_now(repo.library_path, first.id)
    assert sent == []
    assert pending.status == "running" and pending.metadata["local_result_recovery"]["can_recover"]
    completed = queue.run_generation_job_now(repo.library_path, other.id)
    assert completed.status == "succeeded" and (repo.library_path / completed.result_path).read_bytes() == generated
    restored = client.post(f"{BASE}/{first.id}/recover-result")
    assert restored.status_code == 200 and restored.json()["status"] == "succeeded"
    assert (repo.library_path / restored.json()["result_path"]).read_bytes() == upload
    assert sent == ["POST"]


def test_cancel_during_final_file_check_still_prevents_the_post(gallery, monkeypatch):
    repo, pending, sent = gallery
    job = repo.create_job(GenerationJobCreate(provider="openai_compatible", prompt_text="Synthetic image"))
    build_request = httpx.Client.build_request
    evidence = recovery.evidence
    encoded = False

    def encode(*args, **kwargs):
        nonlocal encoded
        request = build_request(*args, **kwargs)
        encoded = True
        return request

    def cancel(library, current):
        nonlocal encoded
        if encoded and current.id == job.id:
            encoded = False
            repo.cancel_job(job.id)
        return evidence(library, current)

    monkeypatch.setattr(httpx.Client, "build_request", encode)
    monkeypatch.setattr(recovery, "evidence", cancel)
    queue.enqueue_generation_jobs(repo.library_path, provider=job.provider)
    function, args = pending.pop()
    function(*args)
    assert repo.get_job(job.id).status == "cancelled"
    assert not sent and not pending


@pytest.mark.parametrize("count", [1, 3, 10])
def test_lost_local_commit_acknowledgment_still_wakes_original_jobs_once(gallery, monkeypatch, count):
    repo, pending, sent = gallery
    client = TestClient(create_app(repo.library_path), raise_server_exceptions=False)
    job = {"provider": "openai_compatible", "prompt_text": "Synthetic image"}
    path = BASE if count == 1 else BASE + "/sets"
    payload = job if count == 1 else {"count": count, "job": job}
    with connect(repo.library_path) as db:
        connection = type(db)
    commit = connection.commit
    interrupted = []

    def lose_ack(db):
        creating = db.in_transaction and db.execute("SELECT 1 FROM generation_submissions").fetchone()
        commit(db)
        if creating and not interrupted:
            interrupted.append(True)
            raise sqlite3.OperationalError("synthetic lost acknowledgment")

    with monkeypatch.context() as scoped:
        scoped.setattr(connection, "commit", lose_ack)
        response = client.post(path, headers=HEADERS, json=payload)
    assert len(pending) == count
    original = client.get(BASE + "/submissions/synthetic-dispatch")
    replay = client.post(path, headers=HEADERS, json=payload)
    assert interrupted and original.status_code == replay.status_code == 200
    assert len(pending) == count
    assert response.status_code == 200
    assert response.json() == original.json() == replay.json()
    barrier = Barrier(count, timeout=30)

    def timeout(_, request):
        sent.append(request.method)
        barrier.wait()
        raise httpx.ReadTimeout("synthetic missing receipt", request=request)

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", timeout)
    with ThreadPoolExecutor(max_workers=count) as pool:
        workers = [pool.submit(function, *args) for function, args in pending]
        for worker in workers:
            worker.result(timeout=45)
    assert not barrier.broken
    assert sent == ["POST"] * count
    jobs = repo.list_jobs()
    assert jobs.total == count
    assert all(job.status == "failed" and job.metadata["failure"]["outcomeUnknown"] for job in jobs.jobs)
    assert client.post(path, headers=HEADERS, json=payload).status_code == 200
    assert client.post(f"{BASE}/{jobs.jobs[0].id}/retry").status_code == 409
    assert len(pending) == count


@pytest.mark.parametrize("provider", [queue.CODEX_PROVIDER_ID, queue.GROK_PROVIDER_ID])
@pytest.mark.parametrize("batch", [False, True])
def test_empty_oauth_prompt_is_rejected_before_creating_a_receipt(gallery, provider, batch):
    repo, pending, sent = gallery
    client = TestClient(create_app(repo.library_path))
    job = {"provider": provider, "prompt_text": "Original" if batch else " \t"}
    if batch:
        job["edited_prompt_text"] = ""
    response = client.post(BASE + ("/sets" if batch else ""), headers=HEADERS,
                           json={"job": job, "count": 10} if batch else job)
    assert response.status_code == 409 and "prompt" in response.text.lower()
    assert client.get(BASE + "/submissions/synthetic-dispatch").status_code == 404
    assert not pending and not sent and repo.list_jobs().total == 0


@pytest.mark.parametrize("provider", [queue.CODEX_PROVIDER_ID, queue.GROK_PROVIDER_ID])
def test_legacy_empty_oauth_batch_cannot_starve_next_job_after_restart(gallery, monkeypatch, provider):
    repo, pending, sent = gallery
    group = repo.create_job_set(GenerationJobCreate(provider=provider, prompt_text="Original"), 10)
    with connect(repo.library_path) as db:
        db.execute("UPDATE generation_jobs SET edited_prompt_text='  ' WHERE generation_group_id=?",
                   (group.generation_group_id,))
    healthy = repo.create_job(GenerationJobCreate(provider=provider, prompt_text="", edited_prompt_text=" valid "))
    generated = png("green")

    def generate(_self, prompt, *args, **kwargs):
        sent.append(prompt)
        if provider == queue.CODEX_PROVIDER_ID:
            return base64.b64encode(generated).decode(), {}
        return generated

    monkeypatch.setattr(OpenAICodexNativeProvider, "_collect_image", generate)
    monkeypatch.setattr(XaiGrokOAuthProvider, "_generate_image", generate)
    queue.recover_interrupted_generation_jobs(repo.library_path, provider=provider)
    queue.enqueue_generation_jobs(repo.library_path, provider=provider)
    assert len(pending) == 10
    # A bounded executor makes an immediate resubmission observable without
    # actually spinning a background worker on a broken queue.
    for _ in range(11):
        function, args = pending.pop(0)
        function(*args)
    assert not pending and sent == ["valid"]
    assert repo.get_job(healthy.id).status == "succeeded"
    rejected = repo.get_generation_set(group.generation_group_id)
    assert rejected.failed == 10 and rejected.remaining == 0
    client = TestClient(create_app(repo.library_path))
    assert client.post(f"{BASE}/{rejected.jobs[0].id}/retry").status_code == 409
    assert not pending


def test_preflight_run_cannot_replace_an_explicit_empty_oauth_edit_with_the_original(gallery, monkeypatch):
    repo, pending, sent = gallery
    client = TestClient(create_app(repo.library_path))
    provider = queue.CODEX_PROVIDER_ID
    old = repo.create_job(GenerationJobCreate(provider=provider, prompt_text="Original"))
    healthy = repo.create_job(GenerationJobCreate(provider=provider, prompt_text="Valid"))
    with connect(repo.library_path) as db:
        db.execute("UPDATE generation_jobs SET edited_prompt_text='' WHERE id=?", (old.id,))

    def generate(_self, prompt, *args, **kwargs):
        sent.append(prompt)
        return base64.b64encode(png("green")).decode(), {}

    monkeypatch.setattr(OpenAICodexNativeProvider, "_collect_image", generate)
    queue.enqueue_generation_jobs(repo.library_path, provider=provider)
    assert len(pending) == 2
    for _ in range(2):
        function, args = pending.pop(0)
        function(*args)
    rejected = repo.get_job(old.id)
    assert rejected.status == "failed" and rejected.metadata["_generation_preflight_failed"]
    assert repo.get_job(healthy.id).status == "succeeded" and sent == ["Valid"]
    for action in ("retry", "run"):
        response = client.post(f"{BASE}/{old.id}/{action}")
        assert response.status_code == 409 and "prompt" in response.text.lower()
        assert repo.get_job(old.id) == rejected
    assert not pending and sent == ["Valid"]


@pytest.mark.parametrize("provider", [queue.CODEX_PROVIDER_ID, queue.GROK_PROVIDER_ID, "openai_compatible"])
def test_inconsistent_legacy_queue_keeps_evidence_and_leaves_slots_for_new_jobs(gallery, provider):
    repo, pending, sent = gallery
    payload = GenerationJobCreate(provider=provider, prompt_text="Synthetic image")
    old = repo.create_job_set(payload, 10)
    with connect(repo.library_path) as db:
        for index, job in enumerate(old.jobs):
            db.execute("""UPDATE generation_jobs SET
                          started_at=CASE WHEN ?=0 THEN created_at END,
                          result_path=CASE WHEN ?=1 THEN 'generation-results/retained.png' END,
                          edited_prompt_text=CASE WHEN ?=0 THEN '  ' END
                          WHERE id=?""", (index % 2, index % 2, index % 3, job.id))
    healthy = repo.create_job(payload)
    queue.recover_interrupted_generation_jobs(repo.library_path, provider=provider)
    queue.enqueue_generation_jobs(repo.library_path, provider=provider)
    assert [args[1] for _, args in pending] == [healthy.id]
    for job in old.jobs:
        with pytest.raises(GenerationJobConflict):
            repo.mark_running(job.id, queued_only=True)
        kept = repo.get_job(job.id)
        assert kept.status == "queued" and (kept.started_at or kept.result_path)
        assert not kept.metadata.get("_generation_preflight_failed")
    assert not sent


@pytest.mark.parametrize("evidence", [
    "{damaged", "[]", '{"restored_outcome_unknown":true}', '{"retried_by_generation_job_id":"next"}',
    '{"execution":{"timings":{"providerMs":0}}}', '{"recipeDispatch":{"step":1}}',
    '{"execution":null}', '{"execution":{"phase":"queued","timings":[]}}',
    '{"execution":{"phase":"unknown","timings":{}}}', '{"execution":{"phase":[],"timings":{}}}',
    '{"failure":{"outcomeUnknown":true}}', '{"error_diagnostics":{"category":"read_timeout"}}',
    '{"error_diagnostics":{"http_status":502}}', '{"stale_running_marked_failed":true}',
])
def test_scan_claim_and_preflight_leave_conflicting_queue_metadata_intact(gallery, evidence):
    repo, _, sent = gallery
    payload = GenerationJobCreate(provider=queue.CODEX_PROVIDER_ID, prompt_text="Synthetic image")
    first, valid = repo.create_job(payload), repo.create_job(payload)
    with connect(repo.library_path) as db:
        if evidence == "{damaged":
            # Only a legacy/damaged database can hold this fixture. The two
            # expression indexes in 019/020 reject malformed JSON at INSERT.
            db.execute("DROP INDEX idx_generation_agent_retry_conversation")
            db.execute("DROP INDEX idx_generation_gallery_root")
        db.execute("UPDATE generation_jobs SET metadata=? WHERE id=?", (evidence, first.id))
    assert [job.id for job in repo.next_queued_provider_jobs(first.provider, limit=1)] == [valid.id]
    with pytest.raises(GenerationJobConflict):
        repo.mark_running(first.id, queued_only=True)
    with pytest.raises(GenerationJobConflict):
        repo.mark_preflight_failed(first.id, "Synthetic preflight failure")
    with connect(repo.library_path) as db:
        unchanged = db.execute("SELECT status,metadata FROM generation_jobs WHERE id=?", (first.id,)).fetchone()
    assert tuple(unchanged) == ("queued", evidence)
    assert not sent


def test_terminal_receipts_on_queued_rows_cannot_be_sent_or_overwritten(gallery):
    repo, pending, sent = gallery
    payload = GenerationJobCreate(provider="openai_compatible", prompt_text="Synthetic image")
    old = repo.create_job_set(payload, 5)
    healthy = repo.create_job(payload)
    with connect(repo.library_path) as db:
        for job, field in zip(old.jobs, ("cancelled_at", "completed_at", "discarded_at", "accepted_at", "result_sha256"),
                              strict=True):
            db.execute(f"UPDATE generation_jobs SET {field}=? WHERE id=?", ("a" * 64, job.id))
    # Either wake or an explicit claim could otherwise resubmit this job.
    queue.enqueue_generation_jobs(repo.library_path, provider=payload.provider)
    assert [args[1] for _, args in pending] == [healthy.id]
    for job in old.jobs:
        before = repo.get_job(job.id)
        with pytest.raises(GenerationJobConflict):
            queue.run_generation_job_now(repo.library_path, job.id)
        with pytest.raises(GenerationJobConflict):
            repo.mark_preflight_failed(job.id, "Synthetic rejection")
        assert repo.get_job(job.id) == before
    assert not sent
