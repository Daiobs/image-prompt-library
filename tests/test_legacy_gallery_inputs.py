"""Pre-digest Library copies, including upgrade and backup paths."""
import hashlib
from unittest.mock import Mock

import pytest

from backend.db import connect
from backend.schemas import GenerationJobCreate
from backend.services import library_archives as archives
from backend.services.generation_jobs import GenerationJobRepository
from test_gallery_review_safety import JOBS, edit, upload
from test_recipe_replay import png, replay


def library_edit(repo, provider):
    source = repo.create_job(GenerationJobCreate(prompt_text="Source"))
    repo.stage_result(source.id, png("red"), "source.png")
    image = repo.accept_result_as_new_item(source.id).item.images[0]
    job = repo.create_job(GenerationJobCreate(
        provider=provider, mode="image_edit", prompt_text="Fixture",
        parameters={"input_images": [{"source": "library", "image_id": image.id}]}))
    result = repo.stage_result(job.id, png("green"), "result.png")
    return result, image


@pytest.mark.parametrize("entry", ["reuse", "retry", "path"])
@pytest.mark.parametrize("fault", ["replaced", "missing_hash", "same_prefix", "intact", "modern"])
def test_legacy_library_copy_identity(replay, monkeypatch, entry, fault):
    library, client, repo, _ = replay
    scheduled = Mock()
    monkeypatch.setattr("backend.routers.generation_jobs.enqueue_generation_jobs", scheduled)
    job, image = library_edit(repo, "openai_codex_oauth_native" if entry == "retry" else "openai_compatible")
    relative = job.parameters["input_images"][0]["result_path"]
    with connect(library) as db:
        if fault != "modern":
            db.execute("UPDATE generation_jobs SET parameters=json_remove(parameters,"
                       " '$.input_images[0].frozen_sha256') WHERE id=?", (job.id,))
        if fault in {"missing_hash", "same_prefix", "modern"}:
            digest = image.file_sha256[:12] + "0" * 52 if fault == "same_prefix" else None
            db.execute("UPDATE images SET file_sha256=? WHERE id=?", (digest, image.id))
    if fault == "replaced":
        (library / relative).write_bytes(png("blue"))
    data = (library / relative).read_bytes()
    before = repo.list_jobs().total
    if entry == "retry":
        response = client.post(f"{JOBS}/{job.id}/discard-and-retry")
    elif entry == "path":
        response = client.post(JOBS, json=edit({"result_path": relative,
                                                "frozen_sha256": hashlib.sha256(data).hexdigest()}))
    else:
        response = client.post(JOBS, json=edit(upload(data, recipe_job_id=job.id, recipe_input_index=0)))
    if fault in {"intact", "modern"}:
        assert response.status_code == 200, response.text
        assert scheduled.call_count == 1
        return
    assert response.status_code == 409
    scheduled.assert_not_called()
    assert repo.list_jobs().total == before
    assert repo.get_job(job.id).status == "succeeded"
    assert (library / job.result_path).read_bytes() == png("green")


def test_legacy_nested_recipe_authenticates_the_original_library_slot(replay):
    library, client, repo, _ = replay
    owner, _ = library_edit(repo, "openai_compatible")
    relative = owner.parameters["input_images"][0]["result_path"]
    nested = repo.create_job(GenerationJobCreate(prompt_text="Nested"))
    with connect(library) as db:
        db.execute("UPDATE generation_jobs SET parameters=json_remove(parameters,"
                   " '$.input_images[0].frozen_sha256') WHERE id=?", (owner.id,))
        db.execute("UPDATE generation_jobs SET parameters=json_object('input_images', "
                   "json_array(json_object('result_path', ?))) WHERE id=?", (relative, nested.id))

    def replay_slot():
        return client.post(JOBS, json=edit(upload((library / relative).read_bytes(),
                                                  recipe_job_id=nested.id, recipe_input_index=0)))

    assert replay_slot().status_code == 200
    (library / relative).write_bytes(png("blue"))
    assert replay_slot().status_code == 409


@pytest.mark.parametrize("separator", ["/", "//", "/./", "\\"])
def test_dot_alias_is_canonical_on_write_and_legacy_records_remain_restorable(tmp_path, separator):
    library = tmp_path / "library"
    repo = GenerationJobRepository(library)
    source = repo.create_job(GenerationJobCreate(prompt_text="Source"))
    original = repo.stage_result(source.id, png("red"), "a.png")
    copy = repo.create_job(GenerationJobCreate(prompt_text="Copy", parameters={
        "input_images": [{"result_path": original.result_path}]}))
    path = copy.parameters["input_images"][0]["result_path"]
    alias = "././" + path
    job = repo.create_job(GenerationJobCreate(prompt_text="Reuse", parameters={
        "input_images": [{"result_path": alias, "preview_path": alias}]}))
    slot = job.parameters["input_images"][0]
    assert slot["result_path"] == slot["preview_path"] == path
    alias = alias.replace("/", separator)
    with connect(library) as db:
        db.execute("UPDATE generation_jobs SET parameters=json_set(parameters,"
                   " '$.input_images[0].result_path', ?) WHERE id=?", (alias, job.id))
    archive = archives.backup_library(library, tmp_path / "legacy.tar.gz")
    restored = archives.restore_library(archive, tmp_path / "restore", confirm=True)
    restored_job = GenerationJobRepository(restored).get_job(job.id)
    assert restored_job.parameters["input_images"][0]["result_path"] == alias
    assert (restored / path).read_bytes() == png("red")
    (library / path).write_bytes(png("blue"))
    with pytest.raises(archives.LibraryArchiveError, match="SHA-256"):
        archives.backup_library(library, tmp_path / "modified.tar.gz")


@pytest.mark.parametrize("alias", ["./generation-references/../originals/x.png",
                                   "./../generation-references/job/x.png",
                                   "/generation-references/job/x.png",
                                   r"C:\generation-references\job\x.png",
                                   r"\\host\generation-references\job\x.png"])
def test_frozen_db_alias_does_not_authorize_another_root(tmp_path, alias):
    library = tmp_path / "library"
    jobs = GenerationJobRepository(library)
    job = jobs.create_job(GenerationJobCreate(prompt_text="Fixture"))
    path = library / "generation-references" / "job" / "x.png"
    path.parent.mkdir(parents=True)
    path.write_bytes(png("red"))
    (library / "originals" / "x.png").write_bytes(png("red"))
    with connect(library) as db:
        db.execute("UPDATE generation_jobs SET parameters=json_object('input_images', "
                   "json_array(json_object('result_path', ?, 'frozen_sha256', ?))) WHERE id=?",
                   (alias, hashlib.sha256(png("red")).hexdigest(), job.id))
    with pytest.raises(archives.LibraryArchiveError):
        archives.backup_library(library, tmp_path / "unsafe.tar.gz")
