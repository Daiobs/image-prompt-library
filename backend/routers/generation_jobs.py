import json
import re
import sqlite3

from fastapi import APIRouter, File, Form, HTTPException, Query, Request, UploadFile
from PIL import UnidentifiedImageError

from backend.schemas import (
    GenerationJobAcceptAsNewItemRequest,
    GenerationJobAcceptIntoItemRequest,
    GenerationJobAcceptResult,
    GenerationJobCreate,
    GenerationJobList,
    GenerationJobRecord,
    GenerationJobSetCreate,
    GenerationJobSetRecord,
    GenerationJobStatusCounts,
    GenerationJobRetryResult,
)
from backend.services.generation_jobs import (
    GenerationJobConflict,
    GenerationImageValidationError,
    GenerationJobRepository,
    sanitize_generation_error,
    sanitize_generation_parameters,
)
from backend.services.generation_queue import AUTOMATED_PROVIDER_IDS, _continue_generation_queue, enqueue_generation_jobs, run_generation_job_now
from backend.services.openai_codex_native import (
    CodexNativeAuthError,
    CodexNativeRateLimitError,
)
from backend.services.xai_grok_oauth import GrokOAuthError, GrokOAuthRateLimitError
from backend.services.openai_compatible import OpenAICompatibleError
from backend.services.capture_organizer import enqueue_jobs as enqueue_metadata_jobs
from backend.services import generation_submissions as submissions

router = APIRouter(prefix="/generation-jobs", tags=["generation-jobs"])

MAX_UPLOAD_BYTES = 30 * 1024 * 1024


def _sanitize_generation_input_image_spec(spec: object) -> object:
    if not isinstance(spec, dict):
        return sanitize_generation_parameters({"value": spec}, redact_image_data=True).get("value")
    has_inline_image = any(
        str(key).lower().replace("_", "").replace("-", "").endswith(("dataurl", "imageurl"))
        or (isinstance(value, str) and value.lstrip().lower().startswith("data:image/"))
        for key, value in spec.items()
    )
    sanitized = sanitize_generation_parameters(spec, redact_image_data=True)
    if has_inline_image:
        sanitized["has_data_url"] = True
        sanitized["data_url_redacted"] = True
    return sanitized


def _sanitize_generation_job_parameters(parameters: object) -> object:
    # Remove multi-megabyte inline image payloads before credential scanning.
    # Scanning bytes which are never returned makes every history poll expensive.
    redacted = sanitize_generation_parameters(parameters, redact_image_data=True)
    input_images = parameters.get("input_images") if isinstance(parameters, dict) else None
    if not isinstance(input_images, list):
        return redacted
    redacted["input_images"] = [
        _sanitize_generation_input_image_spec(item) for item in input_images
    ]
    return redacted


def _sanitize_generation_job_record(job: GenerationJobRecord, repository: GenerationJobRepository | None = None) -> GenerationJobRecord:
    if repository is not None:
        job = repository.prepare_recipe_references(job)
    payload = job.model_dump()
    payload["parameters"] = _sanitize_generation_job_parameters(payload.get("parameters"))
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


def _sanitize_generation_job_list(jobs: GenerationJobList, repository: GenerationJobRepository | None = None) -> GenerationJobList:
    return GenerationJobList(
        jobs=[_sanitize_generation_job_record(job, repository) for job in jobs.jobs],
        total=jobs.total,
        limit=jobs.limit,
        offset=jobs.offset,
        status_counts=jobs.status_counts,
        generation_sets=[
            GenerationJobSetRecord(
                **{**group.model_dump(), "jobs": [_sanitize_generation_job_record(job, repository) for job in group.jobs]}
            )
            for group in jobs.generation_sets
        ],
        provider_queue_states=jobs.provider_queue_states,
    )


def repo(request: Request) -> GenerationJobRepository:
    return GenerationJobRepository(request.app.state.library_path)


def _action_id(request: Request) -> str | None:
    keys = request.headers.getlist("Idempotency-Key")
    if not keys:
        return None
    if len(keys) != 1 or not re.fullmatch(r"[A-Za-z0-9_-]{1,100}", keys[0]):
        raise HTTPException(status_code=422, detail="Invalid submission ID")
    return keys[0]


def _public_receipt(record):
    if isinstance(record, GenerationJobAcceptResult):
        return GenerationJobAcceptResult(job=_sanitize_generation_job_record(record.job), item=record.item)
    if isinstance(record, GenerationJobSetRecord):
        return record.model_copy(update={"jobs": [_sanitize_generation_job_record(job) for job in record.jobs]})
    return _sanitize_generation_job_record(record)


@router.get("/submissions/{request_id}")
def generation_submission(request_id: str, request: Request):
    try:
        record = submissions.lookup(repo(request), request_id)
    except GenerationJobConflict as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    if record is None:
        raise HTTPException(status_code=404, detail="No committed receipt yet")
    return _public_receipt(record)


@router.post("", response_model=GenerationJobRecord)
def create_generation_job(payload: GenerationJobCreate, request: Request):
    repository = repo(request)
    try:
        created, fresh = submissions.perform(
            repository, _action_id(request), "job", payload.model_dump(),
            lambda action: repository.create_job(payload, submission=action))
    except OpenAICompatibleError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except KeyError as exc:
        raise HTTPException(status_code=404, detail="Source item not found") from exc
    except GenerationJobConflict as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    if fresh and created.provider in AUTOMATED_PROVIDER_IDS:
        enqueue_generation_jobs(request.app.state.library_path, provider=created.provider)
    return _sanitize_generation_job_record(created)


@router.post("/sets", response_model=GenerationJobSetRecord)
def create_generation_job_set(payload: GenerationJobSetCreate, request: Request):
    repository = repo(request)
    try:
        created, fresh = submissions.perform(
            repository, _action_id(request), "set", payload.model_dump(),
            lambda action: repository.create_job_set(payload.job, payload.count, submission=action))
    except OpenAICompatibleError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except KeyError as exc:
        raise HTTPException(status_code=404, detail="Source item not found") from exc
    except GenerationJobConflict as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    if fresh and created.provider in AUTOMATED_PROVIDER_IDS:
        _continue_generation_queue(request.app.state.library_path, created.provider)
    return _public_receipt(created)


@router.get("", response_model=GenerationJobList)
def list_generation_jobs(
    request: Request,
    status: str | None = None,
    source_item_id: str | None = None,
    limit: int = Query(100, ge=1, le=1000),
    offset: int = Query(0, ge=0),
    prepare_references: bool = True,
    statuses: str | None = None,
):
    selected_statuses = None
    if statuses is not None:
        if status is not None:
            raise HTTPException(status_code=422, detail="Use either status or statuses, not both")
        selected_statuses = list(dict.fromkeys(value.strip() for value in statuses.split(",")))
        if any(value not in GenerationJobStatusCounts.model_fields for value in selected_statuses):
            raise HTTPException(status_code=422, detail="statuses must contain valid generation job statuses")
    repository = repo(request)
    # Gallery/queue polling only needs stored metadata. Full recipe presentation
    # may recover legacy inline images and verify their bytes, so keep that work
    # on an explicit detail read instead of repeating it for every history row.
    # Default to the existing contract for clients which reuse list recipes.
    return _sanitize_generation_job_list(
        repository.list_jobs(
            status=status,
            statuses=selected_statuses,
            source_item_id=source_item_id,
            limit=limit,
            offset=offset,
        ), repository if prepare_references else None
    )


@router.get("/sets/{generation_group_id}", response_model=GenerationJobSetRecord)
def get_generation_job_set(generation_group_id: str, request: Request):
    try:
        created = repo(request).get_generation_set(generation_group_id)
        return GenerationJobSetRecord(
            **{**created.model_dump(), "jobs": [_sanitize_generation_job_record(job) for job in created.jobs]}
        )
    except KeyError as exc:
        raise HTTPException(status_code=404) from exc


@router.post("/sets/{generation_group_id}/cancel-remaining", response_model=GenerationJobSetRecord)
def cancel_remaining_generation_job_set(generation_group_id: str, request: Request):
    try:
        created = repo(request).cancel_generation_set(generation_group_id)
        if created.provider in AUTOMATED_PROVIDER_IDS:
            _continue_generation_queue(request.app.state.library_path, created.provider)
        return GenerationJobSetRecord(
            **{**created.model_dump(), "jobs": [_sanitize_generation_job_record(job) for job in created.jobs]}
        )
    except KeyError as exc:
        raise HTTPException(status_code=404) from exc


@router.get("/for-image/{image_id}", response_model=GenerationJobRecord)
def get_generation_recipe_for_image(image_id: str, request: Request):
    try:
        return _sanitize_generation_job_record(repo(request).job_for_image(image_id), repo(request))
    except KeyError as exc:
        raise HTTPException(status_code=404, detail="No saved generation recipe for this image") from exc


@router.get("/{job_id}/versions")
def generation_versions(job_id: str, request: Request):
    try:
        return repo(request).gallery_versions(job_id)
    except KeyError as exc:
        raise HTTPException(status_code=404) from exc


@router.get("/{job_id}", response_model=GenerationJobRecord)
def get_generation_job(job_id: str, request: Request):
    try:
        return _sanitize_generation_job_record(repo(request).get_job(job_id), repo(request))
    except KeyError as exc:
        raise HTTPException(status_code=404) from exc


@router.post("/{job_id}/result", response_model=GenerationJobRecord)
async def upload_generation_result(
    job_id: str,
    request: Request,
    file: UploadFile = File(...),
    metadata: str = Form("{}"),
):
    data = await file.read(MAX_UPLOAD_BYTES + 1)
    if len(data) > MAX_UPLOAD_BYTES:
        raise HTTPException(status_code=413, detail={"code": "image_file_too_large", "message": "生成结果超过 30 MiB 上限；原文件未修改。"})
    try:
        parsed_metadata = json.loads(metadata) if metadata else {}
        if not isinstance(parsed_metadata, dict):
            parsed_metadata = {}
    except json.JSONDecodeError:
        raise HTTPException(status_code=400, detail="metadata must be a JSON object")
    try:
        return _sanitize_generation_job_record(
            repo(request).stage_result(
                job_id,
                data,
                file.filename or "generated.png",
                parsed_metadata,
                local_upload=True,
            )
        )
    except KeyError as exc:
        raise HTTPException(status_code=404) from exc
    except GenerationImageValidationError as exc:
        raise HTTPException(status_code=exc.status, detail={"code": exc.code, "message": str(exc)}) from exc
    except (GenerationJobConflict, ValueError, UnidentifiedImageError) as exc:
        raise HTTPException(status_code=409 if isinstance(exc, GenerationJobConflict) else 400, detail=str(exc)) from exc


@router.post("/{job_id}/run", response_model=GenerationJobRecord)
def run_generation_job(job_id: str, request: Request):
    provider = ""
    try:
        provider = repo(request).get_job(job_id).provider
        result = _sanitize_generation_job_record(run_generation_job_now(request.app.state.library_path, job_id))
        if provider in AUTOMATED_PROVIDER_IDS:
            _continue_generation_queue(request.app.state.library_path, provider)
        return result
    except KeyError as exc:
        raise HTTPException(status_code=404) from exc
    except GenerationJobConflict as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except (CodexNativeRateLimitError, GrokOAuthRateLimitError) as exc:
        if provider in AUTOMATED_PROVIDER_IDS:
            _continue_generation_queue(request.app.state.library_path, provider)
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except (CodexNativeAuthError, GrokOAuthError, OpenAICompatibleError) as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@router.post("/{job_id}/accept", response_model=GenerationJobAcceptResult)
def accept_generation_job(job_id: str, request: Request):
    repository = repo(request)
    try:
        result, _ = submissions.perform(
            repository, _action_id(request), "accept", [job_id, "source"],
            lambda action: repository.accept_result(job_id, submission=action))
        return GenerationJobAcceptResult(job=_sanitize_generation_job_record(result.job), item=result.item)
    except KeyError as exc:
        raise HTTPException(status_code=404) from exc
    except GenerationJobConflict as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@router.post("/{job_id}/accept-into-item", response_model=GenerationJobAcceptResult)
def accept_generation_job_into_item(job_id: str, payload: GenerationJobAcceptIntoItemRequest, request: Request):
    repository = repo(request)
    try:
        result, _ = submissions.perform(
            repository, _action_id(request), "accept", [job_id, "into", payload.item_id],
            lambda action: repository.accept_result(job_id, target_item_id=payload.item_id, submission=action))
        return GenerationJobAcceptResult(job=_sanitize_generation_job_record(result.job), item=result.item)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail="Item not found") from exc
    except GenerationJobConflict as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@router.post("/{job_id}/accept-as-new-item", response_model=GenerationJobAcceptResult)
def accept_generation_job_as_new_item(job_id: str, request: Request, payload: GenerationJobAcceptAsNewItemRequest | None = None):
    repository = repo(request)
    try:
        result, fresh = submissions.perform(
            repository, _action_id(request), "accept",
            [job_id, "new", (payload or GenerationJobAcceptAsNewItemRequest()).model_dump()],
            lambda action: repository.accept_result_as_new_item(job_id, payload, submission=action))
        if fresh:
            enqueue_metadata_jobs(request.app.state.library_path)
        return GenerationJobAcceptResult(job=_sanitize_generation_job_record(result.job), item=result.item)
    except KeyError as exc:
        raise HTTPException(status_code=404) from exc
    except GenerationJobConflict as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@router.post("/{job_id}/cancel", response_model=GenerationJobRecord)
def cancel_generation_job(job_id: str, request: Request):
    try:
        cancelled = repo(request).cancel_job(job_id)
        if cancelled.provider in AUTOMATED_PROVIDER_IDS:
            enqueue_generation_jobs(request.app.state.library_path, provider=cancelled.provider)
        return _sanitize_generation_job_record(cancelled)
    except KeyError as exc:
        raise HTTPException(status_code=404) from exc
    except GenerationJobConflict as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@router.post("/{job_id}/mark-failed", response_model=GenerationJobRecord)
def mark_generation_job_failed(job_id: str, request: Request):
    try:
        return _sanitize_generation_job_record(repo(request).mark_stale_running_failed(job_id))
    except KeyError as exc:
        raise HTTPException(status_code=404) from exc
    except GenerationJobConflict as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@router.post("/{job_id}/discard", response_model=GenerationJobRecord)
def discard_generation_job(job_id: str, request: Request):
    try:
        return _sanitize_generation_job_record(repo(request).discard_job(job_id))
    except KeyError as exc:
        raise HTTPException(status_code=404) from exc
    except GenerationJobConflict as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@router.post("/{job_id}/recover-result", response_model=GenerationJobRecord)
def recover_generation_job_result(job_id: str, request: Request):
    """Only register already obtained bytes; never dispatch a provider request."""
    try:
        return _sanitize_generation_job_record(repo(request).recover_local_result(job_id))
    except KeyError as exc:
        raise HTTPException(status_code=404, detail="Generation task not found") from exc
    except GenerationJobConflict as exc:
        raise HTTPException(status_code=409, detail=sanitize_generation_error(str(exc))) from None
    except (sqlite3.Error, OSError):
        raise HTTPException(status_code=503, detail="Local result registration is still unavailable. The saved result was retained; no new image request was sent.") from None


@router.post("/{job_id}/retry", response_model=GenerationJobRecord)
def retry_generation_job(job_id: str, request: Request):
    try:
        retry = repo(request).retry_failed_job(job_id)
        if retry.provider in AUTOMATED_PROVIDER_IDS:
            enqueue_generation_jobs(request.app.state.library_path, provider=retry.provider)
        return _sanitize_generation_job_record(retry)
    except KeyError as exc:
        raise HTTPException(status_code=404) from exc
    except GenerationJobConflict as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@router.post("/{job_id}/discard-and-retry", response_model=GenerationJobRetryResult)
def discard_and_retry_generation_job(job_id: str, request: Request):
    try:
        result = repo(request).discard_and_retry_job(job_id)
        if result.retry_job.provider in AUTOMATED_PROVIDER_IDS:
            enqueue_generation_jobs(request.app.state.library_path, provider=result.retry_job.provider)
        return GenerationJobRetryResult(
            discarded_job=_sanitize_generation_job_record(result.discarded_job),
            retry_job=_sanitize_generation_job_record(result.retry_job),
        )
    except KeyError as exc:
        raise HTTPException(status_code=404) from exc
    except GenerationJobConflict as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
