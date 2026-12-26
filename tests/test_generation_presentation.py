"""Public history and Agent results keep local credentials and inline pixels private."""
import copy
import json

from backend.schemas import GenerationJobRecord
from backend.services import credential_safety
from backend.services.generation_presentation import public_job


def test_shared_projection_sanitizes_each_reference_once_and_keeps_the_stored_recipe(monkeypatch):
    normalized = []
    normalize = credential_safety._normalize_structured_key

    def count(key):
        normalized.append(key)
        return normalize(key)

    monkeypatch.setattr(credential_safety, "_normalize_structured_key", count)
    params = {
        "input_images": [
            {"uniqueLabel": "desert", "dataUrl": "data:image/png;base64,c2FtcGxl",
             "meta": {"NestedAPIKeyValueLength": "sensitive", "tokenBudget": 120}},
            {"source": "file", "note": "  DaTa:ImAgE/jpeg;base64,c2FtcGxl"},
            {"name": "local", "url": "https://synthetic.invalid/?accessToken=sensitive"},
            ["data:image/webp;base64,c2FtcGxl", {"Authorization": "sensitive"}],
        ],
        "outputCompression": 0,
    }
    job = GenerationJobRecord(
        id="generation", provider="manual_upload", status="succeeded", created_at="0", updated_at="1",
        prompt_text="  Preserve this line\nLast line  ", parameters=params,
        metadata={"_queued_target": "sensitive", "_generation_accept_claim": "sensitive",
                  "usage": {"input_tokens": 5, "clientSecretValueString": "sensitive"}},
        error="Bearer abcdefghijklmnopqrstuvwxyz",
    )
    before = copy.deepcopy(job.model_dump())
    result = public_job(job)
    assert normalized.count("uniqueLabel") == 1
    assert result.prompt_text == job.prompt_text and result.parameters["outputCompression"] == 0
    assert result.metadata == {"usage": {"input_tokens": 5}}
    assert result.parameters["input_images"] == [
        {"uniqueLabel": "desert", "meta": {"tokenBudget": 120}, "has_data_url": True, "data_url_redacted": True},
        {"source": "file", "note": "[redacted image data]", "has_data_url": True, "data_url_redacted": True},
        {"name": "local", "url": "[redacted credential data]"},
        ["[redacted image data]", {}],
    ]
    assert all(text not in json.dumps(result.model_dump()) for text in ("sensitive", "abcdefgh", "c2FtcGxl"))
    assert job.model_dump() == before


def test_sanitizer_keeps_safe_fields_and_rejects_wrapped_secrets_in_nested_objects():
    expected = {"maxTokens": 10, "headerStyle": "custom", "tokenCount": 3}
    for stem in ("ClientSecret", "AccessToken", "Authorization", "ApiKey", "PrivateKey"):
        for suffix in ("", "Value", "CredentialDataString", "ModeLengthCount"):
            key = "transport" + stem + suffix
            assert credential_safety.contains_embedded_credential(f"details {key}=synthetic")
            assert credential_safety.sanitize_structured_credentials({"nested": [{key: "x", **expected}]}) == {
                "nested": [expected],
            }
