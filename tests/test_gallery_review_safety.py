"""Cross-entry regressions for receipts, local references and Gallery retries."""
import base64
import hashlib
import sqlite3
from concurrent.futures import Future
from unittest.mock import Mock

import httpx
import pytest
from fastapi.testclient import TestClient

from backend.agent_schemas import AgentRoundCreate
from backend.db import connect
from backend.main import create_app
from backend.schemas import GenerationJobCreate
from backend.services import generation_queue as queue
from backend.services.agent_execution import create_image_job
from backend.services.agent_repository import AgentRepository
from backend.services.generation_jobs import GenerationJobRepository
from backend.services.openai_compatible import OpenAICompatibleError, OpenAICompatibleProvider
from test_agent_workspaces import configure, isolated, payload
from test_recipe_replay import png, replay, saved_recipe


JOBS = "/api/generation-jobs"


def upload(data, **fields):
    return {"source": "uploaded", "data_url": "data:image/png;base64," + base64.b64encode(data).decode(), **fields}


def edit(*references):
    return {"prompt_text": "  synthetic\n still life ", "provider": "openai_compatible",
            "mode": "image_edit", "parameters": {"input_images": list(references)}}


def test_gallery_cannot_bypass_a_hybrid_retry_or_remove_the_original(isolated, monkeypatch):
    scheduled = Mock()
    for module in ("generation_jobs", "agent_image_retry"):
        monkeypatch.setattr(f"backend.routers.{module}.enqueue_generation_jobs", scheduled)
    requests = []
    pixels = png("red")

    def handle(request):
        requests.append((request.method, request.url.path))
        if len(requests) == 1:
            return httpx.Response(200, json={"data": [{"b64_json": base64.b64encode(pixels).decode()}]})
        return httpx.Response(504)

    def factory(*args, **kwargs):
        return httpx.Client(transport=httpx.MockTransport(handle))

    for module in ("agent_execution", "agent_image_retry", "openai_compatible"):
        monkeypatch.setattr(f"backend.services.{module}.create_api_client", factory)
    client = TestClient(create_app(isolated))
    config = configure(client, isolated, "https://example.invalid/v1")
    agent = AgentRepository(isolated)
    snapshot = client.post("/api/agent/conversations", json={"id": "conv"}).json()
    agent.create_round("conv", AgentRoundCreate(**payload(snapshot, config, prompt="synthetic")))
    job = create_image_job(agent, "req_1", 1, "call", "single", "synthetic", {})
    original = queue._run_provider_job(isolated, job.id, job.provider)
    agent.update("req_1", state="completed", outcome="known")
    retry = {"retryId": "next", "conversationId": "conv", "configRevision": config["revision"],
             "params": {"size": "1024x1024", "quality": "auto", "output_format": "png"},
             "imageConfig": {"profileId": "mock", "model": "gpt-image-2"}, "confirmed": True}
    url = f"{JOBS}/{job.id}"
    attempt = client.post(url + "/retry-current", json=retry)
    assert attempt.status_code == 202, attempt.text
    child = attempt.json()["job"]["id"]
    assert scheduled.call_count == 1
    assert client.post(url + "/discard-and-retry").status_code == 409
    with pytest.raises(OpenAICompatibleError):
        queue._run_provider_job(isolated, child, job.provider)
    assert agent.jobs.get_job(child).metadata["failure"]["outcomeUnknown"]
    assert client.post(url + "/retry-current", json={**retry, "retryId": "another"}).status_code == 409
    assert client.post(url + "/discard-and-retry").status_code == 409
    assert client.post(f"{JOBS}/{child}/retry").status_code == 409
    assert (isolated / original.result_path).read_bytes() == pixels
    assert agent.jobs.list_jobs().total == 2
    assert scheduled.call_count == 1
    assert requests == [("POST", "/v1/images/generations")] * 2


def test_discard_rechecks_agent_link_under_write_lock(replay, monkeypatch):
    library, client, repo, _ = replay
    job = repo.create_job(GenerationJobCreate(prompt_text="preview", provider="openai_compatible"))
    original = repo.stage_result(job.id, png("red"), "original.png")
    prepare = GenerationJobRepository._prepare_retry_inputs

    def raced(self, *args, **kwargs):
        result = prepare(self, *args, **kwargs)
        with connect(library) as conn:
            conn.execute("UPDATE generation_jobs SET metadata=json_set(metadata, '$.latestRetryJobId', 'pending') WHERE id=?", (job.id,))
        return result

    monkeypatch.setattr(GenerationJobRepository, "_prepare_retry_inputs", raced)
    assert client.post(f"{JOBS}/{job.id}/discard-and-retry").status_code == 409
    assert (library / original.result_path).read_bytes() == png("red")
    assert repo.list_jobs().total == 1


@pytest.mark.parametrize("batch", [False, True])
@pytest.mark.parametrize("inline", [False, True])
def test_restored_recipe_uses_parent_slot_and_verified_bytes(replay, batch, inline):
    library, client, repo, _ = replay
    recipe, originals, _ = saved_recipe(replay, 2, inline)
    path = library / recipe["parameters"]["input_images"][1]["result_path"]
    before = repo.list_jobs().total

    def submit(data, index=1):
        reference = upload(data, recipe_job_id=recipe["id"], recipe_input_index=index,
                           frozen_sha256=hashlib.sha256(data).hexdigest())
        job = edit(reference)
        return client.post(JOBS + "/sets", json={"count": 3, "job": job}) if batch else client.post(JOBS, json=job)

    assert submit(originals[1], 0).status_code == 409
    assert submit(originals[1], 99).status_code == 409
    replaced = png("yellow")
    assert submit(replaced).status_code == 409
    path.write_bytes(replaced)
    assert submit(replaced).status_code == 409
    assert submit(originals[1]).status_code == 409
    assert repo.list_jobs().total == before
    path.write_bytes(originals[1])
    response = submit(originals[1])
    assert response.status_code == 200, response.text
    jobs = response.json()["jobs"] if batch else [response.json()]
    assert len(jobs) == (3 if batch else 1)
    for item in jobs:
        spec = repo.get_job(item["id"]).parameters["input_images"][0]
        assert (library / spec["result_path"]).read_bytes() == originals[1]
        assert "recipe_job_id" not in spec and "recipe_input_index" not in spec


def test_nested_legacy_slot_still_verifies_copy_owner(replay):
    library, client, repo, _ = replay
    owner, originals, _ = saved_recipe(replay, 1)
    path = owner["parameters"]["input_images"][0]["result_path"]
    legacy = repo.create_job(GenerationJobCreate(prompt_text="legacy"))
    with connect(library) as conn:
        conn.execute("UPDATE generation_jobs SET parameters=json_object('input_images', "
                     "json_array(json_object('result_path', ?))) WHERE id=?", (path, legacy.id))
    original = upload(originals[0], recipe_job_id=legacy.id, recipe_input_index=0)
    assert client.post(JOBS, json=edit(original)).status_code == 200
    changed = png("orange")
    (library / path).write_bytes(changed)
    swapped = upload(changed, recipe_job_id=legacy.id, recipe_input_index=0)
    assert client.post(JOBS, json=edit(swapped)).status_code == 409


def test_failed_attempt_cannot_clean_unrelated_files_in_new_directory(replay, monkeypatch):
    library, client, repo, _ = replay
    persist = GenerationJobRepository._persist_inline_reference
    unrelated = []

    def interleave(self, *args, **kwargs):
        frozen = library / persist(self, *args, **kwargs)
        neighbor = frozen.with_name("from-another-operation.png")
        neighbor.write_bytes(png("orange"))
        unrelated.append(neighbor)
        return frozen.relative_to(library).as_posix()

    monkeypatch.setattr(GenerationJobRepository, "_persist_inline_reference", interleave)
    broken = edit(upload(png("blue")), {"result_path": "generation-results/missing/missing.png"})
    assert client.post(JOBS, json=broken).status_code == 409
    assert repo.list_jobs().total == 0
    assert [p for p in (library / "generation-references").rglob("*") if p.is_file()] == unrelated
    assert unrelated[0].read_bytes() == png("orange")


def test_committed_receipt_retries_local_queue_wakeup_only(replay, monkeypatch):
    library, client, repo, _ = replay
    monkeypatch.setattr("backend.routers.generation_jobs.enqueue_generation_jobs", queue.enqueue_generation_jobs)
    submit = Mock(return_value=Future())
    monkeypatch.setattr(queue._executor, "submit", submit)
    wake = Mock()
    monkeypatch.setattr(queue, "_schedule_pause_wake", wake)
    monkeypatch.setattr(queue, "_active", set())
    monkeypatch.setattr(queue, "_active_providers", {})
    monkeypatch.setattr(queue, "_futures", {})
    headers = {"Idempotency-Key": "local-resume"}
    data = {"provider": "openai_compatible", "prompt_text": "synthetic"}
    with monkeypatch.context() as scoped:
        scoped.setattr(GenerationJobRepository, "mark_provider_wave_started", Mock(side_effect=sqlite3.OperationalError("busy")))
        response = client.post(JOBS, json=data, headers=headers)
    assert response.status_code == 200
    job_id = response.json()["id"]
    assert client.get(JOBS + "/submissions/local-resume").json()["id"] == job_id
    assert client.post(JOBS, json=data, headers=headers).json()["id"] == job_id
    wake.assert_called_once_with(library, "openai_compatible", queue.QUEUE_RESUME_RETRY_SECONDS)
    submit.assert_not_called()
    for _ in range(2):
        queue._continue_generation_queue(library, "openai_compatible")
    submit.assert_called_once_with(queue._run_job_and_continue, library, job_id, "openai_compatible")
    assert repo.list_jobs().total == 1


def test_rejected_single_does_not_leak_files_or_erase_committed_references(replay, monkeypatch):
    library, client, repo, _ = replay
    body = edit(upload(png("red")))
    with monkeypatch.context() as scoped:
        second_read = Mock(side_effect=sqlite3.OperationalError("read after commit"))
        scoped.setattr(repo, "get_job", second_read)
        repo.create_job(GenerationJobCreate(**body))
        second_read.assert_not_called()
    stored = repo.list_jobs().jobs[0]
    original = library / repo.get_job(stored.id).parameters["input_images"][0]["result_path"]
    broken = edit(upload(png("blue")), {"result_path": "generation-results/missing/missing.png"})
    for _ in range(2):
        response = client.post(JOBS, json=broken, headers={"Idempotency-Key": "bad-reference"})
        assert response.status_code == 409
        assert client.get(JOBS + "/submissions/bad-reference").status_code == 404
        assert repo.list_jobs().total == 1
        assert [p for p in (library / "generation-references").rglob("*") if p.is_file()] == [original]
        assert original.read_bytes() == png("red")


def test_manual_input_shapes_and_picker_literal_prefixes(replay):
    _, client, repo, _ = replay
    invalid = {"prompt_text": "invalid", "parameters": {"input_images": 1}}
    assert client.post(JOBS, json=invalid).status_code == 409
    assert client.post(JOBS + "/sets", json={"count": 1, "job": invalid}).status_code == 409
    assert repo.list_jobs().total == 0
    for term, color in [("fox OR dog AND NOT", "red"), ("fox dog", "blue")]:
        job = repo.create_job(GenerationJobCreate(prompt_text=term))
        repo.stage_result(job.id, png(color), "image.png")
        repo.accept_result_as_new_item(job.id)
    for term, matches in [("fox do", 2), ("fox OR dog", 1), ("AND", 1), ("NOT", 1)]:
        page = client.get("/api/reference-images", params={"source": "library", "q": term})
        assert page.status_code == 200
        assert page.json()["total"] == matches


@pytest.mark.parametrize("damage", ["missing", "corrupt"])
def test_input_preflight_can_retry_after_exact_restore_without_earlier_post(replay, damage):
    library, _, repo, config = replay
    image = png("green")
    job = repo.create_job(GenerationJobCreate(**edit(upload(image))))
    path = library / job.parameters["input_images"][0]["result_path"]
    if damage == "missing":
        path.unlink()
    else:
        path.write_bytes(b"invalid image")
    mock = Mock(return_value=httpx.Response(200, json={"data": [{"b64_json": base64.b64encode(png("blue")).decode()}]}))
    with httpx.Client(transport=httpx.MockTransport(mock)) as client:
        provider = OpenAICompatibleProvider(config, client)
        with pytest.raises(OpenAICompatibleError):
            provider.run_job(library, job.id)
        mock.assert_not_called()
        assert repo.get_job(job.id).metadata["failure"]["kind"] == "reference_missing"
        path.write_bytes(image)
        retry = repo.retry_failed_job(job.id)
        assert provider.run_job(library, retry.id).status == "succeeded"
    assert mock.call_count == 1
