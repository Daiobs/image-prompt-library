"""A released slot should not replay paid work or hydrate a whole backlog."""
from concurrent.futures import Future, ThreadPoolExecutor
from hashlib import sha256
from io import BytesIO
import json
import sqlite3

from PIL import Image
import pytest

from backend.db import connect
from backend.schemas import GenerationJobCreate
from backend.services import generation_queue as queue, generation_result_recovery as recovery
from backend.services.generation_jobs import GenerationJobRepository


@pytest.fixture
def scheduler(tmp_path, monkeypatch):
    repo = GenerationJobRepository(tmp_path / "library")
    pending = []

    def submit(worker, *args):
        pending.append((worker, args))
        return Future()

    monkeypatch.setattr(queue._executor, "submit", submit)
    for name, value in (("_active", set()), ("_active_providers", {}), ("_futures", {}),
                        ("_closing", set()), ("_pause_timers", {})):
        monkeypatch.setattr(queue, name, value)
    monkeypatch.setattr(queue, "_provider_for", lambda _: pytest.fail("Unexpected provider call"))
    return repo, pending


def task(provider=queue.CODEX_PROVIDER_ID):
    return GenerationJobCreate(provider=provider, prompt_text="Synthetic queue test", model="synthetic-image")


def keep_receipt(repo, job):
    buffer = BytesIO()
    Image.new("RGB", (8, 8), "blue").save(buffer, "PNG")
    data = buffer.getvalue()
    path = recovery.job_directory(repo.library_path, job.id) / f"result-{sha256(data).hexdigest()}.png"
    path.parent.mkdir(parents=True)
    path.write_bytes(data)
    recovery.write_receipt(repo.library_path, job, path.relative_to(repo.library_path).as_posix(), data)
    return data


def complete_one(repo, provider=queue.CODEX_PROVIDER_ID):
    with queue._lock:
        queue._continue_automated_generation_queues(repo.library_path, completed_provider=provider)


def test_one_free_slot_skips_reserved_and_contradictory_jobs_without_reading_receipts(scheduler, monkeypatch):
    repo, pending = scheduler
    old = repo.create_job_set(task(), 10)
    with connect(repo.library_path) as conn:
        conn.execute("UPDATE generation_jobs SET metadata=?", ('{"failure":{"outcomeUnknown":true}}',))
    retained = repo.create_job(task())
    keep_receipt(repo, retained)
    active = repo.create_job_set(task(), 10)
    for job in active.jobs[:9]:
        queue._active.add(job.id)
        queue._active_providers[job.id] = job.provider
    repo.create_job_set(task(), 10)
    inspected, connections, queries = [], [], []
    evidence, open_db = recovery.evidence, sqlite3.connect

    def track_evidence(library, job):
        inspected.append(job.id)
        return evidence(library, job)

    def track_connect(*args, **kwargs):
        connections.append(args[0])
        db = open_db(*args, **kwargs)
        db.set_trace_callback(queries.append)
        return db

    with monkeypatch.context() as patch:
        patch.setattr(sqlite3, "connect", track_connect)
        patch.setattr(recovery, "evidence", track_evidence)
        patch.setattr(recovery, "_read_regular", lambda *_: pytest.fail("Decoded a retained receipt"))
        patch.setattr(GenerationJobRepository, "_record_from_row", lambda *_: pytest.fail("Projected a recipe"))
        complete_one(repo)
    assert inspected == [retained.id, active.jobs[9].id]
    assert len(pending) == 1 and pending[0][1][1] == active.jobs[9].id
    assert len(queue._active) == 10
    assert len(connections) <= 5
    # Once the only ready provider fills its quota, one final lookup can
    # check the remaining providers without reading that provider's backlog.
    assert 1 <= sum("FROM generation_jobs" in sql and "status='queued'" in sql for sql in queries) <= 2
    assert repo.get_job(retained.id).metadata["local_result_recovery"]["can_recover"]
    assert all(repo.get_job(job.id).status == "queued" for job in old.jobs)


@pytest.mark.parametrize("layout", ["single", "late", "ties"])
def test_candidate_metadata_reads_stop_at_each_provider_quota(scheduler, layout):
    repo, _ = scheduler
    providers = sorted(queue.AUTOMATED_PROVIDER_IDS)
    sequence = [providers[0]] * 512
    if layout == "late":
        sequence.extend(providers[1:])
    elif layout == "ties":
        sequence = providers * 128
    metadata = json.dumps({"padding": "x" * 4096})
    expected = {}
    limit = 2 if layout == "ties" else 1
    # The existing status/creation index visits rowids backwards on a tie.
    for i in (reversed(range(len(sequence))) if layout == "ties" else range(len(sequence))):
        ids = expected.setdefault(sequence[i], [])
        if len(ids) < limit:
            ids.append(f"gen_{i}")
    inspected, statements = [], []

    def row_factory(cursor, values):
        row = sqlite3.Row(cursor, values)
        if "metadata" in row.keys():
            inspected.append(len(row["metadata"]))
        return row

    with connect(repo.library_path) as conn:
        conn.executemany("""INSERT INTO generation_jobs(id,provider,status,prompt_text,created_at,updated_at,metadata)
                            VALUES(?,?,'queued','Synthetic',?,'2026',?)""",
                         [(f"gen_{i}", name, "2026" if layout == "ties" else f"2026-{i:04d}", metadata)
                          for i, name in enumerate(sequence)])
        conn.row_factory = row_factory
        conn.set_trace_callback(statements.append)
        result = repo.queued_provider_candidates(providers, limit=limit, active_ids=set(), connection=conn)
    assert {p: [row["id"] for row in rows] for p, rows in result.items()} == expected
    assert inspected == [len(metadata)] * sum(map(len, expected.values()))
    assert sum("FROM generation_jobs" in sql for sql in statements) <= len(providers)


def test_unrelated_result_commit_does_not_offer_a_retained_job_to_a_worker(scheduler, monkeypatch):
    repo, pending = scheduler
    retained = repo.create_job(task())
    image = keep_receipt(repo, retained)
    sibling = repo.create_job(task())
    repo.mark_running(sibling.id)
    ordinary = repo.create_job(task())
    evidence = recovery.evidence
    committed = []

    # A simultaneous result write changes the presentation layer's staging
    # epoch. Suppressing a stale UI badge must never authorize a queue wake.
    with ThreadPoolExecutor(max_workers=1) as writer, monkeypatch.context() as patch:
        def interleave(library, job):
            present = evidence(library, job)
            if present and job.id == retained.id and not committed:
                commit = writer.submit(repo.stage_result, sibling.id, image, "synthetic.png")
                committed.append(commit.result(timeout=5).id)
            return present

        patch.setattr(recovery, "evidence", interleave)
        complete_one(repo)
    assert committed == [sibling.id]
    assert [args[1] for _, args in pending] == [ordinary.id]
    assert repo.get_job(retained.id).metadata["local_result_recovery"]["can_recover"]


def test_unreadable_legacy_records_do_not_reenter_workers_or_hide_new_work(scheduler):
    repo, pending = scheduler
    bad_refs, bad_position, bad_size = repo.create_job_set(task(), 3).jobs
    with connect(repo.library_path) as conn:
        conn.execute("UPDATE generation_jobs SET reference_image_ids='123' WHERE id=?", (bad_refs.id,))
        conn.execute("UPDATE generation_jobs SET generation_group_index='damaged' WHERE id=?", (bad_position.id,))
        conn.execute("UPDATE generation_jobs SET generation_group_size='damaged' WHERE id=?", (bad_size.id,))
    ordinary = repo.create_job(task())
    queue.enqueue_generation_jobs(repo.library_path)
    complete_one(repo)
    assert [args[1] for _, args in pending] == [ordinary.id]
    with connect(repo.library_path) as conn:
        kept = conn.execute("SELECT COUNT(*) FROM generation_jobs WHERE generation_group_id=? AND status='queued'",
                            (bad_refs.generation_group_id,)).fetchone()
        assert kept[0] == 3


def test_broken_agent_links_cannot_consume_the_last_worker_repeatedly(scheduler):
    repo, pending = scheduler
    bad = repo.create_job_set(task(queue.COMPATIBLE_PROVIDER_ID), 5)
    links = [{"conversationId": "missing-request"}, {"requestId": None}, {"requestId": 123},
             {"requestId": " "}, "legacy-label"]
    with connect(repo.library_path) as conn:
        conn.executemany("UPDATE generation_jobs SET metadata=? WHERE id=?",
                         [(json.dumps({"agent": link}), job.id) for job, link in zip(bad.jobs, links)])
    ordinary = repo.create_job(task(queue.COMPATIBLE_PROVIDER_ID))
    queue._active.update(f"active-{i}" for i in range(9))
    queue.enqueue_generation_jobs(repo.library_path, provider=ordinary.provider)
    assert [args[1] for _, args in pending] == [ordinary.id]
    assert all(repo.get_job(job.id).status == "queued" for job in bad.jobs)


def test_an_older_blocked_row_cannot_move_its_provider_ahead_of_the_oldest_ready_job(scheduler):
    repo, pending = scheduler
    for provider in (queue.COMPATIBLE_PROVIDER_ID, queue.GROK_PROVIDER_ID):
        repo.create_job(task(provider))
    with connect(repo.library_path) as conn:
        conn.execute("UPDATE generation_jobs SET metadata=?", ('{"failure":{"outcomeUnknown":true}}',))
    retained = repo.create_job(task(queue.GROK_PROVIDER_ID))
    keep_receipt(repo, retained)
    first = repo.create_job(task(queue.CODEX_PROVIDER_ID))
    repo.create_job(task(queue.COMPATIBLE_PROVIDER_ID))
    repo.create_job(task(queue.GROK_PROVIDER_ID))
    queue._active.update(f"active-{i}" for i in range(9))
    complete_one(repo, "agent_native_batch")
    assert [args[1] for _, args in pending] == [first.id]


@pytest.mark.parametrize("same_time", [False, True])
def test_third_provider_gets_a_turn_even_while_two_queues_stay_busy(scheduler, same_time):
    repo, pending = scheduler
    finished = queue.CODEX_PROVIDER_ID
    first = repo.create_job_set(task(queue.GROK_PROVIDER_ID), 3)
    second = repo.create_job_set(task(queue.COMPATIBLE_PROVIDER_ID), 3)
    repo.create_job_set(task(finished), 3)
    if same_time:
        with connect(repo.library_path) as conn:
            conn.execute("UPDATE generation_jobs SET created_at='2026-01-02T00:00:00+00:00'")
    queue._active.update(f"finishing-{i}" for i in range(9))
    queue._active_providers.update(dict.fromkeys(queue._active, finished))
    complete_one(repo, finished)
    assert [args[2] for _, args in pending] == [first.provider]
    # The same provider has another completion. The older waiting queue
    # already occupies one slot, so the remaining provider gets this turn.
    queue._active.remove("finishing-0")
    queue._active_providers.pop("finishing-0")
    complete_one(repo, finished)
    assert [args[2] for _, args in pending] == [first.provider, second.provider]
    assert len(queue._active) == 10


def test_completion_handles_paused_and_drained_providers_even_without_queued_rows(scheduler, monkeypatch):
    repo, pending = scheduler
    paused, drained = queue.GROK_PROVIDER_ID, queue.COMPATIBLE_PROVIDER_ID
    repo.record_provider_rate_limit(paused, 120)
    repo.record_provider_rate_limit(drained, 20)
    with connect(repo.library_path) as conn:
        conn.execute("UPDATE provider_queue_states SET paused_until=NULL, wave_active=1 WHERE provider=?", (drained,))
    wakes = []
    monkeypatch.setattr(queue, "_schedule_pause_wake", lambda *args: wakes.append(args))
    complete_one(repo)
    assert not pending
    assert len(wakes) == 1 and wakes[0][:2] == (repo.library_path, paused) and wakes[0][2] > 0
    assert repo.get_provider_queue_state(drained).backoff_seconds == 0


def test_competing_provider_filling_the_last_slot_does_not_carry_over_a_drained_wave(scheduler):
    repo, pending = scheduler
    finished = queue.CODEX_PROVIDER_ID
    repo.record_provider_rate_limit(finished, 60)
    with connect(repo.library_path) as conn:
        conn.execute("UPDATE provider_queue_states SET paused_until=NULL, wave_active=1 WHERE provider=?", (finished,))
    other = repo.create_job(task(queue.GROK_PROVIDER_ID))
    queue._active.update(f"active-{i}" for i in range(9))
    complete_one(repo, finished)
    assert [args[1] for _, args in pending] == [other.id]
    assert len(queue._active) == 10
    assert repo.get_provider_queue_state(finished).backoff_seconds == 0
    assert repo.record_provider_rate_limit(finished).backoff_seconds == 60


def test_temporary_sweep_failure_resumes_once_and_worker_rechecks_late_receipt(scheduler, monkeypatch):
    repo, pending = scheduler
    job = repo.create_job(task())
    wakes = []

    def busy(*_, **kwargs):
        raise sqlite3.OperationalError("synthetic busy")

    monkeypatch.setattr(queue, "_schedule_pause_wake", lambda *args: wakes.append(args))
    with monkeypatch.context() as patch:
        patch.setattr(GenerationJobRepository, "queued_provider_candidates", busy)
        complete_one(repo)
    assert not pending
    assert set(wakes) == {(repo.library_path, p, queue.QUEUE_RESUME_RETRY_SECONDS)
                          for p in queue.AUTOMATED_PROVIDER_IDS}
    for _ in range(2):
        queue._continue_generation_queue(repo.library_path, job.provider)
    assert len(pending) == 1
    keep_receipt(repo, job)
    worker, args = pending.pop()
    worker(*args)
    assert repo.get_job(job.id).status == "succeeded"
    assert not pending and not queue._active
