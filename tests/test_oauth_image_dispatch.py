"""An OAuth image POST may be billed even when its response is lost."""
import base64
from io import BytesIO

import httpx
import pytest
from PIL import Image

from backend.schemas import GenerationJobCreate
from backend.services import openai_codex_native as codex, xai_grok_oauth as grok
from backend.services.generation_jobs import GenerationJobConflict, GenerationJobRepository


@pytest.fixture(params=[codex.PROVIDER_ID, grok.PROVIDER_ID])
def oauth_job(request, tmp_path, monkeypatch):
    for suffix in ("AUTH_PATH", "GROK_AUTH_PATH", "CONFIG_PATH", "CAPTURE_CLIENTS_PATH",
                   "OPENAI_COMPATIBLE_CONFIG_PATH", "CAPTURE_ORGANIZER_CONFIG_PATH"):
        monkeypatch.setenv("IMAGE_PROMPT_LIBRARY_" + suffix, str(tmp_path / "config" / (suffix + ".json")))
    repo = GenerationJobRepository(tmp_path / "library")
    job = repo.create_job(GenerationJobCreate(provider=request.param, prompt_text="Synthetic image"))
    provider, error = ((codex.OpenAICodexNativeProvider, codex.CodexNativeAuthError)
                       if request.param == codex.PROVIDER_ID else (grok.XaiGrokOAuthProvider, grok.GrokOAuthError))

    class Auth:
        def read_tokens(self, **kwargs):
            return {"access_token": "fixture"}

    calls = []

    def post(client, url, **kwargs):
        calls.append(url)
        assert url.endswith("/images/generations")
        if isinstance(worker.reply, Exception):
            raise worker.reply
        return worker.reply

    worker = provider(auth_store=Auth())
    monkeypatch.setattr(httpx.Client, "post", post)
    return repo, job.id, worker, error, calls


@pytest.mark.parametrize("reply,category", [
    (httpx.ReadTimeout("Lost response"), "read_timeout"),
    (httpx.RemoteProtocolError("Connection dropped"), "connection_error"),
    (httpx.Response(504), "read_timeout"),
    (httpx.Response(200, content=b"not JSON"), "invalid_json_response"),
    (httpx.Response(200, json={"data": []}), "missing_image"),
    (httpx.Response(200, json={"data": [{"b64_json": "!"}]}), "base64_decode"),
    (httpx.Response(200, json={"data": [{"b64_json": "YWJj"}]}), "image_decode"),
])
def test_inconclusive_oauth_image_post_blocks_both_paid_retry_paths(oauth_job, reply, category):
    repo, jid, worker, error, calls = oauth_job
    worker.reply = reply
    with pytest.raises(error):
        worker.run_job(repo.library_path, jid)
    failed = repo.get_job(jid)
    assert failed.status == "failed"
    assert failed.metadata["failure"]["outcomeUnknown"] is True
    assert failed.metadata["error_diagnostics"]["category"] == category
    with pytest.raises(GenerationJobConflict):
        worker.run_job(repo.library_path, jid)
    with pytest.raises(GenerationJobConflict):
        repo.retry_failed_job(jid)
    assert len(calls) == 1 and repo.list_jobs().total == 1


@pytest.mark.parametrize("status", [None, 400, 401, 429])
def test_oauth_preflight_or_explicit_rejection_allows_manual_retry(oauth_job, status, monkeypatch):
    repo, jid, worker, error, calls = oauth_job
    if status is None:
        def reject(**kwargs):
            raise error("Synthetic login required")
        monkeypatch.setattr(worker.auth_store, "read_tokens", reject)
    else:
        worker.reply = httpx.Response(status, json={"error": {"message": "Rejected"}})
    with pytest.raises(error):
        worker.run_job(repo.library_path, jid)
    metadata = repo.get_job(jid).metadata
    assert metadata["failure"]["outcomeUnknown"] is False
    if status is None:
        assert metadata["error_diagnostics"] == {"category": "local_validation"}
    else:
        assert metadata["error_diagnostics"]["http_status"] == status
    assert repo.retry_failed_job(jid).status == "queued"
    assert len(calls) == int(status is not None)


def test_oauth_registered_bytes_recover_locally_after_db_write_error(oauth_job, monkeypatch):
    repo, jid, worker, _, calls = oauth_job
    data = BytesIO()
    Image.new("RGB", (12, 16), "blue").save(data, "PNG")
    worker.reply = httpx.Response(200, json={"data": [{"b64_json": base64.b64encode(data.getvalue()).decode()}]})

    def unavailable(*args, **kwargs):
        raise OSError("Synthetic write failure")

    with monkeypatch.context() as scoped:
        scoped.setattr(GenerationJobRepository, "_register_local_result", unavailable)
        worker.run_job(repo.library_path, jid)
    assert repo.local_result_recovery(jid)["can_recover"]
    with pytest.raises(GenerationJobConflict):
        repo.retry_failed_job(jid)
    assert repo.recover_local_result(jid).status == "succeeded"
    assert len(calls) == 1
