from __future__ import annotations

import hashlib
import base64
import binascii
import json
import logging
import math
import os
import re
import sqlite3
import time
from collections import OrderedDict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from contextlib import contextmanager, nullcontext, suppress
from contextvars import ContextVar
from io import BytesIO
from threading import RLock
from types import SimpleNamespace

from PIL import Image, UnidentifiedImageError

from backend.config import resolve_library_storage_path
from backend.db import connect
from backend.repositories import ItemImageFileMissing, ItemRepository, StoredImageInput, new_id, now
from backend.schemas import (
    GenerationJobAcceptAsNewItemRequest,
    GenerationJobAcceptResult,
    GenerationJobCreate,
    GenerationGalleryPage,
    GenerationJobList,
    GenerationJobRecord,
    GenerationJobSetRecord,
    GenerationJobRetryResult,
    GenerationProviderQueueState,
    ItemCreate,
    PromptIn,
)
from backend.services.credential_safety import contains_embedded_credential, sanitize_structured_credentials
from backend.services import generation_retry_lineage as lineage
from backend.services.gallery_history import gallery_delta
from backend.services.image_store import MAX_IMAGE_PIXELS, _atomic_write_bytes, _file_sha256, store_image
from backend.services.agent_diagnostics import (
    classify_failure, duration_ms, image_dispatch_possible, image_outcome_unknown, legacy_interruption, record_measurement, safe_diagnostics,
)


class GenerationJobConflict(ValueError):
    pass


class GenerationImageValidationError(GenerationJobConflict):
    """Safe content-validation detail shared by Agent and Gallery boundaries."""
    def __init__(self, code: str, message: str, status: int = 400):
        super().__init__(message)
        self.code, self.status = code, status


def result_generation_model(job: GenerationJobRecord) -> str | None:
    """Keep the compatible service's reported model separate from the request."""
    if job.provider != "openai_compatible":
        return job.model
    response = job.metadata.get("response", {})
    model = response.get("model") if isinstance(response, dict) else None
    return model if isinstance(model, str) and model.strip() else None


MAX_GENERATION_INPUT_IMAGES = 4
GENERATION_INPUT_LIMITS = {"xai_grok_oauth": 3}
OAUTH_IMAGE_PROVIDERS = {"openai_codex_oauth_native", "xai_grok_oauth"}
REFERENCE_MODES = {"image_edit", "text_reference_to_image"}
PreparedReferenceImage = tuple[bytes, str, str | None, str | None, str | None]
STALE_RUNNING_JOB_AFTER = timedelta(minutes=10)
STALE_RUNNING_JOB_ERROR = "Generation took too long and may have stalled. Retry to run it again."
GENERATION_RESULT_ROOT = "generation-results"
GENERATION_REFERENCE_ROOT = "generation-references"
STREAM_PREVIEW_DIRECTORY = "stream-preview"
STREAM_PREVIEW_MAX_BYTES = 30 * 1024 * 1024
GENERATION_INPUT_IMAGE_ROOTS = {GENERATION_RESULT_ROOT, GENERATION_REFERENCE_ROOT}
_ACCEPT_CLAIM_METADATA_KEY = "_generation_accept_claim"
_ACCEPT_CLAIM_TIMESTAMP_METADATA_KEY = "_generation_accept_claim_at"
_ACCEPT_ARTIFACTS_METADATA_KEY = "_generation_accept_artifacts"
_ACCEPT_ATOMIC_METADATA_KEY = "_generation_accept_atomic"
# Persist UTC wall-clock age so a lease remains recoverable after restart.
ACCEPT_CLAIM_LEASE_AFTER = timedelta(minutes=10)
_DISCARD_REPAIR_LOCK = RLock()
_QUEUE_CLOCK_LOCK = RLock()
_RESULT_RECOVERY_LOCK = RLock()
_RESULT_STATE_LOCK = RLock()
_RESULT_STAGING_ACTIVE: set[tuple[str,str]] = set()
_RESULT_STAGING_EPOCH = 0
# In-process origins only. Restarted/evicted jobs have an unknown queue duration;
# wall-clock timestamps must not be substituted for a monotonic measurement.
_QUEUE_CLOCKS: OrderedDict[tuple[str, str], float] = OrderedDict()
_DISPATCH_JOB = ContextVar("generation_dispatch_job", default=None)


def _check_image_post(request) -> None:
    active = _DISPATCH_JOB.get()
    if active is not None and (request is None or request.method == "POST"):
        repo, job = active
        repo.assert_dispatch_allowed(job)


def guard_image_post(client) -> None:
    """Check after HTTPX serializes the request, including large inline images.

    A shared client keeps a stateless hook, never a previous job's identity.
    Adapters without request hooks check immediately before their send call.
    """
    if _DISPATCH_JOB.get() is None:
        return
    hooks = getattr(client, "event_hooks", None)
    if isinstance(hooks, dict) and isinstance(hooks.get("request"), list):
        if _check_image_post not in hooks["request"]:
            hooks["request"].append(_check_image_post)
    else:
        _check_image_post(None)


def _remember_queue_start(library_path: Path, job_id: str) -> None:
    with _QUEUE_CLOCK_LOCK:
        _QUEUE_CLOCKS[(str(library_path.resolve()), job_id)] = time.monotonic()
        while len(_QUEUE_CLOCKS) > 4096:
            _QUEUE_CLOCKS.popitem(last=False)


def _queue_duration(library_path: Path, job_id: str) -> float | None:
    with _QUEUE_CLOCK_LOCK:
        start = _QUEUE_CLOCKS.pop((str(library_path.resolve()), job_id), None)
    return duration_ms((time.monotonic() - start) * 1000) if start is not None else None


logger = logging.getLogger(__name__)


def _verify_image_source(source) -> str:
    """Apply the same input-image checks to a file or already-read original bytes."""
    try:
        with Image.open(source) as image:
            image_format = image.format
            image.verify()
    except (UnidentifiedImageError, OSError, ValueError) as exc:
        raise GenerationJobConflict("Generation edit input image is invalid") from exc
    return Image.MIME.get(image_format or "", "image/png")


def _verify_image_file(path: Path) -> str:
    return _verify_image_source(path)


def _validate_storeable_image_bytes(data: bytes, *, allowed_formats=None) -> tuple[str, int, int]:
    try:
        with Image.open(BytesIO(data)) as image:
            image_format = image.format
            width, height = image.size
            if width * height > MAX_IMAGE_PIXELS:
                raise GenerationImageValidationError('image_pixel_limit_exceeded',
                    f'图片为 {width} × {height}，共 {width * height:,} 像素，当前上限为 {MAX_IMAGE_PIXELS:,} 像素；原文件未修改。', 413)
            if allowed_formats is not None and image_format not in allowed_formats:
                raise GenerationImageValidationError('image_format_unsupported',
                    '此图片格式不受支持，请使用 PNG、JPEG 或 WebP 图片；原文件未修改。', 415)
            image.verify()
        # Some formats only validate headers in verify(). Decode the bounded
        # raster before persisting anything, without re-encoding the original.
        with Image.open(BytesIO(data)) as image:
            image.load()
        return image_format, width, height
    except GenerationJobConflict:
        raise
    except (Image.DecompressionBombError, Image.DecompressionBombWarning, MemoryError) as exc:
        # Pillow can reject before returning a usable Image object. Do not
        # extract guessed dimensions or private metadata from exception text.
        raise GenerationImageValidationError('image_safety_limit_exceeded',
            f'图片触发安全解码限制，当前像素上限为 {MAX_IMAGE_PIXELS:,}；请使用较小的图片。原文件未修改。', 413) from exc
    except (UnidentifiedImageError, OSError, ValueError, SyntaxError, EOFError) as exc:
        raise GenerationImageValidationError('image_decode_failed',
            '图片文件已损坏或无法解码，请重新导出后添加；原文件未修改。') from exc


def _ensure_resolved_child(path: Path, parent: Path) -> None:
    try:
        path.relative_to(parent)
    except ValueError as exc:
        raise GenerationJobConflict("Generation image path is invalid") from exc


def _reject_symlink_path_components(base: Path, relative_path: Path, *, message: str) -> None:
    current = base
    for part in relative_path.parts:
        current = current / part
        if current.is_symlink():
            raise GenerationJobConflict(message)


def resolve_generation_write_path(
    library_path: Path | str,
    relative_path: str,
    *,
    allowed_root: str,
) -> Path:
    rel = Path(relative_path)
    if not relative_path or rel.is_absolute() or ".." in rel.parts or len(rel.parts) < 3 or rel.parts[0] != allowed_root:
        raise GenerationJobConflict("Generation image path is invalid")
    library_abs = Path(library_path).resolve()
    root_path = library_abs / allowed_root
    if root_path.is_symlink():
        raise GenerationJobConflict("Generation image path is invalid")
    _reject_symlink_path_components(library_abs, rel.parent, message="Generation image path is invalid")
    try:
        root_abs = resolve_library_storage_path(library_abs, allowed_root)
        dest_abs = resolve_library_storage_path(library_abs, rel)
    except ValueError as exc:
        raise GenerationJobConflict("Generation image path is invalid") from exc
    if dest_abs.is_symlink():
        raise GenerationJobConflict("Generation image path is invalid")
    if dest_abs.exists():
        _ensure_resolved_child(dest_abs.resolve(), root_abs)
    return dest_abs


def resolve_generation_input_image_file(
    library_path: Path | str,
    result_path: str,
    *,
    allowed_roots: set[str] | None = None,
) -> Path:
    """Resolve an existing safe input path; callers still validate image bytes."""
    roots = allowed_roots or GENERATION_INPUT_IMAGE_ROOTS
    rel = Path(result_path)
    if not result_path or rel.is_absolute() or ".." in rel.parts or len(rel.parts) < 3 or rel.parts[0] not in roots:
        raise GenerationJobConflict("Generation edit input image path is invalid")
    if len(rel.parts) >= 4 and rel.parts[0] == GENERATION_RESULT_ROOT and rel.parts[2] == STREAM_PREVIEW_DIRECTORY:
        raise GenerationJobConflict("An unfinished stream preview cannot be used as a generation input")
    library_abs = Path(library_path).resolve()
    allowed_root_path = library_abs / rel.parts[0]
    if allowed_root_path.is_symlink():
        raise GenerationJobConflict("Generation edit input image path is invalid")
    _reject_symlink_path_components(library_abs, rel, message="Generation edit input image path is invalid")
    try:
        candidate = resolve_library_storage_path(library_abs, rel)
    except ValueError as exc:
        raise GenerationJobConflict("Generation edit input image path is invalid") from exc
    if not candidate.is_file():
        raise GenerationJobConflict("Generation edit input image is missing")
    if rel.parts[0] in GENERATION_INPUT_IMAGE_ROOTS and candidate.relative_to(library_abs).as_posix() != rel.as_posix():
        # File-system aliases must not bypass exact path keys in copy receipts.
        raise GenerationJobConflict("Generation image path does not match its recorded spelling")
    return candidate


def resolve_generation_input_image_path(
    library_path: Path | str,
    result_path: str,
    *,
    allowed_roots: set[str] | None = None,
) -> tuple[Path, str]:
    candidate = resolve_generation_input_image_file(library_path, result_path, allowed_roots=allowed_roots)
    return candidate, _verify_image_file(candidate)


def require_oauth_prompt(job: GenerationJobCreate) -> None:
    if job.provider in OAUTH_IMAGE_PROVIDERS:
        prompt = job.edited_prompt_text if job.edited_prompt_text is not None else job.prompt_text
        if not prompt.strip():
            raise GenerationJobConflict("Generation prompt is required")


# The scan and both transactional transitions must agree on what can
# legitimately still be queued. Do not reconcile conflicting history here.
_NEVER_STARTED = """
    started_at IS NULL AND completed_at IS NULL AND cancelled_at IS NULL
    AND discarded_at IS NULL AND accepted_at IS NULL AND accepted_image_id IS NULL
    AND result_path IS NULL AND result_sha256 IS NULL AND result_width IS NULL AND result_height IS NULL
"""


def _unclaimed_queue_metadata(metadata) -> bool:
    """Damaged execution records cannot be claimed, even for a preflight."""
    if not isinstance(metadata, dict):
        return False
    # Failed attempts keep their receipts on the original job. A legitimate
    # queued retry has its own identity and does not inherit these fields.
    if (metadata.get("failure") is not None or metadata.get("error_diagnostics") is not None
            or metadata.get("stale_running_marked_failed")):
        return False
    if "execution" in metadata:
        execution = metadata["execution"]
        if (not isinstance(execution, dict) or execution.get("phase") != "queued"
                or not isinstance(execution.get("timings"), dict)
                or execution["timings"].get("resultWriteMs") is not None):
            return False
    return (not image_dispatch_possible(metadata, None)
            and not metadata.get("restored_outcome_unknown")
            and not metadata.get(lineage.CHILD))


def oauth_input_specs(job) -> list:
    """Upgrade Library IDs only for an edit, never a text job's provenance."""
    inputs = (job.parameters or {}).get("input_images")
    if not inputs and job.mode in REFERENCE_MODES and job.reference_image_ids:
        return [{"source": "library", "image_id": image_id} for image_id in job.reference_image_ids]
    return inputs or []


def oauth_dispatch_inputs(job, error_type) -> list:
    """A missing or malformed edit source must not become a paid text request."""
    inputs = (job.parameters or {}).get("input_images")
    if inputs is None:
        inputs = []
    if (not isinstance(inputs, list) or (not inputs and getattr(job, "mode", None) in REFERENCE_MODES)
            or any(not isinstance(spec, dict) for spec in inputs)):
        raise error_type("Missing or invalid reference image for editing")
    return inputs


def compatible_input_specs(job) -> list:
    """Keep dispatch, retries and saving consistent for pre-snapshot API jobs."""
    inputs = (job.parameters or {}).get("input_images")
    if inputs:
        return inputs
    ids = getattr(job, "reference_image_ids", None)
    if ids:
        return [{"source": "library", "image_id": image_id} for image_id in ids]
    copies = (getattr(job, "metadata", None) or {}).get("reference_image_copies", [])
    return [{"result_path": entry.get("copied_path")} for entry in copies]


def frozen_reference_matches(job, spec: dict, data: bytes, *, library_path: Path | str | None = None) -> bool:
    return _matches_reference_digests(getattr(job, "metadata", None) or {}, spec, data, library_path)


def _library_copy_digest(library_path, path: str, spec: dict) -> str | None:
    """Resolve an old snapshot via its registered source, never a short hash alone."""
    if library_path is None:
        return None
    relative = Path(path)
    with connect(library_path) as conn:
        image_id = spec.get("image_id")
        if not image_id:
            # Reusing an older job's path could drop its Library ID. Look up
            # only that job's matching slot, not a name guessed from the file.
            owner = conn.execute("SELECT parameters FROM generation_jobs WHERE id=?", (relative.parts[1],)).fetchone()
            slots = _from_json(owner[0], {}).get("input_images") if owner else None
            matches = [s for s in slots if isinstance(s, dict) and isinstance(s.get("result_path"), str)
                       and Path(s["result_path"]).as_posix() == path] if isinstance(slots, list) else []
            if not matches or any(s != matches[0] for s in matches):
                return None
            if "frozen_sha256" in matches[0]:
                return matches[0]["frozen_sha256"]
            image_id = matches[0].get("image_id")
        if not isinstance(image_id, str) or not image_id:
            return None
        image = conn.execute("SELECT file_sha256 FROM images WHERE id=?", (image_id,)).fetchone()
    if not image or not isinstance(image[0], str):
        return None
    digest = image[0].lower()
    return digest if relative.stem == f"from-library-{image_id}-{digest[:12]}" else None


def _matches_reference_digests(metadata: dict, spec: dict, data: bytes, library_path=None) -> bool:
    """Check the bytes about to be used against the available full digests.

    Older queued inputs may only have the inline snapshot name or copy receipt.
    Do not infer a full identity from the short suffix of a from-* file.
    """
    expected = [spec["frozen_sha256"]] if "frozen_sha256" in spec else []
    path = spec.get("result_path")
    if isinstance(path, str):
        path = Path(path).as_posix()
    if isinstance(path, str) and path.startswith(GENERATION_REFERENCE_ROOT + "/"):
        match = re.fullmatch(r"input-\d+-([0-9a-f]{64})\.\w+", Path(path).name, re.IGNORECASE)
        if match:
            expected.append(match[1].lower())
        copies = metadata.get("reference_image_copies")
        if isinstance(copies, list):
            expected.extend(copy["sha256"] for copy in copies
                            if isinstance(copy, dict) and isinstance(copy.get("copied_path"), str)
                            and Path(copy["copied_path"]).as_posix().casefold() == path.casefold() and "sha256" in copy)
        retry = metadata.get("agentRetry")
        agent = metadata.get("agent")
        snapshot = agent.get("nativeReferenceSnapshot") if isinstance(agent, dict) else None
        for owner, key in ((retry, "referenceHashes"), (snapshot, "references")):
            entries = owner.get(key) if isinstance(owner, dict) else None
            if isinstance(entries, list):
                expected.extend(entry["sha256"] for entry in entries
                                if isinstance(entry, dict) and entry.get("path") == path and "sha256" in entry)
        # Agent jobs may carry only the immutable asset path, including old jobs
        # and confirmed recipes whose input spec is part of the frozen snapshot.
        if library_path is not None and path.startswith(GENERATION_REFERENCE_ROOT + "/agent/"):
            with connect(library_path) as conn:
                assets = conn.execute("SELECT sha256 FROM agent_assets WHERE path=?", (path,)).fetchall()
            if not assets:
                return False
            expected.extend(asset["sha256"] for asset in assets)
        name = Path(path).name
        if not expected and (spec.get("cloned_from_library") or name.lower().startswith("from-library-")):
            expected.append(_library_copy_digest(library_path, path, spec))
    if not expected:
        return True
    digest = hashlib.sha256(data).hexdigest()
    return all(value == digest for value in expected)


def _to_json(value) -> str:
    return json.dumps(value, ensure_ascii=False)


def _from_json(raw: str | None, fallback):
    if not raw:
        return fallback
    try:
        parsed = json.loads(raw)
        return parsed if parsed is not None else fallback
    except json.JSONDecodeError:
        return fallback


def _classify_error(message: str) -> str:
    lowered = (message or "").lower()
    if any(term in lowered for term in ("rate limit", "rate_limit", "rate-limit", "too many", "slow down", "retry later", "429")):
        return "rate_limited"
    if any(term in lowered for term in ("unavailable", "timeout", "temporarily", "gateway", "500", "502", "503", "504")):
        return "provider_unavailable"
    if any(term in lowered for term in ("policy", "safety", "not allowed", "violat")):
        return "policy_violation"
    if any(term in lowered for term in (
        "auth",
        "login",
        "token",
        "credential",
        "unauthorized",
        "forbidden",
        "permission denied",
        "invalid_grant",
        "invalid grant",
        "api key",
        "api_key",
        "apikey",
        "401",
        "403",
    )) or _contains_sensitive_error_material(message):
        return "auth_required"
    if "refus" in lowered:
        return "policy_violation"
    return "unknown"


_SENSITIVE_ERROR_MARKERS = (
    "bearer",
    "authorization",
    "access_token",
    "refresh_token",
    "id_token",
    "authorization_code",
    "code_verifier",
    "device_auth_id",
    "user_code",
    "api key",
    "api_key",
    "apikey",
    "client secret",
    "client_secret",
    "cookie",
    "session",
    "session token",
    "session_token",
    "session id",
    "session_id",
    "password",
)
_SENSITIVE_ERROR_PATTERNS = (
    re.compile(r"\bsk-[A-Za-z0-9_-]{8,}\b", re.IGNORECASE),
    re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\b"),
    re.compile(r"(?:^|[?&,\s{])[\"']?(?:token|secret|password|key)[\"']?\s*[:=]\s*[\"']?[^\s,;&}\"']+", re.IGNORECASE),
)


def _contains_sensitive_error_material(error: str) -> bool:
    message = str(error or "")
    lowered = message.lower()
    return contains_embedded_credential(message) or any(marker in lowered for marker in _SENSITIVE_ERROR_MARKERS) or any(
        pattern.search(message) for pattern in _SENSITIVE_ERROR_PATTERNS
    )


def sanitize_generation_error(error: str) -> str:
    message = str(error or "Generation failed")
    if _contains_sensitive_error_material(message):
        return "Generation failed; provider returned a credential-related error"
    return message[:1000]


def _failure_message(provider, diagnostics, failure, error):
    # Preserve the existing sanitized OAuth input and rate-limit explanations
    # when attaching the newly recorded preflight / refusal evidence.
    if not failure['outcomeUnknown'] and provider in OAUTH_IMAGE_PROVIDERS and (
            diagnostics.get('category') == 'local_validation' or diagnostics.get('http_status') == 429):
        return sanitize_generation_error(error)
    return failure['message']


def sanitize_generation_parameters(parameters: object, *, redact_image_data: bool = False) -> dict:
    return sanitize_structured_credentials(parameters, redact_image_data=redact_image_data)


def _sanitize_compatible_enqueue_parameters(parameters: dict) -> dict:
    """Scan metadata first; stage inline images only until strict persistence.

    The caller must pass these inputs through _prepare_reference_input_clones
    with persist_inline=True, which validates their bytes and removes data_url
    before any database write. Other strings and all reference metadata retain
    the ordinary credential filtering.
    """
    prepared = dict(parameters)
    images = prepared.get("input_images")
    if not isinstance(images, list):
        return sanitize_generation_parameters(prepared)
    staged = {}
    copied = []
    for index, raw in enumerate(images):
        spec = dict(raw) if isinstance(raw, dict) else raw
        if isinstance(spec, dict) and spec.get("source") != "library" and isinstance(spec.get("data_url"), str):
            # Legacy API recipes can carry both the exact inline pixels and a
            # stale non-Library path. Match recipe display and paid dispatch.
            # Explicit parent edits and Library identities still require an
            # unambiguous source. Invalid inline bytes must never use the path.
            if spec.get("result_path") and not spec.get("image_id") and "edit_parent_id" not in spec:
                for key in ("result_path", "preview_path", "source_result_path", "source_generation_job_id",
                            "cloned_from_generation_result", "source_original_path", "source_item_id",
                            "cloned_from_library", "frozen_sha256"):
                    spec.pop(key, None)
            staged[index] = spec.pop("data_url")
        copied.append(spec)
    prepared["input_images"] = copied
    sanitized = sanitize_generation_parameters(prepared)
    for index, data_url in staged.items():
        sanitized["input_images"][index]["data_url"] = data_url
    return sanitized


def _generation_provenance_parameters(parameters: dict) -> dict:
    return sanitize_generation_parameters(parameters, redact_image_data=True)


def _parse_timestamp(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _accept_claim_info(metadata: dict, updated_at: str | None) -> tuple[object, datetime | None, bool]:
    """Return (token, claimed_at, present), including legacy bare-token claims.

    New claims keep the token in the existing metadata key and persist their
    wall-clock lease start in a companion key. Older claims have no companion
    timestamp, so their row update time is the safest available age signal.
    """
    if not isinstance(metadata, dict):
        return None, None, False
    raw_claim = metadata.get(_ACCEPT_CLAIM_METADATA_KEY)
    if not raw_claim:
        return None, None, False
    token = raw_claim
    timestamp_value = metadata.get(_ACCEPT_CLAIM_TIMESTAMP_METADATA_KEY)
    claimed_at = _parse_timestamp(timestamp_value) if isinstance(timestamp_value, str) else None
    if isinstance(raw_claim, dict):
        token = raw_claim.get("token") or raw_claim.get("claim_token")
        if claimed_at is None:
            for key in ("claimed_at", "created_at", "timestamp"):
                nested_timestamp = raw_claim.get(key)
                if isinstance(nested_timestamp, str):
                    claimed_at = _parse_timestamp(nested_timestamp)
                    if claimed_at is not None:
                        break
    if claimed_at is None:
        claimed_at = _parse_timestamp(updated_at)
    return token, claimed_at, True


def _accept_claim_mode(metadata: dict) -> str | None:
    if not isinstance(metadata, dict):
        return None
    raw_claim = metadata.get(_ACCEPT_CLAIM_METADATA_KEY)
    if isinstance(raw_claim, dict) and raw_claim.get("mode") in {"existing_item", "new_item"}:
        return raw_claim["mode"]
    artifacts = metadata.get(_ACCEPT_ARTIFACTS_METADATA_KEY)
    if isinstance(artifacts, dict) and artifacts.get("mode") in {"existing_item", "new_item"}:
        return artifacts["mode"]
    return None


def _accept_claim_is_stale(metadata: dict, updated_at: str | None) -> bool:
    _, claimed_at, present = _accept_claim_info(metadata, updated_at)
    if not present or claimed_at is None:
        return False
    return datetime.now(timezone.utc) - claimed_at >= ACCEPT_CLAIM_LEASE_AFTER


class GenerationJobRepository:

    def __init__(self, library_path: Path | str):
        self.library_path = Path(library_path)
        # ItemRepository initializes the shared library and runs migrations.
        self.items = ItemRepository(self.library_path)

    def _freeze_compatible_request(self, payload: GenerationJobCreate, *, queue_metadata=None) -> GenerationJobCreate:
        require_oauth_prompt(payload)
        local_edit = "local_edit" in payload.parameters
        if local_edit and (payload.provider != "openai_compatible" or payload.mode != "image_edit"
                           or not payload.parameters.get("compatible_profile_id") or not payload.model
                           or not payload.prompt_text.strip() or payload.edited_prompt_text is not None
                           or payload.reference_image_ids or payload.parameters.get("aspect_ratio_prompt_injection")):
            raise GenerationJobConflict("局部编辑需要明确的图片 API、模型、修改说明和一张原图。")
        if "input_images" in payload.parameters and not isinstance(payload.parameters["input_images"], list):
            raise GenerationJobConflict("Generation input_images must be a list")
        if payload.provider in OAUTH_IMAGE_PROVIDERS and not payload.parameters.get("input_images"):
            specs = oauth_input_specs(payload)
            if specs:
                return payload.model_copy(update={"parameters": {**payload.parameters, "input_images": specs}})
        if payload.provider != "openai_compatible":
            return payload
        # Freeze before queueing, so changing provider defaults cannot alter a batch.
        from .openai_compatible import OpenAICompatibleConfig
        parameters = dict(payload.parameters or {})
        if not parameters.get("input_images") and payload.reference_image_ids:
            parameters["input_images"] = compatible_input_specs(payload)
        if payload.model:
            parameters["model"] = payload.model
        config = OpenAICompatibleConfig(library_path=self.library_path).read(parameters.get("compatible_profile_id"))
        parameters["compatible_profile_id"] = config["id"]
        parameters["compatible_profile_name"] = config["display_name"]
        for key, default in (("base_url_mode", "versioned"), ("stream", False), ("partial_images", 0), ("response_format", "auto")):
            parameters.setdefault(key, config.get(key, default))
        from .providers.profiles import protocol, normalize_profile_parameters, execution_identity, queued_target_identity
        selected_protocol = protocol(config)
        preset = config.get('service_preset', 'generic')
        if local_edit:
            if selected_protocol != 'openai_compatible' or preset != 'generic' or not config.get('api_key'):
                raise GenerationJobConflict("局部编辑需要支持遮罩的 OpenAI 兼容 Images 连接。")
            if config.get("model") != payload.model:
                raise GenerationJobConflict("图片模型已更改，请重新打开局部编辑。")
            # An uncomposited streaming preview could show changes outside the selection.
            parameters.update(stream=False, partial_images=0, output_format="png")
        if 'service_preset' in parameters and parameters['service_preset'] != preset:
            raise GenerationJobConflict('Saved recipe service preset differs from the selected connection; explicitly choose a new recipe')
        if preset != 'generic':
            parameters['service_preset'] = preset
        if 'protocol' in parameters and parameters['protocol'] != selected_protocol:
            raise GenerationJobConflict('Saved recipe protocol differs from the selected connection; explicitly choose a new recipe')
        if selected_protocol != 'openai_compatible':
            parameters['protocol'] = selected_protocol
            parameters['protocol_profile_fingerprint'] = execution_identity(config)
        elif queue_metadata is not None:
            queue_metadata['_queued_target'] = queued_target_identity(config)
        parameters = normalize_profile_parameters(parameters, config)
        return payload.model_copy(update={"model": parameters["model"], "parameters": parameters})

    def _restore_compatible_request(self, job: GenerationJobRecord) -> GenerationJobRecord:
        if job.provider != "openai_compatible":
            return job
        from .agent_diagnostics import UNVERIFIED_QUEUE_TARGET
        from .providers.job_runner import missing_queue_binding
        if missing_queue_binding(job, retry=True):
            raise GenerationJobConflict(UNVERIFIED_QUEUE_TARGET)
        parameters = dict(job.parameters or {})
        requested = job.metadata.get("requested", {})
        if isinstance(requested, dict):
            for key in ("model", "quality", "size", "requested_aspect_ratio", "aspect_ratio_prompt_injection", "background", "output_format", "output_compression", "moderation", "compatible_profile_id", "compatible_profile_name", "base_url_mode", "stream", "partial_images", "response_format", "protocol", "provider_options", "service_preset"):
                if key in requested:
                    parameters[key] = requested[key]
        parameters.setdefault("compatible_profile_id", "legacy")
        parameters.setdefault('protocol', 'openai_compatible')
        from .openai_compatible import OpenAICompatibleConfig, OpenAICompatibleError
        try:
            settings = OpenAICompatibleConfig(library_path=self.library_path).read(parameters["compatible_profile_id"])
        except OpenAICompatibleError as exc:
            raise GenerationJobConflict(str(exc)) from None
        model = parameters.get("model") or job.model
        if not model:
            raise GenerationJobConflict("This legacy job has no recorded request model. Use it as a draft and explicitly choose a model before generating.")
        metadata = dict(job.metadata)
        from .providers.profiles import execution_identity, queued_target_identity
        if (parameters['protocol'] != job.parameters.get('protocol', 'openai_compatible')
                or parameters['protocol'] != settings.get('protocol', 'openai_compatible')):
            raise GenerationJobConflict('The saved connection protocol changed; review the current connection before retrying.')
        if parameters['protocol'] == 'openai_compatible':
            current_target = queued_target_identity(settings)
            if metadata.setdefault('_queued_target', current_target) != current_target:
                raise GenerationJobConflict('The saved connection changed; review the current connection and create a new explicit request.')
        elif parameters.get('protocol_profile_fingerprint') != execution_identity(settings):
            raise GenerationJobConflict('The saved native connection changed; review the current connection and create a new explicit request.')
        return job.model_copy(update={"model": model, "parameters": parameters, "metadata": metadata})

    def job_for_image(self, image_id: str) -> GenerationJobRecord:
        with connect(self.library_path) as conn:
            # A later job can share this exact image; its own receipt stays
            # valid without replacing the recipe originally saved to Library.
            row = conn.execute("""
                SELECT * FROM generation_jobs WHERE accepted_image_id=?
                ORDER BY accepted_at IS NULL, accepted_at, created_at, id LIMIT 1
            """, (image_id,)).fetchone()
        if row is None:
            raise KeyError(image_id)
        return self._record_from_row(row)

    def _edit_parent_bytes(self, parent, expected):
        """Read the selected version, never a client-supplied file path."""
        from .generation_result_recovery import MAX_RESULT_BYTES, _read_regular

        rel = Path(parent['result_path'])
        if (not isinstance(expected, str) or not re.fullmatch(r'[a-f0-9]{64}', expected)
                or expected != parent['result_sha256'] or len(rel.parts) != 3 or rel.parts[1] != parent['id']):
            raise GenerationJobConflict("原图版本不匹配，请重新打开局部编辑。")
        try:
            path = resolve_generation_input_image_file(
                self.library_path, parent['result_path'], allowed_roots={GENERATION_RESULT_ROOT})
            return _read_regular(path, MAX_RESULT_BYTES)
        except (OSError, ValueError) as exc:
            raise GenerationJobConflict("原图缺失、已更改或超出大小限制，请重新检查。") from exc

    def _gallery_edit(self, mode, parameters, *, job_id=None, created_files=None):
        """Bind only an explicit Continue editing action to the exact frozen pixels."""
        images = parameters.get("input_images")
        if "local_edit" in parameters and (
                not isinstance(images, list) or len(images) != 1 or not isinstance(images[0], dict)
                or not images[0].get("edit_parent_id")):
            raise GenerationJobConflict("局部编辑必须指定唯一的原始版本。")
        if not isinstance(images, list):
            return {}
        sources = [spec for spec in images if isinstance(spec, dict)
                   and ('edit_parent_id' in spec or 'edit_parent_sha256' in spec)]
        if not sources:
            return {}
        if len(sources) != 1 or sources[0] is not images[0] or mode != 'image_edit':
            raise GenerationJobConflict("请将所选编辑版本保留为第一张参考图。")
        source = sources[0]
        parent_id = source.pop("edit_parent_id", None)
        by_reference = 'edit_parent_sha256' in source
        if not isinstance(parent_id, str) or not parent_id:
            raise GenerationJobConflict("所选编辑版本不完整，请重新选择。")
        if by_reference:
            if (not job_id or "local_edit" not in parameters or source.get('source') != 'generated_result'
                    or source.keys() != {'source', 'edit_parent_sha256'}):
                raise GenerationJobConflict("局部编辑只能引用所选原图，请重新选择。")
        elif (source.get('source') != 'uploaded' or source.get('image_id') or source.get('result_path')
              or not isinstance(source.get('data_url'), str)):
            raise GenerationJobConflict("所选版本的图片信息不完整，请重新选择。")
        with connect(self.library_path) as conn:
            parent = conn.execute("""SELECT id, status, result_path, result_sha256,
                        json_extract(metadata, '$.gallery_edit.root_id') AS root_id
                        FROM generation_jobs WHERE id=?""", (parent_id,)).fetchone()
        if not parent or parent['status'] not in {'succeeded','accepted'} or not parent['result_path']:
            raise GenerationJobConflict("所选编辑版本已不可用，请重新选择。")
        pixels = (self._edit_parent_bytes(parent, source.pop('edit_parent_sha256')) if by_reference
                  else self._inline_bytes(source['data_url']))
        if hashlib.sha256(pixels).hexdigest() != parent['result_sha256']:
            raise GenerationJobConflict("参考图与所选编辑版本不符，请重新选择。")
        source['source_generation_job_id'] = parent_id
        lineage = {'root_id': parent['root_id'] or parent_id, 'parent_id': parent_id}
        if "local_edit" in parameters:
            from .gallery_mask import prepare_mask
            try:
                mask = prepare_mask(pixels, parameters["local_edit"], parameters["size"])
            except ValueError as exc:
                raise GenerationJobConflict(str(exc)) from None
            lineage["mask_sha256"] = hashlib.sha256(mask).hexdigest()
            lineage["parent_sha256"] = parent['result_sha256']
            # Freeze exactly the bytes used to rasterize the mask. Keep the
            # existing inline snapshot format for retries, backup and restore.
            relative = self._persist_reference_bytes(job_id, 0, pixels, created_files)
            source.pop('data_url', None)
            source.update(source='uploaded', result_path=relative, preview_path=relative)
        return {'gallery_edit': lineage}

    def gallery_versions(self, job_id):
        """Return only version navigation fields, including failed branches."""
        with connect(self.library_path) as conn:
            root = conn.execute("""SELECT COALESCE(json_extract(metadata, '$.gallery_edit.root_id'), id)
                                   FROM generation_jobs WHERE id=?""", (job_id,)).fetchone()
            if root is None:
                raise KeyError(job_id)
            return [dict(row) for row in conn.execute("""
                SELECT id, status, json_extract(metadata, '$.gallery_edit.parent_id') AS parent_id
                FROM generation_jobs WHERE id=? OR json_extract(metadata, '$.gallery_edit.root_id')=?
                ORDER BY created_at, generation_group_index, id
            """, (root[0], root[0]))]

    def create_job(self, payload: GenerationJobCreate, *, job_id: str | None = None, connection=None,
                   metadata: dict | None = None, submission=None) -> GenerationJobRecord:
        if "local_edit" in payload.parameters and submission is None:
            raise GenerationJobConflict("局部编辑需要提交标识。")
        metadata = dict(metadata or {})
        payload = self._freeze_compatible_request(payload, queue_metadata=metadata)
        if payload.source_item_id:
            self.items.get_item(payload.source_item_id)
        parameters = _sanitize_compatible_enqueue_parameters(payload.parameters) if payload.provider == "openai_compatible" else sanitize_generation_parameters(payload.parameters)
        input_images = parameters.get("input_images")
        input_limit = GENERATION_INPUT_LIMITS.get(payload.provider, MAX_GENERATION_INPUT_IMAGES)
        if isinstance(input_images, list) and len(input_images) > input_limit:
            raise GenerationJobConflict(f"Generation edit supports up to {input_limit} input images")
        job_id = job_id or new_id("gen")
        self._verify_recipe_uploads(parameters)
        # Agent-owned transactions manage their own lifetime. A standalone job
        # can compensate only a fresh, unregistered directory that it owns.
        root = self.library_path / GENERATION_REFERENCE_ROOT / job_id
        created_files = {} if connection is None and not os.path.lexists(root) else None
        try:
            metadata.update(self._gallery_edit(payload.mode, parameters, job_id=job_id, created_files=created_files))
            return self._insert_job(payload, job_id, parameters, metadata, connection, submission, created_files)
        except Exception:
            if created_files:
                self._cleanup_uncommitted_job(job_id, created_files)
            raise

    def _cleanup_uncommitted_job(self, job_id: str, created_files: dict[Path, str]) -> None:
        # Commit can succeed even if the following read fails. If ownership
        # cannot be proved, leave the originals in place for inspection.
        try:
            root = resolve_library_storage_path(self.library_path, Path(GENERATION_REFERENCE_ROOT) / job_id)
            if (root != self.library_path.resolve() / GENERATION_REFERENCE_ROOT / job_id
                    or not root.is_dir() or not re.fullmatch(r'gen_[a-f0-9]{16}', job_id)):
                return
            with connect(self.library_path) as conn:
                conn.execute("BEGIN IMMEDIATE")
                if conn.execute("SELECT 1 FROM generation_jobs WHERE id=?", (job_id,)).fetchone():
                    return
                for path, digest in created_files.items():
                    if (path.parent == root and not path.is_symlink() and path.is_file()
                            and _file_sha256(path) == digest):
                        path.unlink()
                with suppress(OSError):
                    root.rmdir()
        except (OSError, sqlite3.Error, ValueError):
            logger.warning("Unconfirmed reference cleanup deferred for %s", job_id)

    def _insert_job(self, payload, job_id, parameters, metadata, connection, submission, created_files):
        prepared_parameters, library_reference_ids = self._prepare_library_reference_inputs(
            job_id, parameters, created_files=created_files)
        prepared_parameters, reference_image_copies = self._prepare_reference_input_clones(
            job_id, prepared_parameters, persist_inline=payload.provider == "openai_compatible",
            created_files=created_files)
        prepared_parameters = sanitize_generation_parameters(prepared_parameters)
        metadata = {**(metadata or {}), **({"reference_image_copies": reference_image_copies} if reference_image_copies else {})}
        timestamp = now()
        with (nullcontext(connection) if connection is not None else connect(self.library_path)) as conn:
            if submission is not None:
                submission.record(conn, job_id)
            if "local_edit" in prepared_parameters:
                # The receipt owns the write transaction. A discard while
                # preparing the mask must win before this job can be queued.
                edit = metadata['gallery_edit']
                if not conn.execute("""
                    SELECT 1 FROM generation_jobs WHERE id=? AND status IN ('succeeded','accepted')
                    AND result_path IS NOT NULL AND result_sha256=?
                """, (edit['parent_id'], edit['parent_sha256'])).fetchone():
                    raise GenerationJobConflict("原图版本已变更，请重新打开局部编辑。")
            created = conn.execute(
                """
                INSERT INTO generation_jobs(
                    id, source_item_id, mode, provider, model, status, prompt_language,
                    prompt_text, edited_prompt_text, reference_image_ids, parameters,
                    metadata, created_at, updated_at
                ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                """,
                (
                    job_id,
                    payload.source_item_id,
                    payload.mode,
                    payload.provider,
                    payload.model,
                    "queued",
                    payload.prompt_language,
                    payload.prompt_text,
                    payload.edited_prompt_text,
                    _to_json(library_reference_ids or payload.reference_image_ids),
                    _to_json(prepared_parameters),
                    _to_json(metadata),
                    timestamp,
                    timestamp,
                ),
            )
            if created.rowcount != 1:
                raise GenerationJobConflict("Generation job was not recorded")
            # Materialize the response before commit. A second connection here
            # could fail after the durable receipt but before the queue wake.
            result = self._job_in_transaction(conn, job_id)
            _remember_queue_start(self.library_path, job_id)
            if connection is None:
                conn.commit()
            return result

    def _prepare_library_reference_inputs(self, job_id: str, parameters: dict, *,
                                          created_files: dict[Path, str] | None = None) -> tuple[dict, list[str]]:
        prepared = dict(parameters or {})
        raw_images = prepared.get("input_images")
        if not isinstance(raw_images, list):
            return prepared, []
        library_reference_ids: list[str] = []
        input_specs = []
        for raw in raw_images:
            if not isinstance(raw, dict):
                input_specs.append(raw)
                continue
            spec = dict(raw)
            # The caller may be replaying an old recipe. Only the bytes
            # actually frozen for this job can supply its integrity record.
            spec.pop("frozen_sha256", None)
            image_id = spec.get("image_id")
            if spec.get("data_url") and (image_id or spec.get("result_path") or spec.get("source") == "library"):
                raise GenerationJobConflict("Choose one reference source per image before generating")
            if spec.get("source") == "library" or image_id:
                if not isinstance(image_id, str) or not image_id:
                    raise GenerationJobConflict("Library generation reference requires image_id")
                try:
                    image = self.items.get_image(image_id)
                except KeyError as exc:
                    preserved_result_path = spec.get("result_path")
                    if isinstance(preserved_result_path, str) and preserved_result_path:
                        # Authenticate the original copy in the common reference
                        # path below before deriving a new job's frozen digest.
                        if Path(preserved_result_path).parts[:1] != (GENERATION_REFERENCE_ROOT,):
                            raise GenerationJobConflict("Library reference must use a preserved copy")
                        input_specs.append(spec)
                        continue
                    raise GenerationJobConflict("Library generation reference image not found") from exc
                source_path, _ = resolve_generation_input_image_path(
                    self.library_path,
                    image.original_path,
                    allowed_roots={"originals"},
                )
                data = source_path.read_bytes()
                sha = hashlib.sha256(data).hexdigest()
                if image.file_sha256 and image.file_sha256.lower() != sha:
                    raise GenerationJobConflict("Library reference does not match its registered SHA-256")
                suffix = Path(image.original_path).suffix.lower()
                if suffix not in {".png", ".jpg", ".jpeg", ".webp", ".gif"}:
                    suffix = ".png"
                copied_rel = Path(GENERATION_REFERENCE_ROOT) / job_id / f"from-library-{image.id}-{sha[:12]}{suffix}"
                copied_path = resolve_generation_write_path(
                    self.library_path,
                    copied_rel.as_posix(),
                    allowed_root=GENERATION_REFERENCE_ROOT,
                )
                copied_path.parent.mkdir(parents=True, exist_ok=True)
                if copied_path.exists() and hashlib.sha256(copied_path.read_bytes()).hexdigest() != sha:
                    raise GenerationJobConflict("Reference clone path collision")
                if not copied_path.exists():
                    _atomic_write_bytes(copied_path, data)
                    if created_files is not None:
                        created_files[copied_path] = sha
                spec.update({
                    "source": "library",
                    "image_id": image.id,
                    "source_item_id": image.item_id,
                    "role": image.role,
                    "name": str(spec.get("name") or f"Library image {len(library_reference_ids) + 1}"),
                    "source_original_path": image.original_path,
                    "result_path": copied_rel.as_posix(),
                    "preview_path": copied_rel.as_posix(),
                    "cloned_from_library": True,
                    "frozen_sha256": sha,
                })
                library_reference_ids.append(image.id)
            input_specs.append(spec)
        prepared["input_images"] = input_specs
        return prepared, library_reference_ids

    def resolve_library_reference(self, image_id: str, *, include_trashed: bool = False):
        try:
            image = self.items.get_image(image_id, include_trashed=include_trashed)
        except KeyError as exc:
            raise GenerationJobConflict("Library generation reference image not found") from exc
        path, mime_type = resolve_generation_input_image_path(
            self.library_path,
            image.original_path,
            allowed_roots={"originals"},
        )
        return image, path, mime_type

    def read_library_reference(self, image_id: str, *, include_trashed: bool = False):
        """Legacy ID-only inputs have no snapshot. Verify the exact bytes used."""
        image, path, mime = self.resolve_library_reference(image_id, include_trashed=include_trashed)
        data = path.read_bytes()
        if image.file_sha256 and image.file_sha256.lower() != hashlib.sha256(data).hexdigest():
            raise GenerationJobConflict("Library reference does not match its registered SHA-256")
        return image, data, mime

    def _is_generation_result_path(self, value: str) -> bool:
        path = Path(value)
        return (
            not path.is_absolute()
            and ".." not in path.parts
            and len(path.parts) >= 3
            and path.parts[0] == GENERATION_RESULT_ROOT
        )

    def _clone_generation_result_input(
        self, *, job_id: str, result_path: str, name: str | None = None,
        discarded_source: GenerationJobRecord | None = None,
        retry_of: str | None = None,
        created_files: dict[Path, str] | None = None,
    ) -> tuple[str, dict] | None:
        if not self._is_generation_result_path(result_path):
            return None
        source_rel = Path(result_path)
        source_abs, _ = resolve_generation_input_image_path(
            self.library_path,
            result_path,
            allowed_roots={GENERATION_RESULT_ROOT},
        )
        try:
            data = source_abs.read_bytes()
        except FileNotFoundError as exc:
            raise GenerationJobConflict("Generation reference source image is missing") from exc
        sha = hashlib.sha256(data).hexdigest()
        suffix = source_rel.suffix.lower() or Path(name or "reference.png").suffix.lower() or ".png"
        if suffix not in {".png", ".jpg", ".jpeg", ".webp", ".gif"}:
            suffix = ".png"
        source_job_id = source_rel.parts[1]
        if discarded_source is not None:
            # Discard claims the row before repairing legacy references.
            # Only this internal path may read a result after that transition.
            if discarded_source.id != source_job_id or discarded_source.result_path != result_path:
                raise GenerationJobConflict("Discarded result identity changed")
            expected = discarded_source.result_sha256 or discarded_source.metadata.get("discarded_result_sha256")
        else:
            with connect(self.library_path) as conn:
                owner = conn.execute("""
                    SELECT result_sha256 FROM generation_jobs WHERE id=? AND result_path=?
                    AND status IN ('succeeded', 'accepted')
                """, (source_job_id, source_rel.as_posix())).fetchone()
                if owner is None and retry_of:
                    # A legacy failed job can still point at the old path while
                    # discard is repairing its references. Only copy the exact
                    # registered bytes for this existing downstream binding.
                    owner = conn.execute("""
                        SELECT json_extract(metadata, '$.discarded_result_sha256') AS result_sha256
                        FROM generation_jobs WHERE id=? AND status='discarded'
                        AND json_extract(metadata, '$.discard_repair_pending')=1
                        AND json_extract(metadata, '$.discarded_result_path')=?
                        AND json_extract(metadata, '$.discarded_result_sha256')=?
                        AND EXISTS (
                            SELECT 1 FROM generation_jobs d, json_each(d.parameters, '$.input_images') ref
                            WHERE d.id=? AND d.status='failed' AND ref.type='object'
                            AND json_extract(ref.value, '$.result_path')=?
                        )
                    """, (source_job_id, source_rel.as_posix(), sha, retry_of, result_path)).fetchone()
            if owner is None:
                raise GenerationJobConflict("Generation input image is not a registered result")
            expected = owner["result_sha256"]
        if expected is not None and sha != expected:
            raise GenerationJobConflict("Generation input image does not match its registered SHA-256")
        dest_rel = Path(GENERATION_REFERENCE_ROOT) / job_id / f"from-{source_job_id}-{sha[:12]}{suffix}"
        dest_abs = resolve_generation_write_path(
            self.library_path,
            dest_rel.as_posix(),
            allowed_root=GENERATION_REFERENCE_ROOT,
        )
        dest_abs.parent.mkdir(parents=True, exist_ok=True)
        existed = dest_abs.exists()
        if not existed or hashlib.sha256(dest_abs.read_bytes()).hexdigest() != sha:
            # Repair a partial deterministic copy, but never claim an existing
            # path as a new file for compensation.
            _atomic_write_bytes(dest_abs, data)
            if not existed and created_files is not None:
                created_files[dest_abs] = sha
        copy_meta = {
            "source_generation_job_id": source_job_id,
            "source_result_path": source_rel.as_posix(),
            "copied_path": dest_rel.as_posix(),
            "sha256": sha,
        }
        return dest_rel.as_posix(), copy_meta

    def _authenticate_preserved_copy(self, spec: dict, path: Path) -> str:
        relative = Path(spec["result_path"])
        data = path.read_bytes()
        with connect(self.library_path) as conn:
            owner = conn.execute(
                "SELECT parameters, metadata FROM generation_jobs WHERE id=?", (relative.parts[1],)
            ).fetchone()
            # A case-insensitive volume can preserve the caller's spelling
            # even after resolve(). Never lose the owner by varying a job ID.
            if owner is None and relative.parts[1] != relative.parts[1].lower():
                if conn.execute("SELECT 1 FROM generation_jobs WHERE id=?", (relative.parts[1].lower(),)).fetchone():
                    raise GenerationJobConflict("Reference owner differs from its registered spelling")
        digest = hashlib.sha256(data).hexdigest()
        metadata = _from_json(owner["metadata"], {}) if owner is not None else {}
        matched = False
        if owner is not None:
            original = _from_json(owner["parameters"], {}).get("input_images")
            for entry in original if isinstance(original, list) else ():
                if (isinstance(entry, dict) and isinstance(entry.get("result_path"), str)
                        and Path(entry["result_path"]).as_posix().casefold() == relative.as_posix().casefold()):
                    matched = True
                    if not _matches_reference_digests(metadata, entry, data, self.library_path):
                        raise GenerationJobConflict("Frozen reference image changed; reselect the original image")
        # Legacy copies may only carry a copy receipt or a full hash in the
        # filename. A digest supplied by a client never authenticates the file.
        if matched:
            if "frozen_sha256" in spec and spec["frozen_sha256"] != digest:
                raise GenerationJobConflict("Frozen reference image changed")
            return digest
        if relative.name.lower().startswith("from-library-") and "frozen_sha256" not in spec:
            raise GenerationJobConflict("Cannot verify the saved Library copy; reselect the original image")
        if not _matches_reference_digests(metadata, spec, data, self.library_path):
            raise GenerationJobConflict("Frozen reference image changed")
        return digest

    def _prepare_reference_input_clones(self, job_id: str, parameters: dict, *, persist_inline: bool = False,
                                        created_files: dict[Path, str] | None = None,
                                        retry_of: str | None = None) -> tuple[dict, list[dict]]:
        prepared = dict(parameters or {})
        raw_images = prepared.get("input_images")
        if not isinstance(raw_images, list):
            return prepared, []
        cloned_specs = []
        copy_metadata = []
        for index, raw in enumerate(raw_images):
            if not isinstance(raw, dict):
                cloned_specs.append(raw)
                continue
            spec = dict(raw)
            if persist_inline and spec.get("source") != "library" and isinstance(spec.get("data_url"), str):
                spec["result_path"] = self._persist_inline_reference(job_id, index, spec["data_url"], created_files)
                spec["preview_path"] = spec["result_path"]
                del spec["data_url"]
            result_path = spec.get("result_path")
            if isinstance(result_path, str) and result_path:
                clone = self._clone_generation_result_input(job_id=job_id, result_path=result_path,
                                                            name=str(spec.get("name") or ""), retry_of=retry_of,
                                                            created_files=created_files)
                if clone is not None:
                    copied_path, meta = clone
                    spec["result_path"] = copied_path
                    if spec.get("preview_path") == result_path:
                        spec["preview_path"] = copied_path
                    spec["source_result_path"] = result_path
                    spec["source_generation_job_id"] = meta["source_generation_job_id"]
                    spec["cloned_from_generation_result"] = True
                    spec["frozen_sha256"] = meta["sha256"]
                    copy_metadata.append(meta)
                else:
                    path, _ = resolve_generation_input_image_path(self.library_path, result_path)
                    # Persist the same relative spelling used by backup manifests.
                    spec["result_path"] = Path(result_path).as_posix()
                    if spec.get("preview_path") == result_path:
                        spec["preview_path"] = spec["result_path"]
                    # Newly captured inputs have just been verified. Agent
                    # assets use their own immutable task-scoped identities.
                    owner = Path(result_path).parts[1]
                    if owner.casefold() == "agent" and owner != "agent":
                        raise GenerationJobConflict("Reference owner differs from its registered spelling")
                    if owner == "agent" and retry_of:
                        # Do this before discarding the only successful image.
                        data = path.read_bytes()
                        if not _matches_reference_digests({}, spec, data, self.library_path):
                            raise GenerationJobConflict("Frozen Agent reference image changed")
                        spec["frozen_sha256"] = hashlib.sha256(data).hexdigest()
                    elif owner not in (job_id, "agent"):
                        spec["frozen_sha256"] = self._authenticate_preserved_copy(spec, path)
            cloned_specs.append(spec)
        prepared["input_images"] = cloned_specs
        return prepared, copy_metadata

    @staticmethod
    def _inline_bytes(data_url: str) -> bytes:
        header, separator, encoded = data_url.partition(",")
        if not separator or not header.startswith("data:image/") or ";base64" not in header:
            raise GenerationJobConflict("Generation edit input image must be a data URL image")
        try:
            return base64.b64decode(encoded, validate=True)
        except (binascii.Error, ValueError) as exc:
            raise GenerationJobConflict("Generation edit input image contains invalid image data") from exc

    def _persist_inline_reference(self, job_id: str, index: int, data_url: str,
                                  created_files: dict[Path, str] | None = None) -> str:
        return self._persist_reference_bytes(job_id, index, self._inline_bytes(data_url), created_files)

    def _persist_reference_bytes(self, job_id: str, index: int, data: bytes,
                                 created_files: dict[Path, str] | None) -> str:
        fmt, _, _ = _validate_storeable_image_bytes(data)
        suffix = {"PNG": "png", "JPEG": "jpg", "WEBP": "webp", "GIF": "gif"}.get(fmt, "png")
        digest = hashlib.sha256(data).hexdigest()
        relative = f"{GENERATION_REFERENCE_ROOT}/{job_id}/input-{index}-{digest}.{suffix}"
        target = resolve_generation_write_path(self.library_path, relative, allowed_root=GENERATION_REFERENCE_ROOT)
        target.parent.mkdir(parents=True, exist_ok=True)
        if target.exists():
            if hashlib.sha256(target.read_bytes()).hexdigest() != digest:
                raise GenerationJobConflict("Reference snapshot path collision")
        else:
            _atomic_write_bytes(target, data)
            if created_files is not None:
                created_files[target] = digest
        return relative

    @staticmethod
    def _recipe_slots(job: GenerationJobRecord) -> list:
        """Use the same slot order for presentation and replay, including legacy copy receipts."""
        inputs = job.parameters.get("input_images")
        if not isinstance(inputs, list) or not inputs:
            copies = (job.metadata or {}).get("reference_image_copies")
            copies = copies if isinstance(copies, list) else []
            reference_ids = job.reference_image_ids or []
            inputs = []
            for index in range(max(len(copies), len(reference_ids))):
                copy = copies[index] if index < len(copies) else None
                # Retain each original slot even when its snapshot has disappeared.
                # Never use the generated output as a replacement reference.
                if isinstance(copy, dict) and isinstance(copy.get("copied_path"), str):
                    inputs.append({"name": f"Reference {index + 1}", "result_path": copy["copied_path"]})
                elif index < len(reference_ids):
                    inputs.append({"name": f"Reference {index + 1}", "source": "library", "image_id": reference_ids[index]})
                else:
                    inputs.append({"name": f"Reference {index + 1}"})
        return inputs

    def _verify_recipe_uploads(self, parameters: dict) -> None:
        """Browser-decoded recipe images still belong to their original task and slot."""
        originals = {}
        for spec in parameters.get("input_images") or []:
            if not isinstance(spec, dict) or not ("recipe_job_id" in spec or "recipe_input_index" in spec):
                continue
            job_id = spec.pop("recipe_job_id", None)
            index = spec.pop("recipe_input_index", None)
            if (not isinstance(job_id, str) or not job_id or type(index) is not int or index < 0
                    or spec.get("source") != "uploaded" or not isinstance(spec.get("data_url"), str)
                    or spec.get("image_id") or spec.get("result_path") or "edit_parent_id" in spec):
                raise GenerationJobConflict("配方参考图来源不完整，请重新选择。")
            try:
                if job_id not in originals:
                    job = self.get_job(job_id)
                    originals[job_id] = (job, self._recipe_slots(job))
                job, slots = originals[job_id]
                if index >= len(slots) or not isinstance(slots[index], dict):
                    raise GenerationJobConflict("配方参考图位置无效，请重新选择。")
                original = slots[index]
                data = self._inline_bytes(spec["data_url"])
                path = original.get("result_path")
                if original.get("source") != "library" and isinstance(original.get("data_url"), str):
                    # These legacy requests used inline bytes even with a stale path.
                    valid = data == self._inline_bytes(original["data_url"])
                elif isinstance(path, str) and path:
                    local = resolve_generation_input_image_file(self.library_path, path)
                    digest = hashlib.sha256(data).hexdigest()
                    if self._is_generation_result_path(path):
                        owner = self.get_job(Path(path).parts[1])
                        valid = owner.result_path == path and owner.result_sha256 == digest and _file_sha256(local) == digest
                    else:
                        valid = frozen_reference_matches(job, original, data, library_path=self.library_path)
                        # A legacy slot can point into a different job's snapshots.
                        # Its owner may have the only surviving full digest.
                        if Path(path).parts[1] not in (job_id, "agent"):
                            valid = valid and self._authenticate_preserved_copy(original, local) == digest
                        else:
                            valid = valid and _file_sha256(local) == digest
                elif original.get("source") == "library" and original.get("image_id"):
                    _, pixels, _ = self.read_library_reference(original["image_id"])
                    valid = pixels == data
                else:
                    valid = False
            except (KeyError, OSError, ValueError):
                valid = False
            if not valid:
                raise GenerationJobConflict("配方参考图缺失或已改变，请重新选择图片。")

    def prepare_recipe_references(self, job: GenerationJobRecord) -> GenerationJobRecord:
        """Expose durable originals for legacy inline inputs without revealing data URLs.

        Only API recipe presentation uses this lazy repair; ordinary repository reads
        remain read-only. Missing/broken slots are retained so clients block replay.
        """
        parameters = dict(job.parameters or {})
        inputs = self._recipe_slots(job)
        if not inputs:
            return job
        repaired = []
        for index, raw in enumerate(inputs):
            spec = dict(raw) if isinstance(raw, dict) else raw
            if isinstance(spec, dict) and not spec.get("result_path") and spec.get("source") == "library" and spec.get("image_id"):
                try:
                    resolved, _ = self._prepare_library_reference_inputs(job.id, {"input_images": [spec]})
                    spec = resolved["input_images"][0]
                except (GenerationJobConflict, OSError, ValueError):
                    pass
            if isinstance(spec, dict) and spec.get("source") != "library" and isinstance(spec.get("data_url"), str):
                # Inline bytes are the provider's actual source for this shape;
                # an invalid inline image must not fall back to a different path.
                spec.pop("result_path", None)
                spec.pop("preview_path", None)
                try:
                    spec["result_path"] = self._persist_inline_reference(job.id, index, spec["data_url"])
                    spec["preview_path"] = spec["result_path"]
                except (GenerationJobConflict, OSError, ValueError):
                    pass
            repaired.append(spec)
        parameters["input_images"] = repaired
        return job.model_copy(update={"parameters": parameters})

    def get_job(self, job_id: str) -> GenerationJobRecord:
        with connect(self.library_path) as conn:
            return self._job_in_transaction(conn, job_id)

    def _job_in_transaction(self, conn, job_id: str) -> GenerationJobRecord:
        row = conn.execute("SELECT * FROM generation_jobs WHERE id=?", (job_id,)).fetchone()
        if row is None:
            raise KeyError(job_id)
        return self._record_from_row(row, connection=conn)

    def get_generation_set(self, generation_group_id: str, *, original_only=False) -> GenerationJobSetRecord:
        with connect(self.library_path) as conn:
            return self._set_in_transaction(conn, generation_group_id, original_only=original_only)

    def _set_in_transaction(self, conn, generation_group_id, *, original_only=False) -> GenerationJobSetRecord:
        group = conn.execute(
            "SELECT * FROM generation_sets WHERE generation_group_id=?",
            (generation_group_id,),
        ).fetchone()
        if group is None:
            raise KeyError(generation_group_id)
        rows = conn.execute(
            "SELECT * FROM generation_jobs WHERE generation_group_id=? ORDER BY generation_group_index ASC",
            (generation_group_id,),
        ).fetchall()
        if original_only:
            rows = [row for row in rows if not _from_json(row["metadata"], {}).get("retry_of_generation_job_id")]
            if [row["generation_group_index"] for row in rows] != list(range(1, group["total"] + 1)):
                raise GenerationJobConflict("The original generation set is incomplete")
        return self._generation_set_from_rows(group, rows)

    def cancel_generation_set(self, generation_group_id: str) -> GenerationJobSetRecord:
        timestamp = now()
        with connect(self.library_path) as conn:
            group = conn.execute(
                "SELECT * FROM generation_sets WHERE generation_group_id=?",
                (generation_group_id,),
            ).fetchone()
            if group is None:
                raise KeyError(generation_group_id)
            conn.execute(
                """
                UPDATE generation_jobs
                SET status='cancelled', cancelled_at=?, completed_at=?, updated_at=?
                WHERE generation_group_id=? AND status IN ('queued', 'running')
                """,
                (timestamp, timestamp, timestamp, generation_group_id),
            )
            conn.execute(
                "UPDATE generation_sets SET updated_at=? WHERE generation_group_id=?",
                (timestamp, generation_group_id),
            )
            conn.commit()
        result = self.get_generation_set(generation_group_id)
        for job in result.jobs:
            if job.status == "cancelled":
                self.clear_stream_preview(job.id)
        return self.get_generation_set(generation_group_id)

    @staticmethod
    def _current_generation_set_records(records: list[dict]) -> list[dict]:
        records_by_id = {record["id"]: record for record in records}
        valid_replacements: dict[str, str] = {}
        for record in records:
            replacement_id = record["metadata"].get("retried_by_generation_job_id")
            if (
                record["status"] not in {"failed", "discarded"}
                or not isinstance(replacement_id, str)
                or not record["generation_group_id"]
                or not isinstance(record["generation_group_index"], int)
                or record["generation_group_index"] < 1
            ):
                continue
            replacement = records_by_id.get(replacement_id)
            if (
                replacement is None
                or replacement["metadata"].get("retry_of_generation_job_id") != record["id"]
                or replacement["generation_group_id"] != record["generation_group_id"]
                or replacement["generation_group_index"] != record["generation_group_index"]
            ):
                continue
            valid_replacements[record["id"]] = replacement["id"]

        superseded_ids: set[str] = set()
        for record_id in valid_replacements:
            chain: set[str] = set()
            current_id = record_id
            while current_id in valid_replacements:
                if current_id in chain:
                    chain.clear()
                    break
                chain.add(current_id)
                current_id = valid_replacements[current_id]
            superseded_ids.update(chain)
        return [record for record in records if record["id"] not in superseded_ids]

    def _generation_set_from_rows(self, group, rows, *, include_jobs: bool = True) -> GenerationJobSetRecord:
        counts = {status: 0 for status in ("queued", "running", "succeeded", "failed", "accepted", "discarded", "cancelled")}
        # Summaries need only identity, status and retry links. In particular,
        # never decode inline input images merely to count a batch's states.
        states = [dict(row) for row in rows]
        for state in states:
            metadata = _from_json(state.get("metadata"), {})
            state["metadata"] = metadata if isinstance(metadata, dict) else {}
        for record in self._current_generation_set_records(states):
            counts[record["status"]] = counts.get(record["status"], 0) + 1
        total = int(group["total"])
        completed = counts["succeeded"] + counts["failed"] + counts["accepted"] + counts["discarded"] + counts["cancelled"]
        return GenerationJobSetRecord(
            generation_group_id=group["generation_group_id"],
            provider=group["provider"],
            created_at=group["created_at"],
            total=total,
            queued=counts["queued"],
            running=counts["running"],
            succeeded=counts["succeeded"],
            failed=counts["failed"],
            accepted=counts["accepted"],
            discarded=counts["discarded"],
            cancelled=counts["cancelled"],
            completed=completed,
            remaining=max(0, total - completed),
            jobs=[self._record_from_row(row) for row in rows] if include_jobs else [],
        )

    @staticmethod
    def _rows_by_ids(conn, job_ids: list[str]) -> list[sqlite3.Row]:
        """Fetch only the requested recipes, once each and in caller order."""
        ids = list(dict.fromkeys(job_ids))
        by_id = {}
        for start in range(0, len(ids), 500):
            batch = ids[start:start + 500]
            rows = conn.execute(
                f"SELECT * FROM generation_jobs WHERE id IN ({','.join('?' for _ in batch)})",
                batch,
            ).fetchall()
            by_id.update((row["id"], row) for row in rows)
        return [by_id[job_id] for job_id in ids if job_id in by_id]

    def records_by_ids(self, conn, job_ids: list[str]) -> dict[str, GenerationJobRecord]:
        return {row["id"]: self._record_from_row(row, connection=conn)
                for row in self._rows_by_ids(conn, job_ids)}

    def list_jobs(
        self,
        *,
        status: str | None = None,
        statuses: list[str] | None = None,
        source_item_id: str | None = None,
        limit: int = 100,
        offset: int = 0,
        gallery: bool = False,
        gallery_revision: str | None = None,
    ) -> GenerationJobList:
        conditions = []
        params: list[object] = []
        if status is not None and statuses is not None:
            raise ValueError("Use either status or statuses, not both")
        if status:
            conditions.append("status=?")
            params.append(status)
        elif statuses:
            conditions.append(f"status IN ({','.join('?' for _ in statuses)})")
            params.extend(statuses)
        if source_item_id is not None:
            conditions.append("source_item_id=?")
            params.append(source_item_id)
        where = f"WHERE {' AND '.join(conditions)}" if conditions else ""
        with connect(self.library_path) as conn:
            # Counts, page identity, recipes and retry parents must agree even
            # when the queue is committing results during the read.
            conn.execute("BEGIN")
            total = conn.execute(f"SELECT COUNT(*) FROM generation_jobs {where}", params).fetchone()[0]
            status_rows = conn.execute(
                "SELECT status, COUNT(*) AS count FROM generation_jobs GROUP BY status"
            ).fetchall()
            status_counts = {row["status"]: int(row["count"]) for row in status_rows}
            # Select/sort only IDs before reading large recipe records. Sorting
            # full rows spills historical inline image payloads into SQLite's
            # temporary sorter, even when the requested page is very small.
            # Without a filter, sorting text IDs reads the entire recipe table.
            # Existing indexes cover created_at and rowid. Resolve IDs only
            # for the resulting page and explicitly restore the same tie order.
            page_sql = (
                f"SELECT id FROM generation_jobs {where} ORDER BY created_at DESC, rowid LIMIT ? OFFSET ?"
                if where else
                """SELECT id FROM generation_jobs WHERE rowid IN (
                       SELECT rowid FROM generation_jobs ORDER BY created_at DESC, rowid LIMIT ? OFFSET ?
                   ) ORDER BY created_at DESC, rowid"""
            )
            page_ids = [row["id"] for row in conn.execute(
                page_sql, (*params, limit + 1 if gallery else limit, offset),
            ).fetchall()]
            # An item may enter and another leave a filter between two GETs,
            # keeping all counts identical. Check continuity with one ID only.
            next_id = page_ids.pop() if gallery and len(page_ids) > limit else None
            rows = self._rows_by_ids(conn, page_ids)
            if gallery:
                revision, order, changed = gallery_delta(
                    rows, revision=gallery_revision, library=self.library_path, status=status,
                    statuses=statuses, source_item_id=source_item_id, offset=offset,
                )
                return GenerationGalleryPage(
                    jobs=[self._record_from_row(row, connection=conn) for row in changed],
                    gallery_revision=revision, gallery_order=order, gallery_next_id=next_id, total=total,
                    limit=limit, offset=offset, status_counts=status_counts,
                )
            page_group_ids = list(dict.fromkeys(
                row["generation_group_id"] for row in rows if row["generation_group_id"]
            ))
            visibility = []
            summary_params: list[object] = []
            if status is None and not statuses:
                source_filter = " AND jobs.source_item_id=?" if source_item_id is not None else ""
                # Find active groups once using the status index, even for the
                # one-row queue preview. Don't probe every historical batch.
                visibility.append(
                    "sets.generation_group_id IN ("
                    "SELECT jobs.generation_group_id FROM generation_jobs AS jobs "
                    "WHERE jobs.status IN ('queued', 'running')"
                    f"{source_filter}"
                    ")"
                )
                if source_item_id is not None:
                    summary_params.append(source_item_id)
            if page_group_ids:
                visibility.append(f"sets.generation_group_id IN ({','.join('?' for _ in page_group_ids)})")
                summary_params.extend(page_group_ids)
            if visibility:
                set_rows = conn.execute(
                    f"""
                    SELECT
                        sets.generation_group_id,
                        sets.provider,
                        sets.created_at,
                        sets.total
                    FROM generation_sets AS sets
                    WHERE {' OR '.join(visibility)}
                    ORDER BY sets.created_at DESC, sets.rowid
                    """,
                    summary_params,
                ).fetchall()
                summary_group_ids = [row["generation_group_id"] for row in set_rows]
                if summary_group_ids:
                    set_job_rows = []
                    for start in range(0, len(summary_group_ids), 500):
                        group_id_chunk = summary_group_ids[start:start + 500]
                        group_job_params: list[object] = list(group_id_chunk)
                        group_job_filter = ""
                        if source_item_id is not None:
                            group_job_filter = " AND source_item_id=?"
                            group_job_params.append(source_item_id)
                        set_job_rows.extend(conn.execute(
                            f"""
                            SELECT id, status, generation_group_id, generation_group_index, metadata
                            FROM generation_jobs
                            WHERE generation_group_id IN ({','.join('?' for _ in group_id_chunk)})
                            {group_job_filter}
                            ORDER BY generation_group_id, generation_group_index ASC, created_at ASC
                            """,
                            group_job_params,
                        ).fetchall())
                else:
                    set_job_rows = []
            else:
                set_rows = []
                set_job_rows = []
            jobs = [self._record_from_row(row, connection=conn) for row in rows]
        set_jobs_by_group: dict[str, list[object]] = {}
        for row in set_job_rows:
            set_jobs_by_group.setdefault(row["generation_group_id"], []).append(row)
        generation_sets = [
            self._generation_set_from_rows(
                row,
                set_jobs_by_group.get(row["generation_group_id"], []),
                include_jobs=False,
            )
            for row in set_rows
        ]
        return GenerationJobList(
            jobs=jobs,
            total=total,
            limit=limit,
            offset=offset,
            status_counts=status_counts,
            generation_sets=generation_sets,
            provider_queue_states=self.list_provider_queue_states(),
        )

    def _remove_stream_preview_files(self, job_id: str, *, keep: str | None = None) -> bool:
        # Only these reserved transient filenames belong to this feature. Never
        # follow metadata-provided paths or remove a whole result directory.
        removed = True
        for extension in ("png", "jpg", "webp"):
            relative = Path(GENERATION_RESULT_ROOT) / job_id / STREAM_PREVIEW_DIRECTORY / f"image.{extension}"
            if relative.as_posix() == keep:
                continue
            try:
                path = resolve_generation_write_path(self.library_path, relative.as_posix(), allowed_root=GENERATION_RESULT_ROOT)
                path.unlink(missing_ok=True)
            except (OSError, GenerationJobConflict):
                # A locked preview must not turn a completed paid request into
                # a failed job. Terminal metadata remains available for cleanup.
                removed = False
        return removed

    def stage_stream_preview(self, job_id: str, data: bytes, metadata: dict | None = None) -> None:
        """Replace a running job's transient preview without publishing a result."""
        if not data or len(data) > STREAM_PREVIEW_MAX_BYTES:
            raise GenerationJobConflict("Generation stream preview exceeds the image size limit")
        _validate_storeable_image_bytes(data)
        with Image.open(BytesIO(data)) as image:
            image.load()
            width, height = image.size
            extension = {"PNG": "png", "JPEG": "jpg", "WEBP": "webp"}.get(image.format or "")
        if extension is None:
            raise GenerationJobConflict("Generation stream preview format is unsupported")
        index = (metadata or {}).get("partial_image_index", 0)
        if not isinstance(index, int) or isinstance(index, bool) or not 0 <= index <= 3:
            raise GenerationJobConflict("Generation stream preview index is invalid")
        relative = Path(GENERATION_RESULT_ROOT) / job_id / STREAM_PREVIEW_DIRECTORY / f"image.{extension}"
        # A transaction serializes preview updates with cancellation/completion.
        # Late callbacks never write another preview after a terminal transition.
        with connect(self.library_path) as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute("SELECT status, metadata FROM generation_jobs WHERE id=?", (job_id,)).fetchone()
            if row is None:
                raise KeyError(job_id)
            if row["status"] != "running":
                return
            path = resolve_generation_write_path(self.library_path, relative.as_posix(), allowed_root=GENERATION_RESULT_ROOT)
            path.parent.mkdir(parents=True, exist_ok=True)
            current = _from_json(row["metadata"], {})
            current = current if isinstance(current, dict) else {}
            # A replacement can use a different format. Retain the last committed
            # preview until its metadata replacement commits, so a failed SQL write
            # can restore the old bytes without touching a final result or another job.
            previous = current.get("stream_preview")
            previous_path = None
            previous_bytes = None
            if isinstance(previous, dict):
                previous_relative = previous.get("path")
                allowed_paths = {
                    (Path(GENERATION_RESULT_ROOT) / job_id / STREAM_PREVIEW_DIRECTORY / f"image.{suffix}").as_posix()
                    for suffix in ("png", "jpg", "webp")
                }
                if isinstance(previous_relative, str) and previous_relative in allowed_paths:
                    previous_path = resolve_generation_write_path(self.library_path, previous_relative, allowed_root=GENERATION_RESULT_ROOT)
                    if previous_path.is_file() and previous_path.stat().st_size <= STREAM_PREVIEW_MAX_BYTES:
                        previous_bytes = previous_path.read_bytes()
            current["stream_preview"] = {
                "path": relative.as_posix(), "width": width, "height": height,
                "index": index, "version": hashlib.sha256(data).hexdigest(),
            }
            try:
                _atomic_write_bytes(path, data)
                conn.execute("UPDATE generation_jobs SET metadata=?, updated_at=? WHERE id=?", (_to_json(current), now(), job_id))
                self._remove_stream_preview_files(job_id, keep=relative.as_posix())
                conn.commit()
            except Exception:
                # Compensate before releasing the transaction lock. In particular,
                # a first frame must not become an orphan if its UPDATE/COMMIT fails.
                with suppress(OSError, sqlite3.Error):
                    compensate = True
                    if not conn.in_transaction:
                        # SQLite can automatically roll back on an I/O error. Get
                        # the lock back and do not overwrite a concurrent terminal
                        # transition or a newer/actually committed preview.
                        conn.execute("BEGIN IMMEDIATE")
                        latest = conn.execute("SELECT status, metadata FROM generation_jobs WHERE id=?", (job_id,)).fetchone()
                        compensate = latest is not None and latest["status"] == "running" and latest["metadata"] == row["metadata"]
                        if latest is not None and latest["status"] not in {"queued", "running"}:
                            self._remove_stream_preview_files(job_id)
                    if compensate:
                        path.unlink(missing_ok=True)
                        if previous_bytes is not None and previous_path is not None:
                            _atomic_write_bytes(previous_path, previous_bytes)
                raise

    def clear_stream_preview(self, job_id: str) -> None:
        with connect(self.library_path) as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute("SELECT status, metadata FROM generation_jobs WHERE id=?", (job_id,)).fetchone()
            if row is None or row["status"] in {"queued", "running"}:
                return
            metadata = _from_json(row["metadata"], {})
            if not self._remove_stream_preview_files(job_id):
                return
            if isinstance(metadata, dict) and "stream_preview" in metadata:
                metadata.pop("stream_preview", None)
                conn.execute("UPDATE generation_jobs SET metadata=? WHERE id=?", (_to_json(metadata), job_id))
            conn.commit()

    def clear_terminal_stream_previews(self) -> None:
        with connect(self.library_path) as conn:
            rows = conn.execute("SELECT id FROM generation_jobs WHERE status NOT IN ('queued', 'running') AND json_valid(metadata) AND json_type(metadata, '$.stream_preview') IS NOT NULL").fetchall()
        for row in rows:
            self.clear_stream_preview(row["id"])

    def mark_running(self, job_id: str, *, queued_only: bool = False, allow_preflight_retry: bool = False) -> GenerationJobRecord:
        self.assert_no_local_result_pending(job_id)
        timestamp = now()
        with connect(self.library_path) as conn:
            conn.execute('BEGIN IMMEDIATE')
            row = conn.execute(f"""SELECT metadata,status,provider,started_at,error,
                                   ({_NEVER_STARTED}) AS never_started FROM generation_jobs WHERE id=?""",
                               (job_id,)).fetchone()
            if row is None:
                raise KeyError(job_id)
            metadata = _from_json(row['metadata'], None)
            if not isinstance(metadata, dict) or (row["status"] == "queued" and (
                    not row["never_started"] or not _unclaimed_queue_metadata(metadata))):
                raise GenerationJobConflict("Unexpected start or result on queued job. Check the original receipt before dispatch.")
            if lineage.retry_dispatch_blocked(conn, self, job_id, row['provider'], metadata):
                raise GenerationJobConflict('重试来源或原图片结果需要核对，不会重复提交。')
            if metadata.get("retried_by_generation_job_id"):
                raise GenerationJobConflict("Failed generation job has already been retried")
            if metadata.get('restored_outcome_unknown') or (
                row['status'] == 'failed' and image_outcome_unknown(
                    row['provider'], metadata, started_at=row['started_at'], error=row['error'])
            ):
                raise GenerationJobConflict('Original image request outcome is unknown; verify its receipt before resubmitting.')
            execution = metadata.setdefault('execution', {'version': 1, 'phase': 'queued',
                'timings': {key: None for key in ('queueMs', 'preparationMs', 'providerMs', 'resultWriteMs')}})
            # Only the first direct retry of a never-dispatched preflight can
            # consume this marker. Recheck it under the same lock as the claim.
            if allow_preflight_retry and row['status'] == 'failed' and metadata.get('_generation_preflight_failed') is True:
                queued_only = False
            allowed = {'queued'} if queued_only else {'queued', 'failed'}
            if row['status'] in allowed:
                metadata.pop('_generation_preflight_failed', None)
                execution['timings']['queueMs'] = _queue_duration(self.library_path, job_id)
                execution['phase'] = 'preparing'
            cursor = conn.execute(
                """
                UPDATE generation_jobs
                SET status='running', error=NULL, started_at=COALESCE(started_at, ?), updated_at=?, metadata=?
                WHERE id=? AND (status='queued' OR (?=0 AND status='failed'))
                """,
                (timestamp, timestamp, _to_json(metadata), job_id, int(queued_only)),
            )
            if cursor.rowcount != 1:
                expected = 'queued' if queued_only else 'queued or failed'
                raise GenerationJobConflict(f"Generation job must be {expected} before run; current status is {row['status']}")
            result = self._job_in_transaction(conn, job_id)
            conn.commit()
            return result

    def assert_dispatch_allowed(self, job: GenerationJobRecord) -> None:
        """Recheck cancellation and final images after preparing the request."""
        from backend.services.generation_result_recovery import BLOCKED_MESSAGE, evidence

        # A local upload can have durable bytes while SQLite still says running.
        # Check disk first so cancellation during that I/O wins before the POST.
        if evidence(self.library_path, job):
            raise GenerationJobConflict(BLOCKED_MESSAGE)
        with connect(self.library_path) as conn:
            self._assert_result_owner_active(conn, job)
            if not conn.execute(
                "SELECT 1 FROM generation_jobs WHERE id=? AND provider=? AND status='running'",
                (job.id, job.provider),
            ).fetchone():
                raise GenerationJobConflict("Generation job is no longer running; no request was sent")

    @contextmanager
    def image_dispatch(self, job: GenerationJobRecord):
        self.assert_dispatch_allowed(job)
        token = _DISPATCH_JOB.set((self, job))
        try:
            yield
        finally:
            _DISPATCH_JOB.reset(token)

    def mark_preflight_failed(self, job_id: str, error: str) -> GenerationJobRecord:
        """Record a rejected, never-dispatched attempt without claiming paid bytes.

        Storage validation can fail before the normal pending-result guard can
        safely inspect its directory. Only a queued job that has never started
        can take this path; an earlier dispatch must keep its recovery evidence.
        """
        timestamp = now()
        with connect(self.library_path) as conn:
            conn.execute('BEGIN IMMEDIATE')
            row = conn.execute(f"""SELECT status,metadata,({_NEVER_STARTED}) AS never_started
                                   FROM generation_jobs WHERE id=?""", (job_id,)).fetchone()
            if row is None:
                raise KeyError(job_id)
            metadata = _from_json(row['metadata'], None)
            if row["status"] != "queued" or not row["never_started"] or not _unclaimed_queue_metadata(metadata):
                raise GenerationJobConflict('Only a never-dispatched queued job can fail preflight')
            metadata = sanitize_generation_parameters(metadata, redact_image_data=True)
            metadata['_generation_preflight_failed'] = True
            metadata['error_kind'] = _classify_error(str(error or ''))
            conn.execute("""UPDATE generation_jobs SET status='failed',error=?,metadata=?,
                started_at=?,completed_at=?,updated_at=? WHERE id=?""",
                (sanitize_generation_error(error),_to_json(metadata),timestamp,timestamp,timestamp,job_id))
            conn.commit()
        return self.get_job(job_id)

    def mark_failed(self, job_id: str, error: str, retry_after_seconds: int | None = None, *, diagnostics: dict | None = None) -> GenerationJobRecord:
        self.assert_no_local_result_pending(job_id)
        timestamp = now()
        redacted_error = sanitize_generation_error(error)
        with connect(self.library_path) as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute("SELECT status, provider, metadata FROM generation_jobs WHERE id=?", (job_id,)).fetchone()
            if row is None:
                raise KeyError(job_id)
            if row["status"] not in {"queued", "running", "failed"}:
                raise GenerationJobConflict(f"Generation job cannot be marked failed from status {row['status']}")
            metadata = _from_json(row["metadata"], {})
            if not isinstance(metadata, dict):
                metadata = {}
            metadata = sanitize_generation_parameters(metadata, redact_image_data=True)
            metadata["error_kind"] = _classify_error(str(error or ""))
            if diagnostics is not None:
                metadata["error_diagnostics"] = safe_diagnostics(diagnostics)
                metadata["failure"] = classify_failure(diagnostics)
                redacted_error = _failure_message(row["provider"], metadata["error_diagnostics"],
                                                  metadata["failure"], redacted_error)
            if retry_after_seconds is not None:
                metadata["retry_after_seconds"] = max(0, min(300, int(retry_after_seconds)))
            cursor = conn.execute(
                """
                UPDATE generation_jobs
                SET status='failed', error=?, metadata=?, updated_at=?, completed_at=?
                WHERE id=? AND status IN ('queued', 'running', 'failed')
                """,
                (redacted_error, _to_json(metadata), timestamp, timestamp, job_id),
            )
            conn.commit()
        if cursor.rowcount != 1:
            current = self.get_job(job_id)
            raise GenerationJobConflict(f"Generation job cannot be marked failed from status {current.status}")
        self.clear_stream_preview(job_id)
        return self.get_job(job_id)

    def record_execution(self, job_id: str, phase: str | None = None, **durations) -> bool:
        return record_measurement(self._record_execution, job_id, phase, **durations)

    def _record_execution(self, job_id: str, phase: str | None = None, **durations) -> None:
        """Persist bounded monotonic measurements, never wall-clock estimates."""
        with connect(self.library_path) as conn:
            conn.execute('BEGIN IMMEDIATE')
            row = conn.execute('SELECT metadata FROM generation_jobs WHERE id=?', (job_id,)).fetchone()
            if row is None:
                raise KeyError(job_id)
            metadata = _from_json(row['metadata'], {})
            execution = metadata.setdefault('execution', {'version': 1, 'phase': 'queued',
                'timings': {key: None for key in ('queueMs', 'preparationMs', 'providerMs', 'resultWriteMs')}})
            if phase in {'queued', 'preparing', 'generating', 'processing_results', 'completed', 'failed', 'unknown'}:
                execution['phase'] = phase
            for key, value in durations.items():
                if key in {'queueMs', 'preparationMs', 'providerMs', 'resultWriteMs'}:
                    execution['timings'][key] = duration_ms(value)
            conn.execute('UPDATE generation_jobs SET metadata=?,updated_at=? WHERE id=?', (_to_json(metadata), now(), job_id))
            conn.commit()

    def mark_running_provider_jobs_failed(self, provider: str, error: str) -> list[GenerationJobRecord]:
        with connect(self.library_path) as conn:
            rows = conn.execute(
                """
                SELECT id FROM generation_jobs
                WHERE provider=? AND status='running'
                ORDER BY created_at ASC
                """,
                (provider,),
            ).fetchall()
        diagnostics = {'category': 'backend_restart'} if provider != 'manual_upload' else None
        return [self.mark_failed(row["id"], error, diagnostics=diagnostics) for row in rows
                if not self.get_job(row['id']).metadata.get('local_result_recovery')]

    def mark_stale_running_failed(self, job_id: str) -> GenerationJobRecord:
        self.assert_no_local_result_pending(job_id)
        job = self.get_job(job_id)
        if job.provider == "openai_compatible":
            raise GenerationJobConflict("Elapsed time alone cannot establish failure of a paid image request. Check the service logs before resubmitting; local cancellation does not cancel upstream work or billing.")
        if job.status != "running":
            raise GenerationJobConflict(f"Only running generation jobs can be marked failed; current status is {job.status}")
        started_at = _parse_timestamp(job.started_at or job.updated_at)
        if started_at is None:
            raise GenerationJobConflict("Running generation job has no start timestamp yet")
        age = datetime.now(timezone.utc) - started_at
        if age < STALE_RUNNING_JOB_AFTER:
            remaining = int((STALE_RUNNING_JOB_AFTER - age).total_seconds() // 60) + 1
            raise GenerationJobConflict(f"Generation job is not stale yet; wait about {remaining} more minute(s)")
        timestamp = now()
        redacted_error = sanitize_generation_error(STALE_RUNNING_JOB_ERROR)
        metadata = sanitize_generation_parameters(dict(job.metadata or {}), redact_image_data=True)
        metadata["error_kind"] = _classify_error(redacted_error)
        metadata["stale_running_marked_failed"] = True
        metadata["stale_running_threshold_minutes"] = int(STALE_RUNNING_JOB_AFTER.total_seconds() // 60)
        if job.provider != "manual_upload":
            diagnostics = {"category": "incomplete_stream"}
            metadata["error_diagnostics"] = diagnostics
            metadata["failure"] = classify_failure(diagnostics)
            redacted_error = metadata["failure"]["message"]
        with connect(self.library_path) as conn:
            cursor = conn.execute(
                """
                UPDATE generation_jobs
                SET status='failed', error=?, metadata=?, updated_at=?, completed_at=?
                WHERE id=? AND status='running'
                """,
                (redacted_error, _to_json(metadata), timestamp, timestamp, job_id),
            )
            conn.commit()
        if cursor.rowcount != 1:
            current = self.get_job(job_id)
            raise GenerationJobConflict(f"Only running generation jobs can be marked failed; current status is {current.status}")
        self.clear_stream_preview(job_id)
        return self.get_job(job_id)

    def local_result_recovery(self, job_id: str) -> dict | None:
        from backend.services.generation_result_recovery import (
            BLOCKED_MESSAGE, PENDING_MESSAGE, RecoveryConflict, evidence, validate_receipt,
            require_native_success_compatible,
        )
        job = self.get_job(job_id)
        if not evidence(self.library_path, job):
            return None
        try:
            require_native_success_compatible(job.provider, job.id, job.metadata)
            receipt = validate_receipt(self.library_path, job)
            if job.status in {'succeeded','accepted'} and job.result_sha256 == receipt['result']['sha256']:
                return None
            if (job.status not in {'queued','running','failed'} or job.result_path
                    or job.metadata.get('retried_by_generation_job_id')
                    or job.metadata.get(_ACCEPT_CLAIM_METADATA_KEY)):
                raise RecoveryConflict(BLOCKED_MESSAGE)
            return {'state':'pending', 'message':PENDING_MESSAGE, 'can_recover':True}
        except (OSError,ValueError):
            return {'state':'blocked', 'message':BLOCKED_MESSAGE, 'can_recover':False}

    def assert_no_local_result_pending(self, job_id: str) -> None:
        state = self.local_result_recovery(job_id)
        if state is not None:
            raise GenerationJobConflict(state['message'])

    def recover_local_result(self, job_id: str) -> GenerationJobRecord:
        from backend.services.generation_result_recovery import validate_receipt, evidence, RecoveryConflict
        try:
            with _RESULT_RECOVERY_LOCK:
                from backend.services.agent_native_result_recovery import ensure_native_job, retire_native_receipt
                native_proof = ensure_native_job(self,job_id)
                job = self.get_job(job_id)
                if not evidence(self.library_path, job):
                    if job.status in {'succeeded','accepted'} and job.result_path:
                        self._prepare_result_image(job)
                        return job
                    raise GenerationJobConflict('No proven local final result is available to recover')
                receipt = validate_receipt(self.library_path, job)
                registered = self._register_local_result(job_id, receipt, recovery=True)
                if native_proof:
                    retire_native_receipt(self.library_path, registered, native_proof)
                return registered
        except (RecoveryConflict,OSError) as exc:
            from backend.services.generation_result_recovery import BLOCKED_MESSAGE
            raise GenerationJobConflict(BLOCKED_MESSAGE) from None

    def recover_local_results(self, *, provider: str | None = None, limit: int = 100) -> dict:
        from backend.services.generation_result_recovery import RECEIPT_NAME
        from backend.services.agent_native_result_recovery import recover_native_results, next_recovery_scan_batch
        result = recover_native_results(self,provider=provider,limit=limit)
        root = self.library_path / GENERATION_RESULT_ROOT
        if not root.is_dir():
            return result
        # Only explicit receipts are considered. Never claim orphan images by
        # their filenames or scan/rewrite the user's historical assets.
        page = next_recovery_scan_batch(self.library_path,RECEIPT_NAME,provider=provider,limit=limit)
        if page['scan_warning']:
            result['scan_warning'] = True
        for receipt in page['paths']:
            job_id = receipt.parent.name
            try:
                job = self.get_job(job_id)
                if provider is not None and job.provider != provider:
                    continue
                self.recover_local_result(job_id)
                if job_id not in result['recovered']:
                    result['recovered'].append(job_id)
            except (KeyError,OSError,ValueError,sqlite3.Error):
                if job_id not in result['blocked']:
                    result['blocked'].append(job_id)
        return result

    def stage_result(self, job_id: str, data: bytes, filename: str, metadata: dict | None = None,
                     *, job_snapshot: GenerationJobRecord | None = None, local_upload: bool = False) -> GenerationJobRecord:
        return self._stage_result_bytes(job_id, data, metadata, job_snapshot=job_snapshot,
                                        local_upload=local_upload, register=True)

    def retain_interrupted_result(self, job: GenerationJobRecord, data: bytes) -> None:
        """Keep a complete paid image without claiming success for an interrupted owner."""
        self._stage_result_bytes(job.id, data, None, job_snapshot=job, local_upload=False, register=False)

    def _stage_result_bytes(self, job_id, data, metadata, *, job_snapshot, local_upload, register):
        global _RESULT_STAGING_EPOCH
        from backend.services.generation_result_recovery import write_receipt
        job = job_snapshot or self.get_job(job_id)
        if job.id != job_id:
            raise GenerationJobConflict('Result identity differs from the generation job')
        if job_snapshot is None and job.metadata.get(_ACCEPT_CLAIM_METADATA_KEY):
            # A fresh local request can reject a known invalid mutation before
            # creating anything. Paid providers pass their pre-dispatch snapshot
            # so a cancellation/acceptance race still preserves received bytes.
            raise GenerationJobConflict('Generation job is currently being accepted')
        if job.status in {"accepted", "discarded", "cancelled"}:
            raise GenerationJobConflict("Generation job is already finalized")
        _validate_storeable_image_bytes(data)
        with Image.open(BytesIO(data)) as image:
            suffix = {'PNG':'.png','JPEG':'.jpg','WEBP':'.webp','GIF':'.gif'}[image.format]
        sha = hashlib.sha256(data).hexdigest()
        result_rel = Path(GENERATION_RESULT_ROOT) / job_id / f"result-{sha}{suffix}"
        result_abs = resolve_generation_write_path(
            self.library_path,
            result_rel.as_posix(),
            allowed_root=GENERATION_RESULT_ROOT,
        )
        with _RESULT_RECOVERY_LOCK:
            if local_upload:
                # A fresh upload has no paid dispatch snapshot. Reject invalid
                # transitions before writing either bytes or recovery evidence.
                # Recheck here in case a paid result arrived during decoding.
                with connect(self.library_path) as conn:
                    row = conn.execute("SELECT * FROM generation_jobs WHERE id=?", (job_id,)).fetchone()
                    if row is None:
                        raise KeyError(job_id)
                    job = self._record_from_row(row)
                    if job.metadata.get(_ACCEPT_CLAIM_METADATA_KEY):
                        raise GenerationJobConflict("Generation job is currently being accepted")
                    if job.status == "succeeded" and job.result_sha256 == sha and job.result_path:
                        self._prepare_result_image(job)
                        return job
                    if (job.status not in {"queued", "running"} or job.result_path
                            or job.metadata.get("retried_by_generation_job_id")
                            or job.metadata.get("restored_outcome_unknown")):
                        raise GenerationJobConflict(f"Generation result cannot be staged from status {job.status}")
                    self._assert_result_owner_active(conn, job)
            if job_snapshot is None:
                # Older internal producers have no snapshot but may already
                # hold paid bytes. Keep those bytes on owner conflict while
                # still protecting a previous registration awaiting recovery.
                self.assert_no_local_result_pending(job_id)
            active_key = (str(self.library_path.resolve()),job_id)
            with _RESULT_STATE_LOCK:
                _RESULT_STAGING_EPOCH += 1
                _RESULT_STAGING_ACTIVE.add(active_key)
            try:
                from backend.services.generation_result_recovery import job_directory
                job_directory(self.library_path, job_id)
                result_abs.parent.mkdir(parents=True, exist_ok=True)
                _atomic_write_bytes(result_abs, data)
                # Receipt creation failure deliberately retains the paid bytes.
                try:
                    receipt = write_receipt(self.library_path, job, result_rel.as_posix(), data)
                except OSError:
                    logger.error('Could not persist local recovery receipt for %s; final image retained but automatic recovery evidence is incomplete',job_id,exc_info=True)
                    raise
                if register:
                    return self._register_local_result(job_id, receipt, metadata)
            finally:
                with _RESULT_STATE_LOCK:
                    _RESULT_STAGING_ACTIVE.discard(active_key)
                    _RESULT_STAGING_EPOCH += 1

    def _register_local_result(self, job_id: str, receipt: dict, metadata: dict | None = None, *, recovery=False) -> GenerationJobRecord:
        from backend.services.generation_result_recovery import identity, clear_receipt, require_native_success_compatible
        result = receipt['result']
        timestamp = now()
        try:
            with connect(self.library_path) as conn:
                conn.execute("BEGIN IMMEDIATE")
                row = conn.execute("SELECT * FROM generation_jobs WHERE id=?", (job_id,)).fetchone()
                if row is None:
                    raise KeyError(job_id)
                current = self._record_from_row(row)
                if identity(current) != receipt['identity_sha256']:
                    raise GenerationJobConflict('Local result identity no longer matches this task')
                require_native_success_compatible(current.provider, current.id, current.metadata)
                raw_metadata = _from_json(row['metadata'],{})
                if isinstance(raw_metadata,dict) and raw_metadata.get(_ACCEPT_CLAIM_METADATA_KEY):
                    raise GenerationJobConflict('Generation job is currently being accepted')
                if recovery:
                    from backend.services.generation_result_recovery import validate_receipt
                    # Revalidate under the writer claim. No competing local
                    # recovery or committed cancel/cleanup can slip past it.
                    if validate_receipt(self.library_path,current) != receipt:
                        raise GenerationJobConflict('Local result changed during recovery')
                if row['status'] in {'succeeded','accepted'}:
                    if row['result_sha256'] != result['sha256'] or row['result_path'] != result['path']:
                        raise GenerationJobConflict('A different result is already registered')
                    conn.commit()
                    clear_receipt(self.library_path, current)
                    return self.get_job(job_id)
                self._assert_result_owner_active(conn,current)
                result_metadata = _from_json(row["metadata"], {})
                if not isinstance(result_metadata, dict):
                    result_metadata = {}
                if result_metadata.get(_ACCEPT_CLAIM_METADATA_KEY):
                    raise GenerationJobConflict("Generation job is currently being accepted")
                if (row["status"] not in ({"queued", "running", "failed"} if recovery else {"queued", "running"})
                        or row['result_path'] or result_metadata.get('retried_by_generation_job_id')):
                    raise GenerationJobConflict(f"Generation result cannot be staged from status {row['status']}")
                result_metadata.pop('local_result_recovery', None)
                result_metadata.pop('_generation_preflight_failed', None)
                if recovery:
                    result_metadata['local_result_recovered'] = True
                    result_metadata['decoded_image'] = {key:result[key] for key in ('format','width','height')}
                    for key in ('failure','error_kind','error_diagnostics','retry_after_seconds','restored_outcome_unknown'):
                        result_metadata.pop(key, None)
                sanitized_metadata = sanitize_generation_parameters(metadata, redact_image_data=True)
                if sanitized_metadata:
                    for key, value in sanitized_metadata.items():
                        if key.startswith("_generation_accept_"):
                            continue
                        if key in {"reference_image_copies", "gallery_edit"}:
                            continue
                        if key == "stream_preview":
                            continue
                        if key == 'local_result_recovery':
                            continue
                        if key in {'_generation_preflight_failed', '_queued_target', 'restored_outcome_unknown'}:
                            continue
                        if key in {"retry_of_generation_job_id", "retried_by_generation_job_id"}:
                            continue
                        result_metadata[key] = value
                result_metadata = sanitize_generation_parameters(result_metadata, redact_image_data=True)
                cursor = conn.execute(
                    """
                    UPDATE generation_jobs
                    SET status='succeeded', result_path=?, result_width=?, result_height=?, result_sha256=?,
                        metadata=?, error=NULL, updated_at=?, completed_at=?
                    WHERE id=? AND status IN ('queued', 'running', 'failed')
                    """,
                    (result['path'], result['width'], result['height'], result['sha256'], _to_json(result_metadata), timestamp, timestamp, job_id),
                )
                if cursor.rowcount != 1:
                    raise GenerationJobConflict("Generation job result could not be staged")
                conn.commit()
        except sqlite3.Error:
            # A busy or failed database write says nothing about the provider
            # result. Keep the paid image bytes under the job's own result folder
            # (the name includes the content hash), so they can be recovered.
            logger.warning("Could not record generation result for %s; kept final image and local recovery receipt", job_id, exc_info=True)
            raise
        # Even a user-operation conflict must not destroy a received paid image.
        clear_receipt(self.library_path, self.get_job(job_id))
        with suppress(OSError,sqlite3.Error):
            self.clear_stream_preview(job_id)
        return self.get_job(job_id)

    @staticmethod
    def _assert_result_owner_active(conn, job: GenerationJobRecord) -> None:
        """Serialize result registration with Agent stop/delete operations.

        A stop may have read outputTaskIds before a Native local repair added
        its original mapping. Checking only the child row can miss that stop.
        Explicit standalone image retries have their own authorization; the
        historical source stop does not cancel a later user-created retry, but
        deleting its source round/conversation still invalidates ownership.
        """
        mapping = conn.execute('SELECT request_id,step,call_id,item_id FROM agent_tool_jobs WHERE job_id=?',
                               (job.id,)).fetchone()
        is_retry = bool(re.fullmatch(r'gen_retry_[a-f0-9]{64}',job.id))
        if mapping is None and not is_retry:
            # Only Agent allocates UUID, Native and recipe child IDs. Losing a
            # mapping cannot turn one into an independently owned Gallery job.
            if (re.fullmatch(r'gen_(?:[a-f0-9]{32}|(?:native|recipe)_[a-f0-9]{64})', job.id)
                    or job.provider in {'agent_native', 'agent_native_batch'}):
                raise GenerationJobConflict('Missing Agent result mapping')
            # Metadata alone does not establish Agent ownership. Ordinary
            # imports/uploads may retain literal, untrusted provenance fields.
            return
        link = job.metadata.get('agentRetry' if is_retry else 'agent')
        if not isinstance(link,dict):
            raise GenerationJobConflict('Agent result ownership is missing or changed')
        request_id = link.get('sourceRequestId') if is_retry else link.get('requestId')
        if is_retry:
            if mapping is not None:
                raise GenerationJobConflict('Unexpected Agent retry mapping')
            retry_id = link.get('retryId')
            mapping = conn.execute('SELECT request_id FROM agent_tool_jobs WHERE job_id=?',(link.get('rootSourceJobId'),)).fetchone()
            if (not isinstance(retry_id,str) or job.id != 'gen_retry_'+hashlib.sha256(retry_id.encode()).hexdigest()
                    or mapping is None):
                raise GenerationJobConflict('Agent retry ownership is missing or changed')
        elif (type(link.get('step')) is not int or link['step'] != mapping['step']
              or link.get('toolCallId') != mapping['call_id'] or link.get('batchItemId') != mapping['item_id']):
            raise GenerationJobConflict('Agent result mapping changed')
        if not request_id or request_id != mapping['request_id']:
            raise GenerationJobConflict('Agent result ownership is missing or changed')
        owner = conn.execute('''SELECT r.stop_requested,r.state,r.round_id,r.conversation_id,
            a.deleted AS round_deleted,c.deleted AS conversation_deleted
            FROM agent_requests r JOIN agent_rounds a ON a.id=r.round_id
            JOIN agent_conversations c ON c.id=r.conversation_id
            WHERE r.id=? AND a.request_id=r.id AND a.conversation_id=r.conversation_id''',(request_id,)).fetchone()
        if (owner is None or owner['round_deleted'] or owner['conversation_deleted']
                or owner['round_id'] != link.get('roundId')
                or owner['conversation_id'] != link.get('conversationId')
                or not is_retry and (owner['stop_requested'] or owner['state'] == 'stopped')):
            raise GenerationJobConflict('原对话已停止、删除或改变；保留的本地图片不会覆盖用户操作。')

    def _resolve_job_result_image_path(self, job: GenerationJobRecord) -> Path:
        if not job.result_path:
            raise GenerationJobConflict("Generation result file is missing")
        result_rel = Path(job.result_path)
        if (
            result_rel.is_absolute()
            or ".." in result_rel.parts
            or len(result_rel.parts) < 3
            or result_rel.parts[0] != GENERATION_RESULT_ROOT
            or result_rel.parts[1] != job.id
        ):
            raise GenerationJobConflict("Generation result file path is invalid")
        result_abs, _ = resolve_generation_input_image_path(
            self.library_path,
            job.result_path,
            allowed_roots={GENERATION_RESULT_ROOT},
        )
        return result_abs

    def _prepare_result_image(self, job: GenerationJobRecord) -> tuple[bytes, str]:
        result_abs = self._resolve_job_result_image_path(job)
        data = result_abs.read_bytes()
        if not re.fullmatch(r"[0-9a-f]{64}", str(job.result_sha256 or "")):
            raise GenerationJobConflict("Generation result integrity record is missing")
        if hashlib.sha256(data).hexdigest() != job.result_sha256:
            raise GenerationJobConflict("Generation result file changed after it was staged")
        _validate_storeable_image_bytes(data)
        return data, Path(job.result_path or "generated.png").name

    def _store_prepared_image(self, prepared_image: tuple[bytes, str]):
        data, name = prepared_image
        return store_image(self.library_path, data, name)

    def _input_image_specs(self, job: GenerationJobRecord) -> list[dict]:
        raw_images = job.parameters.get("input_images") if isinstance(job.parameters, dict) else None
        if not raw_images and job.provider == "openai_compatible":
            raw_images = compatible_input_specs(job)
        if not isinstance(raw_images, list):
            return []
        return [raw for raw in raw_images[:MAX_GENERATION_INPUT_IMAGES] if isinstance(raw, dict)]

    def _generation_job_provenance(self, source_job_id: object) -> tuple[str | None, str | None]:
        if not isinstance(source_job_id, str) or not source_job_id:
            return None, None
        with connect(self.library_path) as conn:
            row = conn.execute(
                "SELECT provider, model, metadata FROM generation_jobs WHERE id=?",
                (source_job_id,),
            ).fetchone()
        if row is None:
            return None, None
        provider = str(row["provider"]).strip() if row["provider"] else None
        model = str(row["model"]).strip() if row["model"] else None
        if provider == "openai_compatible":
            response = _from_json(row["metadata"], {}).get("response", {})
            model = response.get("model") if isinstance(response, dict) else None
            model = model if isinstance(model, str) else None
        return provider or None, model or None

    def _prepare_input_reference_images(
        self,
        job: GenerationJobRecord,
        *,
        claim_token: str | None = None,
    ) -> list[PreparedReferenceImage]:
        prepared: list[PreparedReferenceImage] = []
        for index, spec in enumerate(self._input_image_specs(job)):
            if claim_token is not None:
                self._require_acceptance_claim(job.id, claim_token)
            name = str(spec.get("name") or f"generation-reference-{index + 1}.png")
            data: bytes | None = None
            source_image_id: str | None = None
            generation_provider: str | None = None
            generation_model: str | None = None
            image_id = spec.get("image_id")
            if spec.get("source") == "library" and isinstance(image_id, str) and image_id:
                result_path = spec.get("result_path")
                if isinstance(result_path, str) and result_path:
                    source_path, _ = resolve_generation_input_image_path(
                        self.library_path,
                        result_path,
                        allowed_roots={GENERATION_REFERENCE_ROOT},
                    )
                    data = source_path.read_bytes()
                    name = Path(result_path).name
                    try:
                        source_image = self.items.get_image(image_id, include_trashed=True)
                    except KeyError:
                        source_image = None
                else:
                    source_image, data, _ = self.read_library_reference(image_id, include_trashed=True)
                    name = Path(source_image.original_path).name
                if source_image is not None:
                    generation_provider = source_image.generation_provider
                    generation_model = source_image.generation_model
                source_image_id = image_id
            data_url = spec.get("data_url")
            if data is None and isinstance(data_url, str) and data_url:
                # Both OAuth adapters favored inline data over a path in old
                # uploads. Do not attribute those bytes to the unrelated file.
                data = self._inline_bytes(data_url)
                spec = {"data_url": data_url}
            result_path = spec.get("result_path")
            if data is None and isinstance(result_path, str) and result_path:
                source_path, _ = resolve_generation_input_image_path(self.library_path, result_path)
                data = source_path.read_bytes()
                name = Path(result_path).name
            if data:
                if not frozen_reference_matches(job, spec, data, library_path=self.library_path):
                    raise GenerationJobConflict("Frozen reference image changed before acceptance")
                _validate_storeable_image_bytes(data)
                if generation_provider is None and generation_model is None:
                    generation_provider, generation_model = self._generation_job_provenance(
                        spec.get("source_generation_job_id")
                    )
                prepared.append((data, name, source_image_id, generation_provider, generation_model))
        return prepared

    def _linked_agent_retry(self, job: GenerationJobRecord, specs: list, prepared: list[PreparedReferenceImage]) -> bool:
        """A retry keeps its real root receipt; it is never a new Agent tool call."""
        link = job.metadata.get('agentRetry')
        fields = ('retryId', 'rootSourceJobId', 'sourceJobId', 'sourceRequestId', 'roundId', 'conversationId')
        if not isinstance(link, dict) or not all(isinstance(link.get(key), str) and link[key] for key in fields):
            return False
        if job.id != 'gen_retry_' + hashlib.sha256(link['retryId'].encode('utf-8')).hexdigest():
            return False
        with connect(self.library_path) as conn:
            root = conn.execute('''SELECT g.*, r.data AS agent_round_data
                FROM generation_jobs g JOIN agent_tool_jobs t ON t.job_id=g.id
                JOIN agent_requests a ON a.id=t.request_id
                JOIN agent_rounds r ON r.id=a.round_id AND r.conversation_id=a.conversation_id
                WHERE g.id=? AND a.id=? AND a.round_id=? AND a.conversation_id=?''',
                (link['rootSourceJobId'], link['sourceRequestId'], link['roundId'], link['conversationId'])).fetchone()
            parent = conn.execute('SELECT metadata FROM generation_jobs WHERE id=?', (link['sourceJobId'],)).fetchone()
            if root is None or parent is None or root['id'] not in json.loads(root['agent_round_data']).get('outputTaskIds', []):
                return False
            parent_metadata = json.loads(parent['metadata'])
            if parent_metadata.get('latestRetryJobId') != job.id:
                return False
            if link['sourceJobId'] != root['id']:
                ancestor = parent_metadata.get('agentRetry')
                if not isinstance(ancestor, dict) or any(ancestor.get(key) != link[key] for key in (
                        'rootSourceJobId', 'sourceRequestId', 'roundId', 'conversationId')):
                    return False
            original = self._record_from_row(root)
            original_specs = self._input_image_specs(original)
            if len(specs) != len(original_specs):
                return False
            expected = {entry.get('copied_path'): entry.get('sha256') for entry in
                        original.metadata.get('reference_image_copies', []) if isinstance(entry, dict)}
            # A source result may already have been cleaned; its immutable
            # frozen identity still authenticates the retry's retained bytes.
            for before, after, image in zip(original_specs, specs, prepared):
                path = before.get('result_path')
                asset = conn.execute('SELECT sha256 FROM agent_assets WHERE path=?', (path,)).fetchone()
                digest = asset['sha256'] if asset else expected.get(path)
                if before.get('name') != after.get('name') or not digest or hashlib.sha256(image[0]).hexdigest() != digest:
                    return False
        return True

    def _library_agent_prompt(
        self, job: GenerationJobRecord, text: str, prepared: list[PreparedReferenceImage],
    ) -> tuple[str, dict]:
        """Resolve only linked Agent markers; keep the original recipe untouched."""
        agent = job.metadata.get("agent")
        specs = self._input_image_specs(job)
        if len(specs) != len(prepared):
            return text, {}
        linked = False
        if isinstance(agent, dict) and agent.get('requestId'):
            with connect(self.library_path) as conn:
                linked = conn.execute(
                    "SELECT 1 FROM agent_tool_jobs WHERE job_id=? AND request_id=?",
                    (job.id, agent["requestId"]),
                ).fetchone() is not None
        if not linked and not self._linked_agent_retry(job, specs, prepared):
            return text, {}
        labels: dict[str, str] = {}
        image_labels: dict[str, str] = {}
        references = []
        for index, (spec, image) in enumerate(zip(specs, prepared), start=1):
            sha = hashlib.sha256(image[0]).hexdigest()
            # The Library image store deduplicates identical reference bytes.
            label = image_labels.setdefault(sha, f"参考图{len(image_labels) + 1}")
            ref_id = spec.get("name")
            if not isinstance(ref_id, str) or not re.fullmatch(r"round-\d+-(?:image|reference)-\d+", ref_id):
                continue
            if ref_id in labels:
                # An ambiguous mapping must never silently choose a different image.
                return text, {}
            labels[ref_id] = label
            references.append({"id": ref_id, "label": label, "input_index": index, "sha256": sha})
        marker = re.compile(r'''<ref\s+id=(["'])(round-\d+-(?:image|reference)-\d+)\1\s*/>''')
        readable = marker.sub(lambda match: f"【{labels[match[2]]}】" if match[2] in labels else match[0], text)
        if readable == text:
            return text, {}
        return readable, {"agent_reference_prompt": {"raw_text": text, "references": references}}

    @staticmethod
    def _acceptance_artifacts(metadata: dict) -> dict:
        artifacts = metadata.get(_ACCEPT_ARTIFACTS_METADATA_KEY)
        return dict(artifacts) if isinstance(artifacts, dict) else {}

    @staticmethod
    def _legacy_new_item(conn, job_id: str) -> str | None:
        """Only an interrupted pre-atomic save may recover by prompt provenance."""
        rows = conn.execute("""
            SELECT DISTINCT i.id FROM items i JOIN prompts p ON p.item_id=i.id
            WHERE json_valid(p.provenance)
              AND json_extract(p.provenance, '$.source_generation_job_id')=?
              AND json_extract(p.provenance, '$.kind') IN ('generation_variant','generation_standalone')
            LIMIT 2
        """, (job_id,)).fetchall()
        if len(rows) > 1:
            raise GenerationJobConflict("Multiple items match the interrupted save. Check the original item.")
        return rows[0]["id"] if rows else None

    def _store_input_reference_images(
        self, job_id: str, claim_token: str, references: list[PreparedReferenceImage],
    ) -> list[tuple[str | None, StoredImageInput]]:
        """Decode/write outside the SQLite writer lock. Never publish partial rows."""
        stored = []
        for data, name, image_id, provider, model in references:
            self._require_acceptance_claim(job_id, claim_token)
            media = store_image(self.library_path, data, name)
            stored.append((image_id, StoredImageInput(
                **vars(media), generation_provider=provider, generation_model=model, role="reference_image",
            )))
        return stored

    def _attach_image(self, conn, item_id: str, image: StoredImageInput, *,
                      prior_result_id: str | None = None) -> str:
        # Dedupe under the same write lock as the originating job's receipt.
        row = None
        if prior_result_id:
            row = conn.execute(
                "SELECT id, item_id, role, file_sha256, original_path FROM images WHERE id=?",
                (prior_result_id,),
            ).fetchone()
            if row is not None and (row["item_id"] != item_id or row["role"] != image.role
                                    or row["file_sha256"] != image.file_sha256):
                raise GenerationJobConflict("The interrupted save no longer matches the original image")
        if row is None:
            # Cleanup may have removed a broken legacy row. An explicit resume
            # can recreate it on the original live item from the verified result.
            # Store paths can change with the month or filename extension.
            row = conn.execute("""
                SELECT id, file_sha256, original_path FROM images
                WHERE item_id=? AND role=? AND (file_sha256=? OR original_path=?)
                ORDER BY created_at, id LIMIT 1
            """, (item_id, image.role, image.file_sha256, image.original_path)).fetchone()
        if row is not None:
            if row["file_sha256"] and row["file_sha256"] != image.file_sha256:
                raise GenerationJobConflict("Library image identity changed during acceptance")
            path = self.items._safe_library_file(row["original_path"])
            if path is None or not path.is_file():
                raise GenerationJobConflict("Library image is missing. Check the original item.")
            if _file_sha256(path) != image.file_sha256:
                raise GenerationJobConflict("The existing Library image does not match the saved bytes")
            return row["id"]
        return self.items.add_image_in_transaction(conn, item_id, image)

    def _claim_acceptance(
        self,
        job_id: str,
        *,
        require_source_item: bool,
        acceptance_mode: str | None = None,
        target_item_id: str | None = None,
        submission=None,
    ) -> tuple[GenerationJobRecord, str]:
        claim_token = new_id("accept")
        requested_mode = acceptance_mode or ("existing_item" if require_source_item else "new_item")
        with connect(self.library_path) as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute("SELECT * FROM generation_jobs WHERE id=?", (job_id,)).fetchone()
            if row is None:
                raise KeyError(job_id)
            if require_source_item and not row["source_item_id"]:
                raise GenerationJobConflict("Generation job has no source item to attach to")
            if row["status"] != "succeeded" or not row["result_path"]:
                raise GenerationJobConflict("Generation job must be succeeded before accept")
            if row["accepted_image_id"]:
                raise GenerationJobConflict("Generation job is already finalized")
            metadata = _from_json(row["metadata"], {})
            if not isinstance(metadata, dict):
                metadata = {}
            if metadata.get(_ACCEPT_CLAIM_METADATA_KEY):
                if not _accept_claim_is_stale(metadata, row["updated_at"]):
                    raise GenerationJobConflict("Generation job is already being accepted")
                existing_mode = _accept_claim_mode(metadata)
                prior = metadata[_ACCEPT_CLAIM_METADATA_KEY]
                if isinstance(prior, dict) and "submission" in prior:
                    stored = prior["submission"]
                    if (submission is None or not isinstance(stored, list) or len(stored) != 2
                            or stored[1] != submission.fingerprint):
                        raise GenerationJobConflict("This interrupted save requires its original target and options.")
                if existing_mode is not None and existing_mode != requested_mode:
                    raise GenerationJobConflict(
                        "This result has an interrupted save. Resume the same save action before choosing another."
                    )
            artifacts = self._acceptance_artifacts(metadata)
            target = (target_item_id or row["source_item_id"]) if requested_mode == "existing_item" else None
            # Older releases committed an item/image before the receipt. Only
            # inspect provenance when such a lease actually existed. A deleted
            # accepted image can leave a valid unrelated item with the same
            # provenance. A fresh save must never attach to it by accident.
            legacy = metadata.get(_ACCEPT_CLAIM_METADATA_KEY) and not metadata.get(_ACCEPT_ATOMIC_METADATA_KEY)
            if legacy and not artifacts:
                if requested_mode == "new_item":
                    recovered = self._legacy_new_item(conn, job_id)
                    if recovered:
                        artifacts = {"mode": "new_item", "item_id": recovered}
                elif row["source_item_id"] and conn.execute(
                    "SELECT 1 FROM images WHERE item_id=? AND file_sha256=? AND role='result_image'",
                    (row["source_item_id"], row["result_sha256"]),
                ).fetchone():
                    artifacts = {"mode": "existing_item", "item_id": row["source_item_id"]}
                if artifacts:
                    metadata[_ACCEPT_ARTIFACTS_METADATA_KEY] = artifacts
            if artifacts and artifacts.get("mode") != requested_mode:
                raise GenerationJobConflict("Resume the same interrupted save action.")
            recorded_target = artifacts.get("item_id") or metadata.get(_ACCEPT_ATOMIC_METADATA_KEY)
            if requested_mode == "existing_item" and recorded_target and recorded_target != target:
                raise GenerationJobConflict("This result has an interrupted save. Resume it with the same target item.")
            metadata[_ACCEPT_ATOMIC_METADATA_KEY] = target or True
            metadata.pop(_ACCEPT_CLAIM_METADATA_KEY, None)
            metadata.pop(_ACCEPT_CLAIM_TIMESTAMP_METADATA_KEY, None)
            claim_timestamp = now()
            metadata[_ACCEPT_CLAIM_METADATA_KEY] = {"token": claim_token, "mode": requested_mode}
            if submission is not None:
                metadata[_ACCEPT_CLAIM_METADATA_KEY]["submission"] = [submission.request_id, submission.fingerprint]
            metadata[_ACCEPT_CLAIM_TIMESTAMP_METADATA_KEY] = claim_timestamp
            cursor = conn.execute(
                """UPDATE generation_jobs
                   SET metadata=?, updated_at=?
                   WHERE id=? AND status='succeeded' AND accepted_image_id IS NULL AND metadata=?""",
                (_to_json(metadata), claim_timestamp, job_id, row["metadata"]),
            )
            if cursor.rowcount != 1:
                raise GenerationJobConflict("Generation job is already being accepted")
            conn.commit()
        return self.get_job(job_id), claim_token

    def _clear_stale_acceptance_claim(self, job_id: str) -> GenerationJobRecord:
        with connect(self.library_path) as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute("SELECT * FROM generation_jobs WHERE id=?", (job_id,)).fetchone()
            if row is None:
                raise KeyError(job_id)
            metadata = _from_json(row["metadata"], {})
            if not isinstance(metadata, dict):
                metadata = {}
            if self._acceptance_artifacts(metadata):
                # A failed resume releases its lease, not the partial legacy save.
                raise GenerationJobConflict(
                    "This result has an interrupted save. Save it again before discarding or retrying."
                )
            if not _accept_claim_is_stale(metadata, row["updated_at"]):
                conn.commit()
                return self._record_from_row(row)
            atomic = metadata.get(_ACCEPT_ATOMIC_METADATA_KEY)
            recovered_item = None if atomic else self._legacy_new_item(conn, job_id)
            recovered_image = None
            if not atomic and row["source_item_id"] and row["result_sha256"]:
                recovered_image = conn.execute(
                    """SELECT 1 FROM images
                       WHERE item_id=? AND role='result_image' AND file_sha256=?
                       LIMIT 1""",
                    (row["source_item_id"], row["result_sha256"]),
                ).fetchone()
            if recovered_item is not None or recovered_image is not None:
                conn.commit()
                raise GenerationJobConflict(
                    "This result has an interrupted save. Save it again before discarding or retrying."
                )
            metadata.pop(_ACCEPT_CLAIM_METADATA_KEY, None)
            metadata.pop(_ACCEPT_CLAIM_TIMESTAMP_METADATA_KEY, None)
            metadata.pop(_ACCEPT_ATOMIC_METADATA_KEY, None)
            cursor = conn.execute(
                "UPDATE generation_jobs SET metadata=?, updated_at=? WHERE id=? AND metadata=?",
                (_to_json(metadata), now(), job_id, row["metadata"]),
            )
            conn.commit()
        if cursor.rowcount != 1:
            return self.get_job(job_id)
        return self.get_job(job_id)

    def _release_acceptance(self, job_id: str, claim_token: str) -> None:
        with connect(self.library_path) as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute("SELECT status, metadata, updated_at FROM generation_jobs WHERE id=?", (job_id,)).fetchone()
            if row is None:
                conn.commit()
                return
            metadata = _from_json(row["metadata"], {})
            if not isinstance(metadata, dict):
                conn.commit()
                return
            current_token, _, _ = _accept_claim_info(metadata, row["updated_at"])
            if current_token != claim_token:
                conn.commit()
                return
            metadata.pop(_ACCEPT_CLAIM_METADATA_KEY, None)
            metadata.pop(_ACCEPT_CLAIM_TIMESTAMP_METADATA_KEY, None)
            metadata.pop(_ACCEPT_ATOMIC_METADATA_KEY, None)
            conn.execute(
                "UPDATE generation_jobs SET metadata=?, updated_at=? WHERE id=?",
                (_to_json(metadata), now(), job_id),
            )
            conn.commit()

    def _refresh_acceptance_claim(self, job_id: str, claim_token: str) -> bool:
        """Heartbeat a live acceptance lease without changing its ownership."""
        with connect(self.library_path) as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT status, accepted_image_id, metadata, updated_at FROM generation_jobs WHERE id=?",
                (job_id,),
            ).fetchone()
            if row is None:
                conn.commit()
                return False
            metadata = _from_json(row["metadata"], {})
            if not isinstance(metadata, dict):
                conn.commit()
                return False
            current_token, _, _ = _accept_claim_info(metadata, row["updated_at"])
            if row["status"] != "succeeded" or row["accepted_image_id"] or current_token != claim_token:
                conn.commit()
                return False
            timestamp = now()
            metadata[_ACCEPT_CLAIM_TIMESTAMP_METADATA_KEY] = timestamp
            cursor = conn.execute(
                """UPDATE generation_jobs
                   SET metadata=?, updated_at=?
                   WHERE id=? AND status='succeeded' AND accepted_image_id IS NULL AND metadata=?""",
                (_to_json(metadata), timestamp, job_id, row["metadata"]),
            )
            conn.commit()
            return cursor.rowcount == 1

    def _acceptance_claim_can_cleanup(self, job_id: str, claim_token: str) -> bool:
        """Allow cleanup for our claim or after a terminal losing transition."""
        with connect(self.library_path) as conn:
            row = conn.execute("SELECT status, metadata, updated_at FROM generation_jobs WHERE id=?", (job_id,)).fetchone()
        if row is None:
            return True
        metadata = _from_json(row["metadata"], {})
        if not isinstance(metadata, dict):
            return row["status"] in {"failed", "discarded", "cancelled"}
        current_token, _, _ = _accept_claim_info(metadata, row["updated_at"])
        if current_token == claim_token:
            return True
        return row["status"] in {"failed", "discarded", "cancelled"}

    def _require_acceptance_claim(self, job_id: str, claim_token: str) -> None:
        if not self._refresh_acceptance_claim(job_id, claim_token):
            raise GenerationJobConflict("Generation job acceptance claim is no longer owned")

    def _finalize_acceptance(
        self, job_id: str, image_id: str, claim_token: str, *, conn,
        auto_title: bool = False, manual_title: bool = False,
    ) -> None:
        timestamp = now()
        row = conn.execute("SELECT status, accepted_image_id, metadata, updated_at FROM generation_jobs WHERE id=?", (job_id,)).fetchone()
        if row is None:
            raise KeyError(job_id)
        metadata = _from_json(row["metadata"], {})
        current_token, _, _ = _accept_claim_info(metadata, row["updated_at"])
        if (
            row["status"] != "succeeded"
            or row["accepted_image_id"]
            or not isinstance(metadata, dict)
            or current_token != claim_token
        ):
            raise GenerationJobConflict(f"Generation job cannot be accepted; current status is {row['status']}")
        claim = metadata[_ACCEPT_CLAIM_METADATA_KEY]
        if isinstance(claim, dict) and claim.get("submission"):
            from .generation_submissions import Submission
            request_id, digest = claim["submission"]
            Submission(request_id, "accept", digest).record(conn, _to_json([job_id, image_id]))
        metadata.pop(_ACCEPT_CLAIM_METADATA_KEY, None)
        metadata.pop(_ACCEPT_CLAIM_TIMESTAMP_METADATA_KEY, None)
        metadata.pop(_ACCEPT_ARTIFACTS_METADATA_KEY, None)
        metadata.pop(_ACCEPT_ATOMIC_METADATA_KEY, None)
        cursor = conn.execute(
            """UPDATE generation_jobs
               SET status='accepted', accepted_image_id=?, accepted_at=?, updated_at=?, metadata=?
               WHERE id=? AND status='succeeded' AND accepted_image_id IS NULL""",
            (image_id, timestamp, timestamp, _to_json(metadata), job_id),
        )
        if cursor.rowcount != 1:
            raise GenerationJobConflict("Generation job could not be accepted")
        if auto_title:
            from .capture_organizer import register_gallery_title
            image = conn.execute("SELECT item_id FROM images WHERE id=?", (image_id,)).fetchone()
            register_gallery_title(
                conn, self.library_path, image["item_id"], image_id,
                auto_title=True, manual_title=manual_title,
            )

    def _complete_acceptance(
        self, job: GenerationJobRecord, claim_token: str, references: list[PreparedReferenceImage],
        *, item_id: str | None = None, new_item: ItemCreate | None = None,
        auto_title: bool = False, manual_title: bool = False,
    ) -> GenerationJobAcceptResult:
        artifacts = self._acceptance_artifacts(job.metadata)
        self._require_acceptance_claim(job.id, claim_token)
        result = self._prepare_result_image(job)
        self._require_acceptance_claim(job.id, claim_token)
        stored = self._store_prepared_image(result)
        if not self._refresh_acceptance_claim(job.id, claim_token):
            if self._acceptance_claim_can_cleanup(job.id, claim_token):
                self.items._remove_unreferenced_media_files({
                    stored.original_path, stored.thumb_path, stored.preview_path,
                })
            raise GenerationJobConflict("Generation job acceptance claim is no longer owned")
        result_input = StoredImageInput(
            **vars(stored), generation_provider=job.provider, generation_model=result_generation_model(job),
        )
        prepared = self._store_input_reference_images(job.id, claim_token, references)
        try:
            with connect(self.library_path) as conn:
                conn.execute("BEGIN IMMEDIATE")
                if new_item:
                    item_id = artifacts.get("item_id") or self.items.create_item_in_transaction(conn, new_item)
                if not item_id or not conn.execute(
                    "SELECT 1 FROM items WHERE id=? AND deleted_at IS NULL", (item_id,)
                ).fetchone():
                    raise KeyError(item_id)
                image_id = self._attach_image(conn, item_id, result_input,
                                              prior_result_id=artifacts.get("result_image_id"))
                for source_id, reference in prepared:
                    if new_item is None and source_id and conn.execute(
                        "SELECT 1 FROM images WHERE id=? AND item_id=? AND file_sha256=?",
                        (source_id, item_id, reference.file_sha256),
                    ).fetchone():
                        continue
                    self._attach_image(conn, item_id, reference)
                # Recheck ownership under lock. On conflict the result, references,
                # search, title job and receipt all roll back, including a new item.
                self._finalize_acceptance(job.id, image_id, claim_token, conn=conn,
                                          auto_title=auto_title, manual_title=manual_title)
                # Materialize both halves of this response from one snapshot.
                # A later removal and re-save must not substitute a new image ID.
                saved_row = conn.execute("SELECT * FROM generation_jobs WHERE id=?", (job.id,)).fetchone()
                response = GenerationJobAcceptResult(
                    job=self._record_from_row(saved_row), item=self.items.get_item_in_transaction(conn, item_id),
                )
                conn.commit()
        except ItemImageFileMissing as exc:
            raise GenerationJobConflict(str(exc)) from exc
        return response

    def accept_result(self, job_id: str, target_item_id: str | None = None, *, submission=None) -> GenerationJobAcceptResult:
        job, claim_token = self._claim_acceptance(
            job_id, require_source_item=target_item_id is None, acceptance_mode="existing_item",
            target_item_id=target_item_id, submission=submission,
        )
        try:
            item_id = target_item_id or job.source_item_id
            if not item_id:
                raise GenerationJobConflict("A target item is required to accept this result")
            self.items.get_item(item_id)
            references = self._prepare_input_reference_images(job, claim_token=claim_token) if target_item_id is None else []
            return self._complete_acceptance(job, claim_token, references, item_id=item_id)
        except Exception:
            self._release_acceptance(job_id, claim_token)
            raise

    def accept_result_as_new_item(self, job_id: str, overrides: GenerationJobAcceptAsNewItemRequest | None = None,
                                  *, submission=None) -> GenerationJobAcceptResult:
        job, claim_token = self._claim_acceptance(job_id, require_source_item=False, submission=submission)
        try:
            source_item = self.items.get_item(job.source_item_id, include_trashed=True) if job.source_item_id else None
        except Exception:
            self._release_acceptance(job_id, claim_token)
            raise
        prompt_text = job.edited_prompt_text if job.edited_prompt_text is not None else job.prompt_text
        if not prompt_text.strip():
            self._release_acceptance(job_id, claim_token)
            raise GenerationJobConflict("Generation job has no prompt text for a new item")
        overrides = overrides or GenerationJobAcceptAsNewItemRequest()
        provenance = {
            "kind": "generation_variant" if job.source_item_id else "generation_standalone",
            "source_language": job.prompt_language or "en",
            "source_item_id": job.source_item_id,
            "source_generation_job_id": job.id,
            "provider": job.provider,
            "model": job.model,
            "mode": job.mode,
            "parameters": _generation_provenance_parameters(job.parameters),
        }
        if job.provider == "openai_compatible":
            provenance["model"] = result_generation_model(job)
            provenance["requested_model"] = job.model
            provenance["requested"] = sanitize_generation_parameters(job.metadata.get("requested", {}), redact_image_data=True)
            provenance["response"] = sanitize_generation_parameters(job.metadata.get("response", {}), redact_image_data=True)
            provenance["decoded_image"] = sanitize_generation_parameters(job.metadata.get("decoded_image", {"width": job.result_width, "height": job.result_height}), redact_image_data=True)
            for key in ("mismatches", "request_diagnostics"):
                if key in job.metadata:
                    provenance[key] = sanitize_generation_parameters({key: job.metadata[key]}, redact_image_data=True)[key]
        try:
            input_reference_images = self._prepare_input_reference_images(job, claim_token=claim_token)
            if overrides.prompts:
                prompts = []
                for index, prompt in enumerate(overrides.prompts):
                    prompt_provenance = sanitize_generation_parameters(prompt.provenance, redact_image_data=True)
                    prompt_provenance.update(provenance)
                    prompts.append(PromptIn(
                        language=prompt.language,
                        text=prompt.text,
                        is_primary=prompt.is_primary or index == 0,
                        is_original=prompt.is_original or index == 0,
                        provenance=prompt_provenance,
                    ))
            else:
                prompt_text, reference_provenance = self._library_agent_prompt(job, prompt_text, input_reference_images)
                prompts = [PromptIn(
                    language=job.prompt_language or "en",
                    text=prompt_text,
                    is_primary=True,
                    is_original=True,
                    provenance={**provenance, **reference_provenance},
                )]
        except Exception:
            self._release_acceptance(job_id, claim_token)
            raise
        default_title = f"{source_item.title} Variant" if source_item else "Generated image"
        default_notes = f"Variant generated from item {job.source_item_id} via GenerationJob {job.id}." if source_item else f"Generated via GenerationJob {job.id}."
        try:
            new_item = ItemCreate(
                title=(overrides.title or default_title).strip() or default_title,
                model=overrides.model or ((result_generation_model(job) or "Unreported") if job.provider == "openai_compatible" else (job.model or (source_item.model if source_item else "ChatGPT Image2"))),
                source_name=overrides.source_name if overrides.source_name is not None else "Generation variant",
                source_url=overrides.source_url if overrides.source_url is not None else (source_item.source_url if source_item else None),
                author=overrides.author if overrides.author is not None else "User",
                cluster_id=None if overrides.cluster_name else (source_item.cluster.id if source_item and source_item.cluster else None),
                cluster_name=overrides.cluster_name,
                tags=overrides.tags if overrides.tags is not None else ([tag.name for tag in source_item.tags] if source_item else []),
                prompts=prompts,
                notes=overrides.notes if overrides.notes is not None else default_notes,
            )
            return self._complete_acceptance(
                job, claim_token, input_reference_images, new_item=new_item,
                auto_title=overrides.auto_title, manual_title=bool(overrides.title and overrides.title.strip()),
            )
        except Exception:
            self._release_acceptance(job_id, claim_token)
            raise

    def _result_path_is_discardable(self, job: GenerationJobRecord) -> bool:
        if (
            job.status != "succeeded"
            or not job.result_path
            or job.accepted_image_id
            or (
                job.metadata.get(_ACCEPT_CLAIM_METADATA_KEY)
                and not _accept_claim_is_stale(job.metadata, job.updated_at)
            )
        ):
            return False
        result_rel = Path(job.result_path)
        if not (
            not result_rel.is_absolute()
            and ".." not in result_rel.parts
            and len(result_rel.parts) >= 3
            and result_rel.parts[0] == GENERATION_RESULT_ROOT
            and result_rel.parts[1] == job.id
        ):
            return False
        try:
            self._resolve_job_result_image_path(job)
        except GenerationJobConflict:
            return False
        return True

    def _result_path_has_item_image_references(self, result_path: str) -> bool:
        with connect(self.library_path) as conn:
            image_ref = conn.execute(
                """SELECT 1 FROM images
                   WHERE original_path=? OR thumb_path=? OR preview_path=?
                   LIMIT 1""",
                (result_path, result_path, result_path),
            ).fetchone()
            return image_ref is not None

    def _generation_jobs_referencing_result_path(self, job: GenerationJobRecord) -> list[GenerationJobRecord]:
        if not job.result_path:
            return []
        matches: list[GenerationJobRecord] = []
        with connect(self.library_path) as conn:
            rows = conn.execute(
                """SELECT * FROM generation_jobs
                   WHERE id<>?
                   ORDER BY created_at ASC""",
                (job.id,),
            ).fetchall()
        for row in rows:
            candidate = self._record_from_row(row)
            raw_images = candidate.parameters.get("input_images") if isinstance(candidate.parameters, dict) else None
            if not isinstance(raw_images, list):
                continue
            for raw in raw_images:
                if isinstance(raw, dict) and raw.get("result_path") == job.result_path:
                    matches.append(candidate)
                    break
        return matches

    def _repair_generation_job_references_to_result(self, job: GenerationJobRecord) -> int:
        if not job.result_path:
            return 0
        with _DISCARD_REPAIR_LOCK:
            repaired_count = 0
            downstream_ids = [downstream.id for downstream in self._generation_jobs_referencing_result_path(job)]
            for downstream_id in downstream_ids:
                with connect(self.library_path) as conn:
                    conn.execute("BEGIN IMMEDIATE")
                    row = conn.execute("SELECT * FROM generation_jobs WHERE id=?", (downstream_id,)).fetchone()
                    if row is None:
                        conn.commit()
                        continue
                    downstream = self._record_from_row(row)
                    parameters = dict(downstream.parameters or {})
                    raw_images = parameters.get("input_images")
                    if not isinstance(raw_images, list):
                        conn.commit()
                        continue
                    changed = False
                    copy_metadata = []
                    new_images = []
                    for raw in raw_images:
                        if not isinstance(raw, dict):
                            new_images.append(raw)
                            continue
                        spec = dict(raw)
                        if spec.get("result_path") == job.result_path:
                            clone = self._clone_generation_result_input(
                                job_id=downstream.id,
                                result_path=job.result_path,
                                name=str(spec.get("name") or ""),
                                discarded_source=job,
                            )
                            if clone is not None:
                                copied_path, meta = clone
                                spec["result_path"] = copied_path
                                if spec.get("preview_path") == job.result_path:
                                    spec["preview_path"] = copied_path
                                spec["source_result_path"] = job.result_path
                                spec["source_generation_job_id"] = job.id
                                spec["cloned_from_generation_result"] = True
                                spec["frozen_sha256"] = meta["sha256"]
                                copy_metadata.append(meta)
                                changed = True
                        new_images.append(spec)
                    if not changed:
                        conn.commit()
                        continue
                    parameters["input_images"] = new_images
                    metadata = dict(downstream.metadata or {})
                    existing_copies = metadata.get("reference_image_copies")
                    if not isinstance(existing_copies, list):
                        existing_copies = []
                    existing_copies.extend(copy_metadata)
                    metadata["reference_image_copies"] = existing_copies
                    metadata["reference_image_repair"] = {
                        "repaired_from_discard_job_id": job.id,
                        "source_result_path": job.result_path,
                        "repaired_at": now(),
                    }
                    conn.execute(
                        "UPDATE generation_jobs SET parameters=?, metadata=?, updated_at=? WHERE id=?",
                        (_to_json(parameters), _to_json(metadata), now(), downstream.id),
                    )
                    conn.commit()
                repaired_count += 1
            return repaired_count

    @staticmethod
    def _has_result_marker(result_abs: Path) -> bool:
        from backend.services.agent_native_result_recovery import NATIVE_RECEIPT_NAME
        from backend.services.generation_result_recovery import RECEIPT_NAME
        return any(os.path.lexists(result_abs.parent / name) for name in (NATIVE_RECEIPT_NAME, RECEIPT_NAME))

    def _check_discard_markers(self, job_id: str, result_abs: Path) -> None:
        # Older versions / interrupted cleanup can leave a receipt after a
        # successful commit. Reuse full local proof checks before discarding.
        if self._has_result_marker(result_abs):
            self.recover_local_result(job_id)
            if self._has_result_marker(result_abs):
                raise GenerationJobConflict("Local result evidence could not be cleared safely")

    def _remove_discarded_result_file(self, result_abs: Path) -> None:
        if self._has_result_marker(result_abs):
            raise GenerationJobConflict("Local result evidence still requires verification")
        try:
            result_abs.unlink()
        except FileNotFoundError:
            pass
        except OSError as exc:
            raise GenerationJobConflict("Generation result could not be removed. Retry the discard.") from exc
        with suppress(OSError):
            result_abs.parent.rmdir()

    def _mark_discard_repair_complete(self, job_id: str, result_path: str) -> None:
        with connect(self.library_path) as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute("SELECT status, metadata FROM generation_jobs WHERE id=?", (job_id,)).fetchone()
            if row is None or row["status"] != "discarded":
                conn.commit()
                return
            metadata = _from_json(row["metadata"], {})
            if not isinstance(metadata, dict):
                conn.commit()
                return
            if not metadata.get("discard_repair_pending") or metadata.get("discarded_result_path") != result_path:
                conn.commit()
                return
            metadata.pop("discard_repair_pending", None)
            metadata.pop("discarded_result_sha256", None)
            conn.execute(
                "UPDATE generation_jobs SET metadata=?, updated_at=? WHERE id=?",
                (_to_json(metadata), now(), job_id),
            )
            conn.commit()

    def _resume_pending_discard_repair(self, job_id: str) -> GenerationJobRecord | None:
        with connect(self.library_path) as conn:
            row = conn.execute("SELECT * FROM generation_jobs WHERE id=?", (job_id,)).fetchone()
        if row is None or row["status"] != "discarded":
            return None
        metadata = _from_json(row["metadata"], {})
        if not isinstance(metadata, dict) or not metadata.get("discard_repair_pending"):
            return None
        result_path = metadata.get("discarded_result_path")
        if not isinstance(result_path, str) or not result_path:
            return None
        job = self._record_from_row(row).model_copy(update={"result_path": result_path})
        self._repair_generation_job_references_to_result(job)
        try:
            result_abs = self._resolve_job_result_image_path(job)
        except GenerationJobConflict as exc:
            if "missing" not in str(exc).lower():
                raise
            self._mark_discard_repair_complete(job_id, result_path)
            return self.get_job(job_id)
        self._remove_discarded_result_file(result_abs)
        self._mark_discard_repair_complete(job_id, result_path)
        return self.get_job(job_id)

    def resume_pending_discard_repairs(self) -> list[GenerationJobRecord]:
        with connect(self.library_path) as conn:
            rows = conn.execute(
                "SELECT id, metadata FROM generation_jobs WHERE status='discarded' ORDER BY created_at ASC"
            ).fetchall()
        resumed: list[GenerationJobRecord] = []
        for row in rows:
            metadata = _from_json(row["metadata"], {})
            if not isinstance(metadata, dict) or not metadata.get("discard_repair_pending"):
                continue
            try:
                repaired = self._resume_pending_discard_repair(row["id"])
            except (GenerationJobConflict, OSError):
                logger.warning("Could not resume discard repair for %s", row["id"], exc_info=True)
                continue
            if repaired is not None:
                resumed.append(repaired)
        return resumed

    def discard_job(self, job_id: str) -> GenerationJobRecord:
        pending = self._resume_pending_discard_repair(job_id)
        if pending is not None:
            return pending
        job = self._clear_stale_acceptance_claim(job_id)
        if job.status == "accepted" or job.accepted_image_id:
            raise GenerationJobConflict("Accepted generation jobs cannot be discarded")
        if not self._result_path_is_discardable(job):
            raise GenerationJobConflict("Only transient generation results in a safe path can be discarded")
        if self._result_path_has_item_image_references(job.result_path or ""):
            raise GenerationJobConflict("Generation result is saved to library data and cannot be discarded")
        # The terminal transition owns the discard before any downstream repair
        # can mutate another job. A competing status update therefore wins or
        # loses before repair, never after a side effect has been applied.
        result_abs = self._resolve_job_result_image_path(job)
        self._check_discard_markers(job_id, result_abs)
        timestamp = now()
        with connect(self.library_path) as conn:
            conn.execute("BEGIN IMMEDIATE")
            current = conn.execute(
                "SELECT status, result_path, accepted_image_id, metadata, updated_at FROM generation_jobs WHERE id=?",
                (job_id,),
            ).fetchone()
            if current is None:
                raise KeyError(job_id)
            metadata = _from_json(current["metadata"], {})
            if not isinstance(metadata, dict):
                metadata = {}
            if (
                current["status"] != "succeeded"
                or current["result_path"] != job.result_path
                or current["accepted_image_id"]
                or metadata.get(_ACCEPT_CLAIM_METADATA_KEY)
                or self._acceptance_artifacts(metadata)
            ):
                raise GenerationJobConflict(f"Only transient succeeded generation results can be discarded; current status is {current['status']}")
            metadata.pop(_ACCEPT_CLAIM_METADATA_KEY, None)
            metadata.pop(_ACCEPT_CLAIM_TIMESTAMP_METADATA_KEY, None)
            metadata = sanitize_generation_parameters(metadata, redact_image_data=True)
            metadata["discarded_result_path"] = job.result_path
            metadata["discard_repair_pending"] = True
            metadata["discarded_result_sha256"] = job.result_sha256
            cursor = conn.execute(
                """
                UPDATE generation_jobs
                SET status='discarded', result_path=NULL, result_width=NULL, result_height=NULL, result_sha256=NULL,
                    metadata=?, discarded_at=?, updated_at=?
                WHERE id=? AND status='succeeded' AND accepted_image_id IS NULL
                """,
                (_to_json(metadata), timestamp, timestamp, job_id),
            )
            conn.commit()
        if cursor.rowcount != 1:
            current = self.get_job(job_id)
            raise GenerationJobConflict(f"Only transient succeeded generation results can be discarded; current status is {current.status}")
        self._repair_generation_job_references_to_result(job)
        self._remove_discarded_result_file(result_abs)
        self._mark_discard_repair_complete(job_id, job.result_path or "")
        return self.get_job(job_id)

    def _check_gallery_retry(self, conn, row):
        """Only the Agent retry path can validate its whole chain and frozen authorization."""
        metadata = _from_json(row['metadata'], {})
        if lineage.gallery_blocked(conn, row['id'], row['provider'], metadata, library=self.library_path):
            raise GenerationJobConflict('请在 Agent 中核对原请求并确认当前生图配置，不能从旧入口重复提交。')
        if row['status'] == 'failed' and image_outcome_unknown(
                row['provider'], metadata, started_at=row['started_at'], error=row['error']):
            raise GenerationJobConflict('原图片请求的结果尚未确认，请先核对原请求，不能重复提交。')

    def _gallery_retry_source(self, job_id):
        with connect(self.library_path) as conn:
            row = conn.execute("SELECT * FROM generation_jobs WHERE id=?", (job_id,)).fetchone()
            if row is None:
                raise KeyError(job_id)
            self._check_gallery_retry(conn, row)
        return self._record_from_row(row)

    def _prepare_retry_inputs(self, job, retry_id: str, reason: str, *, created_files=None) -> tuple[dict, dict]:
        require_oauth_prompt(job)
        parameters = sanitize_generation_parameters(job.parameters)
        specs = parameters.get("input_images")
        if job.provider == "openai_compatible":
            specs = compatible_input_specs(job)
        elif job.provider in OAUTH_IMAGE_PROVIDERS:
            specs = oauth_input_specs(job)
            if not specs and job.mode in REFERENCE_MODES:
                raise GenerationJobConflict("Missing reference image for editing")
        if specs:
            inputs = []
            for raw in specs:
                if not isinstance(raw, dict):
                    raise GenerationJobConflict("Invalid reference image")
                spec = dict(raw)
                if spec.get("source") == "library" and not spec.get("result_path"):
                    # Pre-snapshot jobs only carried a Library ID.
                    prepared, _ = self._prepare_library_reference_inputs(
                        retry_id, {"input_images": [spec]}, created_files=created_files)
                    spec = prepared["input_images"][0]
                elif spec.get("source") != "library" and spec.get("data_url"):
                    # Legacy uploads always sent their inline pixels first.
                    for key in ("result_path", "preview_path", "source_result_path",
                                "source_generation_job_id", "cloned_from_generation_result"):
                        spec.pop(key, None)
                inputs.append(spec)
            parameters["input_images"] = inputs
        prepared, copies = self._prepare_reference_input_clones(
            retry_id, parameters, retry_of=job.id, created_files=created_files)
        metadata = {"retry_of_generation_job_id": job.id, "retry_reason": reason}
        for key in ("gallery_edit", "_queued_target"):
            if key in job.metadata:
                metadata[key] = job.metadata[key]
        if copies:
            metadata["reference_image_copies"] = copies
        return prepared, metadata

    def retry_failed_job(self, job_id: str) -> GenerationJobRecord:
        self.assert_no_local_result_pending(job_id)
        retry_id = new_id("gen")
        timestamp = now()
        created_files = {}
        try:
            job = self._gallery_retry_source(job_id)
            if job.status != "failed":
                raise GenerationJobConflict(f"Only failed generation jobs can be retried; current status is {job.status}")
            job = self._restore_compatible_request(job)
            prepared_parameters, retry_metadata = self._prepare_retry_inputs(
                job, retry_id, "failed_retry", created_files=created_files)
            with connect(self.library_path) as conn:
                conn.execute("BEGIN IMMEDIATE")
                current = conn.execute("SELECT * FROM generation_jobs WHERE id=?", (job_id,)).fetchone()
                if current is None:
                    raise KeyError(job_id)
                if current["status"] != "failed":
                    raise GenerationJobConflict(f"Only failed generation jobs can be retried; current status is {current['status']}")
                original_metadata = _from_json(current["metadata"], {})
                if not isinstance(original_metadata, dict):
                    original_metadata = {}
                original_metadata = sanitize_generation_parameters(original_metadata, redact_image_data=True)
                self._check_gallery_retry(conn, current)
                self.assert_no_local_result_pending(job_id)
                if original_metadata.get("retried_by_generation_job_id"):
                    raise GenerationJobConflict("Failed generation job has already been retried")
                if original_metadata.get("_generation_preflight_failed") != job.metadata.get("_generation_preflight_failed"):
                    raise GenerationJobConflict("Another run already consumed this preflight retry")
                # Consume the single-use /run permission, but keep the evidence
                # that this parent never dispatched for the child's lineage check.
                if original_metadata.pop("_generation_preflight_failed", None) is True:
                    if original_metadata.get("error_diagnostics") is None:
                        original_metadata["error_diagnostics"] = {"category": "local_validation"}
                original_metadata["retried_by_generation_job_id"] = retry_id
                cursor = conn.execute(
                    """
                    UPDATE generation_jobs
                    SET metadata=?, updated_at=?
                    WHERE id=? AND status='failed' AND metadata=?
                    """,
                    (_to_json(original_metadata), timestamp, job.id, current["metadata"]),
                )
                if cursor.rowcount != 1:
                    raise GenerationJobConflict("Failed generation job has already been retried")
                conn.execute(
                    """
                    INSERT INTO generation_jobs(
                        id, source_item_id, mode, provider, model, status, prompt_language,
                        prompt_text, edited_prompt_text, reference_image_ids, parameters,
                        metadata, generation_group_id, generation_group_index, generation_group_size,
                        created_at, updated_at
                    ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                    """,
                    (
                        retry_id,
                        job.source_item_id,
                        job.mode,
                        job.provider,
                        job.model,
                        "queued",
                        job.prompt_language,
                        job.prompt_text,
                        job.edited_prompt_text,
                        _to_json(job.reference_image_ids),
                        _to_json(prepared_parameters),
                        _to_json(retry_metadata),
                        job.generation_group_id,
                        job.generation_group_index,
                        job.generation_group_size,
                        timestamp,
                        timestamp,
                    ),
                )
                result = self._job_in_transaction(conn, retry_id)
                conn.commit()
                return result
        except Exception:
            if created_files:
                self._cleanup_uncommitted_job(retry_id, created_files)
            raise

    def discard_and_retry_job(self, job_id: str) -> GenerationJobRetryResult:
        self.assert_no_local_result_pending(job_id)
        # A concurrent caller must not mistake an in-progress discard repair for
        # a previous interrupted operation and report a second successful claim.
        with _DISCARD_REPAIR_LOCK:
            return self._discard_and_retry_job(job_id)

    def _discard_and_retry_job(self, job_id: str) -> GenerationJobRetryResult:
        self._gallery_retry_source(job_id)
        pending = self._resume_pending_discard_repair(job_id)
        if pending is not None:
            retry_id = pending.metadata.get("retried_by_generation_job_id")
            if isinstance(retry_id, str) and retry_id:
                return GenerationJobRetryResult(discarded_job=pending, retry_job=self.get_job(retry_id))
        job = self._clear_stale_acceptance_claim(job_id)
        job = self._restore_compatible_request(job)
        if job.status == "accepted" or job.accepted_image_id:
            raise GenerationJobConflict("Saved generation jobs cannot be retried. Create a variant instead.")
        if job.status != "succeeded" or not job.result_path:
            raise GenerationJobConflict("Only unsaved ready generation results can be retried")
        if not self._result_path_is_discardable(job):
            raise GenerationJobConflict("Only transient generation results in a safe path can be retried")
        if self._result_path_has_item_image_references(job.result_path or ""):
            raise GenerationJobConflict("Generation result is saved to library data and cannot be retried")
        # As with discard_job, claim the terminal state before repairing any
        # downstream generation references.
        result_abs = self._resolve_job_result_image_path(job)
        self._check_discard_markers(job_id, result_abs)
        retry_id = new_id("gen")
        timestamp = now()
        prepared_parameters, retry_metadata = self._prepare_retry_inputs(job, retry_id, "discard_and_retry")
        with connect(self.library_path) as conn:
            conn.execute("BEGIN IMMEDIATE")
            current = conn.execute("SELECT * FROM generation_jobs WHERE id=?", (job_id,)).fetchone()
            if current is None:
                raise KeyError(job_id)
            current_metadata = _from_json(current["metadata"], {})
            if not isinstance(current_metadata, dict):
                current_metadata = {}
            self._check_gallery_retry(conn, current)
            self.assert_no_local_result_pending(job_id)
            if (
                current["status"] != "succeeded"
                or current["result_path"] != job.result_path
                or current["accepted_image_id"]
                or current_metadata.get(_ACCEPT_CLAIM_METADATA_KEY)
                or self._acceptance_artifacts(current_metadata)
            ):
                raise GenerationJobConflict(f"Only unsaved ready generation results can be retried; current status is {current['status']}")
            current_metadata.pop(_ACCEPT_CLAIM_METADATA_KEY, None)
            current_metadata.pop(_ACCEPT_CLAIM_TIMESTAMP_METADATA_KEY, None)
            discarded_metadata = sanitize_generation_parameters(current_metadata, redact_image_data=True)
            discarded_metadata["discarded_result_path"] = job.result_path
            discarded_metadata["discard_repair_pending"] = True
            discarded_metadata["discarded_result_sha256"] = job.result_sha256
            discarded_metadata["retried_by_generation_job_id"] = retry_id
            cursor = conn.execute(
                """
                UPDATE generation_jobs
                SET status='discarded', result_path=NULL, result_width=NULL, result_height=NULL, result_sha256=NULL,
                    metadata=?, discarded_at=?, updated_at=?
                WHERE id=? AND status='succeeded' AND accepted_image_id IS NULL
                """,
                (_to_json(discarded_metadata), timestamp, timestamp, job.id),
            )
            if cursor.rowcount != 1:
                conn.rollback()
                current = self.get_job(job_id)
                raise GenerationJobConflict(f"Only unsaved ready generation results can be retried; current status is {current.status}")
            conn.execute(
                """
                INSERT INTO generation_jobs(
                    id, source_item_id, mode, provider, model, status, prompt_language,
                    prompt_text, edited_prompt_text, reference_image_ids, parameters,
                    metadata, generation_group_id, generation_group_index, generation_group_size,
                    created_at, updated_at
                ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                """,
                (
                    retry_id,
                    job.source_item_id,
                    job.mode,
                    job.provider,
                    job.model,
                    "queued",
                    job.prompt_language,
                    job.prompt_text,
                    job.edited_prompt_text,
                    _to_json(job.reference_image_ids),
                    _to_json(prepared_parameters),
                    _to_json(retry_metadata),
                    job.generation_group_id,
                    job.generation_group_index,
                    job.generation_group_size,
                    timestamp,
                    timestamp,
                ),
            )
            conn.commit()
        self._repair_generation_job_references_to_result(job)
        self._remove_discarded_result_file(result_abs)
        self._mark_discard_repair_complete(job_id, job.result_path or "")
        return GenerationJobRetryResult(discarded_job=self.get_job(job.id), retry_job=self.get_job(retry_id))

    def cancel_job(self, job_id: str) -> GenerationJobRecord:
        job = self.get_job(job_id)
        if job.status not in {"queued", "running"}:
            raise GenerationJobConflict(f"Only queued or running generation jobs can be cancelled; current status is {job.status}")
        timestamp = now()
        with connect(self.library_path) as conn:
            cursor = conn.execute(
                """
                UPDATE generation_jobs
                SET status='cancelled', cancelled_at=?, completed_at=?, updated_at=?
                WHERE id=? AND status IN ('queued', 'running')
                """,
                (timestamp, timestamp, timestamp, job_id),
            )
            conn.commit()
        if cursor.rowcount != 1:
            current = self.get_job(job_id)
            raise GenerationJobConflict(f"Only queued or running generation jobs can be cancelled; current status is {current.status}")
        self.clear_stream_preview(job_id)
        return self.get_job(job_id)

    def create_job_set(self, payload: GenerationJobCreate, count: int, *, submission=None) -> GenerationJobSetRecord:
        if "local_edit" in payload.parameters:
            raise GenerationJobConflict("局部编辑一次只能提交一张图片。")
        queue_metadata = {}
        payload = self._freeze_compatible_request(payload, queue_metadata=queue_metadata)
        if count not in {1, 3, 5, 10}:
            raise GenerationJobConflict("Generation set count must be one of 1, 3, 5, or 10")
        if payload.provider == "manual_upload" and count != 1:
            raise GenerationJobConflict("Manual result upload supports one image at a time")
        if payload.source_item_id:
            self.items.get_item(payload.source_item_id)
        parameters = _sanitize_compatible_enqueue_parameters(payload.parameters) if payload.provider == "openai_compatible" else sanitize_generation_parameters(payload.parameters)
        input_images = parameters.get("input_images")
        input_limit = GENERATION_INPUT_LIMITS.get(payload.provider, MAX_GENERATION_INPUT_IMAGES)
        if isinstance(input_images, list) and len(input_images) > input_limit:
            raise GenerationJobConflict(f"Generation edit supports up to {input_limit} input images")
        generation_group_id = new_id("gen-group")
        self._verify_recipe_uploads(parameters)
        queue_metadata.update(self._gallery_edit(payload.mode, parameters))
        prepared_rows = []
        created_files: dict[str, dict[Path, str]] = {}
        timestamp = now()
        try:
            for index in range(1, count + 1):
                job_id = new_id("gen")
                owned = created_files.setdefault(job_id, {})
                prepared_parameters, library_reference_ids = self._prepare_library_reference_inputs(
                    job_id, parameters, created_files=owned)
                prepared_parameters, reference_image_copies = self._prepare_reference_input_clones(
                    job_id, prepared_parameters, persist_inline=payload.provider == "openai_compatible", created_files=owned)
                prepared_parameters = sanitize_generation_parameters(prepared_parameters)
                metadata = {"reference_image_copies": reference_image_copies} if reference_image_copies else {}
                metadata.update(queue_metadata)
                prepared_rows.append((
                    job_id,
                    payload.source_item_id,
                    payload.mode,
                    payload.provider,
                    payload.model,
                    "queued",
                    payload.prompt_language,
                    payload.prompt_text,
                    payload.edited_prompt_text,
                    _to_json(library_reference_ids or payload.reference_image_ids),
                    _to_json(prepared_parameters),
                    _to_json(metadata),
                    generation_group_id,
                    index,
                    count,
                    timestamp,
                    timestamp,
                ))
            with connect(self.library_path) as conn:
                if submission is not None:
                    submission.record(conn, generation_group_id)
                group = conn.execute(
                    "INSERT INTO generation_sets(generation_group_id, provider, total, created_at, updated_at) VALUES(?,?,?,?,?)",
                    (generation_group_id, payload.provider, count, timestamp, timestamp),
                )
                members = conn.executemany(
                    """
                    INSERT INTO generation_jobs(
                        id, source_item_id, mode, provider, model, status, prompt_language,
                        prompt_text, edited_prompt_text, reference_image_ids, parameters,
                        metadata, generation_group_id, generation_group_index, generation_group_size,
                        created_at, updated_at
                    ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                    """,
                    prepared_rows,
                )
                if group.rowcount != 1 or members.rowcount != count:
                    raise GenerationJobConflict("Incomplete generation set was not recorded")
                result = self._set_in_transaction(conn, generation_group_id, original_only=True)
                conn.commit()
                return result
        except Exception:
            for job_id, owned in created_files.items():
                if owned:
                    self._cleanup_uncommitted_job(job_id, owned)
            raise

    def cancel_active_jobs(self) -> int:
        """Cancel every queued or running job in one database update."""
        timestamp = now()
        with connect(self.library_path) as conn:
            conn.execute("BEGIN IMMEDIATE")
            rows = conn.execute("SELECT id FROM generation_jobs WHERE status IN ('queued', 'running')").fetchall()
            cursor = conn.execute(
                """
                UPDATE generation_jobs
                SET status='cancelled', cancelled_at=?, completed_at=?, updated_at=?
                WHERE status IN ('queued', 'running')
                """,
                (timestamp, timestamp, timestamp),
            )
            conn.commit()
        for row in rows:
            self.clear_stream_preview(row["id"])
        return int(cursor.rowcount)

    def get_provider_queue_state(self, provider: str) -> GenerationProviderQueueState:
        with connect(self.library_path) as conn:
            row = conn.execute("SELECT * FROM provider_queue_states WHERE provider=?", (provider,)).fetchone()
        return self._provider_queue_state_from_row(provider, row)

    def list_provider_queue_states(self, providers: list[str] | None = None) -> list[GenerationProviderQueueState]:
        requested = list(dict.fromkeys(str(provider) for provider in (providers or []) if provider))
        with connect(self.library_path) as conn:
            rows = conn.execute("SELECT * FROM provider_queue_states ORDER BY provider ASC").fetchall()
        by_provider = {row["provider"]: row for row in rows}
        names = requested or list(by_provider)
        return [self._provider_queue_state_from_row(provider, by_provider.get(provider)) for provider in names]

    def record_provider_rate_limit(self, provider: str, retry_after_seconds: int | None = None) -> GenerationProviderQueueState:
        timestamp = now()
        current_time = datetime.now(timezone.utc)
        with connect(self.library_path) as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute("SELECT * FROM provider_queue_states WHERE provider=?", (provider,)).fetchone()
            existing_until = _parse_timestamp(row["paused_until"]) if row else None
            if existing_until and existing_until > current_time:
                if retry_after_seconds is not None:
                    delay = max(0, min(300, int(retry_after_seconds)))
                    extended_until = current_time + timedelta(seconds=delay)
                    if extended_until > existing_until:
                        conn.execute(
                            """
                            UPDATE provider_queue_states
                            SET paused_until=?, retry_after_seconds=?, backoff_seconds=?, updated_at=?
                            WHERE provider=?
                            """,
                            (extended_until.isoformat(), delay, delay, timestamp, provider),
                        )
                conn.commit()
                return self.get_provider_queue_state(provider)
            incident_count = (int(row["incident_count"]) if row else 0) + 1
            fallback = (60, 120, 240, 300)[min(incident_count - 1, 3)]
            delay = max(0, min(300, int(retry_after_seconds))) if retry_after_seconds is not None else fallback
            paused_until = (current_time + timedelta(seconds=delay)).isoformat()
            conn.execute(
                """
                INSERT INTO provider_queue_states(
                    provider, paused_until, retry_after_seconds, backoff_seconds,
                    incident_count, wave_active, updated_at
                ) VALUES(?,?,?,?,?,?,?)
                ON CONFLICT(provider) DO UPDATE SET
                    paused_until=excluded.paused_until,
                    retry_after_seconds=excluded.retry_after_seconds,
                    backoff_seconds=excluded.backoff_seconds,
                    incident_count=excluded.incident_count,
                    wave_active=0,
                    updated_at=excluded.updated_at
                """,
                (provider, paused_until, delay, delay, incident_count, 0, timestamp),
            )
            conn.commit()
        return self.get_provider_queue_state(provider)

    def mark_provider_wave_started(self, provider: str) -> None:
        timestamp = now()
        with connect(self.library_path) as conn:
            conn.execute(
                "UPDATE provider_queue_states SET wave_active=1, updated_at=? WHERE provider=? AND backoff_seconds > 0",
                (timestamp, provider),
            )
            conn.commit()

    def clear_provider_backoff_if_drained(self, provider: str, *, active_count: int) -> None:
        if active_count:
            return
        timestamp = now()
        with connect(self.library_path) as conn:
            row = conn.execute("SELECT * FROM provider_queue_states WHERE provider=?", (provider,)).fetchone()
            if row is None or not row["wave_active"]:
                return
            queued = conn.execute(
                "SELECT COUNT(*) FROM generation_jobs WHERE provider=? AND status='queued'",
                (provider,),
            ).fetchone()[0]
            if queued:
                return
            conn.execute(
                """
                UPDATE provider_queue_states
                SET paused_until=NULL, retry_after_seconds=0, backoff_seconds=0,
                    incident_count=0, wave_active=0, updated_at=?
                WHERE provider=?
                """,
                (timestamp, provider),
            )
            conn.commit()

    def _provider_queue_state_from_row(self, provider: str, row) -> GenerationProviderQueueState:
        if row is None:
            return GenerationProviderQueueState(provider=provider)
        paused_until = row["paused_until"]
        expiry = _parse_timestamp(paused_until)
        remaining = max(0, math.ceil((expiry - datetime.now(timezone.utc)).total_seconds())) if expiry else 0
        return GenerationProviderQueueState(
            provider=provider,
            paused=bool(expiry and expiry > datetime.now(timezone.utc)),
            paused_until=paused_until,
            retry_after_seconds=remaining,
            backoff_seconds=int(row["backoff_seconds"] or 0),
        )

    def queued_provider_candidates(self, providers: list[str], *, limit: int, active_ids: set[str],
                                   connection=None) -> dict[str, list[sqlite3.Row]]:
        """Read each candidate once. Only eligible rows can influence provider priority."""
        from backend.services.generation_result_recovery import evidence

        wanted = max(0, int(limit))
        if not wanted or not providers:
            return {}
        result = {}
        with (nullcontext(connection) if connection is not None else connect(self.library_path)) as conn:
            # A contradictory historical row cannot be claimed or declared
            # never sent. An unreadable reference list or batch position also
            # fails before the worker claim and would immediately requeue.
            if connection is None:
                conn.execute("BEGIN")
            # Share one read snapshot. After a provider has enough candidates,
            # exclude its backlog in SQLite and resume after this exact row.
            # The status/created index is read backwards, including its rowid tie.
            remaining = list(dict.fromkeys(providers))
            resume, params = "", ()
            while remaining:
                cursor = conn.execute(
                    f"""
                    SELECT id, provider, created_at, rowid, metadata FROM generation_jobs
                    WHERE provider IN ({','.join('?' for _ in remaining)}) AND status='queued' {resume}
                      AND {_NEVER_STARTED}
                      AND CASE WHEN json_valid(reference_image_ids) THEN json_type(reference_image_ids)='array' ELSE 0 END
                      AND typeof(generation_group_index) IN ('integer','null')
                      AND typeof(generation_group_size) IN ('integer','null')
                      AND CASE WHEN json_valid(metadata) THEN json_type(metadata)='object'
                        AND (json_type(metadata, '$.agent') IS NULL OR (
                          json_type(metadata, '$.agent.requestId')='text'
                          AND trim(json_extract(metadata, '$.agent.requestId'))!='' AND EXISTS (
                            SELECT 1 FROM agent_requests
                            WHERE agent_requests.id=json_extract(generation_jobs.metadata, '$.agent.requestId')
                              AND agent_requests.state IN ('queued','running','waiting_for_jobs')
                              AND agent_requests.stop_requested=0
                          )
                        ))
                      ELSE 0 END
                    ORDER BY created_at ASC, rowid DESC
                    """,
                    (*remaining, *params),
                )
                try:
                    for row in cursor:
                        job_id, provider = row["id"], row["provider"]
                        if job_id in active_ids:
                            continue
                        metadata = _from_json(row["metadata"], None)
                        if not _unclaimed_queue_metadata(metadata):
                            continue
                        # SQL guarantees these fields. Any local evidence on a
                        # queued job blocks dispatch, even an unreadable receipt.
                        # The worker independently validates a late result.
                        job = SimpleNamespace(id=job_id, provider=provider, metadata=metadata,
                                              status="queued", started_at=None, result_path=None)
                        if evidence(self.library_path, job) or lineage.retry_dispatch_blocked(
                                conn, self, job_id, provider, metadata):
                            continue
                        result.setdefault(provider, []).append(row)
                        if len(result[provider]) == wanted:
                            remaining.remove(provider)
                            resume = "AND (created_at, -rowid) > (?, ?)"
                            params = (row["created_at"], -row["rowid"])
                            break
                    else:
                        return result
                finally:
                    cursor.close()
        return result

    def next_queued_provider_jobs(self, provider: str, *, limit: int) -> list[GenerationJobRecord]:
        with connect(self.library_path) as conn:
            conn.execute("BEGIN")
            rows = self.queued_provider_candidates([provider], limit=limit, active_ids=set(), connection=conn)
            ids = [row["id"] for row in rows.get(provider, ())]
            jobs = [self._record_from_row(row) for row in self._rows_by_ids(conn, ids)]
        return [job for job in jobs if not job.metadata.get("local_result_recovery")]

    def _record_from_row(self, row, *, connection=None) -> GenerationJobRecord:
        inspect_staging = row['status'] not in {'succeeded', 'accepted'}
        if inspect_staging:
            active_key = (str(self.library_path.resolve()), row['id'])
            with _RESULT_STATE_LOCK:
                staging_epoch = _RESULT_STAGING_EPOCH
                was_staging = active_key in _RESULT_STAGING_ACTIVE
        data = dict(row)
        data["reference_image_ids"] = [str(value) for value in _from_json(data.get("reference_image_ids"), [])]
        params = _from_json(data.get("parameters"), {})
        meta = _from_json(data.get("metadata"), {})
        data["parameters"] = params if isinstance(params, dict) else {}
        data["metadata"] = meta if isinstance(meta, dict) else {}
        # Recovery availability is a read-time projection of local evidence,
        # never an assertion accepted from provider-supplied metadata.
        data['metadata'].pop('local_result_recovery',None)
        data['metadata'].pop('retry_lineage_blocked', None)
        if (connection is not None and lineage.PARENT in data['metadata'] and not isinstance(meta.get('agentRetry'), dict)
                and lineage.gallery_blocked(connection, row['id'], row['provider'], meta)):
            data['metadata']['retry_lineage_blocked'] = True
        # Old records are projected safely, without mutating their stored history.
        if data["status"] == "failed":
            interrupted = legacy_interruption(data["provider"], data["metadata"],
                                              started_at=data.get("started_at"), error=data.get("error"))
            if interrupted and not isinstance(data["metadata"].get("error_diagnostics"), dict):
                data["metadata"]["error_diagnostics"] = {"category": interrupted}
        diagnostics = data['metadata'].get('error_diagnostics')
        uncertain = data['status'] == 'failed' and image_outcome_unknown(
            data['provider'], data['metadata'], started_at=data.get('started_at'), error=data.get('error'))
        # An Agent link alone blocks unsafe replay but is not evidence of a paid
        # dispatch. Preserve the historical status of never-started children.
        if (isinstance(diagnostics, dict) or data['metadata'].get('restored_outcome_unknown')
                or (uncertain and image_dispatch_possible(data['metadata'], data.get('started_at')))):
            failure = classify_failure(diagnostics)
            if uncertain:
                failure['outcomeUnknown'] = True
                if data['metadata'].get('restored_outcome_unknown'):
                    reason = '历史备份中的任务未重发，请核对备份后原请求是否已完成。'
                    failure.update(kind='unknown', message=reason, detail=reason, reasonProvided=True)
                elif not diagnostics:
                    reason = '任务缺少最终回执，请按创建时间和请求模型核对供应商记录，避免重复计费。'
                    failure.update(kind='unknown', message=reason, detail=reason, reasonProvided=True)
            data['metadata']['failure'] = failure
            # An empty allowlist means that no HTTP receipt was available.
            data['metadata']['error_diagnostics'] = safe_diagnostics(diagnostics)
            if data.get('error') and (diagnostics is not None or data['metadata'].get('restored_outcome_unknown')):
                data['error'] = _failure_message(data['provider'], data['metadata']['error_diagnostics'], failure, data['error'])
        record = GenerationJobRecord(**data)
        from backend.services.generation_result_recovery import describe_evidence
        if inspect_staging and not was_staging:
            state = describe_evidence(self.library_path,record)
            if state is not None:
                # The row may have been read just before another worker
                # committed and removed its receipt. An unreferenced-looking
                # filename in that stale snapshot must not abort the Agent.
                with connect(self.library_path) as latest_connection:
                    latest = latest_connection.execute('SELECT status,result_path FROM generation_jobs WHERE id=?',(record.id,)).fetchone()
                # Only in-memory state is inspected while holding this lock.
                # Path.resolve/SQLite/file reads can yield to a committing
                # worker and must stay outside the atomic epoch+active check.
                with _RESULT_STATE_LOCK:
                    if (staging_epoch == _RESULT_STAGING_EPOCH and active_key not in _RESULT_STAGING_ACTIVE
                            and (latest is None or not (latest['status'] in {'succeeded','accepted'} and latest['result_path']))):
                        record.metadata['local_result_recovery'] = state
        return record
