"""Bound the cost of observing Agent state without changing the stored request."""
import json
import sqlite3
from io import BytesIO

import pytest
from PIL import Image

from backend.db import connect
from backend.schemas import GenerationJobCreate
from backend.services.agent_execution import create_image_job
from backend.services.agent_progress import limited_view
from backend.services.agent_repository import AgentError, encoded
from test_agent_context_correctness import add_round
from test_agent_image_selection import body, repo
from test_agent_workspaces import image_bytes


def trace_reads(monkeypatch):
    original = sqlite3.connect
    connections, queries, columns = [], [], set()

    def authorize(action, table, column, database, trigger):
        if action == sqlite3.SQLITE_READ:
            columns.add((table, column))
        return sqlite3.SQLITE_OK

    def traced(*args, **kwargs):
        conn = original(*args, **kwargs)
        connections.append(conn)
        conn.set_authorizer(authorize)
        conn.set_trace_callback(lambda sql: queries.append(sql) if sql.lstrip().upper().startswith(("SELECT", "WITH")) else None)
        return conn

    monkeypatch.setattr(sqlite3, "connect", traced)
    return connections, queries, columns


def test_request_state_and_answer_use_one_snapshot_when_another_connection_finishes(repo, monkeypatch):
    from backend.services import agent_repository

    repo.create_round("conversation", body(repo))
    before = repo.request("request")
    writes = []

    def finish_after_state_read(statement):
        if not writes and "FROM agent_rounds" in statement:
            writes.append("started")
            repo.update("request", state="completed", outcome="known", text="Final answer")
            writes.append("committed")

    def traced_connect(library):
        reader = connect(library)
        reader.set_trace_callback(finish_after_state_read)
        return reader

    with monkeypatch.context() as patch:
        patch.setattr(agent_repository, "connect", traced_connect)
        during = repo.request("request")
    assert writes == ["started", "committed"]
    assert during == before
    after = repo.request("request")
    assert after["state"] == "completed" and after["round"]["assistantContent"] == "Final answer"
    assert after["updated_at"] > before["updated_at"]


def test_snapshot_batches_images_and_jobs_without_loading_frozen_history(repo, monkeypatch):
    source = repo.store_asset(image_bytes("red"), None)["id"]
    mask = repo.store_asset(image_bytes("black"), None, kind="mask")["id"]
    preview = repo.store_asset(image_bytes("blue"), None, kind="preview")["id"]
    add_round(repo, "earlier", "One historical attachment", assets=[source])
    repo.create_round("conversation", body(repo))
    pending = create_image_job(repo, "request", 1, "batch", "first", "first", {})
    done = create_image_job(repo, "request", 1, "batch", "second", "second", {})
    repo.jobs.stage_result(done.id, image_bytes(), "result.png")
    with connect(repo.library) as conn:
        conn.execute("UPDATE generation_jobs SET metadata=json_set(metadata,'$.agent.partialImageId',?) WHERE id=?",
                     (preview, pending.id))
        turn = json.loads(conn.execute("SELECT data FROM agent_rounds WHERE request_id='request'").fetchone()[0])
        turn.update(inputImageIds=[source], taskImageIds=[source], maskImageId=mask,
                    maskTargetImageId=source, outputTaskIds=[done.id, pending.id, "missing"])
        conn.execute("UPDATE agent_rounds SET data=? WHERE request_id='request'", (encoded(turn),))

    connections, queries, columns = trace_reads(monkeypatch)
    full = repo.snapshot(request_id="request")
    assert [job["id"] for job in full["jobs"]] == [done.id, pending.id]
    assert [image["id"] for image in full["images"]] == [
        source, mask, "output_" + done.id, preview, "output_" + pending.id, "output_missing",
    ]
    assert full["images"][2]["status"] == "available"
    assert full["images"][4]["status"] == "pending"
    assert full["images"][4]["url"] == full["images"][3]["url"]
    assert full["images"][5]["status"] == "removed"
    assert full["conversation"]["rounds"][-1]["resultSummary"]["imageJobsMissing"] == 1
    assert full["request"]["toolCalls"][0]["jobIds"] == [pending.id, done.id]
    assert ("agent_requests", "history") not in columns
    assert len(connections) == 1
    assert len([sql for sql in queries if "FROM agent_assets" in sql]) == 1
    assert len([sql for sql in queries if "SELECT * FROM generation_jobs" in sql]) == 1

    connections.clear()
    assert repo.progress_view("request") == limited_view(full)
    assert len(connections) == 1
    assert repo.snapshot("conversation") == full
    assert ("agent_requests", "history") not in columns

    # A later observation must see a changed preview and a missing reference.
    with connect(repo.library) as conn:
        conn.execute("UPDATE agent_assets SET path='generation-references/absent.png' WHERE id=?", (preview,))
    changed = {image["id"]: image for image in repo.progress_view("request")["images"]}
    assert changed[preview]["status"] == "removed"
    assert changed["output_" + pending.id]["url"] is None
    with connect(repo.library) as conn:
        conn.execute("DELETE FROM agent_assets WHERE id=?", (mask,))
    with pytest.raises(AgentError) as exc:
        repo.snapshot("conversation")
    assert exc.value.code == "reference_missing" and exc.value.status == 404


def test_legacy_input_only_outputs_use_the_same_snapshot_without_publishing_their_jobs(repo, monkeypatch):
    saved, pending = [repo.jobs.create_job(GenerationJobCreate(prompt_text=name)) for name in ("saved", "pending")]
    repo.jobs.stage_result(saved.id, image_bytes(), "result.png")
    preview = repo.store_asset(image_bytes("blue"), None, kind="preview")["id"]
    repo.create_round("conversation", body(repo))
    ids = ["output_" + saved.id, "output_" + pending.id, "output_removed"]
    with connect(repo.library) as conn:
        conn.execute("UPDATE generation_jobs SET metadata=json_set(metadata,'$.agent.partialImageId',?) WHERE id=?",
                     (preview, pending.id))
        conn.execute("UPDATE agent_rounds SET data=json_set(data,'$.inputImageIds',json(?)) WHERE request_id='request'",
                     (encoded(ids),))
    expected = [repo.image(aid) for aid in ids]
    assert [image["status"] for image in expected] == ["available", "pending", "removed"]
    assert expected[1]["url"] == repo.image(preview)["url"]
    connections, queries, _ = trace_reads(monkeypatch)
    full = repo.snapshot(request_id="request")
    assert full["images"] == expected and full["jobs"] == []
    assert len(connections) == 1
    assert len([sql for sql in queries if "SELECT * FROM generation_jobs" in sql]) == 1
    connections.clear()
    assert repo.progress_view("request") == limited_view(full)
    assert len(connections) == 1


@pytest.mark.parametrize("fmt, expected", [
    ("PNG", "image/png"), ("JPEG", "image/jpeg"), ("WEBP", "image/webp"), ("GIF", "image/gif"),
])
def test_historical_result_type_survives_a_cold_process_without_decoding(repo, monkeypatch, fmt, expected):
    repo.create_round("conversation", body(repo))
    job = create_image_job(repo, "request", 1, "call", "single", "Synthetic image", {})
    buf = BytesIO()
    Image.new("RGB", (20, 18), "green").save(buf, fmt)
    repo.jobs.stage_result(job.id, buf.getvalue(), "untrusted-filename.jpg")
    monkeypatch.setattr(Image, "MIME", {})
    monkeypatch.setattr(Image, "open", lambda *args, **kwargs: pytest.fail("Decoded image for a snapshot"))
    full = repo.snapshot(request_id="request")
    output, = full["images"]
    assert output["id"] == "output_" + job.id and output["status"] == "available"
    assert output["mimeType"] == expected
    assert repo.progress_view("request") == limited_view(full)


def test_conversation_page_uses_bounded_reads_without_loading_drafts(repo, monkeypatch):
    add_round(repo, "old", "Hidden")
    repo.create_round("conversation", body(repo))
    with connect(repo.library) as conn:
        conn.execute("UPDATE agent_rounds SET deleted=1 WHERE request_id='old'")
        conn.executemany("""INSERT INTO agent_conversations(id,title,created_at,updated_at)
                            VALUES(?1,?1,0,0)""", [(f"extra-{i:02d}",) for i in range(25)])
    connections, queries, columns = trace_reads(monkeypatch)
    page = repo.list_conversations(limit=20)
    assert page["nextCursor"] == "20"
    first = page["conversations"][0]
    assert first["id"] == "conversation" and first["runningRequestId"] == "request" and first["roundCount"] == 1
    assert all(c["runningRequestId"] is None and c["roundCount"] == 0 for c in page["conversations"][1:])
    assert len(connections) == 1 and len(queries) <= 2
    assert ("agent_conversations", "editing_tasks") not in columns
    assert ("agent_requests", "history") not in columns
    assert ("agent_rounds", "data") not in columns


def test_history_marker_reads_only_the_conversation_index_and_detects_late_edits(repo, monkeypatch):
    parent = add_round(repo, "old", "Earlier attachment")
    add_round(repo, "live", "Continue", parent=parent)
    with connect(repo.library) as conn:
        # The timestamp is physically after this large field in the table.
        conn.execute("UPDATE agent_requests SET history=? WHERE id='old'", (encoded(["x" * 524288]),))
    _, queries, columns = trace_reads(monkeypatch)
    before = repo.progress_structure("live")
    statement, = [sql for sql in queries if "agent_rounds" in sql and "updated_at" in sql]
    assert ("agent_requests", "history") not in columns
    with connect(repo.library) as conn:
        plan = [row[3] for row in conn.execute("EXPLAIN QUERY PLAN " + statement)]
    assert any("COVERING INDEX idx_agent_request_marker" in detail for detail in plan), plan
    repo.update("live", text="New token")
    assert repo.progress_structure("live") == before
    repo.update("old", text="Late receipt")
    assert repo.progress_structure("live") != before


def test_history_receipts_do_not_follow_frozen_transcript_pages(repo, monkeypatch):
    parent = None
    for index in range(6):
        parent = add_round(repo, f"req-{index}", "Keep exact text 🙂", parent=parent)
    repo.update("req-2", state="failed", outcome="unknown",
                error={"code": "upstream_error", "message": "Uncertain result"})
    expected = repo.snapshot("conversation")
    with connect(repo.library) as conn:
        conn.execute("UPDATE agent_requests SET history=?", (encoded(["x" * 524288]),))
    _, queries, columns = trace_reads(monkeypatch)
    for analyze in (False, True):
        if analyze:
            with connect(repo.library) as conn:
                conn.execute("ANALYZE")
        queries.clear()
        assert repo.snapshot("conversation") == expected
        assert ("agent_requests", "history") not in columns
        statement, = [sql for sql in queries if "FROM agent_requests" in sql and "frozen" in sql]
        with connect(repo.library) as conn:
            plan = [row[3] for row in conn.execute("EXPLAIN QUERY PLAN " + statement)]
        assert any("COVERING INDEX idx_agent_request_snapshot" in detail for detail in plan), plan


def test_live_receipts_use_the_index_with_or_without_statistics(repo, monkeypatch):
    from backend.services.agent_execution import _read_active_status

    repo.create_round("conversation", body(repo))
    expected = repo.progress_view("request")
    with connect(repo.library) as conn:
        conn.execute("UPDATE agent_requests SET history=?", (encoded(["x" * 524288]),))
    _, queries, columns = trace_reads(monkeypatch)
    for analyze in (False, True):
        with connect(repo.library) as conn:
            if analyze:
                conn.execute("ANALYZE")
            queries.clear()
            _read_active_status(conn, repo, "request", "conversation")
            assert repo._request_for_update(conn, "request")["state"] == expected["request"]["state"]
            assert repo.progress_view("request") == expected
            assert repo.progress_token("request")[0][1] == expected["request"]["state"]
            receipts = [sql for sql in queries if "FROM agent_requests" in sql and "stop_requested" in sql]
            token, = [sql for sql in queries if "agent_rounds" in sql and "updated_at" in sql]
            assert len(receipts) == 3
            assert ("agent_requests", "history") not in columns
            for sql in [*receipts, token]:
                plan = [row[3] for row in conn.execute("EXPLAIN QUERY PLAN " + sql)]
                assert any("COVERING INDEX idx_agent_request_snapshot" in line for line in plan), plan
            with pytest.raises(AgentError) as mismatch:
                _read_active_status(conn, repo, "request", "unrelated")
            assert mismatch.value.status == 404


def test_progress_uses_the_same_recovery_marker_as_a_complete_snapshot(repo):
    repo.create_round("conversation", body(repo))
    repo.update("request", state="failed", outcome="known",
                error={"code": "local_result_pending", "message": "Synthetic local receipt"})
    def marker():
        view = repo.progress_view("request")
        assert view == limited_view(repo.snapshot(request_id="request"))
        hint = view["round"]["localRecovery"]
        assert hint["state"] == "check_required" and not hint["canRecover"]
        return hint["marker"]

    previous = marker()
    with connect(repo.library) as conn:
        conn.execute("UPDATE agent_requests SET updated_at=updated_at+1 WHERE id='request'")
    assert marker() != previous


def test_deleted_round_retains_receipt_without_offering_a_resume(repo):
    snapshot, _ = repo.create_round("conversation", body(repo, images=False))
    repo.update("request", state="interrupted", outcome="not_sent",
                error={"code": "interrupted", "message": "Synthetic interruption"})
    assert repo.snapshot(request_id="request")["request"]["canResume"]
    with pytest.raises(AgentError) as mismatch:
        repo.snapshot("other-conversation", request_id="request")
    assert mismatch.value.status == 404
    repo.delete("conversation", snapshot["request"]["roundId"])
    receipt = repo.snapshot(request_id="request")
    assert receipt["conversation"]["rounds"] == []
    assert receipt["request"]["state"] == "interrupted"
    assert not receipt["request"]["canResume"]
    with pytest.raises(AgentError) as exc:
        repo.resume("request", "after-delete")
    assert exc.value.code == "resume_not_safe"
    repo.delete("conversation")
    with pytest.raises(AgentError) as exc:
        repo.snapshot(request_id="request")
    assert exc.value.status == 404
