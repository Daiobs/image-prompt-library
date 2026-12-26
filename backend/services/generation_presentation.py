"""The public job projection shared by Gallery, Agent snapshots and retry receipts."""
from __future__ import annotations

from backend.schemas import GenerationJobRecord
from backend.services.generation_jobs import (
    GenerationJobRepository,
    sanitize_generation_error,
    sanitize_generation_parameters,
)


def public_job_parameters(parameters: object) -> dict:
    # The credential filter already visits every nested reference and drops
    # inline bytes. Add the legacy presence flags without sanitizing it again.
    public = sanitize_generation_parameters(parameters, redact_image_data=True)
    images = public.get("input_images")
    if isinstance(parameters, dict) and isinstance(images, list):
        for raw, visible in zip(parameters["input_images"], images, strict=True):
            if isinstance(raw, dict) and isinstance(visible, dict) and any(
                str(key).lower().replace("_", "").replace("-", "").endswith(("dataurl", "imageurl"))
                or (isinstance(value, str) and value.lstrip()[:11].lower() == "data:image/")
                for key, value in raw.items()
            ):
                visible["has_data_url"] = True
                visible["data_url_redacted"] = True
    return public


def public_job(job: GenerationJobRecord, repository: GenerationJobRepository | None = None) -> GenerationJobRecord:
    if repository is not None:
        job = repository.prepare_recipe_references(job)
    payload = job.model_dump()
    payload["parameters"] = public_job_parameters(payload.get("parameters"))
    metadata = payload.get("metadata")
    if isinstance(metadata, dict):
        visible_metadata = {
            key: value
            for key, value in metadata.items()
            if not key.startswith("_generation_accept_") and key != "_queued_target"
        }
        payload["metadata"] = sanitize_generation_parameters(visible_metadata, redact_image_data=True)
    if payload.get("error"):
        payload["error"] = sanitize_generation_error(str(payload["error"]))
    return GenerationJobRecord(**payload)
