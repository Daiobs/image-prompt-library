"""Restore publishes exactly one verified copy and preserves actionable recovery errors."""
import os
from pathlib import Path

import pytest

from backend import db
from backend.services import library_archives as archives
from backend.services.library_archives import LibraryArchiveError, backup_library, restore_library


@pytest.fixture(scope="module")
def archive(tmp_path_factory):
    root = tmp_path_factory.mktemp("restore-source")
    source = root / "source"
    db.init_db(source)
    for name in archives.REQUIRED_STORAGE_ROOTS:
        (source / name).mkdir(exist_ok=True)
    (source / "originals" / "data").write_bytes(b"new")
    return backup_library(source, root / "library.tar.gz")


def _active(tmp_path):
    active = tmp_path / "active"
    active.mkdir()
    (active / "original").write_bytes(b"previous")
    return active


@pytest.mark.parametrize("case", ["empty", "rollback", "both", "published"])
def test_cleanup_failure_retains_restore_state_and_paths(archive, tmp_path, monkeypatch, case):
    active = tmp_path / "active" if case == "empty" else _active(tmp_path)
    replace, rmdir = os.replace, os.rmdir

    def move(src, dst):
        if dst == active and case != "published":
            if src.name == "library":
                raise OSError("publication refused")
            if case == "both":
                raise OSError("rollback refused")
        return replace(src, dst)

    def cleanup(path, *args, **kwargs):
        if Path(path).name.startswith(".active.restore-"):
            raise PermissionError("cleanup refused")
        return rmdir(path, *args, **kwargs)

    monkeypatch.setattr(os, "replace", move)
    monkeypatch.setattr(os, "rmdir", cleanup)
    with pytest.raises(LibraryArchiveError) as failure:
        restore_library(archive, active, confirm=True)

    message = str(failure.value)
    stage, = tmp_path.glob(".active.restore-*")
    assert "cleanup refused" in message and str(stage) in message
    if case == "published":
        assert "published" in message and str(active) in message
        assert (active / "originals" / "data").read_bytes() == b"new"
        assert str(archives.LAST_PRESERVED_PATH) in message
    else:
        assert "publication refused" in message
        assert archives.LAST_PRESERVED_PATH is None
    if case == "empty":
        assert "remains empty" in message and not active.exists()
    elif case == "rollback":
        assert "rolled back" in message and (active / "original").read_bytes() == b"previous"
    else:
        preserved, = tmp_path.glob(".active.pre-restore-*")
        assert str(preserved) in message and (preserved / "original").read_bytes() == b"previous"
        if case == "both":
            assert "rollback refused" in message and not active.exists()


@pytest.mark.parametrize("existing", [False, True])
def test_foreign_target_is_not_reported_empty_or_rolled_back(archive, tmp_path, monkeypatch, existing):
    active = _active(tmp_path) if existing else tmp_path / "active"
    replace = os.replace

    def move(src, dst):
        if dst == active and src.name == "library":
            active.mkdir()
            (active / "foreign").write_bytes(b"keep")
            raise PermissionError("destination appeared")
        return replace(src, dst)

    monkeypatch.setattr(os, "replace", move)
    with pytest.raises(LibraryArchiveError, match="destination appeared") as failure:
        restore_library(archive, active, confirm=True)
    message = str(failure.value)
    assert "rolled back" not in message and "remains empty" not in message
    assert (active / "foreign").read_bytes() == b"keep"
    if existing:
        preserved, = tmp_path.glob(".active.pre-restore-*")
        assert str(preserved) in message and (preserved / "original").read_bytes() == b"previous"


@pytest.mark.parametrize("when", ["verification", "before_move"])
def test_replaced_stage_is_neither_published_nor_removed(archive, tmp_path, monkeypatch, when):
    active = _active(tmp_path)
    extract, collect, replace = archives._extract_and_validate, archives.gc.collect, os.replace
    moves = []
    staged = []

    def swap(stage):
        stage.rename(tmp_path / "owned-stage")
        stage.mkdir()
        (stage / "foreign").write_bytes(b"keep")

    def verify(path, stage):
        manifest = extract(path, stage)
        staged.append(stage)
        if when == "verification":
            swap(stage)
            raise LibraryArchiveError("verification interrupted")
        return manifest

    def before_move():
        collect()
        if when == "before_move" and staged:
            swap(staged[0])

    def move(src, dst):
        moves.append(src)
        return replace(src, dst)

    monkeypatch.setattr(archives, "_extract_and_validate", verify)
    monkeypatch.setattr(archives.gc, "collect", before_move)
    monkeypatch.setattr(os, "replace", move)
    with pytest.raises(LibraryArchiveError, match="changed") as failure:
        restore_library(archive, active, confirm=True)
    if when == "verification":
        assert "verification interrupted" in str(failure.value)
    assert not moves and (active / "original").read_bytes() == b"previous"
    assert str(staged[0].parent) in str(failure.value)
    assert (staged[0] / "foreign").read_bytes() == b"keep"


windows = pytest.mark.skipif(os.name != "nt", reason="Windows file sharing and rename semantics")


@windows
@pytest.mark.parametrize("blocking", ["first", "persistent"])
def test_windows_real_reader_only_retries_publication(archive, tmp_path, monkeypatch, blocking):
    active = _active(tmp_path)
    events = []
    verify = archives._extract_and_validate
    hold = archives._hold_restored_work

    def stage(*args):
        events.append("verify")
        return verify(*args)

    def secure(*args):
        events.append("hold")
        return hold(*args)

    def observe(move):
        def perform(src, dst):
            if dst == active and src.name == "library":
                with pytest.raises(LibraryArchiveError, match="busy"), archives.LibraryOperationLock(active):
                    pytest.fail("publication released the operation lock")
                if blocking == "persistent" or "deny" not in events:
                    with (src / "originals" / "data").open("rb"):
                        try:
                            return move(src, dst)
                        except PermissionError as exc:
                            assert exc.winerror in {5, 32}
                            events.append("deny")
                            raise
                events.append("publish")
            else:
                events.append("preserve" if src == active else "rollback")
            return move(src, dst)
        return perform

    monkeypatch.setattr(archives, "_extract_and_validate", stage)
    monkeypatch.setattr(archives, "_hold_restored_work", secure)
    monkeypatch.setattr(os, "replace", observe(os.replace))
    monkeypatch.setattr(os, "rename", observe(os.rename))
    if blocking == "first":
        assert restore_library(archive, active, confirm=True) == active
        assert events == ["verify", "hold", "preserve", "deny", "publish"]
        assert (active / "originals" / "data").read_bytes() == b"new"
        assert (archives.LAST_PRESERVED_PATH / "original").read_bytes() == b"previous"
    else:
        with pytest.raises(LibraryArchiveError, match="rolled back"):
            restore_library(archive, active, confirm=True)
        assert events == ["verify", "hold", "preserve", "deny", "deny", "deny", "rollback"]
        assert (active / "original").read_bytes() == b"previous"
    assert not list(tmp_path.glob(".active.restore-*"))


@windows
@pytest.mark.parametrize("change", ["none", "original", "draft", "extra", "hardlink", "oversize"])
def test_windows_retry_requires_the_verified_payload_after_migration(tmp_path, monkeypatch, change):
    from backend.services.import_drafts import ImportDraftRepository
    from test_import_atomicity import image_bytes, payload, stage

    source = tmp_path / "source"
    original = "originals/nested/item.png"
    with monkeypatch.context() as legacy:
        legacy.setattr(db, "MIGRATIONS", db.MIGRATIONS[:21])
        drafts = ImportDraftRepository(source)
        relative = stage(source, "pending/input.png", image_bytes())
        drafts.create_draft(payload([relative]))
        (source / original).parent.mkdir(parents=True)
        (source / original).write_bytes(image_bytes())
        archive = backup_library(source, tmp_path / "library.tar.gz")
    active = _active(tmp_path)
    replace = os.replace
    attempts = []

    def move(src, dst):
        if dst != active or src.name != "library":
            return replace(src, dst)
        path = src / (relative if change == "draft" else original)
        before = path.stat()
        with path.open("r+b") as writer:
            with pytest.raises(PermissionError) as denied:
                replace(src, dst)
            assert denied.value.winerror in {5, 32}
            attempts.append("denied")
            if change == "extra":
                path.with_name("unverified").write_bytes(b"unexpected")
            elif change == "hardlink":
                os.link(path, source / "link")
            elif change == "oversize":
                writer.truncate(before.st_size + 1)
            elif change in {"original", "draft"}:
                writer.write(b"BAD!")
        # An in-place edit can preserve both size and timestamp.
        os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns))
        raise denied.value

    monkeypatch.setattr(os, "replace", move)
    if change == "none":
        assert restore_library(archive, active, confirm=True) == active
        assert (active / relative).read_bytes() == (active / original).read_bytes() == image_bytes()
        with db.connect(active) as conn:
            assert archives._migration_ledger(conn) == db.MIGRATIONS
        assert (archives.LAST_PRESERVED_PATH / "original").read_bytes() == b"previous"
    else:
        monkeypatch.setattr(os, "rename", lambda *_: pytest.fail("attempted to publish changed files"))
        with pytest.raises(LibraryArchiveError, match="rolled back"):
            restore_library(archive, active, confirm=True)
        assert (active / "original").read_bytes() == b"previous"
    assert attempts == ["denied"]
    assert not list(tmp_path.glob(".active.restore-*"))


@windows
@pytest.mark.parametrize("change", ["source", "parent", "target", "sidecar", "database"])
def test_windows_changed_paths_prevent_another_rename(archive, tmp_path, monkeypatch, change):
    active = tmp_path / "active"
    replace, rename = os.replace, os.rename
    attempts = []
    foreign = []

    def move(src, dst):
        if dst != active:
            return replace(src, dst)
        attempts.append(src)
        if change == "target":
            active.mkdir()
            foreign.append(active / "foreign")
        elif change == "sidecar":
            foreign.append(src / "db.sqlite-wal")
        elif change == "database":
            foreign.append(src / "db.sqlite")
        else:
            path = src if change == "source" else src.parent
            rename(path, tmp_path / "verified")
            src.mkdir(parents=True)
            foreign.append(src / "foreign")
        before = src.stat()
        foreign[0].write_bytes(b"keep")
        if change == "sidecar":
            os.utime(src, ns=(before.st_atime_ns, before.st_mtime_ns))
        raise OSError(13, "directory changed", None, 32)

    monkeypatch.setattr(os, "replace", move)
    monkeypatch.setattr(os, "rename", move)
    with pytest.raises(LibraryArchiveError, match="directory changed"):
        restore_library(archive, active, confirm=True)
    assert len(attempts) == 1
    if change in {"source", "parent", "target"}:
        assert foreign[0].read_bytes() == b"keep"
    assert not (active / "db.sqlite").exists()


@windows
def test_windows_retry_does_not_replace_target_appearing_after_check(archive, tmp_path, monkeypatch):
    active = _active(tmp_path)
    replace, rename = os.replace, os.rename
    attempts = []

    def denied(src, dst):
        if dst == active:
            attempts.append("denied")
            raise OSError(13, "temporary sharing violation", None, 32)
        return replace(src, dst)

    def raced(src, dst):
        attempts.append("race")
        active.mkdir()
        (active / "foreign").write_bytes(b"keep")
        return rename(src, dst)

    monkeypatch.setattr(os, "replace", denied)
    monkeypatch.setattr(os, "rename", raced)
    with pytest.raises(LibraryArchiveError, match="occupied") as failure:
        restore_library(archive, active, confirm=True)
    assert attempts == ["denied", "race"]
    assert (active / "foreign").read_bytes() == b"keep"
    preserved, = tmp_path.glob(".active.pre-restore-*")
    assert str(preserved) in str(failure.value) and (preserved / "original").read_bytes() == b"previous"


@windows
def test_windows_preserve_failure_leaves_active_untouched(archive, tmp_path, monkeypatch):
    active = _active(tmp_path)
    replace = os.replace
    attempts = []

    def busy(src, dst):
        attempts.append(src)
        with (active / "original").open("rb"):
            return replace(src, dst)

    monkeypatch.setattr(os, "replace", busy)
    with pytest.raises(LibraryArchiveError, match="not moved"):
        restore_library(archive, active, confirm=True)
    assert attempts == [active]
    assert not list(tmp_path.glob(".active.pre-restore-*"))
    assert (active / "original").read_bytes() == b"previous"


@windows
def test_windows_retry_requires_a_local_volume(archive, tmp_path, monkeypatch):
    import ctypes

    active = tmp_path / "active"
    monkeypatch.setattr(ctypes.windll.kernel32, "GetDriveTypeW", lambda root: 4)  # DRIVE_REMOTE

    def denied(src, dst):
        raise OSError(13, "remote refusal", None, 5)

    monkeypatch.setattr(os, "replace", denied)
    with pytest.raises(LibraryArchiveError, match="remote refusal"):
        restore_library(archive, active, confirm=True)
    assert not active.exists()
