"""Portable archives retain only the local images still needed by pending drafts."""
import hashlib
from io import BytesIO
import os

import pytest
from PIL import Image

from backend.db import connect
from backend.schemas import GenerationJobCreate, ImportDraftCreate, ItemCreate, RepositoryIngestRequest
from backend.services import library_archives as archives
from backend.services.generation_jobs import GenerationJobRepository
from backend.services.import_drafts import ImportDraftConflict, ImportDraftRepository
from backend.services.repository_ingest import ingest_repository_to_drafts
from test_import_atomicity import directory_link
from test_library_archives import _rewrite_archive


def image_bytes(color):
    stream = BytesIO()
    Image.new("RGB", (8, 10), color).save(stream, "PNG")
    return stream.getvalue()


def ingest(tmp_path):
    source = tmp_path / "source"
    source.mkdir()
    (source / "sample.png").write_bytes(image_bytes("red"))
    (source / "sample.md").write_text(
        "# Samples\n\n## Card\n\n![sample](sample.png)\n\n```text\nSmall red box\n```\n", encoding="utf-8")
    library = tmp_path / "library"
    draft = ingest_repository_to_drafts(RepositoryIngestRequest(path=str(source)), library).drafts[0]
    return library, draft, draft.media[0].staged_path


def draft_for(repo, path):
    return repo.create_draft(ImportDraftCreate(
        source_type="repository", title="Fixture", media=[{"staged_path": path}]))


def test_restored_pending_import_is_acceptable_without_its_source(tmp_path):
    library, draft, relative = ingest(tmp_path)
    repo = ImportDraftRepository(library)
    shared = draft_for(repo, relative)
    other = library / "import-staging" / "accepted.png"
    other.write_bytes(image_bytes("green"))
    repo.accept_draft(draft_for(repo, "import-staging/accepted.png").id)
    (other.parent / "unowned.png").write_bytes(image_bytes("purple"))
    (other.parent / "private.json").write_bytes(b"outside the import payload")
    (tmp_path / "source" / "sample.png").unlink()

    archive = archives.backup_library(library, tmp_path / "pending.tar.gz")
    manifest = archives.verify_backup(archive)
    pending = [entry["path"] for entry in manifest["files"] if entry["path"].startswith("library/import-staging/")]
    assert pending == [f"library/{relative}"]
    assert "import-staging" not in manifest["required_storage_roots"]
    restored = archives.restore_library(archive, tmp_path / "restored", confirm=True)
    assert (restored / relative).read_bytes() == image_bytes("red")
    recovered = ImportDraftRepository(restored)
    assert recovered.get_draft(shared.id).status == "staged"
    result = recovered.accept_draft(draft.id)
    assert result.draft.status == "accepted"
    assert (restored / result.item.images[0].original_path).read_bytes() == image_bytes("red")
    assert repo.get_draft(draft.id).status == "staged"


def test_unregistered_digest_requires_real_pixels_and_ignores_descriptive_sources(tmp_path):
    library = tmp_path / "library"
    repo = ImportDraftRepository(library)
    repo.create_draft(ImportDraftCreate(source_type="manual", title="Remote only",
        media=[{"url": "https://example.invalid/sample.png", "original_path": "/never/open"}]))
    assert archives.verify_backup(archives.backup_library(library, tmp_path / "metadata.tar.gz"))["format_version"] == 1
    path = library / "import-staging" / "local.png"
    path.parent.mkdir()
    path.write_bytes(image_bytes("green"))
    draft = draft_for(repo, "import-staging/local.png")
    archive = archives.backup_library(library, tmp_path / "local.tar.gz")
    target = archives.restore_library(archive, tmp_path / "target", confirm=True)
    saved = ImportDraftRepository(target).accept_draft(draft.id).item
    assert saved.images[0].file_sha256 == hashlib.sha256(path.read_bytes()).hexdigest()
    path.write_bytes(b"not an image")
    with pytest.raises(archives.LibraryArchiveError):
        archives.backup_library(library, tmp_path / "invalid.tar.gz")
    assert not (tmp_path / "invalid.tar.gz").exists()


@pytest.mark.parametrize("damage", ["digest", "hardlink", "link", "parent_link", "root_link", "traversal", "wrong_root"])
def test_draft_backup_rejects_replaced_or_redirected_images(tmp_path, damage):
    library, _, relative = ingest(tmp_path)
    path = library / relative
    if damage == "digest":
        path.write_bytes(image_bytes("blue"))
    elif damage in ("traversal", "wrong_root"):
        invalid = "import-staging/../other.png" if damage == "traversal" else "originals/other.png"
        draft_for(ImportDraftRepository(library), invalid)
    else:
        target = {"root_link": path.parent.parent, "parent_link": path.parent}.get(damage, path)
        outside = tmp_path / "outside"
        target.rename(outside)
        try:
            if damage == "hardlink":
                os.link(outside, target)
            elif damage in ("root_link", "parent_link"):
                directory_link(target, outside)
            else:
                target.symlink_to(outside)
        except OSError as exc:
            pytest.skip(f"Links unavailable on this filesystem: {exc}")
    try:
        with pytest.raises(archives.LibraryArchiveError):
            archives.backup_library(library, tmp_path / "unsafe.tar.gz")
        assert not (tmp_path / "unsafe.tar.gz").exists()
    finally:
        if os.name == "nt" and damage in ("root_link", "parent_link"):
            os.rmdir(target)  # Remove only the temporary junction itself.


def remove_image(manifest, path):
    manifest["files"] = [entry for entry in manifest["files"] if entry["path"] != path]
    manifest["total_size"] = sum(entry["size"] for entry in manifest["files"])


def test_legacy_package_keeps_unavailable_drafts_visible_and_rebackup_reports_missing(tmp_path, caplog):
    library, draft, path = ingest(tmp_path)
    repo = ImportDraftRepository(library)
    saved = repo.items.create_item(ItemCreate(title="Other"))
    archive = archives.backup_library(library, tmp_path / "new.tar.gz")
    member = "library/" + path

    def older(manifest):
        remove_image(manifest, member)
        manifest["format_version"] = 1
        manifest.pop("missing_import_images", None)

    legacy = _rewrite_archive(archive, tmp_path / "legacy.tar.gz", omit={member}, manifest_update=older)
    assert archives.verify_backup(legacy)["format_version"] == 1
    assert "staged import" in caplog.text
    caplog.clear()
    restored = archives.restore_library(legacy, tmp_path / "restored", confirm=True)
    assert "staged import" in caplog.text
    drafts = ImportDraftRepository(restored)
    assert drafts.items.get_item(saved.id).title == "Other"
    assert drafts.get_draft(draft.id).status == "staged"
    with pytest.raises(ImportDraftConflict, match="missing"):
        drafts.accept_draft(draft.id)
    available = restored / "import-staging" / "other.png"
    available.parent.mkdir(exist_ok=True)
    available.write_bytes(image_bytes("green"))
    retained = draft_for(drafts, "import-staging\\other.png")
    caplog.clear()
    next_archive = archives.backup_library(restored, tmp_path / "next.tar.gz")
    assert "staged import" in caplog.text
    caplog.clear()
    assert archives.verify_backup(next_archive)["missing_import_images"] == [path]
    assert "staged import" in caplog.text
    second = archives.restore_library(next_archive, tmp_path / "second", confirm=True)
    assert ImportDraftRepository(second).get_draft(draft.id).media == draft.media
    assert not (second / path).exists()
    imported = ImportDraftRepository(second).accept_draft(retained.id).item
    assert imported.images[0].file_sha256 == hashlib.sha256(available.read_bytes()).hexdigest()


def test_disappearing_image_is_not_reclassified_as_already_missing(tmp_path, monkeypatch):
    library, _, path = ingest(tmp_path)
    snapshot = archives._snapshot_database

    def remove_after_enumeration(source, destination):
        snapshot(source, destination)
        (library / path).unlink()

    monkeypatch.setattr(archives, "_snapshot_database", remove_after_enumeration)
    with pytest.raises(archives.LibraryArchiveError, match="changed"):
        archives.backup_library(library, tmp_path / "interrupted.tar.gz")
    assert not (tmp_path / "interrupted.tar.gz").exists()


def test_inline_filename_hash_cannot_override_a_different_frozen_digest(tmp_path):
    library = tmp_path / "library"
    jobs = GenerationJobRepository(library)
    data = image_bytes("red")
    file = library / "generation-references" / "fixture" / f"input-0-{hashlib.sha256(data).hexdigest()}.png"
    file.parent.mkdir(parents=True)
    file.write_bytes(data)
    job = jobs.create_job(GenerationJobCreate(prompt_text="Test", parameters={
        "input_images": [{"result_path": file.relative_to(library).as_posix()}]}))
    with connect(library) as conn:
        conn.execute("UPDATE generation_jobs SET parameters=json_set(parameters, '$.input_images[0].frozen_sha256', ?) "
                     "WHERE id=?", ("0" * 64, job.id))
    with pytest.raises(archives.LibraryArchiveError, match="SHA-256"):
        archives.backup_library(library, tmp_path / "conflict.tar.gz")


@pytest.mark.parametrize("damage", ["omit", "add", "replace", "extra_missing", "missing_and_present"])
def test_even_a_matching_manifest_requires_exact_staged_ownership(tmp_path, damage):
    library, _, path = ingest(tmp_path)
    archive = archives.backup_library(library, tmp_path / "base.tar.gz")
    name = "library/" + path
    extra = "library/import-staging/unclaimed.png"
    changed = image_bytes("blue")

    def forge(manifest):
        if damage in ("omit", "replace"):
            remove_image(manifest, name)
        if damage in ("add", "replace"):
            manifest["files"].append({"path": extra if damage == "add" else name, "size": len(changed),
                                      "sha256": hashlib.sha256(changed).hexdigest()})
            manifest["total_size"] += len(changed)
        if damage in ("extra_missing", "missing_and_present"):
            manifest["missing_import_images"] = [path if damage == "missing_and_present" else "import-staging/unclaimed.png"]

    modified = _rewrite_archive(archive, tmp_path / "changed.tar.gz", manifest_update=forge,
                                omit={name} if damage == "omit" else set(),
                                extra={extra: changed} if damage == "add" else {},
                                replace={name: changed} if damage == "replace" else {})
    with pytest.raises(archives.LibraryArchiveError):
        archives.verify_backup(modified)
    with pytest.raises(archives.LibraryArchiveError):
        archives.restore_library(modified, library, confirm=True)
    assert (library / path).read_bytes() == image_bytes("red")
