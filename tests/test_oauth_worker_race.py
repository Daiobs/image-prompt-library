"""A queued OAuth worker cannot re-dispatch after /run has failed its job."""
from concurrent.futures import Future
import base64

from fastapi.testclient import TestClient
import pytest

from backend.main import create_app
from backend.db import connect
from backend.schemas import GenerationJobCreate
from backend.services import generation_queue as queue
from backend.services.generation_jobs import GenerationJobConflict, GenerationJobRepository
from backend.services.openai_codex_native import OpenAICodexNativeProvider, CodexNativeRateLimitError
from backend.services.xai_grok_oauth import XaiGrokOAuthProvider, GrokOAuthRateLimitError
from test_generation_jobs import png_bytes


@pytest.fixture(autouse=True)
def isolate_config(tmp_path, monkeypatch):
    for suffix in ("AUTH_PATH", "GROK_AUTH_PATH", "CONFIG_PATH", "CAPTURE_CLIENTS_PATH",
                   "OPENAI_COMPATIBLE_CONFIG_PATH", "CAPTURE_ORGANIZER_CONFIG_PATH"):
        monkeypatch.setenv("IMAGE_PROMPT_LIBRARY_" + suffix, str(tmp_path / "config" / (suffix + ".json")))


@pytest.mark.parametrize("provider,provider_class,dispatch,error", [
    ("xai_grok_oauth", XaiGrokOAuthProvider, "_generate_image", GrokOAuthRateLimitError),
    ("openai_codex_oauth_native", OpenAICodexNativeProvider, "_collect_image", CodexNativeRateLimitError),
])
@pytest.mark.parametrize("race", ["before-worker", "before-claim"])
def test_queued_worker_cannot_redeliver_failed_direct_run(
        tmp_path, monkeypatch, provider, provider_class, dispatch, error, race):
    library = tmp_path / "library"
    client = TestClient(create_app(library_path=library))
    calls, pending, direct = [], [], []
    for attr, empty in [("_active", set()), ("_active_providers", {}), ("_futures", {})]:
        monkeypatch.setattr(queue, attr, empty)

    def reject(*args, **kwargs):
        calls.append(dispatch)
        raise error("Synthetic 429", retry_after_seconds=120)

    def submit(function, *args):
        pending.append((function, args))
        return Future()

    monkeypatch.setattr(provider_class, dispatch, reject)
    monkeypatch.setattr(queue._executor, "submit", submit)
    monkeypatch.setattr(queue, "_schedule_pause_wake", lambda *_: None)
    response = client.post("/api/generation-jobs", headers={"Idempotency-Key": "one-action"},
                           json={"provider": provider, "prompt_text": "Synthetic"})
    assert response.status_code == 200, response.text
    assert len(pending) == 1
    job_id = response.json()["id"]
    path = "/api/generation-jobs/" + job_id + "/run"
    original_claim = GenerationJobRepository.mark_running
    interrupted = False

    def interleave(self, job, *args, **kwargs):
        nonlocal interrupted
        if not interrupted:
            interrupted = True
            direct.append(client.post(path))
        return original_claim(self, job, *args, **kwargs)

    if race == "before-worker":
        direct.append(client.post(path))
    else:
        # The worker already read 'queued'. A pre-check outside the database
        # claim would miss this concurrent terminal transition.
        monkeypatch.setattr(GenerationJobRepository, "mark_running", interleave)
    function, args = pending.pop()
    function(*args)

    assert len(direct) == 1 and direct[0].status_code == 409
    repo = GenerationJobRepository(library)
    assert repo.get_job(job_id).status == "failed"
    assert repo.get_provider_queue_state(provider).paused
    assert calls == [dispatch]
    assert not pending
    # Retrying a dispatched request requires a new job identity.
    assert client.post(path).status_code == 409
    assert calls == [dispatch]
    retry = client.post("/api/generation-jobs/" + job_id + "/retry")
    assert retry.status_code == 200 and retry.json()["id"] != job_id
    assert retry.json()["status"] == "queued"
    assert not pending


@pytest.mark.parametrize("lost_claim", [False, True])
def test_only_explicit_run_can_recover_a_never_dispatched_codex_preflight(tmp_path, monkeypatch, lost_claim):
    library = tmp_path / "library"
    repo = GenerationJobRepository(library)
    job = repo.create_job(GenerationJobCreate(provider="openai_codex_oauth_native", prompt_text="Synthetic"))
    repo.mark_preflight_failed(job.id, "Synthetic unavailable storage")
    calls = []

    def reject(*args, **kwargs):
        calls.append("dispatch")
        raise CodexNativeRateLimitError("Synthetic 429", retry_after_seconds=120)

    monkeypatch.setattr(OpenAICodexNativeProvider, "_collect_image", reject)
    with pytest.raises(GenerationJobConflict):
        queue._run_provider_job(library, job.id, job.provider)
    assert not calls
    if lost_claim:
        # A second direct call races the first after both read the preflight flag.
        original = GenerationJobRepository.mark_running
        called = False

        def interleave(self, jid, **kwargs):
            nonlocal called
            if not called:
                called = True
                with pytest.raises(CodexNativeRateLimitError):
                    queue.run_generation_job_now(library, jid)
            return original(self, jid, **kwargs)

        monkeypatch.setattr(GenerationJobRepository, "mark_running", interleave)
    with pytest.raises(GenerationJobConflict if lost_claim else CodexNativeRateLimitError):
        queue.run_generation_job_now(library, job.id)
    assert calls == ["dispatch"]
    assert "_generation_preflight_failed" not in repo.get_job(job.id).metadata


@pytest.mark.parametrize("race", ["retry-first", "legacy-marker", "run-first"])
def test_preflight_retry_and_run_share_one_claim(tmp_path, monkeypatch, race):
    library = tmp_path / "library"
    repo = GenerationJobRepository(library)
    job = repo.create_job(GenerationJobCreate(provider="openai_codex_oauth_native", prompt_text="Synthetic"))
    repo.mark_preflight_failed(job.id, "Synthetic unavailable storage")
    calls = []

    def collect(*args, **kwargs):
        calls.append("dispatch")
        if race == "run-first":
            raise CodexNativeRateLimitError("Synthetic 429", retry_after_seconds=60)
        return base64.b64encode(png_bytes("blue")).decode(), {}

    monkeypatch.setattr(OpenAICodexNativeProvider, "_collect_image", collect)
    if race == "run-first":
        # /retry has read the preflight marker but /run consumes it and
        # receives a real rejection before the new job can be committed.
        prepare = repo._prepare_reference_input_clones

        def interleave(*args, **kwargs):
            with pytest.raises(CodexNativeRateLimitError):
                queue.run_generation_job_now(library, job.id)
            return prepare(*args, **kwargs)

        monkeypatch.setattr(repo, "_prepare_reference_input_clones", interleave)
        with pytest.raises(GenerationJobConflict):
            repo.retry_failed_job(job.id)
        assert repo.list_jobs().total == 1
    else:
        retry = repo.retry_failed_job(job.id)
        parent = repo.get_job(job.id)
        assert "_generation_preflight_failed" not in parent.metadata
        assert parent.metadata["error_diagnostics"] == {"category": "local_validation"}
        assert parent.metadata["failure"]["outcomeUnknown"] is False
        assert "error_diagnostics" not in retry.metadata
        assert queue._run_provider_job(library, retry.id, retry.provider).status == "succeeded"
        if race == "legacy-marker":
            # Earlier versions did not remove the flag on the original.
            with connect(library) as conn:
                conn.execute("""UPDATE generation_jobs SET metadata=json_set(metadata,
                             '$._generation_preflight_failed',json('true')) WHERE id=?""", (job.id,))
        with pytest.raises(GenerationJobConflict):
            queue.run_generation_job_now(library, job.id)
        assert repo.get_job(job.id).status == "failed"
        assert repo.list_jobs().total == 2
    assert calls == ["dispatch"]
