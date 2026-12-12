"""Portable archives keep old recipes usable without accepting unsafe inputs."""
import hashlib
import json

import pytest
from fastapi.testclient import TestClient

from backend import db
from backend.main import create_app
from backend.schemas import GenerationJobCreate
from backend.services.generation_jobs import GenerationJobRepository
from backend.services.import_drafts import ImportDraftRepository
from backend.services.library_archives import LibraryArchiveError, backup_library, restore_library, verify_backup
from test_import_atomicity import image_bytes, payload, stage
from test_library_archives import _init_migration_prefix, _rewrite_archive


def repository_image(tmp_path, name, data):
    source = tmp_path / "repo"
    source.mkdir()
    (source / name).write_bytes(data)
    (source / "gallery.md").write_text(
        f"# Samples\n\n## Card\n\n![sample]({name})\n\n```text\nBlue box\n```\n", encoding="utf-8")
    client = TestClient(create_app(library_path=tmp_path / "library"))
    return client.post("/api/import-drafts/repository", json={"path": str(source)})


@pytest.mark.parametrize("name", ["box.jfif", "box.png"])
def test_repository_stages_by_decoded_format_and_restores_exact_jpeg(tmp_path, name):
    data = image_bytes("blue", fmt="JPEG")
    draft = repository_image(tmp_path, name, data).json()["drafts"][0]
    media = draft["media"][0]
    assert media["original_path"] == name
    assert media["staged_path"].endswith(".jpg")
    assert media["file_sha256"] == hashlib.sha256(data).hexdigest()
    (tmp_path / "repo" / name).unlink()
    archive = backup_library(tmp_path / "library", tmp_path / "new.tar.gz")
    assert verify_backup(archive)["format_version"] == 2
    restored = restore_library(archive, tmp_path / "restored", confirm=True)
    saved = ImportDraftRepository(restored).accept_draft(draft["id"])
    assert (restored / saved.item.images[0].original_path).read_bytes() == data


def test_existing_jfif_can_be_backed_up_without_rewriting_the_live_draft(tmp_path):
    library = tmp_path / "library"
    repo = ImportDraftRepository(library)
    data = image_bytes("green", fmt="JPEG")
    relative = stage(library, "old.JFIF", data)
    draft = repo.create_draft(payload([relative]))
    archive = backup_library(library, tmp_path / "legacy-jfif.tar.gz")
    restored = restore_library(archive, tmp_path / "restored", confirm=True)
    saved = ImportDraftRepository(restored).accept_draft(draft.id)
    assert (restored / saved.item.images[0].original_path).read_bytes() == data
    assert repo.get_draft(draft.id) == draft
    assert (library / relative).read_bytes() == data
    (library / relative).write_bytes(b"invalid")
    with pytest.raises(LibraryArchiveError):
        backup_library(library, tmp_path / "invalid.tar.gz")


@pytest.mark.parametrize("name,data", [("shape.svg", b"<svg/>"), ("broken.png", b"invalid")])
def test_invalid_repository_image_is_rejected_before_registering_a_draft(tmp_path, name, data):
    response = repository_image(tmp_path, name, data)
    assert response.status_code == 409
    assert str(tmp_path) not in response.text
    library = tmp_path / "library"
    assert ImportDraftRepository(library).list_drafts().total == 0
    assert not list((library / "import-staging").rglob("*"))
    verify_backup(backup_library(library, tmp_path / "valid.tar.gz"))


def test_bad_later_section_leaves_no_partial_repository_import(tmp_path):
    source = tmp_path / "repo"
    source.mkdir()
    (source / "box.jpg").write_bytes(image_bytes(fmt="JPEG"))
    (source / "shape.svg").write_bytes(b"<svg/>")
    (source / "gallery.md").write_text(
        "# Collection\n\n## Good\n![box](box.jpg)\n```text\nBlue box\n```\n\n"
        "## Broken\n![shape](shape.svg)\n```text\nPaper circle\n```\n", encoding="utf-8")
    library = tmp_path / "library"
    client = TestClient(create_app(library_path=library))
    response = client.post("/api/import-drafts/repository", json={"path": str(source)})
    assert response.status_code == 409
    assert not list((library / "import-staging").rglob("*"))
    assert ImportDraftRepository(library).list_drafts().total == 0
    (source / "shape.svg").write_bytes(image_bytes("green"))
    retry = client.post("/api/import-drafts/repository", json={"path": str(source)})
    assert retry.status_code == 200
    assert len(retry.json()["drafts"]) == ImportDraftRepository(library).list_drafts().total == 2
    verify_backup(backup_library(library, tmp_path / "complete.tar.gz"))


def test_discard_only_the_confirmed_draft_and_keep_shared_sources(tmp_path):
    library = tmp_path / "library"
    repo = ImportDraftRepository(library)
    bad = stage(library, "legacy.svg", b"<svg/>")
    good = stage(library, "shared.png", image_bytes())
    invalid = repo.create_draft(payload([bad, good]))
    valid = repo.create_draft(payload([good], prompt="Keep this draft"))
    client = TestClient(create_app(library_path=library))
    url = f"/api/import-drafts/{invalid.id}"
    assert client.post(url + "/discard").status_code == 409
    assert repo.get_draft(invalid.id) == invalid
    with pytest.raises(LibraryArchiveError):
        backup_library(library, tmp_path / "blocked.tar.gz")
    for _ in range(2):
        assert client.post(url + "/discard?confirmed=true").json()["status"] == "discarded"
    assert client.post(url + "/accept").status_code == 409
    assert (library / bad).read_bytes() == b"<svg/>"
    assert (library / good).read_bytes() == image_bytes()
    archive = backup_library(library, tmp_path / "valid.tar.gz")
    restored = restore_library(archive, tmp_path / "restored", confirm=True)
    assert not (restored / bad).exists()
    assert (restored / good).read_bytes() == image_bytes()
    assert ImportDraftRepository(restored).accept_draft(valid.id).draft.status == "accepted"
    accepted = repo.accept_draft(valid.id)
    assert client.post(f"/api/import-drafts/{valid.id}/discard?confirmed=true").status_code == 409
    assert repo.accept_draft(valid.id).item.id == accepted.item.id


def test_legacy_frozen_copy_without_digest_is_required_in_backup_and_restore(tmp_path):
    library = tmp_path / "library"
    jobs = GenerationJobRepository(library)
    source = jobs.create_job(GenerationJobCreate(prompt_text="Synthetic"))
    ready = jobs.stage_result(source.id, image_bytes(), "sample.png")
    child = jobs.create_job(GenerationJobCreate(prompt_text="Edit", mode="image_edit",
        parameters={"input_images": [{"result_path": ready.result_path}]}))
    path = child.parameters["input_images"][0]["result_path"]
    jobs.discard_job(source.id)
    with db.connect(library) as conn:
        metadata = {"reference_image_copies": [{"source_result_path": ready.result_path, "copied_path": path}]}
        conn.execute("UPDATE generation_jobs SET parameters='{}',metadata=? WHERE id=?",
                     (json.dumps(metadata), child.id))
    archive = backup_library(library, tmp_path / "original.tar.gz")
    verify_backup(archive)
    member = "library/" + path

    def omit_image(manifest):
        manifest["files"] = [row for row in manifest["files"] if row["path"] != member]
        manifest["total_size"] = sum(row["size"] for row in manifest["files"])

    damaged = _rewrite_archive(archive, tmp_path / "missing.tar.gz", omit={member}, manifest_update=omit_image)
    with pytest.raises(LibraryArchiveError, match="missing"):
        verify_backup(damaged)
    with pytest.raises(LibraryArchiveError, match="missing"):
        restore_library(damaged, library, confirm=True)
    assert (library / path).read_bytes() == image_bytes()
    (library / path).unlink()
    with pytest.raises(LibraryArchiveError, match="missing"):
        backup_library(library, tmp_path / "incomplete.tar.gz")


@pytest.mark.parametrize("metadata", [
    {"reference_image_copies": [{"copied_path": "originals/other.png"}]},
    {"reference_image_copies": [{"copied_path": "generation-references/../originals/other.png"}]},
    {"agentRetry": {"referenceHashes": [{"path": "generation-references/job/missing.png"}]}},
    {"agentRetry": {"maskReference": {"path": "generation-references/agent/missing.png"}}},
    {"agent": {"nativeReferenceSnapshot": {"references": [{"path": "db.sqlite"}]}}},
])
def test_legacy_frozen_paths_do_not_escape_reference_storage(tmp_path, metadata):
    library = tmp_path / "library"
    jobs = GenerationJobRepository(library)
    job = jobs.create_job(GenerationJobCreate(prompt_text="Synthetic"))
    (library / "originals" / "other.png").write_bytes(image_bytes())
    with db.connect(library) as conn:
        conn.execute("UPDATE generation_jobs SET metadata=? WHERE id=?", (json.dumps(metadata), job.id))
    with pytest.raises(LibraryArchiveError):
        backup_library(library, tmp_path / "unexpected.tar.gz")


def test_schema_019_manual_upload_with_scalar_labels_restores_unmodified(tmp_path):
    library = tmp_path / "library"
    _init_migration_prefix(library, db.MIGRATIONS[:19])
    relative = "generation-results/manual/result.png"
    data = image_bytes()
    (library / relative).parent.mkdir()
    (library / relative).write_bytes(data)
    with db.connect(library) as conn:
        conn.execute("""
            INSERT INTO generation_jobs(id, status, prompt_text, parameters, metadata, result_path,
                result_sha256, created_at, updated_at) VALUES ('manual','succeeded','Synthetic',?,?,?,?, 'now','now')
        """, (json.dumps({"input_images": 1}), json.dumps({"reference_image_copies": 1}),
              relative, hashlib.sha256(data).hexdigest()))
    archive = backup_library(library, tmp_path / "old.tar.gz")
    assert verify_backup(archive)["format_version"] == 1
    restored = restore_library(archive, tmp_path / "restored", confirm=True)
    job = GenerationJobRepository(restored).get_job("manual")
    assert job.status == "succeeded" and job.parameters == {"input_images": 1}
    assert job.metadata["reference_image_copies"] == 1
    assert (restored / job.result_path).read_bytes() == data
    with db.connect(library) as conn:
        assert conn.execute("SELECT count(*) FROM schema_migrations").fetchone()[0] == 19
