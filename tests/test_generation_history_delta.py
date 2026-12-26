"""Exercise the optional Gallery projection through the ordinary HTTP route."""
import json

import pytest
from fastapi.testclient import TestClient

from backend.db import connect
from backend.main import create_app
from backend.schemas import GenerationJobCreate
from backend.services.generation_jobs import GenerationJobRepository
from backend.services.generation_result_recovery import RECEIPT_NAME
from backend.services.generation_retry_lineage import CHILD, PARENT


PATH = "/api/generation-jobs"


@pytest.fixture
def history(tmp_path):
    root = tmp_path / "library"
    repo = GenerationJobRepository(root)
    jobs = repo.create_job_set(GenerationJobCreate(
        provider="test_provider", prompt_text="  Text\nsecond line  ",
    ), 5).jobs
    with connect(root) as db:
        for i, status in enumerate(("succeeded", "running", "accepted", "failed", "queued")):
            db.execute("UPDATE generation_jobs SET status=?, created_at=? WHERE id=?",
                       (status, f"2026-01-0{5 - i}T12:00:00Z", jobs[i].id))
    return TestClient(create_app(root)), root, [job.id for job in jobs]


def read(client, **kwargs):
    response = client.get(PATH, params={"gallery": True, "prepare_references": False, **kwargs})
    assert response.status_code == 200
    return response.json()


def test_expand_and_poll_only_project_changed_or_live_jobs(history, monkeypatch):
    client, root, ids = history
    with connect(root) as db:
        db.execute("UPDATE generation_jobs SET parameters=?, metadata=? WHERE id=?",
                   (json.dumps({"input_images": [{"data_url": "data:image/png;base64,c2FtcGxl"}]}),
                    json.dumps({"_queued_target": "private", "api_key": "synthetic-key"}), ids[0]))
    old = client.get(PATH, params={"prepare_references": False}).json()
    assert old["generation_sets"] and "gallery_revision" not in old
    baseline = read(client, limit=3)
    assert baseline["jobs"] == old["jobs"][:3]
    assert baseline["gallery_next_id"] == ids[3]
    assert not baseline["generation_sets"] and not baseline["provider_queue_states"]
    assert all(text not in json.dumps(baseline) for text in ("private", "synthetic-key", "c2FtcGxl"))
    assert baseline["jobs"][0]["prompt_text"] == "  Text\nsecond line  "
    projected = []
    original = GenerationJobRepository._record_from_row

    def track(self, row, **kw):
        projected.append(row["id"])
        return original(self, row, **kw)

    monkeypatch.setattr(GenerationJobRepository, "_record_from_row", track)
    page = read(client, gallery_revision=baseline["gallery_revision"])
    assert page["gallery_order"] == ids
    assert page["gallery_next_id"] is None
    assert projected == [ids[1], ids[3], ids[4]]
    restored = {job["id"]: job for job in baseline["jobs"] + page["jobs"]}
    assert [restored[key] for key in page["gallery_order"]] == old["jobs"]
    assert page["status_counts"] == old["status_counts"] and page["total"] == 5
    assert page["gallery_revision"] != baseline["gallery_revision"]
    directory = root / "generation-results" / ids[3]
    directory.mkdir(parents=True, exist_ok=True)
    (directory / RECEIPT_NAME).write_text("{broken", encoding="utf-8")
    with connect(root) as db:
        db.execute("UPDATE generation_jobs SET metadata=? WHERE id=?",
                   ('{"preview":{"revision":2}}', ids[1]))
    poll = read(client, gallery_revision=page["gallery_revision"])
    assert poll["gallery_revision"] == page["gallery_revision"]
    assert poll["jobs"][0]["metadata"]["preview"]["revision"] == 2
    assert poll["jobs"][1]["metadata"]["local_result_recovery"]["can_recover"] is False
    assert (directory / RECEIPT_NAME).read_text(encoding="utf-8") == "{broken"


def test_changed_static_row_or_scope_requires_a_full_page(history):
    client, root, ids = history
    previous = read(client, limit=3)
    revision = previous["gallery_revision"]
    for params in ({"gallery_revision": "invalid"}, {"gallery_revision": revision + "0"},
                   {"offset": 1}, {"statuses": "succeeded,accepted,running"},
                   {"gallery_revision": "v1." + "9" * 5000}):
        refreshed = read(client, **{"gallery_revision": revision, "limit": 3, **params})
        assert not refreshed["gallery_order"] and len(refreshed["jobs"]) == 3
    with connect(root) as db:
        db.execute("UPDATE generation_jobs SET edited_prompt_text=? WHERE id=?", ("new\n ", ids[0]))
    changed = read(client, gallery_revision=revision, limit=3)
    assert not changed["gallery_order"] and changed["gallery_revision"] != revision
    assert changed["jobs"][0]["edited_prompt_text"] == "new\n "
    assert changed["jobs"][0]["updated_at"] == previous["jobs"][0]["updated_at"]
    with connect(root) as db:
        db.execute("UPDATE generation_jobs SET created_at='2026-02-01' WHERE id=?", (ids[-1],))
    reordered = read(client, gallery_revision=changed["gallery_revision"], limit=3)
    assert not reordered["gallery_order"] and reordered["jobs"][0]["id"] == ids[-1]
    for params in ({"prepare_references": True}, {"gallery": False}):
        full = read(client, gallery_revision=revision, **params)
        assert "gallery_revision" not in full and len(full["jobs"]) == 5 and full["generation_sets"]
    assert client.get(PATH, params={"offset": 2**63}).status_code == 422


def test_retry_child_is_rechecked_even_if_parent_is_on_another_page(history):
    client, root, ids = history
    with connect(root) as db:
        db.execute("UPDATE generation_jobs SET metadata=? WHERE id=?", (json.dumps({CHILD: ids[0]}), ids[3]))
        db.execute("UPDATE generation_jobs SET metadata=? WHERE id=?",
                   (json.dumps({PARENT: ids[3]}).replace("retry", r"\u0072etry"), ids[0]))
    page = read(client, limit=3)
    assert "retry_lineage_blocked" not in page["jobs"][0]["metadata"]
    with connect(root) as db:
        db.execute("UPDATE generation_jobs SET metadata='{}' WHERE id=?", (ids[3],))
    checked = read(client, limit=3, gallery_revision=page["gallery_revision"])
    assert checked["gallery_order"] == ids[:3]
    assert [row["id"] for row in checked["jobs"]] == ids[:2]
    assert checked["jobs"][0]["metadata"]["retry_lineage_blocked"] is True


def test_gallery_boundary_detects_shift_with_identical_counts(history):
    client, root, ids = history
    with connect(root) as db:
        db.execute("UPDATE generation_jobs SET status='accepted' WHERE id<>?", (ids[-1],))
        db.execute("UPDATE generation_jobs SET status='succeeded' WHERE id=?", (ids[-1],))
    first = read(client, statuses="accepted", limit=2)
    expanded = read(client, statuses="accepted", limit=3, gallery_revision=first["gallery_revision"])
    assert expanded["gallery_order"] == ids[:3] and expanded["gallery_next_id"] == ids[3]
    with connect(root) as db:
        db.execute("UPDATE generation_jobs SET status='succeeded' WHERE id=?", (ids[0],))
        db.execute("UPDATE generation_jobs SET status='accepted' WHERE id=?", (ids[-1],))
    tail = read(client, statuses="accepted", offset=3)
    assert tail["total"] == expanded["total"] and tail["status_counts"] == expanded["status_counts"]
    assert tail["jobs"][0]["id"] != expanded["gallery_next_id"]
    retry = read(client, statuses="accepted", limit=3, gallery_revision=expanded["gallery_revision"])
    assert not retry["gallery_order"] and retry["gallery_next_id"] == tail["jobs"][0]["id"]
    assert [row["id"] for row in retry["jobs"] + tail["jobs"]] == ids[1:]
