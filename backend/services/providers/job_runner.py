"""Shared API-key image lifecycle; local recovery always precedes paid retry.

Extracted from the existing OpenAI-compatible runner without changing its claim,
freeze, preview, finality or recovery behavior. Legacy OAuth and Native executors
remain separate and continue using the original queue/receipt guards.
"""
from pathlib import Path
import hashlib
import time
from backend.services.generation_jobs import GenerationJobRepository, GenerationJobConflict
from backend.services.agent_diagnostics import UNVERIFIED_QUEUE_TARGET, safe_diagnostics
from .base import UnexpectedFinalImages


def missing_queue_binding(job, *, retry=False):
    """A profile ID alone does not identify the original destination or account."""
    parameters = job.parameters or {}
    metadata = getattr(job, 'metadata', {}) or {}
    if parameters.get('protocol', 'openai_compatible') != 'openai_compatible':
        return not parameters.get('protocol_profile_fingerprint')
    if '_queued_target' in metadata:
        return False  # The adapter compares it with the actual sending configuration.
    requested = metadata.get('requested')
    requested = requested if isinstance(requested, dict) else {}
    if metadata.get('agent') or metadata.get('agentRetry'):
        return True
    # A pre-profile task used the single legacy connection. Some old results
    # had 'legacy' added only on one side of the parameters/requested pair.
    if any(values.get('compatible_profile_id', 'legacy') != 'legacy' for values in (parameters, requested)):
        return True
    if 'compatible_profile_id' not in parameters:
        return False
    return not (retry and requested and 'compatible_profile_id' not in requested)


def run_image_job(provider, library_path, job_id, *, provider_id, error_type,
                  repository_factory=GenerationJobRepository):
    repo = repository_factory(library_path)
    job = repo.get_job(job_id)
    if job.provider != provider_id:
        raise GenerationJobConflict("Generation job provider must be openai_compatible")
    if job.status == "succeeded":
        return job
    if job.status != "queued":
        raise GenerationJobConflict("Generation job must be queued; failed paid jobs require explicit resubmission")
    # The earlier read is not a claim: another dispatcher may have already
    # called this paid request and persisted its failure in the meantime.
    repo.mark_running(job_id, queued_only=True)
    preparation_started = time.monotonic()
    try:
        repo.record_execution(job_id, 'preparing')
        provider.config.validate_path(library_path)
        if missing_queue_binding(job) and getattr(provider.config, 'agent_identity_verified', False) is not True:
            raise error_type(UNVERIFIED_QUEUE_TARGET, {
                'category': 'local_validation', 'configuration_reason': 'queued_target_unverified',
                'error': {'code': 'network_configuration'}})
        prompt = job.edited_prompt_text if job.edited_prompt_text is not None else (job.prompt_text or "")
        if not prompt.strip():
            raise error_type("Generation prompt is required")
        inputs = provider._input_images(job, Path(library_path))
        if getattr(job, "mode", "text_to_image") in {"image_edit", "text_reference_to_image"} and not inputs:
            raise error_type("This generation mode requires a reference image")
        parameters = dict(job.parameters or {})
        # Only the server-side queue receipt may supply this private binding.
        parameters.pop('_queued_target', None)
        if '_queued_target' in (getattr(job, 'metadata', {}) or {}):
            parameters['_queued_target'] = job.metadata['_queued_target']
        # Old jobs belonged to the original single provider, never a later default.
        parameters.setdefault("compatible_profile_id", "legacy")
        # Old queued tasks must keep their original nonstreaming request behavior.
        for key, value in {"base_url_mode": "versioned", "stream": False, "partial_images": 0, "response_format": "auto"}.items():
            parameters.setdefault(key, value)
        if getattr(job, "model", None):
            parameters["model"] = job.model
        if not parameters.get("model"):
            parameters["model"] = ((getattr(job, "metadata", {}) or {}).get("requested") or {}).get("model")
        if not parameters.get("model"):
            raise error_type("This legacy job has no frozen request model; select a model and create a new task before generating")
        options = {}
        binding = (getattr(job, 'metadata', None) or {}).get('gallery_edit') or {}
        if 'local_edit' in parameters or 'mask_sha256' in binding:
            from backend.services.gallery_mask import edit_input_png, prepare_mask
            if (len(inputs) != 1 or job.mode != "image_edit" or not binding.get('parent_id')
                    or parameters.get('protocol', 'openai_compatible') != 'openai_compatible'
                    or parameters.get('service_preset', 'generic') != 'generic'
                    or parameters['input_images'][0].get('source_generation_job_id') != binding['parent_id']):
                raise error_type("局部编辑的原图或协议不匹配。", {"category": "reference_missing"})
            try:
                source = inputs[0][1]
                mask = prepare_mask(source, parameters.get('local_edit'), parameters.get('size', 'auto'))
                inputs = [('reference-1.png', edit_input_png(source), 'image/png')]
            except ValueError as exc:
                raise error_type(str(exc), {"category": "reference_missing"}) from None
            if hashlib.sha256(mask).hexdigest() != binding.get('mask_sha256'):
                raise error_type("局部编辑的选区已改变。", {"category": "reference_missing"})
            options['edit_mask'] = mask
        repo.record_execution(job_id, 'generating', preparationMs=(time.monotonic() - preparation_started) * 1000)
        with repo.image_dispatch(job):
            result = provider.generate(prompt, parameters, inputs, **options,
                on_partial=lambda data, metadata: repo.stage_stream_preview(job_id, data, metadata))
        if isinstance(result, UnexpectedFinalImages):
            from backend.services.generation_result_recovery import job_directory, _image_details
            from backend.services.image_store import _atomic_write_bytes
            directory = job_directory(library_path, job_id)
            directory.mkdir(parents=True, exist_ok=True)
            for image in result.images:
                checked = _image_details(image.data)
                suffix = {'PNG': '.png', 'JPEG': '.jpg', 'WEBP': '.webp', 'GIF': '.gif'}[checked['format']]
                _atomic_write_bytes(directory / ('result-' + checked['sha256'] + suffix), image.data)
            # All obtained finals are retained, but a single authorized task
            # cannot silently select one or turn into several paid tasks.
            raise error_type('Unexpected image output count; obtained files are retained for local inspection')
        data, filename, metadata = result
        if options:
            from backend.services.gallery_mask import composite_edit
            from backend.services.generation_result_recovery import job_directory
            from backend.services.image_store import _atomic_write_bytes
            from backend.services.openai_compatible import _inspect_image
            # A paid proposal is evidence, never a protected final or a second job.
            # Preserve it if composition or local registration is interrupted.
            try:
                directory = job_directory(library_path, job_id)
                directory.mkdir(parents=True, exist_ok=True)
                raw = directory / ('edit-proposal-' + hashlib.sha256(data).hexdigest() + Path(filename).suffix)
                _atomic_write_bytes(raw, data)
                data = composite_edit(source, options['edit_mask'], data)
                filename = 'local-edit.png'
                metadata['proposal_image'] = metadata.get('decoded_image')
                metadata['decoded_image'] = _inspect_image(data, details=True)
            except Exception:
                diagnostics = safe_diagnostics(metadata.get('request_diagnostics') or {})
                raise error_type('局部合成未完成。', {**diagnostics, 'category': 'edit_composition'}) from None
        metadata["source_job_id"] = job_id
        provider_ms = (metadata.get('request_diagnostics') or {}).get('provider_ms')
        if 'request_diagnostics' in metadata:
            metadata['request_diagnostics'] = safe_diagnostics(metadata['request_diagnostics'])
        write_started = time.monotonic()
        repo.stage_result(job_id, data, filename, metadata, job_snapshot=job)
        if options:
            try:
                raw.unlink()
            except OSError:
                pass  # The verified result is already registered.
        repo.record_execution(job_id, 'processing_results', providerMs=provider_ms)
    except Exception as exc:
        # A result receipt that was persisted must never be reclassified by
        # a later instrumentation/read failure.
        if repo.get_job(job_id).status in {'succeeded', 'accepted', 'cancelled'}:
            raise
        if isinstance(repo.local_result_recovery(job_id), dict):
            # A provider success followed by a local write failure is not a
            # failed paid request. The original receipt can be repaired.
            return repo.get_job(job_id)
        message = str(exc) if isinstance(exc, error_type) else "Compatible image generation failed; no automatic retry was attempted"
        diagnostics = exc.diagnostics if isinstance(exc, error_type) else {"category": "internal_error"}
        failed = repo.mark_failed(job_id, message, diagnostics=diagnostics)
        phase = 'unknown' if (failed.metadata.get('failure') or {}).get('outcomeUnknown') else 'failed'
        repo.record_execution(job_id, phase, providerMs=diagnostics.get('provider_ms'))
        raise error_type(message, diagnostics) from None
    repo.record_execution(job_id, 'completed', resultWriteMs=(time.monotonic() - write_started) * 1000)
    return repo.get_job(job_id)


class ApiProfileExecutor:
    """Select the protocol frozen in an existing API-key image task."""
    def run_job(self, library_path, job_id):
        from backend.services.openai_compatible import OpenAICompatibleConfig, OpenAICompatibleError
        from .registry import image_provider_for_profile
        from .errors import ProviderError
        repo = GenerationJobRepository(library_path)
        job = repo.get_job(job_id)
        config = OpenAICompatibleConfig(library_path=library_path)
        try:
            provider = image_provider_for_profile({'protocol': job.parameters.get('protocol', 'openai_compatible')}, config=config)
        except ProviderError:
            if job.status == 'queued':
                repo.mark_running(job_id, queued_only=True)
                repo.mark_failed(job_id, 'Stored image protocol is not supported; no provider request was sent', diagnostics={'category': 'local_validation'})
            raise OpenAICompatibleError('Stored image protocol is not supported') from None
        return provider.run_job(library_path, job_id)
