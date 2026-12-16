"""Synthetic Gallery jobs use the real submission, queue and HTTP adapter paths."""
import sqlite3
from concurrent.futures import Future
from unittest.mock import Mock

from fastapi.testclient import TestClient
import httpx
import pytest

from backend.db import connect
from backend.main import create_app
from backend.schemas import GenerationJobCreate
from backend.services import generation_queue as queue
from backend.services.generation_jobs import GenerationJobConflict, GenerationJobRepository
from backend.services.openai_codex_native import OpenAICodexNativeProvider
from backend.services.openai_compatible import OpenAICompatibleConfig, OpenAICompatibleProvider
from backend.services.xai_grok_oauth import XaiGrokOAuthProvider
from test_agent_image_retry import post, source
from test_agent_workspaces import isolated
from test_gallery_review_safety import edit, upload
from test_recipe_replay import png


BASE = "/api/generation-jobs"
HEADERS = {"Idempotency-Key": "synthetic-dispatch"}


@pytest.fixture
def gallery(tmp_path, monkeypatch):
    library = tmp_path / "library"
    config = OpenAICompatibleConfig(library_path=library)
    config.save({"base_url": "https://synthetic.invalid", "api_key": "synthetic", "model": "synthetic"})
    pending, sent = [], []

    def submit(function, *args):
        pending.append((function, args))
        return Future()

    def reject(_, request):
        sent.append(request.method)
        return httpx.Response(402, json={"error": {"message": "Synthetic rejection"}})

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", reject)
    monkeypatch.setattr(queue._executor, "submit", submit)
    for key, empty in [("_active", set()), ("_active_providers", {}), ("_futures", {})]:
        monkeypatch.setattr(queue, key, empty)
    return GenerationJobRepository(library), pending, sent


@pytest.mark.parametrize("count", [1, 3])
def test_wake_does_not_depend_on_a_second_connection_after_commit(gallery, monkeypatch, count):
    repo, pending, sent = gallery
    client = TestClient(create_app(repo.library_path))
    job = edit(upload(png("red")))
    path = BASE if count == 1 else BASE + "/sets"
    body = job if count == 1 else {"count": count, "job": job}
    with monkeypatch.context() as scoped:
        method = "get_job" if count == 1 else "get_generation_set"
        scoped.setattr(GenerationJobRepository, method, Mock(side_effect=sqlite3.OperationalError("post-commit read")))
        result = client.post(path, json=body, headers=HEADERS)
    assert result.status_code == 200, result.text
    assert len(pending) == count
    for function, args in list(pending):
        function(*args)
    assert sent == ["POST"] * count
    assert client.get(BASE + "/submissions/synthetic-dispatch").status_code == 200
    assert client.post(path, json=body, headers=HEADERS).status_code == 200
    assert len(pending) == count
    assert repo.list_jobs().total == count
    assert all(job.status == "failed" for job in repo.list_jobs().jobs)


def test_claim_does_not_strand_running_job_on_postcommit_read(gallery, monkeypatch):
    repo, _, sent = gallery
    job = repo.create_job(GenerationJobCreate(provider="openai_compatible", prompt_text="synthetic"))
    read = GenerationJobRepository.get_job

    def fail_after_claim(self, job_id):
        row = read(self, job_id)
        if row.status == "running" and not sent:
            raise sqlite3.OperationalError("lost claim read")
        return row

    monkeypatch.setattr(GenerationJobRepository, "get_job", fail_after_claim)
    queue._run_job_and_continue(repo.library_path, job.id, job.provider)
    assert read(repo, job.id).status == "failed"
    assert sent == ["POST"]


def test_failed_claim_projection_leaves_job_queued_for_safe_wake(gallery, monkeypatch):
    repo, pending, sent = gallery
    job = repo.create_job(GenerationJobCreate(provider="openai_compatible", prompt_text="synthetic"))
    project = GenerationJobRepository._record_from_row

    def fail_claim(self, row, **kwargs):
        if row["status"] == "running":
            raise sqlite3.OperationalError("lost claim")
        return project(self, row, **kwargs)

    with monkeypatch.context() as scoped:
        scoped.setattr(GenerationJobRepository, "_record_from_row", fail_claim)
        queue._run_job_and_continue(repo.library_path, job.id, job.provider)
    queued = repo.get_job(job.id)
    assert queued.status == "queued" and queued.started_at is None
    assert not sent and len(pending) == 1
    function, args = pending.pop()
    function(*args)
    assert sent == ["POST"] and repo.get_job(job.id).status == "failed"


@pytest.mark.parametrize("protocol", ["openai_compatible", "gemini_native", "seedream_native"])
@pytest.mark.parametrize("cancel_at", ["input", "client", "encoded"])
def test_cancel_before_image_dispatch_prevents_post(gallery, monkeypatch, protocol, cancel_at):
    repo, _, sent = gallery
    module = "backend.services.openai_compatible"
    if protocol != "openai_compatible":
        module = "backend.services.providers.adapters.native_images"
        model = "gemini-nano-banana-2.1" if protocol == "gemini_native" else "doubao-seedream-4-5-251128"
        OpenAICompatibleConfig(library_path=repo.library_path).save(
            {"protocol": protocol, "base_url": "https://synthetic.invalid", "api_key": "synthetic", "model": model},
            profile_id="native")
    body = edit(upload(png("blue")))
    if protocol != "openai_compatible":
        body["parameters"]["compatible_profile_id"] = "native"
    group = repo.create_job_set(GenerationJobCreate(**body), 3)
    job = group.jobs[0]
    prepare = OpenAICompatibleProvider._input_images

    def prepare_inputs(*args):
        inputs = prepare(*args)
        if cancel_at == "input":
            repo.cancel_job(job.id)
        return inputs

    def create_client(*args, **kwargs):
        if cancel_at == "client":
            repo.cancel_generation_set(group.generation_group_id)
        return httpx.Client(trust_env=False)

    build = httpx.Client.build_request

    def encode(*args, **kwargs):
        request = build(*args, **kwargs)
        if cancel_at == "encoded":
            repo.cancel_job(job.id)
        return request

    monkeypatch.setattr(httpx.Client, "build_request", encode)
    monkeypatch.setattr(OpenAICompatibleProvider, "_input_images", prepare_inputs)
    monkeypatch.setattr(module + ".create_api_client", create_client)
    with pytest.raises(GenerationJobConflict):
        queue._run_provider_job(repo.library_path, job.id, job.provider)
    assert repo.get_job(job.id).status == "cancelled"
    assert not sent


def test_explicit_failed_retry_wakes_without_postcommit_lookup(gallery, monkeypatch):
    repo, pending, sent = gallery
    client = TestClient(create_app(repo.library_path))
    job = repo.create_job(GenerationJobCreate(provider="openai_compatible", prompt_text="synthetic"))
    repo.mark_failed(job.id, "synthetic", diagnostics={"http_status": 429})
    read = GenerationJobRepository.get_job

    def fail_child_lookup(self, job_id):
        if job_id != job.id:
            raise sqlite3.OperationalError("retry read")
        return read(self, job_id)

    with monkeypatch.context() as scoped:
        scoped.setattr(GenerationJobRepository, "get_job", fail_child_lookup)
        response = client.post(f"{BASE}/{job.id}/retry")
    assert response.status_code == 200
    assert response.json()["id"] == repo.get_job(job.id).metadata["retried_by_generation_job_id"]
    assert len(pending) == 1
    function, args = pending.pop()
    function(*args)
    assert sent == ["POST"]
    assert client.post(f"{BASE}/{job.id}/retry").status_code == 409
    assert not pending


@pytest.mark.parametrize("count", [1, 3])
def test_receipt_projection_failure_rolls_back_and_keeps_unrelated_files(gallery, monkeypatch, count):
    repo, pending, sent = gallery
    client = TestClient(create_app(repo.library_path))
    job = edit(upload(png("red")))
    path = BASE if count == 1 else BASE + "/sets"
    body = job if count == 1 else {"count": count, "job": job}
    unrelated = []

    def fail(self, row, **kwargs):
        neighbor = repo.library_path / "generation-references" / row["id"] / "neighbor.png"
        neighbor.write_bytes(png("green"))
        unrelated.append(neighbor)
        raise sqlite3.OperationalError("synthetic projection failure")

    with monkeypatch.context() as scoped:
        scoped.setattr(GenerationJobRepository, "_record_from_row", fail)
        with pytest.raises(sqlite3.OperationalError, match="synthetic projection failure"):
            client.post(path, json=body, headers=HEADERS)
    assert client.get(BASE + "/submissions/synthetic-dispatch").status_code == 404
    assert repo.list_jobs().total == 0
    assert list((repo.library_path / "generation-references").rglob("*.png")) == unrelated
    assert unrelated[0].read_bytes() == png("green")
    assert not pending and not sent


@pytest.mark.parametrize("provider,adapter", [
    ("openai_codex_oauth_native", OpenAICodexNativeProvider),
    ("xai_grok_oauth", XaiGrokOAuthProvider),
])
def test_cancel_during_oauth_preparation_prevents_image_post(gallery, monkeypatch, provider, adapter):
    repo, _, sent = gallery
    job = repo.create_job(GenerationJobCreate(provider=provider, prompt_text="synthetic"))

    def tokens(**_):
        repo.cancel_job(job.id)
        return {"access_token": "synthetic"}

    monkeypatch.setattr(queue, "_provider_for", lambda _: adapter(auth_store=Mock(read_tokens=tokens)))
    with pytest.raises(GenerationJobConflict):
        queue.run_generation_job_now(repo.library_path, job.id)
    assert repo.get_job(job.id).status == "cancelled"
    assert not sent


@pytest.mark.parametrize("source", ["native", "hybrid"], indirect=True)
def test_agent_retry_cancelled_after_encoding_does_not_send(source, monkeypatch):
    _, repo, _, _, sent = source
    job = post(source).json()["job"]
    build = httpx.Client.build_request

    def encode(*args, **kwargs):
        request = build(*args, **kwargs)
        repo.jobs.cancel_job(job["id"])
        return request

    def reject(_, request):
        sent.append(request.method)
        return httpx.Response(402)

    monkeypatch.setattr(httpx.Client, "build_request", encode)
    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", reject)
    with pytest.raises(GenerationJobConflict):
        queue._run_provider_job(repo.library, job["id"], job["provider"])
    assert repo.jobs.get_job(job["id"]).status == "cancelled"
    assert not sent


@pytest.mark.parametrize("count", [1, 3])
def test_lost_commit_acknowledgment_preserves_every_registered_input(gallery, monkeypatch, count):
    repo, _, sent = gallery
    body = GenerationJobCreate(**edit(upload(png("red"))))
    with connect(repo.library_path) as conn:
        connection = type(conn)
    commit = connection.commit

    def lost_ack(db):
        commit(db)
        raise sqlite3.OperationalError("lost acknowledgment")

    with monkeypatch.context() as scoped:
        scoped.setattr(connection, "commit", lost_ack)
        with pytest.raises(sqlite3.OperationalError, match="lost acknowledgment"):
            if count == 1:
                repo.create_job(body)
            else:
                repo.create_job_set(body, count)
    stored = repo.list_jobs()
    assert stored.total == count
    for job in stored.jobs:
        frozen = repo.library_path / job.parameters["input_images"][0]["result_path"]
        assert frozen.read_bytes() == png("red")
    assert not sent
