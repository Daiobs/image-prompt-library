"""Provider dispatch and Library acceptance must use the selected image bytes."""
import pytest

from backend.agent_schemas import AgentPromptExecutionCreate
from backend.db import connect
from backend.services import agent_execution as execution
from backend.services import agent_recipe_execution as recipe_execution
from backend.services.agent_image_retry import AgentImageRetryCreate, AgentImageRetryRepository
from backend.services.agent_repository import AgentError, AgentRepository
from backend.services.generation_jobs import GenerationJobConflict, GenerationJobRepository
from backend.services.generation_queue import (
    _run_provider_job, drain_generation_jobs, open_generation_queue, run_generation_job_now,
)
from backend.services.openai_compatible import OpenAICompatibleError
from test_agent_frozen_assets import add_round, completed_output, counts
from test_agent_image_encoding import assert_same_png, decode_url, native_image_job, png_bytes
from test_agent_image_selection import repo, set_mode
import test_agent_recipe_execution as recipe
from test_agent_workspaces import image_bytes


@pytest.mark.parametrize("source", ["job", "library"])
def test_first_freeze_rejects_a_replaced_source_with_a_recorded_digest(repo, source):
    _, job_id = completed_output(repo, "root")
    if source == "library":
        item = repo.jobs.accept_result_as_new_item(job_id).item
        image = next(image for image in item.images if image.role != "reference_image")
        ref, path = {"kind": "library", "imageId": image.id}, repo.library / image.original_path
    else:
        ref, path = {"kind": "job", "jobId": job_id}, repo.library / repo.jobs.get_job(job_id).result_path
    path.write_bytes(image_bytes("red"))
    with pytest.raises(AgentError) as raised:
        repo.resolve_ref(ref)
    assert raised.value.code == "frozen_reference_invalid"
    assert counts(repo) == (0, 0)


@pytest.mark.parametrize("native", [False, True])
@pytest.mark.parametrize("stage", ["dispatch", "accept"])
def test_queued_agent_image_cannot_use_a_replaced_upload(repo, monkeypatch, native, stage):
    if native:
        set_mode(repo, "native")
    original = image_bytes("red")
    stored = repo.store_asset(original, None)
    add_round(repo, "request", refs=[stored["source"]])
    job = execution.create_image_job(repo, "request", 1, "generate", "one", "Synthetic edit",
                                     {"round-1-reference-1": stored["id"]}, native=native)
    if native:
        with connect(repo.library) as conn:
            conn.execute("UPDATE generation_jobs SET provider='agent_native_batch' WHERE id=?", (job.id,))
        job = repo.jobs.get_job(job.id)
    path = repo.library / repo.asset(stored["id"])["path"]
    calls = recipe.mock_provider(monkeypatch, native=native)
    if stage == "dispatch":
        path.write_bytes(image_bytes("blue"))
        with pytest.raises((AgentError, OpenAICompatibleError)):
            _run_provider_job(repo.library, job.id, job.provider)
        assert not calls
        assert repo.jobs.get_job(job.id).metadata["failure"]["kind"] == "reference_missing"
        return
    assert _run_provider_job(repo.library, job.id, job.provider).status == "succeeded"
    path.write_bytes(image_bytes("blue"))
    with pytest.raises(GenerationJobConflict, match="Frozen reference"):
        repo.jobs.accept_result_as_new_item(job.id)
    assert repo.jobs.get_job(job.id).status == "succeeded"
    path.write_bytes(original)
    item = repo.jobs.accept_result_as_new_item(job.id).item
    assert [(repo.library / image.original_path).read_bytes()
            for image in item.images if image.role == "reference_image"] == [original]
    assert len(calls) == 1


def test_native_batch_delayed_claim_cannot_resend_a_rejected_job(repo, monkeypatch):
    job, _, _, _ = native_image_job(repo, batch=True)
    calls = recipe.mock_provider(monkeypatch, native=True, error="quota")
    claim = GenerationJobRepository.mark_running
    interrupted = False

    def direct_run_before_claim(self, jid, **kwargs):
        nonlocal interrupted
        if not interrupted:
            interrupted = True
            with pytest.raises(AgentError):
                run_generation_job_now(repo.library, jid)
            assert len(calls) == 1 and repo.jobs.get_job(jid).status == "failed"
        return claim(self, jid, **kwargs)

    monkeypatch.setattr(GenerationJobRepository, "mark_running", direct_run_before_claim)
    with pytest.raises(GenerationJobConflict):
        _run_provider_job(repo.library, job.id, job.provider)
    assert len(calls) == 1 and repo.jobs.get_job(job.id).status == "failed"


def create_retry(repo, source_job_id, params):
    payload = AgentImageRetryCreate(retryId="reference-retry", conversationId="conversation",
        configRevision=repo.config()["revision"], imageConfig={"model": "gpt-image-agent"},
        params=params, confirmed=True)
    receipt, created = AgentImageRetryRepository(repo.library).create(source_job_id, payload)
    assert created
    return receipt["job"]


@pytest.mark.parametrize("changed", ["input", "mask"])
def test_native_retry_rechecks_bytes_used_after_preflight(repo, monkeypatch, changed):
    job, _, _, _ = native_image_job(repo, batch=False, with_mask=True)
    repo.jobs.mark_failed(job.id, "Synthetic quota", diagnostics={"http_status": 402,
                          "error": {"code": "insufficient_quota"}})
    repo.update("request", state="failed", outcome="known")
    retry = create_retry(repo, job.id, {"size": "1024x1024", "quality": "auto", "output_format": "png"})
    path = (retry.metadata["agentRetry"]["maskReference"]["path"] if changed == "mask"
            else retry.parameters["input_images"][0]["result_path"])
    preflight = AgentImageRetryRepository._references

    def replace_after_check(self, conn, job):
        result = preflight(self, conn, job)
        (repo.library / path).write_bytes(png_bytes("RGBA", color=60))
        return result

    monkeypatch.setattr(AgentImageRetryRepository, "_references", replace_after_check)
    calls = recipe.mock_provider(monkeypatch, native=True)
    with pytest.raises(AgentError) as raised:
        _run_provider_job(repo.library, retry.id, retry.provider)
    assert raised.value.code == "reference_missing"
    assert not calls
    assert repo.jobs.get_job(retry.id).metadata["failure"]["kind"] == "reference_missing"


def rejected_native_recipe_retry(repo, monkeypatch, original, refs):
    with monkeypatch.context() as setup:
        setup.setattr(recipe, "image_bytes", lambda color: original)
        value, _ = recipe.prepare(repo, native=True, refs=refs)
    rejected = recipe.mock_provider(monkeypatch, native=True, error="quota")
    repo.create_prompt_execution("conversation", AgentPromptExecutionCreate.model_validate(value))
    execution.run_request(repo.library, "direct")
    # The original worker can still be draining the queue after publishing
    # its failure. Finish that wave before exposing the retry to any worker.
    drain_generation_jobs(repo.library)
    open_generation_queue(repo.library)
    source = repo.request("direct")
    assert source["state"] == "failed" and len(rejected) == 1
    retry = create_retry(repo, source["round"]["outputTaskIds"][0], value["params"])
    calls = recipe.mock_provider(monkeypatch, native=True)
    return retry, rejected, calls


def test_confirmed_recipe_retry_verifies_original_before_lossless_png_encoding(repo, monkeypatch):
    original = png_bytes(color=80)
    retry, rejected, calls = rejected_native_recipe_retry(repo, monkeypatch, original, refs=1)
    assert _run_provider_job(repo.library, retry.id, retry.provider).status == "succeeded"
    assert len(calls) == 1
    content = calls[0][1]["input"][0]["content"]
    assert content == rejected[0][1]["input"][0]["content"]
    sent = decode_url(next(item["image_url"] for item in content if item["type"] == "input_image"))
    assert len(sent) < len(original)
    assert_same_png(original, sent)


@pytest.mark.parametrize("field,replacement,when", [
    ("role", "composition", "stored"),
    ("order", 0, "stored"),
    ("role", "composition", "binding_only"),
    ("order", 0, "before_receipt"),
])
def test_native_recipe_retry_rejects_changed_bindings_with_identical_pixels(repo, monkeypatch, field, replacement, when):
    retry, _, calls = rejected_native_recipe_retry(repo, monkeypatch, png_bytes(color=80), refs=2)

    def change_stored_binding():
        with connect(repo.library) as conn:
            conn.execute("UPDATE agent_rounds SET data=json_set(data, ?, ?) WHERE request_id='direct'",
                         ("$.directRecipe.references[1]." + field, replacement))

    if when == "binding_only":
        # A later clean read must not authorize labels built from a different snapshot.
        read = AgentRepository.request
        changed = False

        def change_first_read(self, request_id):
            nonlocal changed
            request = read(self, request_id)
            if request_id == "direct" and not changed:
                request["round"]["directRecipe"]["references"][1][field] = replacement
                changed = True
            return request

        monkeypatch.setattr(AgentRepository, "request", change_first_read)
    elif when == "before_receipt":
        record = recipe_execution.record_recipe_dispatch

        def change_before_record(library, job):
            change_stored_binding()
            return record(library, job)

        monkeypatch.setattr(recipe_execution, "record_recipe_dispatch", change_before_record)
    else:
        change_stored_binding()
    with pytest.raises(AgentError) as raised:
        _run_provider_job(repo.library, retry.id, retry.provider)
    assert raised.value.code == "recipe_changed"
    assert not calls
    failed = repo.jobs.get_job(retry.id)
    assert failed.status == "failed" and "recipeDispatch" not in failed.metadata
    assert not failed.metadata["failure"]["outcomeUnknown"]
