"""A cleanup or sample reinstall must not destroy a local original or its history."""

import json
import sqlite3
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace

import pytest
from PIL import Image

from backend.db import connect
from backend.repositories import ItemRepository, StoredImageInput
from backend.schemas import ItemCreate, ItemUpdate, PromptIn
from backend.services.image_store import store_image
from backend.services.import_sample_bundle import import_sample_bundle
from backend.services.library_archives import LibraryArchiveError, backup_library, verify_backup
from backend.services.library_cleanup import LibraryCleanupService


def _photo(tmp_path):
    library = tmp_path / "library"
    repo = ItemRepository(library)
    item = repo.create_item(ItemCreate(title="Original"))
    data = BytesIO()
    Image.new("RGBA", (640, 320), (80, 40, 20, 90)).save(data, "PNG")
    stored = store_image(library, data.getvalue())
    photo = repo.add_image(item.id, StoredImageInput(**vars(stored), role="reference_image"))
    return repo, photo, LibraryCleanupService(library)


def _apply(service, preview):
    return service.apply(preview, remove_broken_image_records=True, remove_unreferenced_files=True)


@pytest.mark.parametrize("missing", [("thumb_path",), ("preview_path",), ("thumb_path", "preview_path")])
def test_cleanup_rebuilds_only_missing_derivatives_and_keeps_backup_valid(tmp_path, missing):
    repo, photo, cleanup = _photo(tmp_path)
    library = repo.library_path
    original = (library / photo.original_path).read_bytes()
    paths = {column: library / getattr(photo, column) for column in ("thumb_path", "preview_path")}
    for column, path in paths.items():
        if column in missing:
            path.unlink()
        else:
            path.write_bytes(b"keep existing bytes")
    preview = cleanup.preview()
    assert not preview.unreferenced_files
    assert all(not paths[column].exists() for column in missing)
    with pytest.raises(LibraryArchiveError, match="missing or unsafe"):
        backup_library(library, tmp_path / "before.tar.gz")
    result = _apply(cleanup, preview)
    assert result.removed_broken_image_records == result.removed_unreferenced_files == 0
    assert not result.broken_image_records and not result.unreferenced_files
    assert repo.get_item(photo.item_id).images == [photo]
    for column, path in paths.items():
        if column in missing:
            with Image.open(path) as image:
                assert image.format == "WEBP" and image.mode == "RGBA"
                assert image.width == (420 if column == "thumb_path" else 640)
        else:
            assert path.read_bytes() == b"keep existing bytes"
    _apply(cleanup, result)
    assert (library / photo.original_path).read_bytes() == original
    verify_backup(backup_library(library, tmp_path / "repaired.tar.gz"), library)


def test_cleanup_uses_recorded_month_and_keeps_accepted_image_reference(tmp_path):
    repo, photo, cleanup = _photo(tmp_path)
    (repo.library_path / photo.thumb_path).unlink()
    old_path = f"thumbs/2020/01/{photo.file_sha256}.webp"
    with connect(repo.library_path) as conn:
        conn.execute("UPDATE images SET thumb_path=?", (old_path,))
        conn.execute("""INSERT INTO generation_jobs(id,status,prompt_text,accepted_image_id,created_at,updated_at)
                        VALUES('job','accepted','Source',?,datetime('now'),datetime('now'))""", (photo.id,))
    preview = cleanup.preview()
    assert not _apply(cleanup, preview).broken_image_records
    with connect(repo.library_path) as conn:
        assert conn.execute("SELECT accepted_image_id FROM generation_jobs").fetchone()[0] == photo.id
    assert (repo.library_path / old_path).is_file()
    assert not (repo.library_path / photo.thumb_path).exists()


def test_cleanup_rechecks_other_media_owners_after_preview(tmp_path):
    repo, photo, cleanup = _photo(tmp_path)
    extra = repo.library_path / "originals" / "extra.png"
    extra.write_bytes((repo.library_path / photo.original_path).read_bytes())
    preview = cleanup.preview()
    assert [record.path for record in preview.unreferenced_files] == ["originals/extra.png"]
    with connect(repo.library_path) as conn:
        conn.execute("""INSERT INTO generation_jobs(id,prompt_text,result_path,created_at,updated_at)
                        VALUES('job','Source','originals/extra.png',datetime('now'),datetime('now'))""")
    result = _apply(cleanup, preview)
    assert not result.unreferenced_files and not result.removed_unreferenced_files
    assert extra.is_file()


@pytest.mark.parametrize("tag,redirect", [
    (0x9000001A, False),  # Cloud placeholder
    (0, False),           # Unidentified reparse point
    (0xA0000003, True),   # Junction
])
def test_cleanup_distinguishes_redirects_from_managed_files(tmp_path, monkeypatch, tag, redirect):
    repo, photo, cleanup = _photo(tmp_path)
    source = repo.library_path / photo.original_path
    before = source.read_bytes()
    lstat = Path.lstat

    def inspect(path):
        info = lstat(path)
        if path == source:
            return SimpleNamespace(st_mode=info.st_mode, st_file_attributes=0x400, st_reparse_tag=tag)
        return info

    monkeypatch.setattr(Path, "lstat", inspect)
    preview = cleanup.preview()
    assert [issue.reason for issue in preview.broken_image_records] == (["unsafe_image_path"] if redirect else [])
    result = _apply(cleanup, preview)
    assert result.removed_broken_image_records == int(redirect)
    if not redirect:
        assert repo.get_item(photo.item_id).images == [photo]
    assert source.read_bytes() == before


@pytest.mark.parametrize("owner", ["original", "job", "asset", "other-column", "different-sha", "unknown-sha", "same-sha"])
def test_repair_rechecks_every_owner_of_the_derivative_path(tmp_path, owner):
    repo, photo, cleanup = _photo(tmp_path)
    target = repo.library_path / photo.thumb_path
    target.unlink()
    preview = cleanup.preview()
    # This owner appeared after the preview with an alternate Windows spelling.
    alias = photo.thumb_path.replace("thumbs/", "thumbs/./").upper().replace("/", "\\")
    with connect(repo.library_path) as conn:
        if owner == "job":
            conn.execute("""INSERT INTO generation_jobs(id,prompt_text,result_path,created_at,updated_at)
                            VALUES('job','Source',?,datetime('now'),datetime('now'))""", (alias,))
        elif owner == "asset":
            conn.execute("""INSERT INTO agent_assets VALUES('asset','{}',?,'image/webp',1,1,?,0,'reference')""",
                         (alias, photo.file_sha256))
        else:
            digest = {"unknown-sha": None, "different-sha": "f" * 64}.get(owner, photo.file_sha256.upper())
            conn.execute("""INSERT INTO images(id,item_id,original_path,thumb_path,preview_path,file_sha256,role,created_at)
                            VALUES('other',?,?,?,?,?,'result_image',datetime('now'))""",
                         (photo.item_id, alias if owner == "original" else photo.original_path,
                          alias if owner.endswith("-sha") else None,
                          alias if owner == "other-column" else None, digest))
    result = _apply(cleanup, preview)
    assert result.removed_broken_image_records == 0
    assert target.exists() is (owner == "same-sha")
    assert (repo.library_path / photo.original_path).is_file()


def test_cleanup_rechecks_paths_after_encoding_without_holding_the_writer(tmp_path, monkeypatch):
    repo, photo, cleanup = _photo(tmp_path)
    old = repo.library_path / photo.thumb_path
    old.unlink()
    preview = cleanup.preview()

    def encode_and_edit(*args):
        prepared = store_image(*args)
        with connect(repo.library_path) as conn:
            conn.execute("PRAGMA busy_timeout=100")
            conn.execute("UPDATE images SET thumb_path='thumbs/edited.webp' WHERE id=?", (photo.id,))
        return prepared

    monkeypatch.setattr("backend.services.library_cleanup.store_image", encode_and_edit)
    result = _apply(cleanup, preview)
    assert result.broken_image_records[0].path == "thumbs/edited.webp"
    assert not old.exists()
    assert not (repo.library_path / "thumbs/edited.webp").exists()


def test_cleanup_refreshes_ownership_after_another_writer_commits_between_repairs(tmp_path, monkeypatch):
    repo, photo, cleanup = _photo(tmp_path)
    first = repo.library_path / photo.thumb_path
    second = repo.library_path / "thumbs/older.webp"
    second.write_bytes(first.read_bytes())
    repo.add_image(photo.item_id, StoredImageInput(original_path=photo.original_path,
                                                   thumb_path="thumbs/older.webp", file_sha256=photo.file_sha256))
    first.unlink()
    second.unlink()
    preview = cleanup.preview()
    repair, conflict = preview.broken_image_records

    def encode_and_claim(*args):
        prepared = store_image(*args)
        if (repo.library_path / repair.path).exists():
            with connect(repo.library_path) as conn:
                conn.execute("""INSERT INTO generation_jobs(id,prompt_text,result_path,created_at,updated_at)
                                VALUES('job','Source',?,datetime('now'),datetime('now'))""", (conflict.path,))
        return prepared

    monkeypatch.setattr("backend.services.library_cleanup.store_image", encode_and_claim)
    result = _apply(cleanup, preview)
    assert result.broken_image_records == [conflict]
    assert (repo.library_path / repair.path).exists()
    assert not (repo.library_path / conflict.path).exists()


def test_derivative_preview_never_authorizes_removing_a_now_missing_original(tmp_path):
    repo, photo, cleanup = _photo(tmp_path)
    (repo.library_path / photo.preview_path).unlink()
    preview = cleanup.preview()
    (repo.library_path / photo.original_path).unlink()
    result = _apply(cleanup, preview)
    assert result.removed_broken_image_records == 0
    assert repo.get_item(photo.item_id).images == [photo]
    assert result.broken_image_records[0].path == photo.original_path
    assert not result.unreferenced_files


def test_cleanup_does_not_publish_from_changed_or_invalid_original(tmp_path):
    repo, photo, cleanup = _photo(tmp_path)
    (repo.library_path / photo.thumb_path).unlink()
    preview = cleanup.preview()
    source = repo.library_path / photo.original_path
    Image.new("RGB", (16, 16), "blue").save(source)
    for data in (source.read_bytes(), b"damaged"):
        source.write_bytes(data)
        result = _apply(cleanup, preview)
        assert result.removed_broken_image_records == 0
        assert result.broken_image_records and not result.unreferenced_files
        assert not (repo.library_path / photo.thumb_path).exists()
        assert source.read_bytes() == data


def _sample(tmp_path, *, package="sample", title="Sample", text="Source"):
    assets = tmp_path / "assets"
    assets.mkdir(exist_ok=True)
    Image.new("RGB", (10, 10), "red").save(assets / "sample.png")
    manifest = tmp_path / "manifest.json"
    manifest.write_text(json.dumps({
        "schema_version": 2, "id": package,
        "collections": [{"id": "sample", "names": {"en": "Collection"}}],
        "items": [{"id": "one", "slug": "my-sample", "title": title,
                   "collection_id": "sample", "image": "sample.png",
                   "prompts": [{"language": "zh_hans", "text": text}]}],
    }), encoding="utf-8")
    return import_sample_bundle(manifest, assets, tmp_path / "library")


def test_manual_slug_collision_skips_all_changes_including_image_and_collection(tmp_path):
    repo = ItemRepository(tmp_path / "library")
    own = repo.create_item(ItemCreate(title="Private", slug="my-sample", cluster_name="Collection",
                                      prompts=[PromptIn(language="en", text="Private text")]))
    result = _sample(tmp_path)
    assert repo.get_item(own.id) == own
    assert result.item_count == result.image_count == 0
    assert "my-sample" in result.log


def test_sample_preserves_existing_shared_media_and_collection(tmp_path):
    repo = ItemRepository(tmp_path / "library")
    own = repo.create_item(ItemCreate(title="Private", cluster_name="Collection"))
    repo.update_cluster_names(own.cluster.id, {"en": "Keep local label"})
    data = BytesIO()
    Image.new("RGB", (10, 10), "red").save(data, "PNG")
    stored = store_image(repo.library_path, data.getvalue())
    repo.add_image(own.id, StoredImageInput(**vars(stored)))
    thumb = repo.library_path / stored.thumb_path
    thumb.write_bytes(b"keep local bytes")
    before = repo.get_item(own.id)
    assert _sample(tmp_path).image_count == 1
    assert repo.get_item(own.id) == before
    assert thumb.read_bytes() == b"keep local bytes"


def test_sample_does_not_replace_or_adopt_an_unexpected_original(tmp_path):
    repo = ItemRepository(tmp_path / "library")
    data = BytesIO()
    Image.new("RGB", (10, 10), "red").save(data, "PNG")
    stored = store_image(repo.library_path, data.getvalue())
    original = repo.library_path / stored.original_path
    original.write_bytes(b"unrecognized content")
    with pytest.raises(ValueError, match="Existing original"):
        _sample(tmp_path)
    assert original.read_bytes() == b"unrecognized content"
    assert repo.list_items().total == 0


def test_legacy_sample_without_baseline_is_not_assumed_unchanged(tmp_path):
    repo = ItemRepository(tmp_path / "library")
    legacy = repo.create_item(ItemCreate(title="Legacy", slug="my-sample", notes="Sample demo item. Manifest: sample.",
                                         prompts=[PromptIn(text="Local edit")]), imported=True)
    assert "my-sample" in _sample(tmp_path).log
    assert repo.get_item(legacy.id) == legacy


@pytest.mark.parametrize("change", ["title", "prompt", "other-package"])
def test_reinstall_preserves_local_edits_and_other_packages(tmp_path, change):
    _sample(tmp_path)
    repo = ItemRepository(tmp_path / "library")
    item_id = repo.list_items().items[0].id
    if change == "title":
        repo.update_item(item_id, ItemUpdate(title="Local title"))
    if change == "prompt":
        with connect(repo.library_path) as conn:
            conn.execute("UPDATE prompts SET text='Local edit' WHERE item_id=?", (item_id,))
    before = repo.get_item(item_id)
    package = "different" if change == "other-package" else "sample"
    result = _sample(tmp_path, package=package, title="Changed", text="Updated")
    assert repo.get_item(item_id) == before
    assert "my-sample" in result.log


@pytest.mark.parametrize("existing", [False, True])
def test_sample_failure_rolls_back_metadata_prompts_and_search(tmp_path, existing):
    repo = ItemRepository(tmp_path / "library")
    if existing:
        _sample(tmp_path)
    before = repo.list_items()
    with connect(repo.library_path) as conn:
        conn.execute("""CREATE TRIGGER fail_prompt BEFORE INSERT ON prompts
                        WHEN NEW.text='Updated' BEGIN SELECT RAISE(ABORT,'failed prompt'); END""")
    with pytest.raises(sqlite3.IntegrityError, match="failed prompt"):
        _sample(tmp_path, title="Changed", text="Updated")
    assert repo.list_items() == before
    with connect(repo.library_path) as conn:
        assert not conn.execute("SELECT 1 FROM item_search WHERE title='Changed'").fetchone()
        assert conn.execute("SELECT status FROM imports ORDER BY rowid DESC").fetchone()[0] == "failed"
