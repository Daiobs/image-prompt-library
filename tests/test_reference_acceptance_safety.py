"""Synthetic generation-reference integrity regressions. No live providers."""
import base64
import hashlib
import json
from datetime import datetime, timezone
from io import BytesIO
from pathlib import Path

import httpx
import pytest
from PIL import Image

from backend.db import connect
from backend.repositories import StoredImageInput
from backend.schemas import GenerationJobCreate, ItemCreate, ItemImagesUpdate, PromptIn
from backend.services import generation_queue, image_store
from backend.services.generation_jobs import GenerationJobConflict, GenerationJobRepository
from backend.services.generation_submissions import Submission, lookup
from backend.services.library_cleanup import LibraryCleanupService
from backend.services.openai_codex_native import CodexNativeAuthError, OpenAICodexNativeProvider
from backend.services.openai_compatible import OpenAICompatibleConfig, OpenAICompatibleError, OpenAICompatibleProvider
from backend.services.xai_grok_oauth import GrokOAuthError, XaiGrokOAuthProvider


def _png(color):
    buffer = BytesIO()
    Image.new("RGB", (12, 18), color).save(buffer, "PNG")
    return buffer.getvalue()


@pytest.fixture
def frozen_case(tmp_path, monkeypatch):
    library = tmp_path / "library"
    path = tmp_path / "private" / "profiles.json"
    monkeypatch.setenv("IMAGE_PROMPT_LIBRARY_OPENAI_COMPATIBLE_CONFIG_PATH", str(path))
    config = OpenAICompatibleConfig(path, library)
    config.save({"base_url": "https://provider.invalid/v1", "api_key": "fixture-only-key",
                 "model": "synthetic-image", "network_mode": "environment"}, profile_id="fixture")
    repo = GenerationJobRepository(library)
    seed = repo.create_job(GenerationJobCreate(prompt_text="Seed"))
    parent = repo.stage_result(seed.id, _png("red"), "seed.png")
    return library, config, repo, parent


def _create(repo, spec, provider="openai_compatible"):
    parameters = {"input_images": [spec]}
    if provider == "openai_compatible":
        parameters["compatible_profile_id"] = "fixture"
    return repo.create_job(GenerationJobCreate(provider=provider, mode="image_edit",
                                                prompt_text="Edit", parameters=parameters))


@pytest.mark.parametrize(("provider", "adapter", "method", "field"), [
    ("openai_codex_oauth_native", OpenAICodexNativeProvider, "_collect_image", "image_url"),
    ("xai_grok_oauth", XaiGrokOAuthProvider, "_generate_image", "url"),
])
@pytest.mark.parametrize("legacy", [False, True])
def test_oauth_library_id_only_edit_sends_frozen_pixels(frozen_case, monkeypatch, provider, adapter, method, field, legacy):
    library, _, jobs, parent = frozen_case
    image = jobs.accept_result_as_new_item(parent.id).item.images[0]
    job = jobs.create_job(GenerationJobCreate(provider=provider, mode="image_edit", prompt_text="Synthetic",
                                             reference_image_ids=[image.id]))
    if legacy:
        with connect(library) as conn:
            conn.execute("UPDATE generation_jobs SET parameters=json_remove(parameters,'$.input_images') WHERE id=?",
                         (job.id,))
        jobs.mark_failed(job.id, "Synthetic", diagnostics={"category": "rate_limit"})
        job = jobs.retry_failed_job(job.id)
    (library / image.original_path).write_bytes(_png("orange"))
    requests = []

    def respond(self, *args, **kwargs):
        requests.append([base64.b64decode(entry[field].partition(",")[2]) for entry in kwargs["input_images"]])
        if field == "url":
            return _png("blue")
        return base64.b64encode(_png("blue")).decode(), {}

    monkeypatch.setattr(adapter, method, respond)
    assert generation_queue._run_provider_job(library, job.id, provider).status == "succeeded"
    assert requests == [[_png("red")]]


@pytest.mark.parametrize(("provider", "adapter", "method", "error"), [
    ("openai_codex_oauth_native", OpenAICodexNativeProvider, "_collect_image", CodexNativeAuthError),
    ("xai_grok_oauth", XaiGrokOAuthProvider, "_generate_image", GrokOAuthError),
])
@pytest.mark.parametrize("inputs", [[], [{"source": "uploaded"}]])
def test_oauth_edit_missing_pixels_never_becomes_paid_text_request(
        frozen_case, monkeypatch, provider, adapter, method, error, inputs):
    library, _, jobs, _ = frozen_case
    job = jobs.create_job(GenerationJobCreate(provider=provider, mode="image_edit", prompt_text="Synthetic",
                                             parameters={"input_images": inputs}))
    monkeypatch.setattr(adapter, method, lambda *a, **kw: pytest.fail("unexpected paid dispatch"))
    with pytest.raises(error, match="reference image"):
        generation_queue._run_provider_job(library, job.id, provider)
    assert jobs.get_job(job.id).status == "failed"


def test_discard_retry_keeps_legacy_copy_receipt_for_dispatch(frozen_case):
    library, config, repo, parent = frozen_case
    original = _create(repo, {"source": "generated_result", "result_path": parent.result_path})
    repo.stage_result(original.id, _png("green"), "result.png")
    # Pre-upgrade jobs recorded the full copy digest only in reference_image_copies.
    with connect(library) as conn:
        conn.execute("""UPDATE generation_jobs SET parameters=json_remove(parameters,
                     '$.input_images[0].frozen_sha256') WHERE id=?""", (original.id,))
    original = repo.get_job(original.id)
    assert original.metadata["reference_image_copies"][0]["sha256"] == hashlib.sha256(_png("red")).hexdigest()
    retry = repo.discard_and_retry_job(original.id).retry_job
    # Replace after queueing to cover the last gate before a paid request.
    (library / retry.parameters["input_images"][0]["result_path"]).write_bytes(_png("blue"))
    calls = []

    def respond(request):
        calls.append((_png("red") in request.content, _png("blue") in request.content))
        return httpx.Response(200, json={"data": [{"b64_json": base64.b64encode(_png("green")).decode()}]})

    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        try:
            OpenAICompatibleProvider(config, client).run_job(library, retry.id)
        except OpenAICompatibleError:
            pass
    assert calls == [], "Expected no outbound edit. Observed (red, blue) payloads: " + repr(calls)
    assert repo.get_job(retry.id).metadata["failure"]["kind"] == "reference_missing"


def test_reused_copy_case_alias_cannot_attest_replaced_bytes(frozen_case):
    library, _, repo, parent = frozen_case
    original = _create(repo, {"source": "generated_result", "result_path": parent.result_path})
    spec = original.parameters["input_images"][0]
    relative = Path(spec["result_path"])
    path = library / relative
    path.write_bytes(_png("blue"))
    alias = relative.with_name(relative.name.upper())
    # On a case-sensitive filesystem the alias does not exist and must also be rejected.
    if (library / alias).exists():
        assert path.samefile(library / alias)
    total = repo.list_jobs().total
    with pytest.raises(GenerationJobConflict):
        _create(repo, {**spec, "result_path": alias.as_posix(),
                       "frozen_sha256": hashlib.sha256(_png("blue")).hexdigest()})
    assert repo.list_jobs().total == total


@pytest.mark.parametrize(("provider", "adapter", "field"), [
    ("openai_codex_oauth_native", OpenAICodexNativeProvider, "image_url"),
    ("xai_grok_oauth", XaiGrokOAuthProvider, "url"),
])
def test_oauth_acceptance_uses_same_reference_bytes_as_request(frozen_case, provider, adapter, field):
    library, _, repo, parent = frozen_case
    inline = "data:image/png;base64," + base64.b64encode(_png("blue")).decode()
    spec = {"source": "uploaded", "data_url": inline, "result_path": parent.result_path}
    # Ambiguous new inputs cannot be silently assigned to either source.
    with pytest.raises(GenerationJobConflict):
        _create(repo, spec, provider)
    assert repo.list_jobs().total == 1
    # A pre-upgrade row may carry both. Both OAuth adapters used inline bytes.
    job = _create(repo, {"source": "uploaded", "data_url": inline}, provider)
    with connect(library) as conn:
        conn.execute("UPDATE generation_jobs SET parameters=? WHERE id=?",
                     (json.dumps({"input_images": [spec]}), job.id))
    job = repo.get_job(job.id)
    data_url = adapter()._input_image_data_urls(job, library)[0][field]
    dispatched = base64.b64decode(data_url.partition(",")[2])
    assert dispatched == _png("blue")
    repo.stage_result(job.id, _png("green"), "output.png")
    result = repo.accept_result_as_new_item(job.id)
    refs = [(library / image.original_path).read_bytes() for image in result.item.images
            if image.role == "reference_image"]
    assert refs == [dispatched]


def _stage(repo, color="red"):
    job = repo.create_job(GenerationJobCreate(prompt_text="Synthetic"))
    return repo.stage_result(job.id, _png(color), "output.png")


@pytest.mark.parametrize("count", [1, 3])
def test_id_only_compatible_input_never_dispatches_replacement(frozen_case, count):
    library, config, repo, parent = frozen_case
    image = repo.accept_result_as_new_item(parent.id).item.images[0]
    payload = GenerationJobCreate(provider="openai_compatible", mode="image_edit",
                                  prompt_text="Synthetic", reference_image_ids=[image.id],
                                  parameters={"compatible_profile_id": "fixture"})
    job = repo.create_job(payload) if count == 1 else repo.create_job_set(payload, count).jobs[0]
    (library / image.original_path).write_bytes(_png("blue"))
    calls = []

    def respond(request):
        calls.append((_png("red") in request.content, _png("blue") in request.content))
        return httpx.Response(200, json={"data": [{"b64_json": base64.b64encode(_png("green")).decode()}]})

    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        OpenAICompatibleProvider(config, client).run_job(library, job.id)
    saved = repo.accept_result_as_new_item(job.id)
    refs = [(library / entry.original_path).read_bytes() for entry in saved.item.images
            if entry.role == "reference_image"]
    assert calls == [(True, False)], "Expected only the frozen red input, observed (red, blue) " + repr(calls)
    assert refs == [_png("red")]


def _legacy_partial_save(repo, job):
    target = repo.items.create_item(ItemCreate(
        title="Interrupted", prompts=[PromptIn(language="en", text=job.prompt_text,
            is_original=True, provenance={"kind": "generation_standalone", "source_generation_job_id": job.id})]))
    media = repo._store_prepared_image(repo._prepare_result_image(job))
    image = repo.items.add_image(target.id, StoredImageInput(**vars(media)))
    metadata = {
        "_generation_accept_claim": {"mode": "new_item", "token": "accept_0123456789abcdef"},
        "_generation_accept_claim_at": "2020-01-01T00:00:00Z",
        "_generation_accept_artifacts": {
            "mode": "new_item", "item_id": target.id, "result_image_id": image.id,
            "references_complete": True, "image_ids": [image.id],
        },
    }
    with connect(repo.library_path) as db:
        db.execute("UPDATE generation_jobs SET metadata=? WHERE id=?", (json.dumps(metadata), job.id))
    return target, image


def test_interrupted_artifacts_still_block_discard_after_resume_error(tmp_path, monkeypatch):
    repo = GenerationJobRepository(tmp_path / "library")
    job = _stage(repo)
    target, image = _legacy_partial_save(repo, job)

    def unavailable(*args, **kwargs):
        raise OSError("Synthetic storage error")

    with monkeypatch.context() as patch:
        patch.setattr(repo, "_store_prepared_image", unavailable)
        with pytest.raises(OSError):
            repo.accept_result_as_new_item(job.id)
    with pytest.raises(GenerationJobConflict):
        repo.discard_job(job.id)
    with pytest.raises(GenerationJobConflict):
        repo.discard_and_retry_job(job.id)
    resumed = repo.accept_result_as_new_item(job.id)
    assert (resumed.item.id, resumed.job.accepted_image_id) == (target.id, image.id)


def test_explicit_legacy_resume_after_cleanup_rebuilds_missing_image(tmp_path):
    repo = GenerationJobRepository(tmp_path / "library")
    job = _stage(repo)
    target, image = _legacy_partial_save(repo, job)
    (repo.library_path / image.original_path).unlink()
    cleanup = LibraryCleanupService(repo.library_path)
    result = cleanup.apply(cleanup.preview(), remove_broken_image_records=True, remove_unreferenced_files=False)
    assert result.removed_broken_image_records == 1
    resumed = repo.accept_result_as_new_item(job.id)
    assert resumed.item.id == target.id and len(resumed.item.images) == 1
    assert resumed.job.accepted_image_id != image.id
    assert (repo.library_path / resumed.item.images[0].original_path).read_bytes() == _png("red")


def test_identical_result_across_months_preserves_initial_recipe(tmp_path, monkeypatch):
    class Month(datetime):
        @classmethod
        def now(cls, tz=None):
            return cls(2020, 2, 1, tzinfo=timezone.utc)

    repo = GenerationJobRepository(tmp_path / "library")
    first, other = _stage(repo), _stage(repo)
    with monkeypatch.context() as patch:
        patch.setattr(image_store, "datetime", Month)
        saved = repo.accept_result_as_new_item(first.id)
    appended = repo.accept_result(other.id, saved.item.id)
    assert appended.job.accepted_image_id == saved.job.accepted_image_id
    assert len(appended.item.images) == 1
    assert repo.job_for_image(appended.job.accepted_image_id).id == first.id


def test_first_save_response_cannot_return_later_accepted_image(tmp_path, monkeypatch):
    library = tmp_path / "library"
    first, other = GenerationJobRepository(library), GenerationJobRepository(library)

    a = first.accept_result_as_new_item(_stage(first, "red").id).item.id
    b = first.accept_result_as_new_item(_stage(first, "green").id).item.id
    job = _stage(first, "blue")
    original_key = Submission.for_action("original", "accept", [job.id, "into", a])
    new_key = Submission.for_action("new", "accept", [job.id, "into", b])
    read = first.get_job
    completed = []

    def reaccept():
        saved = lookup(other, "original")
        target = saved.item
        original_image = saved.job.accepted_image_id
        rows = [{"id": entry.id, "role": entry.role} for entry in target.images]
        other.items.update_images(target.id, ItemImagesUpdate(
            images=[r for r in rows if r["id"] != original_image], expected_images=rows,
            removed_ids=[original_image]))
        replacement = other.accept_result(job.id, b, submission=new_key)
        completed.append((original_image, replacement.job.accepted_image_id))

    def interleave(job_id):
        if job_id == job.id and not completed and read(job_id).status == "accepted":
            # At this boundary the initial acceptance has committed, but the
            # request has not built its response from the newly committed rows.
            reaccept()
        return read(job_id)

    monkeypatch.setattr(first, "get_job", interleave)
    try:
        response = first.accept_result(job.id, a, submission=original_key)
    except GenerationJobConflict:
        assert completed
        response = None
    if not completed:
        # An implementation building the response before commit has no such window.
        reaccept()
    with pytest.raises(GenerationJobConflict):
        lookup(other, "original")
    assert lookup(other, "new").item.id == b
    if response is not None:
        assert response.item.id == a
        assert response.job.accepted_image_id == completed[0][0]
        assert any(entry.id == response.job.accepted_image_id for entry in response.item.images)


def test_discard_retry_checks_frozen_input_before_discard(frozen_case):
    library, _, repo, parent = frozen_case
    original = _create(repo, {"source": "generated_result", "result_path": parent.result_path})
    ready = repo.stage_result(original.id, _png("green"), "result.png")
    (library / original.parameters["input_images"][0]["result_path"]).write_bytes(_png("blue"))
    with pytest.raises(GenerationJobConflict):
        repo.discard_and_retry_job(original.id)
    assert repo.get_job(original.id).status == "succeeded"
    assert (library / ready.result_path).read_bytes() == _png("green")
    assert repo.list_jobs().total == 2


def test_legacy_id_only_input_with_changed_original_fails_closed(frozen_case):
    library, config, repo, parent = frozen_case
    image = repo.accept_result_as_new_item(parent.id).item.images[0]
    job = _create(repo, {"source": "library", "image_id": image.id})
    with connect(library) as conn:
        conn.execute("""UPDATE generation_jobs SET parameters=json_remove(parameters,
                     '$.input_images') WHERE id=?""", (job.id,))
    (library / image.original_path).write_bytes(_png("blue"))
    calls = []

    def respond(request):
        calls.append(request.method)
        return httpx.Response(200, json={"data": [{"b64_json": base64.b64encode(_png("green")).decode()}]})

    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        with pytest.raises((OpenAICompatibleError, GenerationJobConflict)):
            OpenAICompatibleProvider(config, client).run_job(library, job.id)
    assert calls == []
    assert repo.get_job(job.id).metadata["failure"]["kind"] == "reference_missing"
