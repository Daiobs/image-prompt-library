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
