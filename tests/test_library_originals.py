import hashlib
from io import BytesIO
import os
from pathlib import Path
import sqlite3
import subprocess
import sys

from PIL import Image
import pytest

from backend import db
from backend.services import library_originals as originals
from backend.services.library_archives import LibraryArchiveError, LibraryOperationLock


def image(fmt="PNG", color="red"):
    stream = BytesIO()
    Image.new("RGB", (17, 12), color).save(stream, fmt)
    return stream.getvalue()


def digest(data):
    return hashlib.sha256(data).hexdigest()


@pytest.fixture
def library(tmp_path):
    path = tmp_path / "Library #1"
    db.init_db(path)
    with db.connect(path) as conn:
        conn.executemany("""INSERT INTO items(id,title,slug,archived,deleted_at,created_at,updated_at)
                            VALUES(?1,'private title',?1,?2,?3,'2026','2026')""",
                         [("active", 0, None), ("archive", 1, None), ("trash", 0, "2026"), ("both", 1, "2026")])
        conn.execute("""INSERT INTO prompts(id,item_id,language,text,created_at,updated_at)
                        VALUES('p','active','en','private prompt','2026','2026')""")
    return path


def register(library, relative, data=None, *, item="active", role="result_image", sha=None):
    if data is not None:
        path = library / relative
        path.parent.mkdir(exist_ok=True, parents=True)
        path.write_bytes(data)
    with db.connect(library) as conn:
        return conn.execute("""INSERT INTO images(id,item_id,role,original_path,file_sha256,remote_url,created_at)
            VALUES(hex(randomblob(16)),?,?,?,?, 'https://private.invalid/original','2026')""",
            (item, role, relative, sha)).lastrowid


def cli(tmp_path, *args):
    script = Path(__file__).resolve().parents[1] / "scripts" / "library-archive.py"
    env = {key: value for key, value in os.environ.items() if key.upper() in
           {"SYSTEMROOT", "WINDIR", "PATH", "PATHEXT", "SYSTEMDRIVE", "COMSPEC"}}
    env.update(HOME=str(tmp_path), USERPROFILE=str(tmp_path), TEMP=str(tmp_path), TMP=str(tmp_path),
               IMAGE_PROMPT_LIBRARY_PATH=str(tmp_path / "unused"), IMAGE_PROMPT_LIBRARY_VERSION="test")
    return subprocess.run([sys.executable, "-I", "-B", str(script), "export-originals", *map(str, args)],
                          cwd=tmp_path, env=env, capture_output=True, text=True, timeout=30)


def test_cli_exports_only_registered_visible_originals_and_deduplicates_by_bytes(library, tmp_path):
    png, jpeg, gif = image(), image("JPEG", "green"), image("GIF", "blue")
    path = "originals/2026/private name.jpg"
    register(library, path, png, sha=digest(png).upper())
    register(library, path, sha=digest(png))
    register(library, "originals/other.png", png, sha=digest(png))
    register(library, "originals/reference.png", jpeg, role="reference_image")
    register(library, "originals/old.jpg", gif, item="archive", sha=digest(gif))
    for item in ("trash", "both"):
        register(library, "originals/missing.png", item=item)
    (library / "originals" / "unregistered.png").write_bytes(image("WEBP"))
    (library / "config.json").write_text("private settings")
    before = {p: digest(p.read_bytes()) for p in library.rglob("*") if p.is_file()}
    expected = {digest(png) + ".png": png, digest(jpeg) + ".jpg": jpeg}
    for include in (False, True):
        output = tmp_path / ("all" if include else "visible")
        args = ["--include-archived"] if include else []
        result = cli(tmp_path, "--library", library, "--output", output, *args)
        assert result.returncode == 0, result.stderr
        if include:
            expected[digest(gif) + ".gif"] = gif
        assert f"unique files={len(expected)}, image records={len(expected) + 2}" in result.stdout
        assert "duplicates=2, without stored SHA-256=1" in result.stdout
        assert "private" not in result.stdout + result.stderr
        assert {p.name: p.read_bytes() for p in output.iterdir()} == expected
    assert before == {p: digest(p.read_bytes()) for p in library.rglob("*") if p.is_file()}


def test_cli_requires_explicit_paths_and_honors_the_shared_lock(library, tmp_path):
    output = tmp_path / "new"
    assert cli(tmp_path, "--output", output).returncode == 2
    assert cli(tmp_path, "--library", library).returncode == 2
    with LibraryOperationLock(library):
        failed = cli(tmp_path, "--library", library, "--output", output)
        assert failed.returncode == 2 and "lock" in failed.stderr
    assert not output.exists() and not (tmp_path / "unused").exists()


def test_single_read_only_snapshot_includes_committed_wal_data(library, tmp_path, monkeypatch):
    data = image("WEBP")
    real_connect = sqlite3.connect
    statements, opened = [], []

    def checked(database, **kwargs):
        assert "mode=ro" in database and kwargs["uri"]
        opened.append(database)
        conn = real_connect(database, **kwargs)
        conn.set_trace_callback(statements.append)
        return conn

    with db.connect(library) as writer:
        writer.execute("PRAGMA wal_autocheckpoint=0")
        (library / "originals/private.jpg").write_bytes(data)
        writer.execute("""INSERT INTO images(id,item_id,original_path,file_sha256,created_at)
                          VALUES('only-in-wal','active','originals/private.jpg',?,'2026')""", (digest(data),))
        writer.commit()
        assert (library / "db.sqlite-wal").stat().st_size > 0
        monkeypatch.setattr(sqlite3, "connect", checked)
        output = tmp_path / "export"
        assert originals.export_originals(library, output).files == 1
    assert (output / (digest(data) + ".webp")).read_bytes() == data
    assert len(opened) == 1
    assert statements[:2] == ["PRAGMA query_only=ON", "BEGIN"]
    assert not any("prompt" in sql.lower() or "remote_url" in sql.lower() for sql in statements)


@pytest.mark.parametrize("relative", [
    "thumbs/private.png", "previews/private.png", "generation-results/private.png",
    "originals/../private.png", "originals//private.png", r"originals\private.png",
    "originals/private.png:alt", "/private.png", "https://private.invalid/img", "originals/missing-private.png",
])
def test_invalid_registered_path_fails_closed_without_printing_personal_names(library, tmp_path, relative):
    rowid = register(library, relative)
    output = tmp_path / "new"
    with pytest.raises(LibraryArchiveError, match=f"Image rowid {rowid}") as exc:
        originals.export_originals(library, output)
    assert "private" not in str(exc.value)
    assert [p.name for p in output.iterdir()] == [".export-incomplete"]


def test_a_duplicate_with_a_conflicting_digest_cannot_pass_by_reusing_earlier_validation(library, tmp_path):
    data = image()
    name = "originals/private.png"
    register(library, name, data, sha=digest(data))
    rowid = register(library, name, sha="0" * 64)
    output = tmp_path / "failed"
    failed = cli(tmp_path, "--library", library, "--output", output)
    assert failed.returncode == 2 and f"Image rowid {rowid}" in failed.stderr
    assert "SHA-256" in failed.stderr and "private" not in failed.stderr and not failed.stdout
    assert (output / ".export-incomplete").exists()
    assert (library / name).read_bytes() == data


def test_invalid_pixels_do_not_pass_even_with_a_matching_hash(library, tmp_path):
    data = b"not a valid image"
    rowid = register(library, "originals/private.png", data, sha=digest(data))
    with pytest.raises(LibraryArchiveError, match=f"Image rowid {rowid}"):
        originals.export_originals(library, tmp_path / "out")


def test_refuses_existing_destinations_and_never_creates_a_source_database(library, tmp_path):
    existing = tmp_path / "existing"
    existing.mkdir()
    keep = existing / "keep"
    keep.write_bytes(b"unchanged")
    for dest in (existing, keep, library / "outside", library / "originals" / "new", tmp_path / "absent" / "child"):
        with pytest.raises(LibraryArchiveError):
            originals.export_originals(library, dest)
    assert keep.read_bytes() == b"unchanged"
    missing = tmp_path / "empty"
    (missing / "originals").mkdir(parents=True)
    with pytest.raises(LibraryArchiveError, match="database"):
        originals.export_originals(missing, tmp_path / "out")
    assert not (missing / "db.sqlite").exists() and not (tmp_path / "out").exists()


@pytest.mark.parametrize("hardlink", ["db.sqlite", "originals/private.png"])
def test_rejects_hardlinked_inputs(library, tmp_path, hardlink):
    register(library, "originals/private.png", image())
    other = tmp_path / "outside"
    other.hardlink_to(library / hardlink)
    before = other.read_bytes()
    with pytest.raises(LibraryArchiveError):
        originals.export_originals(library, tmp_path / "new")
    assert other.read_bytes() == before


@pytest.mark.parametrize("redirect", ["source", "database", "destination"])
def test_rejects_redirected_directories_and_database_sidecars(library, tmp_path, monkeypatch, redirect):
    register(library, "originals/nested/private.png", image())
    parent = tmp_path / "parent"
    parent.mkdir()
    sidecar = library / "db.sqlite-wal"
    if redirect == "database":
        sidecar.touch()
        (library / "db.sqlite-shm").touch()
    blocked = {"source": library / "originals/nested", "database": sidecar, "destination": parent}[redirect]
    check = originals.archive._is_reparse_or_link
    monkeypatch.setattr(originals.archive, "_is_reparse_or_link", lambda path: path == blocked or check(path))
    with pytest.raises(LibraryArchiveError):
        originals.export_originals(library, parent / "output")
    assert not list(parent.rglob("*.png"))


def test_conflicting_output_is_never_overwritten_or_removed(library, tmp_path, monkeypatch):
    data = image()
    register(library, "originals/private.png", data)
    output = tmp_path / "output"
    conflict = output / (digest(data) + ".png")
    inspect = originals.inspect_import_image

    def race(content):
        conflict.write_bytes(b"unrelated")
        return inspect(content)

    monkeypatch.setattr(originals, "inspect_import_image", race)
    with pytest.raises(LibraryArchiveError):
        originals.export_originals(library, output)
    assert conflict.read_bytes() == b"unrelated"
    assert (output / ".export-incomplete").exists()


@pytest.mark.parametrize("mutation", ["bytes", "marker", "extra"])
def test_verification_failure_cannot_publish_or_clean_up_other_files(library, tmp_path, monkeypatch, mutation):
    data = image()
    register(library, "originals/private.png", data)
    output = tmp_path / "output"
    marker = output / ".export-incomplete"
    check = originals.archive._file_hash

    def changed(path, **kwargs):
        if mutation == "bytes":
            path.write_bytes(bytes(len(data)))
        elif mutation == "marker":
            marker.write_bytes(b"replaced")
        else:
            (output / "unrelated").write_bytes(b"kept")
        return check(path, **kwargs)

    monkeypatch.setattr(originals.archive, "_file_hash", changed)
    with pytest.raises(LibraryArchiveError):
        originals.export_originals(library, output)
    assert marker.is_file()
    assert (library / "originals/private.png").read_bytes() == data
    if mutation == "marker":
        assert marker.read_bytes() == b"replaced"
    elif mutation == "extra":
        assert (output / "unrelated").read_bytes() == b"kept"


@pytest.mark.parametrize("mutation", ["rewrite", "replace"])
def test_copy_changed_after_its_hash_keeps_the_incomplete_marker(library, tmp_path, monkeypatch, mutation):
    data = image()
    register(library, "originals/first.png", data)
    register(library, "originals/second.png", image(color="blue"))
    output = tmp_path / "new"
    first = output / (digest(data) + ".png")
    check = originals.archive._file_hash

    def during_next_hash(path, **kwargs):
        if path != first:
            info = first.stat()
            if mutation == "rewrite":
                first.write_bytes(bytes(len(data)))
                os.utime(first, ns=(info.st_atime_ns, info.st_mtime_ns + 2_000_000_000))
            else:
                replacement = tmp_path / "other.png"
                replacement.write_bytes(bytes(len(data)))
                os.utime(replacement, ns=(info.st_atime_ns, info.st_mtime_ns))
                replacement.replace(first)
        return check(path, **kwargs)

    monkeypatch.setattr(originals.archive, "_file_hash", during_next_hash)
    with pytest.raises(LibraryArchiveError):
        originals.export_originals(library, output)
    assert (output / ".export-incomplete").is_file()
    assert (library / "originals/first.png").read_bytes() == data
    assert first.read_bytes() == bytes(len(data))
