"""Offline, byte-preserving export of registered Library images only."""
from __future__ import annotations

import hashlib
import os
import sqlite3
import stat
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path

from backend.config import resolve_library_storage_path
from . import library_archives as archive
from .generation_result_recovery import MAX_RESULT_BYTES
from .import_drafts import _file_identity, inspect_import_image
from .library_archives import LibraryArchiveError, LibraryOperationLock


@dataclass(frozen=True)
class OriginalsExport:
    records: int
    files: int
    without_hash: int


def _location(value: Path | str, *, output: bool) -> Path:
    try:
        if not value or str(value).startswith(("//", "\\\\")):
            raise ValueError
        path = Path(value).expanduser()
        if ".." in path.parts or (path.drive and not path.root):
            raise ValueError
        path = path.absolute()
        for component in path.parts[1:]:
            archive._safe_component(component)
        directory = path.parent if output else path
        for parent in reversed((directory, *directory.parents)):
            archive._assert_directory(parent, label="Export path")
        if not output:
            archive._assert_directory(path / "originals", label="Originals")
        return directory.resolve(strict=True) / path.name if output else directory.resolve(strict=True)
    except (ValueError, OSError, RuntimeError):
        reason = "Output requires a safe name and an existing parent" if output else "Library or originals folder is missing or unsafe"
        raise LibraryArchiveError(f"{reason}. Use local directories without links.") from None


def _snapshot(library: Path, include_archived: bool) -> list[tuple]:
    database = library / "db.sqlite"
    try:
        # Never ignore an uncheckpointed WAL. With a closed, checkpointed
        # library, immutable mode avoids creating empty -wal and -shm files.
        for suffix in ("", "-wal", "-shm", "-journal"):
            path = library / ("db.sqlite" + suffix)
            if suffix and not os.path.lexists(path):
                continue
            if not stat.S_ISREG(path.lstat().st_mode):
                raise ValueError
            handle, _ = archive._open_regular_source(path)
            handle.close()
        wal = library / "db.sqlite-wal"
        uri = database.as_uri() + "?mode=ro"
        if not wal.exists() and not (library / "db.sqlite-journal").exists():
            uri += "&immutable=1"
        elif wal.exists() and not (library / "db.sqlite-shm").exists():
            raise LibraryArchiveError("Incomplete WAL")
        with closing(sqlite3.connect(uri, uri=True)) as conn:
            conn.execute("PRAGMA query_only=ON")
            conn.execute("BEGIN")
            return conn.execute("""
                SELECT img.rowid, img.original_path, img.file_sha256
                FROM images img JOIN items i ON i.id=img.item_id
                WHERE i.deleted_at IS NULL AND (i.archived=0 OR ?)
                ORDER BY img.rowid
            """, (int(include_archived),)).fetchall()
    except (sqlite3.Error, ValueError, OSError, RuntimeError):
        raise LibraryArchiveError("Cannot read a safe Library database snapshot. Check db.sqlite and its WAL files.") from None


def _original(library: Path, relative: str, rowid: int) -> bytes:
    try:
        if not archive._canonical_relative(relative).startswith("originals/"):
            raise ValueError
        path = library / relative
        for parent in reversed(path.relative_to(library).parents):
            archive._assert_directory(library / parent, label="Originals")
        if resolve_library_storage_path(library, relative) != path or not stat.S_ISREG(path.lstat().st_mode):
            raise ValueError
        handle, opened = archive._open_regular_source(path)
        with handle:
            if opened.st_size > MAX_RESULT_BYTES:
                raise OverflowError
            data = handle.read(opened.st_size + 1)
            if len(data) != opened.st_size or _file_identity(opened) != _file_identity(os.fstat(handle.fileno())):
                raise ValueError
        after = path.lstat()
        if after.st_nlink != 1 or _file_identity(opened, cross_handle=True) != _file_identity(after, cross_handle=True):
            raise ValueError
        return data
    except OverflowError:
        raise LibraryArchiveError(f"Image rowid {rowid} exceeds the {MAX_RESULT_BYTES // 2**20} MiB safety limit.") from None
    except (OSError, ValueError, RuntimeError):
        raise LibraryArchiveError(f"Image rowid {rowid} has a missing, changed or unsafe original.") from None


def _check_directory(output: Path, identity: os.stat_result) -> None:
    if (archive._is_reparse_or_link(output) or output.resolve(strict=True) != output
            or not archive._same_file_identity(identity, output.lstat())):
        raise LibraryArchiveError("Output directory changed during export.")


def _export(library: Path, output: Path, rows: list[tuple]) -> OriginalsExport:
    # mkdir and xb are exclusive even if another process races our preflight.
    # A failed export keeps its marker and files. Never recursively remove a
    # directory that may now contain files placed there by somebody else.
    output.mkdir(mode=0o700)
    directory = output.lstat()
    _check_directory(output, directory)
    marker = output / ".export-incomplete"
    with marker.open("xb") as stream:
        marker_id = os.fstat(stream.fileno())
    paths, files = {}, {}
    without_hash = 0
    for rowid, relative, expected in rows:
        if type(rowid) is not int:
            raise LibraryArchiveError("Invalid image record in Library database.")
        if not isinstance(relative, str):
            raise LibraryArchiveError(f"Image rowid {rowid} has an invalid original path.")
        data = None
        if relative not in paths:
            data = _original(library, relative, rowid)
            paths[relative] = hashlib.sha256(data).hexdigest()
        digest = paths[relative]
        if expected in (None, ""):
            without_hash += 1
        elif not isinstance(expected, str) or expected.lower() != digest:
            raise LibraryArchiveError(f"Image rowid {rowid} does not match its stored SHA-256.")
        if data is None or digest in files:
            continue
        try:
            extension, _, _ = inspect_import_image(data)
        except (ValueError, MemoryError):
            raise LibraryArchiveError(f"Image rowid {rowid} is damaged, unsupported or too large to decode.") from None
        name = digest + extension
        _check_directory(output, directory)
        try:
            path = output / name
            with path.open("xb") as stream:
                _check_directory(output, directory)
                opened = os.fstat(stream.fileno())
                if opened.st_nlink != 1 or not archive._same_file_identity(opened, path.lstat()):
                    raise OSError("Output file changed")
                stream.write(data)
                stream.flush()
                os.fsync(stream.fileno())
        except OSError:
            raise LibraryArchiveError(f"Cannot write image rowid {rowid}. Check the output folder and free space.") from None
        files[digest] = (name, len(data), rowid)

    _check_directory(output, directory)
    verified = {}
    for digest, (name, size, rowid) in files.items():
        path = output / name
        try:
            before = path.lstat()
            if not stat.S_ISREG(before.st_mode) or archive._file_hash(path, limit=MAX_RESULT_BYTES) != (size, digest):
                raise ValueError
            verified[name] = (_file_identity(before), rowid)
        except (OSError, ValueError):
            raise LibraryArchiveError(f"Output verification failed for image rowid {rowid}.") from None
    _check_directory(output, directory)
    if {p.name for p in output.iterdir()} != {marker.name, *verified}:
        raise LibraryArchiveError("Output contents changed during export.")
    # Hashing a large folder takes time. Recheck early files before removing
    # the marker, even if their names and byte counts have stayed the same.
    for name, (identity, rowid) in verified.items():
        path = output / name
        current = path.lstat()
        if current.st_nlink != 1 or _file_identity(current) != identity or archive._is_reparse_or_link(path):
            raise LibraryArchiveError(f"Exported image rowid {rowid} changed during verification.")
    _check_directory(output, directory)
    current_marker = marker.lstat()
    if (current_marker.st_nlink != 1 or archive._is_reparse_or_link(marker)
            or _file_identity(current_marker, cross_handle=True) != _file_identity(marker_id, cross_handle=True)):
        raise LibraryArchiveError("Export marker changed during export.")
    marker.unlink()
    archive._sync_directory(output)
    return OriginalsExport(len(rows), len(files), without_hash)


def export_originals(library_path: Path | str, output_path: Path | str, *, include_archived: bool = False) -> OriginalsExport:
    library = _location(library_path, output=False)
    output = _location(output_path, output=True)
    lock = LibraryOperationLock(library)
    try:
        archive._assert_outside_library(output, library, label="Output")
        if os.path.lexists(output) or output == lock.path:
            raise ValueError
    except (OSError, ValueError):
        raise LibraryArchiveError("Choose a new output folder outside the Library.") from None
    try:
        lock.acquire()
    except (OSError, ValueError):
        raise LibraryArchiveError("Cannot acquire the Library lock. Close the app and other archive tools first.") from None
    try:
        rows = _snapshot(library, include_archived)
        try:
            return _export(library, output, rows)
        except OSError:
            raise LibraryArchiveError("Export incomplete. Check the output folder, permissions and free space.") from None
    finally:
        lock.release()
