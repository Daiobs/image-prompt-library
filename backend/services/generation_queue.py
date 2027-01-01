from __future__ import annotations

import sqlite3
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import suppress
from pathlib import Path
from threading import BoundedSemaphore, RLock, Timer
from typing import NamedTuple

from backend.schemas import GenerationProviderQueueState
from backend.services.agent_diagnostics import INTERRUPTED_BY_BACKEND_RESTART_ERROR
from backend.services.generation_jobs import GenerationJobConflict, GenerationJobRepository, require_oauth_prompt
from backend.services.openai_codex_native import (
    PROVIDER_ID as CODEX_PROVIDER_ID,
    OpenAICodexNativeProvider,
)
from backend.services.xai_grok_oauth import PROVIDER_ID as GROK_PROVIDER_ID, XaiGrokOAuthProvider
from backend.services.openai_compatible import PROVIDER_ID as COMPATIBLE_PROVIDER_ID, OpenAICompatibleProvider

from backend.services.providers.registry import automated_provider_ids, executor_for
from backend.services.providers.errors import ProviderError

AUTOMATED_PROVIDER_IDS = automated_provider_ids()

MAX_CONCURRENT_GENERATION_JOBS = 10
QUEUE_RESUME_RETRY_SECONDS = 5

_executor = ThreadPoolExecutor(max_workers=MAX_CONCURRENT_GENERATION_JOBS, thread_name_prefix="generation-job")
_lock = RLock()
_active: set[str] = set()
_active_providers: dict[str, str] = {}
_futures: dict[tuple[str, str], Future] = {}
_direct_futures: dict[str, set[Future]] = {}
_closing: set[str] = set()
_pause_timers: dict[tuple[str, str], Timer] = {}
_provider_slots = BoundedSemaphore(MAX_CONCURRENT_GENERATION_JOBS)


class _QueueSweep(NamedTuple):
    repo: GenerationJobRepository
    states: dict[str, GenerationProviderQueueState]
    ready: dict[str, list[sqlite3.Row]]


def _read_queues(library: Path, providers: list[str]) -> _QueueSweep:
    """Select one set of eligible heads for this wake, while the queue lock is held."""
    repo = GenerationJobRepository(library)
    states = {state.provider: state for state in repo.list_provider_queue_states(providers)}
    eligible = [provider for provider in providers if not states[provider].paused]
    ready = repo.queued_provider_candidates(
        eligible, limit=MAX_CONCURRENT_GENERATION_JOBS - len(_active), active_ids=_active
    )
    return _QueueSweep(repo, states, ready)


def open_generation_queue(library_path: Path | str) -> None:
    """Reopen this library only after its previous workers have settled."""
    key = str(Path(library_path).resolve())
    with _lock:
        if any(path == key for path, _ in _futures) or _direct_futures.get(key):
            raise GenerationJobConflict("Generation workers are still shutting down")
        _closing.discard(key)


def close_generation_queue(library_path: Path | str) -> None:
    """Stop new calls/retries; leave unstarted jobs durable for the next startup."""
    key = str(Path(library_path).resolve())
    with _lock:
        _closing.add(key)
        for timer_key in [timer_key for timer_key in _pause_timers if timer_key[0] == key]:
            _pause_timers.pop(timer_key).cancel()
        for (path, _), future in list(_futures.items()):
            if path == key:
                future.cancel()


def drain_generation_jobs(library_path: Path | str) -> None:
    """Keep the library lease until every already-started writer has returned.

    A running provider request cannot safely be killed or replayed. Its normal
    timeout still applies, and shutdown waits for its local result/failure writes.
    """
    key = str(Path(library_path).resolve())
    close_generation_queue(library_path)
    with _lock:
        futures = [future for (path, _), future in _futures.items() if path == key]
        futures.extend(_direct_futures.get(key, ()))
    for future in futures:
        with suppress(Exception):
            future.result()


def _discard_cancelled_job(key: tuple[str, str], future: Future) -> None:
    if future.cancelled():
        with _lock:
            if _futures.get(key) is future:
                _futures.pop(key)
                _active.discard(key[1])
                _active_providers.pop(key[1], None)


def recover_interrupted_generation_jobs(library_path: Path | str, *, provider: str = CODEX_PROVIDER_ID):
    """Fail persisted running jobs left behind by a prior backend process.

    The queue runner is process-local, so running jobs from a previous backend
    process do not have a live provider request or worker in this process.
    Mark them failed instead of silently rerunning paid/non-idempotent generation.
    Persisted queued jobs are still safe to drain because they have not started.
    """
    repo = GenerationJobRepository(Path(library_path))
    repo.recover_local_results(provider=provider)
    repo.resume_pending_discard_repairs()
    repo.clear_terminal_stream_previews()
    return repo.mark_running_provider_jobs_failed(provider, INTERRUPTED_BY_BACKEND_RESTART_ERROR)


def enqueue_generation_jobs(library_path: Path | str, *, provider: str = CODEX_PROVIDER_ID) -> None:
    """Wake committed jobs. A transient local outage must not orphan a fresh receipt."""
    library = Path(library_path)
    try:
        _start_queued_jobs(library, provider)
    except (OSError, sqlite3.Error):
        # Retry only the local queue scan. Active/claimed jobs cannot be sent again.
        _schedule_pause_wake(library, provider, QUEUE_RESUME_RETRY_SECONDS)


def _start_queued_jobs(library: Path, provider: str, *, sweep: _QueueSweep | None = None) -> None:
    """Start queued provider jobs up to the local concurrency cap.

    This is intentionally in-process/local-first. Queued jobs persist in SQLite; the
    active set only protects the current app process from launching more than ten
    provider calls at once.
    """
    key = str(library.resolve())
    with _lock:
        if key in _closing:
            return
        repo, states, ready = sweep or _read_queues(library, [provider])
        available = MAX_CONCURRENT_GENERATION_JOBS - len(_active)
        queued = ready.get(provider, [])
        # A sibling can report a rate limit while we inspect candidates.
        state = repo.get_provider_queue_state(provider) if queued and available > 0 else states[provider]
        if state.paused:
            _schedule_pause_wake(library, provider, state.retry_after_seconds)
            return
        if not queued:
            # A different provider taking the final slot must not carry an
            # already drained wave into this provider's next rate limit.
            if state.backoff_seconds:
                active_count = sum(active_provider == provider for active_provider in _active_providers.values())
                repo.clear_provider_backoff_if_drained(provider, active_count=active_count)
            return
        if available <= 0:
            return
        repo.mark_provider_wave_started(provider)
        for row in queued[:available]:
            job_id = row["id"]
            _active.add(job_id)
            _active_providers[job_id] = provider
            try:
                future = _executor.submit(_run_job_and_continue, library, job_id, provider)
            except Exception:
                _active.discard(job_id)
                _active_providers.pop(job_id, None)
                raise
            job_key = (key, job_id)
            _futures[job_key] = future
            future.add_done_callback(lambda done, key=job_key: _discard_cancelled_job(key, done))


def _run_job_and_continue(library_path: Path, job_id: str, provider: str) -> None:
    key = str(library_path.resolve())
    try:
        _provider_slots.acquire()
        try:
            with _lock:
                if key in _closing:
                    return
            _run_provider_job(library_path, job_id, provider)
        finally:
            _provider_slots.release()
    except Exception:
        # Provider/repository code records failed/cancelled state where possible.
        # The queue runner must never die because one job failed.
        pass
    finally:
        with _lock:
            _active.discard(job_id)
            _active_providers.pop(job_id, None)
            _futures.pop((key, job_id), None)
            if key not in _closing:
                _continue_automated_generation_queues(library_path, completed_provider=provider)


def run_generation_job_now(library_path: Path | str, job_id: str):
    """Run a synchronous native job without exceeding the shared provider cap."""
    library = Path(library_path)
    key = str(library.resolve())
    future = Future()
    with _lock:
        if key in _closing:
            raise GenerationJobConflict("The generation queue is shutting down")
        if not _provider_slots.acquire(blocking=False):
            raise GenerationJobConflict("The generation provider is at its concurrency limit; wait for a running job to finish")
        _direct_futures.setdefault(key, set()).add(future)
    try:
        job = GenerationJobRepository(library).get_job(job_id)
        if (job.provider == CODEX_PROVIDER_ID and job.status == "failed"
                and (job.metadata or {}).get("_generation_preflight_failed") is True):
            return _run_provider_job(library, job_id, job.provider, allow_preflight_retry=True)
        return _run_provider_job(library, job_id, job.provider)
    finally:
        _provider_slots.release()
        with _lock:
            _direct_futures[key].discard(future)
            if not _direct_futures[key]:
                _direct_futures.pop(key)
            future.set_result(None)


def _run_provider_job(library, job_id, provider, *, allow_preflight_retry=False):
    repo = GenerationJobRepository(library)
    job = repo.get_job(job_id)
    if repo.local_result_recovery(job_id) is not None:
        return repo.recover_local_result(job_id)
    if job.status == "queued" or allow_preflight_retry:
        # Older queues can contain blank OAuth prompts. Both OAuth adapters
        # must honor an explicit empty edit, including a direct preflight retry.
        try:
            require_oauth_prompt(job)
        except GenerationJobConflict as error:
            if job.status == "queued":
                repo.mark_preflight_failed(job_id, str(error))
            raise
    if provider == CODEX_PROVIDER_ID and allow_preflight_retry:
        return _provider_for(provider).run_job(library, job_id, allow_preflight_retry=True)
    if provider in {COMPATIBLE_PROVIDER_ID, "agent_native_batch"} and (job.metadata or {}).get("agentRetry"):
        from .agent_image_retry import run_agent_image_retry
        return run_agent_image_retry(library, job_id)
    if provider == COMPATIBLE_PROVIDER_ID and (job.metadata or {}).get("agent"):
        from .agent_execution import run_compatible_agent_job
        return run_compatible_agent_job(library, job_id)
    return _provider_for(provider).run_job(library, job_id)


def _provider_for(provider: str):
    try:
        return executor_for(provider)
    except ProviderError:
        raise GenerationJobConflict(f"Generation provider {provider} does not support automatic generation") from None


def _schedule_pause_wake(library_path: Path, provider: str, delay_seconds: int) -> None:
    key = (str(library_path.resolve()), provider)
    delay = max(0.01, float(delay_seconds or 0))
    with _lock:
        if key[0] in _closing:
            return
        timer = _pause_timers.get(key)
        if timer is not None and timer.is_alive():
            return

        def wake() -> None:
            with _lock:
                # A cancelled callback may already be waiting for the lock.
                # It must not consume a newer timer or resume a reopened queue.
                if _pause_timers.get(key) is not timer:
                    return
                _pause_timers.pop(key, None)
                _continue_generation_queue(library_path, provider)

        timer = Timer(delay, wake)
        timer.daemon = True
        _pause_timers[key] = timer
        timer.start()


def _continue_generation_queue(library_path: Path, provider: str, *, sweep: _QueueSweep | None = None) -> None:
    try:
        if sweep is None:
            enqueue_generation_jobs(library_path, provider=provider)
        else:
            _start_queued_jobs(library_path, provider, sweep=sweep)
    except (OSError, sqlite3.Error):
        _schedule_pause_wake(library_path, provider, QUEUE_RESUME_RETRY_SECONDS)


def _continue_automated_generation_queues(library_path: Path, *, completed_provider: str) -> None:
    try:
        sweep = _read_queues(library_path, sorted(AUTOMATED_PROVIDER_IDS))
    except (OSError, sqlite3.Error):
        for provider in AUTOMATED_PROVIDER_IDS:
            _schedule_pause_wake(library_path, provider, QUEUE_RESUME_RETRY_SECONDS)
        return
    # A fixed alphabetical order starves a third provider if the first two
    # keep feeding each other. Prefer fewer occupied slots, then older work.
    occupied = list(_active_providers.values())

    def priority(provider):
        jobs = sweep.ready.get(provider)
        return (occupied.count(provider), jobs[0]["created_at"] if jobs else "",
                jobs[0]["rowid"] if jobs else 0, provider)

    providers = sorted(AUTOMATED_PROVIDER_IDS - {completed_provider}, key=priority)
    if completed_provider in AUTOMATED_PROVIDER_IDS:
        providers.append(completed_provider)
    for provider in providers:
        _continue_generation_queue(library_path, provider, sweep=sweep)
