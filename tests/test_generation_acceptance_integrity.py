"""Receipt integrity when two saves overlap, or one result is removed and saved again."""
from concurrent.futures import ThreadPoolExecutor
import sqlite3
from threading import Event

from fastapi.testclient import TestClient
import pytest

from backend.db import connect
from backend.main import create_app
from backend.schemas import GenerationJobCreate
from backend.services.generation_jobs import GenerationJobRepository
from backend.services.generation_submissions import Submission
from test_gallery_reaccept import staged


BASE = "/api/generation-jobs/"


def _headers(key):
    return {"Idempotency-Key": key}


@pytest.mark.parametrize("same_key", [True, False], ids=["conflicting-actions", "local-write-error"])
def test_failed_save_cannot_remove_another_jobs_same_pixels(tmp_path, monkeypatch, same_key):
    library = tmp_path / "library"
    client = TestClient(create_app(library_path=library), raise_server_exceptions=False)
    monkeypatch.setattr("backend.routers.generation_jobs.enqueue_metadata_jobs", lambda *_: None)
    seed = staged(client, "red")[0]["id"]
    target = client.post(BASE + seed + "/accept-as-new-item").json()["item"]["id"]
    first, second = (staged(client, "blue")[0]["id"] for _ in range(2))
    before_finalization, second_claim, release_first = Event(), Event(), Event()
    claim = GenerationJobRepository._claim_acceptance
    finalize = GenerationJobRepository._finalize_acceptance

    def claim_in_order(self, job_id, *args, **kwargs):
        if job_id == second:
            second_claim.set()
        return claim(self, job_id, *args, **kwargs)

    def pause_first_save(self, job_id, *args, **kwargs):
        if job_id == first:
            before_finalization.set()
            assert release_first.wait(10)
            if not same_key:
                raise sqlite3.OperationalError("injected write failure before finalization")
        return finalize(self, job_id, *args, **kwargs)

    monkeypatch.setattr(GenerationJobRepository, "_claim_acceptance", claim_in_order)
    monkeypatch.setattr(GenerationJobRepository, "_finalize_acceptance", pause_first_save)

    def save(job_id, key):
        return client.post(BASE + job_id + "/accept-into-item",
                           headers=_headers(key), json={"item_id": target})

    with ThreadPoolExecutor(max_workers=2) as pool:
        a = pool.submit(save, first, "shared" if same_key else "first")
        try:
            assert before_finalization.wait(10)
            # With one transaction the first writer excludes the second until
            # commit/rollback. Older code exposed its image before finalizing.
            with connect(library) as db:
                exposed = db.execute("SELECT count(*) FROM images WHERE item_id=?", (target,)).fetchone()[0] > 1
            b = pool.submit(save, second, "shared" if same_key else "second")
            assert second_claim.wait(10)
            if exposed:
                assert b.result(timeout=10).status_code == 200
        finally:
            release_first.set()
        responses = [a.result(timeout=10), b.result(timeout=10)]

    assert sorted(r.status_code for r in responses) == [200, 409 if same_key else 500]
    winner = next(r.json() for r in responses if r.status_code == 200)
    if not same_key:
        assert winner["job"]["id"] == second
        assert client.get(BASE + "submissions/first").status_code == 404
    receipt = client.get(BASE + "submissions/" + ("shared" if same_key else "second"))
    assert receipt.status_code == 200, receipt.text
    assert receipt.json()["job"]["id"] == winner["job"]["id"]
    image_id = winner["job"]["accepted_image_id"]
    current = client.get(BASE + winner["job"]["id"]).json()
    assert current["status"] == "accepted" and current["accepted_image_id"] == image_id
    images = client.get("/api/items/" + target).json()["images"]
    assert len(images) == 2 and image_id in {image["id"] for image in images}
    assert all((library / image["original_path"]).is_file() for image in images)


@pytest.mark.parametrize("as_new", [True, False], ids=["new-item", "same-target"])
def test_removed_image_receipt_stays_invalid_on_intentional_new_save(tmp_path, monkeypatch, as_new):
    library = tmp_path / "library"
    client = TestClient(create_app(library_path=library))
    monkeypatch.setattr("backend.routers.generation_jobs.enqueue_metadata_jobs", lambda *_: None)
    first, _, data = staged(client, "red")
    second = staged(client, "blue")[0]
    path = BASE + first["id"]
    saved = client.post(path + "/accept-as-new-item", headers=_headers("old"),
                        json={"title": "Original title", "notes": "Original notes"}).json()
    target = saved["item"]["id"]
    original_image = saved["job"]["accepted_image_id"]
    combined = client.post(BASE + second["id"] + "/accept-into-item",
                           headers=_headers("other"), json={"item_id": target}).json()
    expected = [{"id": image["id"], "role": image["role"]} for image in combined["item"]["images"]]
    keep = [image for image in expected if image["id"] != original_image]
    removed = client.put("/api/items/" + target + "/images", json={
        "images": keep, "expected_images": expected, "removed_ids": [original_image],
    })
    assert removed.status_code == 200
    assert client.get(BASE + "submissions/old").status_code == 409
    if as_new:
        new = client.post(path + "/accept-as-new-item", headers=_headers("new"),
                          json={"title": "New title", "notes": "New notes"})
    else:
        new = client.post(path + "/accept-into-item", headers=_headers("new"), json={"item_id": target})
    assert new.status_code == 200, new.text
    value = new.json()
    assert value["job"]["accepted_image_id"] != original_image
    assert client.get(BASE + "submissions/old").status_code == 409
    assert client.get(BASE + "submissions/other").status_code == 200
    assert client.get(BASE + "submissions/new").json()["item"]["id"] == value["item"]["id"]
    image = next(i for i in value["item"]["images"] if i["id"] == value["job"]["accepted_image_id"])
    assert (library / image["original_path"]).read_bytes() == data
    if as_new:
        assert value["item"]["id"] != target
        assert value["item"]["title"] == "New title" and value["item"]["notes"] == "New notes"
        old = client.get("/api/items/" + target).json()
        assert old["title"] == "Original title" and old["notes"] == "Original notes"
        assert [i["id"] for i in old["images"]] == [combined["job"]["accepted_image_id"]]
    else:
        assert value["item"]["id"] == target and len(value["item"]["images"]) == 2


@pytest.mark.parametrize("new_item", [False, True])
def test_crash_rolls_back_media_rows_prompt_search_title_and_receipt_together(tmp_path, monkeypatch, new_item):
    library = tmp_path / "library"
    client = TestClient(create_app(library_path=library))
    monkeypatch.setattr("backend.routers.generation_jobs.enqueue_metadata_jobs", lambda *_: None)
    seed = staged(client, "red")[0]["id"]
    target = client.post(BASE + seed + "/accept-as-new-item").json()["item"]["id"]
    job, _, _ = staged(client, "blue")
    action = Submission.for_action("save", "accept", [job["id"], "new" if new_item else target])
    repo = GenerationJobRepository(library)

    def counts():
        with connect(library) as conn:
            return [conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0] for table in (
                "items", "prompts", "images", "item_search", "gallery_title_jobs", "generation_submissions"
            )]

    def save():
        if new_item:
            return repo.accept_result_as_new_item(job["id"], submission=action)
        return repo.accept_result(job["id"], target, submission=action)

    class Crash(BaseException):
        pass

    finalize = repo._finalize_acceptance

    def crash_after_records(*args, **kwargs):
        finalize(*args, **kwargs)
        raise Crash()

    before = counts()
    with monkeypatch.context() as patch:
        patch.setattr(repo, "_finalize_acceptance", crash_after_records)
        with pytest.raises(Crash):
            save()
    assert counts() == before
    assert repo.get_job(job["id"]).status == "succeeded"
    assert client.get(BASE + "submissions/save").status_code == 404
    with connect(library) as conn:
        conn.execute("""UPDATE generation_jobs SET metadata=json_set(metadata,
                     '$._generation_accept_claim_at','2020-01-01T00:00:00Z') WHERE id=?""", (job["id"],))
    saved = save()
    assert saved.job.status == "accepted"
    assert counts()[2] == before[2] + 1
    assert counts()[0] == before[0] + int(new_item)
    assert client.get(BASE + "submissions/save").json()["item"]["id"] == saved.item.id


def test_appending_identical_pixels_does_not_change_original_library_recipe(tmp_path, monkeypatch):
    library = tmp_path / "library"
    client = TestClient(create_app(library_path=library))
    monkeypatch.setattr("backend.routers.generation_jobs.enqueue_metadata_jobs", lambda *_: None)
    original, prompt, data = staged(client, "blue")
    saved = client.post(BASE + original["id"] + "/accept-as-new-item").json()
    image_id = saved["job"]["accepted_image_id"]
    repo = GenerationJobRepository(library)
    other = repo.create_job(GenerationJobCreate(prompt_text="Other recipe", model="different-model"))
    repo.stage_result(other.id, data, "other.png")
    appended = repo.accept_result(other.id, saved["item"]["id"])
    assert appended.job.accepted_image_id == image_id
    recipe = client.get(BASE + "for-image/" + image_id).json()
    assert recipe["id"] == original["id"] and recipe["prompt_text"] == prompt
    assert recipe["model"] == appended.item.images[0].generation_model == original["model"]
