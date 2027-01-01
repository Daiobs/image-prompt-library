"""Portable, local-only library backup, verification, and restore.

The archive format is deliberately small: a JSON manifest at the archive root
and regular files below ``library/``.  Credentials, configuration, logs, and
other app state are never traversed or copied.
"""

from __future__ import annotations

import gc
import gzip
import hashlib
import json
import logging
import os
import re
import shutil
import sqlite3
import stat
import tarfile
import tempfile
import time
import unicodedata
import uuid
import zlib
from contextlib import ExitStack, closing, contextmanager
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
from typing import Any, BinaryIO, Iterator
from types import SimpleNamespace

from backend import config, db
from backend.services.generation_jobs import sanitize_generation_error, sanitize_generation_parameters
from backend.services.import_drafts import (
    IMPORT_STAGING_ROOT, MAX_IMPORT_IMAGE_BYTES, ImportDraftConflict, inspect_import_image, resolve_import_staging_path,
)

ARCHIVE_FORMAT = "image-prompt-library"
ARCHIVE_VERSION = 2
MANIFEST_NAME = "manifest.json"
LIBRARY_PREFIX = "library"
MANIFEST_KEYS = {
    "format",
    "format_version",
    "app_version",
    "created_at",
    "required_storage_roots",
    "migrations",
    "total_size",
    "files",
}
REQUIRED_STORAGE_ROOTS = (
    "originals",
    "thumbs",
    "previews",
    "generation-results",
    "generation-references",
)

_INTERNAL_ACCEPT_CLAIM_TOKEN_RE = re.compile(r"accept_[0-9a-f]{16}")

# Limits are intentionally conservative enough to avoid archive bombs while
# allowing normal personal libraries.  Tests and packaged callers may inspect
# these constants rather than relying on implementation details.
MAX_MANIFEST_BYTES = 32 * 1024 * 1024
MAX_MEMBER_COUNT = 100_000
MAX_FILE_SIZE = 64 * 1024 * 1024 * 1024
MAX_TOTAL_UNCOMPRESSED_SIZE = 1024 * 1024 * 1024 * 1024
_REPARSE_POINT = 0x0400
_WINDOWS_RESERVED_BASENAMES = {
    "CON",
    "PRN",
    "AUX",
    "NUL",
    *(f"COM{index}" for index in range(1, 10)),
    *(f"LPT{index}" for index in range(1, 10)),
}
LAST_PRESERVED_PATH: Path | None = None


class LibraryArchiveError(ValueError):
    """An actionable archive operation failure."""


class _TrackedGzipReader(gzip.GzipFile):
    """Remember the last tar-sized block read without replaying the gzip stream."""

    last_tar_block: bytes | None = None

    def read(self, size: int = -1) -> bytes:
        data = super().read(size)
        if size == tarfile.BLOCKSIZE:
            self.last_tar_block = data
        return data


def _error(message: str) -> LibraryArchiveError:
    return LibraryArchiveError(message)


def _validate_tar_end(first_end_block: bytes | None, trailing: bytes) -> None:
    zero_block = b"\0" * tarfile.BLOCKSIZE
    if first_end_block != zero_block or trailing[: tarfile.BLOCKSIZE] != zero_block:
        raise _error("Backup archive has an invalid or incomplete tar end marker")
    padding = trailing[tarfile.BLOCKSIZE :]
    if len(trailing) > tarfile.RECORDSIZE or any(padding):
        raise _error("Backup archive contains unexpected data after the tar end marker")


def _path_identities(path: Path | str) -> tuple[Path, Path]:
    absolute = Path(os.path.abspath(Path(path).expanduser()))
    try:
        return absolute, absolute.resolve(strict=False)
    except (OSError, RuntimeError) as exc:
        raise _error(f"Could not safely resolve path: {absolute}") from exc


def _within(candidate: Path, root: Path) -> bool:
    try:
        return os.path.commonpath((os.path.normcase(str(candidate)), os.path.normcase(str(root)))) == os.path.normcase(str(root))
    except ValueError:
        return False


def _is_reparse_or_link(path: Path) -> bool:
    try:
        if path.is_symlink():
            return True
        is_junction = getattr(path, "is_junction", None)
        if is_junction is not None and is_junction():
            return True
        attributes = getattr(path.lstat(), "st_file_attributes", 0)
        return bool(attributes & _REPARSE_POINT)
    except OSError as exc:
        raise _error(f"Could not inspect path safely: {path}") from exc


def _same_file_identity(left: os.stat_result, right: os.stat_result) -> bool:
    return (left.st_dev, left.st_ino) == (right.st_dev, right.st_ino)


def _open_regular_source(path: Path) -> tuple[BinaryIO, os.stat_result]:
    """Open one payload file without following a swapped link."""

    flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0)
    try:
        before = path.lstat()
        if stat.S_ISLNK(before.st_mode) or _is_reparse_or_link(path):
            raise _error(f"Library payload contains a symlink/reparse point: {path}")
        fd = os.open(path, flags)
    except LibraryArchiveError:
        raise
    except OSError as exc:
        raise _error(f"Could not safely open library file: {path}") from exc
    try:
        opened = os.fstat(fd)
        after = path.lstat()
        if (
            not stat.S_ISREG(opened.st_mode)
            or opened.st_nlink > 1
            or not _same_file_identity(before, opened)
            or not _same_file_identity(opened, after)
        ):
            raise _error(f"Library payload changed or is not a private regular file: {path}")
        return os.fdopen(fd, "rb"), opened
    except Exception:
        os.close(fd)
        raise


def _assert_directory(path: Path, *, label: str, required: bool = True) -> bool:
    if not path.exists():
        if os.path.lexists(path):
            raise _error(f"{label} is an unsafe or broken link: {path}")
        if required:
            raise _error(f"{label} does not exist: {path}")
        return False
    if _is_reparse_or_link(path) or not path.is_dir():
        raise _error(f"{label} must be a real directory (not a symlink/reparse point): {path}")
    return True


def _assert_active_library(library: Path, *, must_exist: bool = True) -> bool:
    exists = _assert_directory(library, label="Active library", required=must_exist)
    try:
        config.validate_app_owned_paths(library)
    except ValueError as exc:
        raise _error(str(exc)) from exc
    if not exists:
        return False
    for root_name in REQUIRED_STORAGE_ROOTS:
        root = library / root_name
        if root.exists():
            _assert_directory(root, label=f"Library storage root {root_name}")
    return True


def _assert_outside_library(path: Path, library: Path, *, label: str) -> None:
    absolute, resolved = _path_identities(path)
    library_absolute, library_resolved = _path_identities(library)
    # Check both lexical and resolved identities.  The parent may not exist yet.
    if _within(absolute, library_absolute) or _within(resolved, library_resolved):
        raise _error(f"{label} must resolve outside the active library: {absolute}")


def _safe_component(component: str) -> None:
    if not component or component in {".", ".."}:
        raise _error("Archive path contains an invalid component")
    if any(ord(char) < 32 or ord(char) == 127 for char in component):
        raise _error(f"Archive path contains a control character: {component!r}")
    if component.endswith((".", " ")) or ":" in component or "\\" in component:
        raise _error(f"Archive path contains an unsafe component: {component!r}")
    basename = component.split(".", 1)[0].upper()
    if basename in _WINDOWS_RESERVED_BASENAMES:
        raise _error(f"Archive path contains a Windows-reserved basename: {component!r}")


def _collision_key(value: str) -> str:
    return unicodedata.normalize("NFKC", value).casefold()


def _canonical_relative(value: str | Path, *, require_file_root: bool = True) -> str:
    raw = str(value)
    if "\\" in raw:
        raise _error(f"Archive path must use canonical POSIX separators: {raw!r}")
    p = PurePosixPath(raw)
    if p.is_absolute() or not p.parts:
        raise _error(f"Archive path must be relative: {raw!r}")
    if any(part in {".", ".."} for part in p.parts):
        raise _error(f"Archive path contains traversal: {raw!r}")
    for part in p.parts:
        _safe_component(part)
    if require_file_root and (p.parts[0] not in {"db.sqlite", *REQUIRED_STORAGE_ROOTS}):
        raise _error(f"Archive path is outside the library payload allowlist: {raw!r}")
    canonical = p.as_posix()
    if canonical != raw:
        raise _error(f"Archive path is not canonical: {raw!r}")
    return canonical


def _canonical_member(name: str) -> str:
    if "\\" in name or name.startswith("/") or name.startswith("//"):
        raise _error(f"Archive member has an unsafe path: {name!r}")
    # A Windows drive/UNC path and ADS both contain a colon; reject all colons.
    return PurePosixPath(_canonical_relative(name, require_file_root=False)).as_posix()


def _import_image_path(value: Any) -> str:
    # This exception is local to draft ownership. Formal images/results cannot
    # point into staging and the directory is never recursively archived.
    if not isinstance(value, str) or not value.startswith(IMPORT_STAGING_ROOT + "/"):
        raise _error("Invalid staged import image path")
    path = _canonical_relative(value, require_file_root=False)
    # Older repository drafts preserved the original JPEG suffix.
    if PurePosixPath(path).suffix.lower() not in {".png", ".jpg", ".jpeg", ".jfif", ".webp", ".gif"}:
        raise _error("Unsupported staged import image extension")
    return path


def _pending_import_images(conn: sqlite3.Connection) -> dict[str, str | None]:
    if not conn.execute("PRAGMA table_info(import_drafts)").fetchone():
        return {}
    images: dict[str, str | None] = {}
    folded: set[str] = set()
    rows = conn.execute("""SELECT media FROM import_drafts WHERE status='staged'
                           AND duplicate_of_item_id IS NULL AND accepted_item_id IS NULL""")
    for row in rows:
        try:
            entries = json.loads(row[0])
        except (TypeError, ValueError) as exc:
            raise _error("Invalid staged import media record") from exc
        if not isinstance(entries, list) or any(not isinstance(entry, dict) for entry in entries):
            raise _error("Invalid staged import media record")
        for entry in entries:
            if not entry.get("staged_path"):
                continue  # Remote URLs and original_path are descriptive only.
            # Version 1 retained descriptive database values only, even for
            # unimportable drafts. Enforce path policy before any filesystem
            # access and for every version 2 manifest entry.
            if not isinstance(entry["staged_path"], str):
                raise _error("Invalid staged import image path")
            rel = entry["staged_path"].replace("\\", "/")
            digest = entry.get("file_sha256")
            if digest == "":
                digest = None
            if digest is not None:
                if not isinstance(digest, str) or not re.fullmatch("[a-fA-F0-9]{64}", digest):
                    raise _error("Invalid staged import image SHA-256")
                digest = digest.lower()
            if rel not in images:
                key = _collision_key(rel)
                if key in folded:
                    raise _error("Case-colliding staged import image paths")
                folded.add(key)
            if images.get(rel) and digest and images[rel] != digest:
                raise _error("Conflicting staged import image SHA-256 values")
            images[rel] = digest or images.get(rel)
    return images


def _staged_source(library: Path, relative: str) -> Path | None:
    _import_image_path(relative)
    try:
        source = resolve_import_staging_path(library, relative, require_file=False)
        if source.lstat().st_size > MAX_IMPORT_IMAGE_BYTES:
            raise _error("Staged import image exceeds the file size limit")
        return source
    except FileNotFoundError:
        return None
    except (ImportDraftConflict, OSError) as exc:
        raise _error("Unsafe or unreadable staged import image") from exc


def _validate_import_images(library: Path, pending: dict[str, str | None],
                            hashes: dict[str, str], missing: list[str] | None) -> None:
    # Version 1 never carried draft bytes. Preserve the database as it was,
    # including its unfulfilled references, and surface the limitation.
    unavailable = list(pending) if missing is None else missing
    present = {path for path in hashes if path.startswith(IMPORT_STAGING_ROOT + "/")}
    if (present.intersection(unavailable) or present.union(unavailable) != set(pending)):
        raise _error("Backup staged import images do not match the pending draft records")
    for rel in present:
        if pending[rel] and hashes[rel] != pending[rel]:
            raise _error("Database staged import image SHA-256 does not match the archived file")
        path = _staged_source(library, rel)
        if path is None:
            raise _error("Missing staged import image in the archive")
        try:
            stream, _ = _open_regular_source(path)
            with stream:
                data = stream.read(MAX_IMPORT_IMAGE_BYTES + 1)
            if len(data) > MAX_IMPORT_IMAGE_BYTES or hashlib.sha256(data).hexdigest() != hashes[rel]:
                raise _error("Staged import image changed during verification")
            inspect_import_image(data)
        except (ImportDraftConflict, OSError) as exc:
            raise _error("Could not validate staged import image content") from exc
    if unavailable:
        logging.getLogger(__name__).warning(
            "Backup excludes %d missing staged import image(s). Affected drafts require re-staging before acceptance.",
            len(unavailable))


def _file_hash(path: Path, *, limit: int = MAX_FILE_SIZE) -> tuple[int, str]:
    digest = hashlib.sha256()
    try:
        handle, opened = _open_regular_source(path)
        if opened.st_size > min(limit, MAX_FILE_SIZE):
            handle.close()
            raise _error(f"Library file exceeds the per-file size limit: {path}")
        with handle:
            # A growing file must not extend the read past its checked size.
            remaining = opened.st_size
            while remaining:
                chunk = handle.read(min(1024 * 1024, remaining))
                if not chunk:
                    raise _error(f"Library file changed while it was being read: {path}")
                remaining -= len(chunk)
                digest.update(chunk)
            final = os.fstat(handle.fileno())
    except OSError as exc:
        raise _error(f"Could not read library file: {path}") from exc
    if final.st_size != opened.st_size or not _same_file_identity(opened, final):
        raise _error(f"Library file changed while it was being read: {path}")
    return opened.st_size, digest.hexdigest()


def _stage_file(source: Path, destination: Path, expected_size: int, expected_hash: str) -> None:
    digest = hashlib.sha256()
    written = 0
    try:
        source_handle, opened = _open_regular_source(source)
        with source_handle, destination.open("xb") as output:
            for chunk in iter(lambda: source_handle.read(1024 * 1024), b""):
                written += len(chunk)
                if written > min(MAX_FILE_SIZE, expected_size):
                    raise _error(f"Library file changed during backup: {source}")
                digest.update(chunk)
                output.write(chunk)
            final = os.fstat(source_handle.fileno())
    except LibraryArchiveError:
        raise
    except OSError as exc:
        raise _error(f"Could not stage library file: {source}") from exc
    if (
        written != expected_size
        or digest.hexdigest() != expected_hash
        or final.st_size != opened.st_size
        or not _same_file_identity(opened, final)
    ):
        raise _error(f"Library file changed during backup: {source}")


def _iter_payload_files(library: Path) -> list[tuple[str, Path, int, str]]:
    entries: list[tuple[str, Path, int, str]] = []
    seen_case: set[str] = set()
    total = 0

    def add_file(relative: str, source: Path) -> None:
        nonlocal total
        canonical = _canonical_relative(relative)
        key = _collision_key(canonical)
        if key in seen_case:
            raise _error(f"Library payload contains duplicate/case-colliding path: {canonical}")
        seen_case.add(key)
        size, digest = _file_hash(source)
        total += size
        if total > MAX_TOTAL_UNCOMPRESSED_SIZE:
            raise _error("Library payload exceeds the total uncompressed size limit")
        entries.append((canonical, source, size, digest))
        if len(entries) > MAX_MEMBER_COUNT:
            raise _error("Library payload exceeds the member-count limit")

    db_path = library / "db.sqlite"
    if not db_path.exists():
        raise _error(f"Active library database does not exist: {db_path}")
    if _is_reparse_or_link(db_path):
        raise _error("Active library database must not be a symlink/reparse point")
    # A valid WAL checkpoint can change the main database's physical bytes
    # without changing any committed data. Enumerate only its safe identity and
    # estimated size here; the SQLite online backup below produces the actual
    # consistent payload, whose complete hash is used by the manifest.
    handle, opened = _open_regular_source(db_path)
    handle.close()
    if opened.st_size > MAX_FILE_SIZE:
        raise _error("Library database exceeds the per-file size limit")
    entries.append(("db.sqlite", db_path, opened.st_size, ""))
    seen_case.add(_collision_key("db.sqlite"))
    total += opened.st_size

    def walk(root: Path, rel_root: str) -> None:
        if not root.exists():
            return
        if _is_reparse_or_link(root) or not root.is_dir():
            raise _error(f"Library storage root must be a real directory: {root}")
        try:
            children = sorted(root.iterdir(), key=lambda p: _collision_key(p.name))
        except OSError as exc:
            raise _error(f"Could not enumerate library storage root: {root}") from exc
        for child in children:
            _safe_component(child.name)
            if child.name.casefold().startswith((".receipt-original-", ".receipt-check-")):
                raise _error("Private repair evidence inside the library. Preserve it outside the library before backup.")
            relative = f"{rel_root}/{child.name}"
            if _is_reparse_or_link(child):
                raise _error(f"Library payload contains a symlink/reparse point: {child}")
            if child.is_dir():
                walk(child, relative)
            elif child.is_file():
                add_file(relative, child)
            else:
                raise _error(f"Library payload contains a non-regular file: {child}")

    for root_name in REQUIRED_STORAGE_ROOTS:
        walk(library / root_name, root_name)
    return sorted(entries, key=lambda row: row[0])


def _migration_ledger(conn: sqlite3.Connection) -> list[str]:
    try:
        rows = conn.execute("SELECT version FROM schema_migrations ORDER BY rowid").fetchall()
    except sqlite3.Error as exc:
        raise _error("Library database has no readable schema migration ledger") from exc
    ledger = [str(row[0]) for row in rows]
    if len(ledger) > len(db.MIGRATIONS) or ledger != db.MIGRATIONS[: len(ledger)]:
        raise _error("Library database migration ledger is not an exact known prefix")
    if len(set(ledger)) != len(ledger):
        raise _error("Library database migration ledger contains duplicate versions")
    return ledger


def _validate_schema_contract(conn: sqlite3.Connection, ledger: list[str]) -> None:
    migration_count = len(ledger)
    required_tables = {"schema_migrations"}
    if migration_count >= 1:
        required_tables.update({"clusters", "items", "prompts", "images", "tags", "item_tags", "imports", "item_search"})
    if migration_count >= 6:
        required_tables.add("import_drafts")
    if migration_count >= 7:
        required_tables.add("generation_jobs")
    if migration_count >= 9:
        required_tables.update({"generation_sets", "provider_queue_states"})
    if migration_count >= 12:
        required_tables.add("capture_requests")
    if migration_count >= 13:
        required_tables.add("capture_organizer_jobs")
    if migration_count >= 14:
        required_tables.update({"agent_config", "agent_conversations", "agent_rounds", "agent_requests",
                                "agent_steps", "agent_tool_jobs", "agent_assets", "agent_resumes"})
    if migration_count >= 16:
        required_tables.add("gallery_title_jobs")
    if migration_count >= 18:
        required_tables.add("agent_frozen_sources")
    if migration_count >= 20:
        required_tables.add("generation_submissions")
    schema_objects = {
        str(row[0]): (str(row[1]), str(row[2] or ""))
        for row in conn.execute("SELECT name, type, sql FROM sqlite_master WHERE type IN ('table', 'view')")
    }
    missing_tables = sorted(name for name in required_tables if schema_objects.get(name, (None,))[0] != "table")
    if missing_tables:
        raise _error(f"Library database schema is missing required table: {missing_tables[0]}")
    if migration_count >= 15:
        trigger = conn.execute(
            "SELECT tbl_name FROM sqlite_master WHERE type='trigger' AND name='generation_image_deleted'"
        ).fetchone()
        if not trigger or trigger[0] != "images":
            raise _error("Library database schema is missing required trigger: generation_image_deleted")
    for name in required_tables - {"item_search"}:
        if "CREATE VIRTUAL TABLE" in schema_objects[name][1].upper():
            raise _error(f"Library database schema has an invalid virtual table: {name}")
    if "item_search" in required_tables:
        item_search_sql = schema_objects["item_search"][1].upper()
        if "CREATE VIRTUAL TABLE" not in item_search_sql or "USING FTS5" not in item_search_sql:
            raise _error("Library database schema has an invalid item_search table")

    required_columns: dict[str, set[str]] = {}
    if migration_count >= 2:
        required_columns.setdefault("images", set()).add("role")
    if migration_count >= 4:
        required_columns.setdefault("prompts", set()).update({"is_original", "provenance"})
    if migration_count >= 5:
        required_columns.setdefault("clusters", set()).add("names")
    if migration_count >= 8:
        required_columns.setdefault("generation_jobs", set()).add("cancelled_at")
    if migration_count >= 9:
        required_columns.setdefault("generation_jobs", set()).update(
            {"generation_group_id", "generation_group_index", "generation_group_size"}
        )
    if migration_count >= 11:
        required_columns.setdefault("images", set()).update({"generation_provider", "generation_model"})
    if migration_count >= 12:
        required_columns.setdefault("capture_requests", set()).update({"request_id", "fingerprint", "item_id", "created_at"})
    if migration_count >= 13:
        required_columns.setdefault("capture_organizer_jobs", set()).update({
            "request_id", "item_id", "status", "config_digest", "snapshot", "category", "collection", "created_at", "completed_at",
        })
    if migration_count >= 16:
        required_columns["gallery_title_jobs"] = {
            "item_id", "image_id", "status", "config_digest", "snapshot", "category", "created_at", "completed_at",
        }
    if migration_count >= 17:
        required_columns.setdefault("items", set()).add("deleted_at")
    if migration_count >= 18:
        required_columns["agent_frozen_sources"] = {"source_key", "asset_id"}
    if migration_count >= 19:
        required_columns.setdefault('agent_conversations', set()).add('editing_tasks')
    if migration_count >= 20:
        required_columns["generation_submissions"] = {"request_id", "fingerprint", "kind", "resource_id", "created_at"}
    for table, expected in required_columns.items():
        actual = {str(row[1]) for row in conn.execute(f"PRAGMA table_info({table})")}
        missing_columns = sorted(expected - actual)
        if missing_columns:
            raise _error(f"Library database schema is missing required column: {table}.{missing_columns[0]}")


def _validate_database(path: Path, *, library: Path | None = None,
                       hashes: dict[str, str] | None = None) -> tuple[list[str], dict[str, str | None]]:
    conn: sqlite3.Connection | None = None
    try:
        conn = sqlite3.connect(path)
        conn.execute("PRAGMA foreign_keys = ON")
        integrity = conn.execute("PRAGMA integrity_check").fetchone()
        if not integrity or integrity[0] != "ok":
            raise _error(f"SQLite integrity_check failed: {integrity[0] if integrity else 'no result'}")
        foreign = conn.execute("PRAGMA foreign_key_check").fetchall()
        if foreign:
            raise _error("SQLite foreign_key_check failed")
        ledger = _migration_ledger(conn)
        _validate_schema_contract(conn, ledger)
        _validate_no_stored_credentials(conn)
        if library is not None:
            _validate_referenced_paths(conn, library, hashes)
            _validate_result_recovery_records(conn, library)
        return ledger, _pending_import_images(conn)
    except LibraryArchiveError:
        raise
    except sqlite3.Error as exc:
        raise _error(f"Could not validate SQLite database: {path}") from exc
    finally:
        if conn is not None:
            conn.close()


_RECOVERY_JOB_ID = re.compile(r"gen_(?:[a-f0-9]{16}|[a-f0-9]{32}|(?:native|recipe|retry)_[a-f0-9]{64})")
_RECEIPT_ERRORS = (OSError, ValueError, TypeError, KeyError, AttributeError, RecursionError, sqlite3.Error)


def _archive_job(conn, job_id):
    cursor = conn.execute("SELECT * FROM generation_jobs WHERE id=?", (job_id,))
    row = cursor.fetchone()
    if row is None:
        raise ValueError("Missing original job")
    data = dict(zip((column[0] for column in cursor.description), row))
    for key in ("parameters", "metadata"):
        data[key] = json.loads(data.get(key) or "{}")
        if not isinstance(data[key], dict):
            raise ValueError("Invalid job metadata")
    data["reference_image_ids"] = json.loads(data.get("reference_image_ids") or "[]")
    if not isinstance(data["reference_image_ids"], list):
        raise ValueError("Invalid reference identity")
    return SimpleNamespace(**data)


def _receipt_error(marker, kind):
    # The JSON and directory name may themselves contain sensitive input.
    job_id = marker.parent.name
    if not _RECOVERY_JOB_ID.fullmatch(job_id):
        return _error(f"Invalid {kind} recovery record outside a recognized job directory. "
                      "Preserve the files for manual inspection.")
    return _error(f"Invalid {kind} recovery record for {job_id} ({marker.name}). "
                  "Preserve the original files. Check the task identity, receipt and image against a trusted backup "
                  f"with repair-receipt ARCHIVE --job {job_id} --kind {kind}. Do not regenerate the image.")


def _validate_result_recovery_records(conn: sqlite3.Connection, library: Path) -> None:
    """Retain safe recovery evidence without trusting arbitrary sidecar JSON.

    Inspect frozen job identity directly; constructing a live repository here
    would initialize the database while an archive is being verified. User
    cancellation is deliberately not an archive error or permission to revive.
    """
    from backend.services.generation_result_recovery import RECEIPT_NAME, validate_receipt

    root = library / "generation-results"
    for receipt in root.glob("*/" + RECEIPT_NAME):
        try:
            validate_receipt(library, _archive_job(conn, receipt.parent.name))
        except _RECEIPT_ERRORS:
            raise _receipt_error(receipt, "local") from None
    from backend.services.agent_native_result_recovery import NATIVE_RECEIPT_NAME, validate_native_receipt
    previous_factory = conn.row_factory
    try:
        conn.row_factory = sqlite3.Row
        for receipt in root.glob("*/" + NATIVE_RECEIPT_NAME):
            try:
                validate_native_receipt(library, receipt.parent.name, connection=conn)
            except _RECEIPT_ERRORS:
                raise _receipt_error(receipt, "native") from None
    finally:
        conn.row_factory = previous_factory


def _submission_digests(value: Any) -> bool:
    return (isinstance(value, (tuple, list)) and len(value) == 2
            and all(isinstance(part, str) and re.fullmatch(r"[0-9a-f]{64}", part) for part in value))


def _validate_no_stored_credentials(conn: sqlite3.Connection) -> None:
    """Reject archives that would copy credential-shaped legacy JSON."""

    if conn.execute("PRAGMA table_info(generation_submissions)").fetchone():
        for request_id, fingerprint in conn.execute("SELECT request_id, fingerprint FROM generation_submissions"):
            if not _submission_digests((request_id, fingerprint)):
                raise _error("Library database contains a non-digest generation submission identifier")

    for table, column in (
        ("generation_jobs", "parameters"),
        ("generation_jobs", "metadata"),
        ("prompts", "provenance"),
    ):
        columns = {str(row[1]) for row in conn.execute(f"PRAGMA table_info({table})")}
        if column not in columns:
            continue
        for row in conn.execute(f"SELECT {column} FROM {table} WHERE {column} IS NOT NULL AND {column} != ''"):
            try:
                payload = json.loads(row[0])
            except (TypeError, ValueError) as exc:
                raise _error(f"Library database contains invalid JSON in {table}.{column}") from exc
            if not isinstance(payload, dict):
                raise _error(f"Library database contains invalid JSON in {table}.{column}")
            inspected_payload = payload
            if table == "generation_jobs" and column == "metadata":
                inspected_payload = dict(payload)
                claim = inspected_payload.get("_generation_accept_claim")
                if isinstance(claim, dict):
                    # The only permitted optional field is the hashed
                    # action ID and recipe fingerprint of an interrupted save.
                    valid_internal_claim = (
                        (set(claim) == {"token", "mode"} or (
                            set(claim) == {"token", "mode", "submission"}
                            and _submission_digests(claim["submission"])
                        ))
                        and isinstance(claim.get("token"), str)
                        and _INTERNAL_ACCEPT_CLAIM_TOKEN_RE.fullmatch(claim["token"]) is not None
                        and claim.get("mode") in ("existing_item", "new_item")
                    )
                    if not valid_internal_claim:
                        raise _error(
                            "Library database contains an invalid internal generation acceptance claim; "
                            "preserve the original library and inspect the interrupted save"
                        )
                    inspected_payload["_generation_accept_claim"] = {"mode": claim["mode"]}
            if sanitize_generation_parameters(inspected_payload) != inspected_payload:
                raise _error(
                    f"Library database contains legacy credential-like data in {table}.{column}; "
                    "remove the affected generation record before creating a backup"
                )

    generation_columns = {str(row[1]) for row in conn.execute("PRAGMA table_info(generation_jobs)")}
    if "error" in generation_columns:
        for row in conn.execute("SELECT error FROM generation_jobs WHERE error IS NOT NULL AND error != ''"):
            raw_error = str(row[0])
            if sanitize_generation_error(raw_error) != raw_error[:1000]:
                raise _error(
                    "Library database contains a legacy credential-like generation error; "
                    "remove the affected generation record before creating a backup"
                )


def _validate_referenced_paths(conn: sqlite3.Connection, library: Path, hashes: dict[str, str] | None) -> None:
    """Check database ownership against the already hashed archive payload.

    A legacy file without a registered digest still needs a safe path. A source
    link can outlive its original, whereas a frozen execution copy must survive.
    """
    def validate(value: Any, label: str, *, required: bool = False, digest=None) -> None:
        if value is None or value == "":
            if required:
                raise _error(f"Database {label} must reference a library file")
            return
        if not isinstance(value, str):
            raise _error(f"Database {label} is not a path string")
        rel = _canonical_relative(value)
        if rel == "db.sqlite":
            raise _error(f"Database {label} points at db.sqlite instead of library media")
        target = library / Path(*PurePosixPath(rel).parts)
        if ((hashes is not None and rel not in hashes) or not _within(target, library)
                or not target.is_file() or _is_reparse_or_link(target)):
            raise _error(f"Database {label} references a missing or unsafe library file: {value}")
        if digest is not None and digest != "":
            actual = hashes.get(rel) if hashes is not None else _file_hash(target)[1]
            if not isinstance(digest, str) or actual != digest.lower():
                raise _error(f"Database {label} SHA-256 does not match the archived file: {value}")

    def frozen_path(value: Any) -> Any:
        # Old database entries kept the caller's OS separators and dot
        # segments. PurePosixPath preserves ".." and absolute roots for
        # rejection below. Archive member spelling remains strict.
        if isinstance(value, str):
            return PurePosixPath(value.replace("\\", "/")).as_posix()
        return value

    def frozen_reference(path: Any, digest: Any) -> None:
        path = frozen_path(path)
        if (not isinstance(path, str) or not path.startswith("generation-references/")
                or len(PurePosixPath(path).parts) < 3):
            raise _error("Invalid frozen generation reference path")
        # Inline copies carry a full digest. A short suffix on an older clone
        # cannot establish identity, but the copy still has to be present.
        match = re.fullmatch(r"input-\d+-([0-9a-f]{64})\.\w+", PurePosixPath(path).name)
        if match:
            if digest is not None and digest != match[1]:
                raise _error("Conflicting SHA-256 records for a frozen input image")
            digest = match[1]
        validate(path, "generation_jobs.frozen_reference", required=True, digest=digest)

    def records(value: Any) -> Iterator[dict]:
        # Older manual uploads also used these fields for labels or counts.
        if isinstance(value, list):
            yield from (entry for entry in value if isinstance(entry, dict))

    def frozen_inputs(parameters: dict, metadata: dict) -> None:
        # Do not validate source_result_path / source_original_path. They record
        # lineage, not a dependency on keeping a discarded original around.
        for spec in records(parameters.get("input_images")):
            path = spec.get("result_path")
            if "frozen_sha256" in spec or (isinstance(path, str) and frozen_path(path).startswith("generation-references/")):
                frozen_reference(path, spec.get("frozen_sha256"))
        copies = metadata.get("reference_image_copies")
        retry = metadata.get("agentRetry")
        retry = retry if isinstance(retry, dict) else {}
        agent = metadata.get("agent")
        native = agent.get("nativeReferenceSnapshot") if isinstance(agent, dict) else None
        native = native if isinstance(native, dict) else {}
        for entries, key in ((copies, "copied_path"), (retry.get("referenceHashes"), "path"),
                             (native.get("references"), "path"), ([retry.get("maskReference")], "path")):
            for entry in records(entries):
                if key in entry or "sha256" in entry:
                    frozen_reference(entry.get(key), entry.get("sha256"))

    try:
        columns = {row[1] for row in conn.execute("PRAGMA table_info(images)")}
        if columns:
            selected = [name for name in ("original_path", "thumb_path", "preview_path") if name in columns]
            digest = "file_sha256" if "file_sha256" in columns else "NULL"
            for row in conn.execute(f"SELECT {','.join(selected)}, {digest} FROM images"):
                for name, value in zip(selected, row):
                    original = name == "original_path"
                    validate(value, f"images.{name}", required=original, digest=row[-1] if original else None)
        columns = {row[1] for row in conn.execute("PRAGMA table_info(generation_jobs)")}
        if "result_path" in columns:
            for row in conn.execute("SELECT result_path,result_sha256,parameters,metadata FROM generation_jobs"):
                validate(row[0], "generation_jobs.result_path", digest=row[1])
                frozen_inputs(json.loads(row[2] or "{}"), json.loads(row[3] or "{}"))
        columns = {row[1] for row in conn.execute("PRAGMA table_info(agent_assets)")}
        if "path" in columns:
            for row in conn.execute("SELECT path,sha256 FROM agent_assets"):
                validate(row[0], "agent_assets.path", required=True, digest=row[1])
    except (sqlite3.Error, TypeError, AttributeError, json.JSONDecodeError) as exc:
        raise _error("Could not validate database library references") from exc


def _manifest_bytes(manifest: dict[str, Any]) -> bytes:
    payload = (json.dumps(manifest, ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n").encode("utf-8")
    if len(payload) > MAX_MANIFEST_BYTES:
        raise _error("Archive manifest exceeds the size limit")
    return payload


def _json_no_duplicate_pairs(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise _error(f"Backup manifest contains a duplicate JSON key: {key}")
        result[key] = value
    return result


def _add_bytes(tar: tarfile.TarFile, name: str, payload: bytes, mode: int = 0o600) -> None:
    from io import BytesIO

    info = tarfile.TarInfo(name)
    info.size = len(payload)
    info.mode = mode
    info.mtime = 0
    info.uid = info.gid = 0
    info.uname = info.gname = ""
    tar.addfile(info, BytesIO(payload))


def _add_file(tar: tarfile.TarFile, name: str, source: Path, expected_size: int, expected_hash: str) -> None:
    info = tarfile.TarInfo(name)
    info.size = expected_size
    info.mode = 0o600
    info.mtime = 0
    info.uid = info.gid = 0
    info.uname = info.gname = ""
    try:
        with source.open("rb") as handle:
            tar.addfile(info, handle)
    except OSError as exc:
        raise _error(f"Could not archive library file: {source}") from exc
    # tarfile.addfile consumed the stream itself; hash with a second pass only
    # to detect a source that changed while the operation was running.
    size, actual_hash = _file_hash(source)
    if size != expected_size or actual_hash != expected_hash:
        raise _error(f"Library file changed during backup: {source}")


def _default_backup_path(library: Path, backup_dir: Path | None) -> Path:
    directory = (backup_dir or Path(os.environ.get("BACKUP_DIR", library.parent / "backups")).expanduser()).absolute()
    timestamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    return directory / f"image-prompt-library-{timestamp}-{uuid.uuid4().hex[:8]}.tar.gz"


def _require_free_space(path: Path, required: int, *, operation: str) -> None:
    try:
        available = shutil.disk_usage(path).free
    except OSError as exc:
        raise _error(f"Could not determine free disk space for {operation}: {path}") from exc
    if available < required:
        raise _error(f"Insufficient disk space to stage the {operation} safely")


def _sync_directory(path: Path) -> None:
    """Best-effort directory sync; full power-loss recovery remains out of scope."""

    if os.name != "posix":
        return
    fd: int | None = None
    try:
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
        os.fsync(fd)
    except OSError:
        # Some otherwise supported filesystems do not permit directory fsync.
        pass
    finally:
        if fd is not None:
            os.close(fd)


@contextmanager
def _claim_archive_output(output: Path) -> Iterator[None]:
    """Prevent cooperating processes from publishing to the same output."""

    lock_path = output.parent / ".image-prompt-library-backup-output.lock"
    message = f"Archive output is already being created; retry after it finishes: {output}"
    with LibraryOperationLock(output.parent, _lock_path=lock_path, _busy_message=message):
        if os.path.lexists(output):
            raise _error(f"Archive output already exists; choose a new path: {output}")
        yield


def _resolve_library_arg(library_path: Path | str | None, *, create_default: bool = True) -> Path:
    if library_path is None:
        if create_default:
            return config.resolve_library_path()
        configured = os.environ.get("IMAGE_PROMPT_LIBRARY_PATH")
        return Path(configured).expanduser().absolute() if configured else config.DEFAULT_LIBRARY_PATH.absolute()
    return Path(library_path).expanduser().absolute()


class LibraryOperationLock:
    """A non-blocking sibling lock shared by backup/verify/restore operations."""

    def __init__(
        self,
        library_path: Path | str,
        *,
        _lock_path: Path | None = None,
        _busy_message: str | None = None,
    ):
        if _lock_path is None:
            _, library = _path_identities(library_path)
            self.path = library.parent / f".{library.name}.library-operation.lock"
        else:
            self.path = _lock_path
        self._busy_message = _busy_message or (
            f"Library operation is busy; stop the running app or other backup/restore operation and retry ({self.path})"
        )
        self._handle = None

    def acquire(self) -> "LibraryOperationLock":
        if self._handle is not None:
            return self
        self.path.parent.mkdir(parents=True, exist_ok=True)
        try:
            before = self.path.lstat() if os.path.lexists(self.path) else None
            if before is not None and (stat.S_ISLNK(before.st_mode) or _is_reparse_or_link(self.path)):
                raise _error(f"Library operation lock path is unsafe: {self.path}")
            flags = os.O_RDWR | os.O_CREAT | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0)
            fd = os.open(self.path, flags, 0o600)
            opened = os.fstat(fd)
            after = self.path.lstat()
            if (
                not stat.S_ISREG(opened.st_mode)
                or opened.st_nlink > 1
                or (before is not None and not _same_file_identity(before, opened))
                or not _same_file_identity(opened, after)
            ):
                os.close(fd)
                raise _error(f"Library operation lock path is unsafe: {self.path}")
            try:
                self._handle = os.fdopen(fd, "r+b", buffering=0)
            except Exception:
                os.close(fd)
                raise
            self._handle.seek(0)
            if os.name == "nt":
                import msvcrt

                if self.path.stat().st_size == 0:
                    self._handle.write(b"0")
                    self._handle.flush()
                self._handle.seek(0)
                msvcrt.locking(self._handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(self._handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except LibraryArchiveError:
            self.release()
            raise
        except (OSError, IOError) as exc:
            self.release()
            raise _error(self._busy_message) from exc
        return self

    def release(self) -> None:
        if self._handle is None:
            return
        try:
            if os.name == "nt":
                import msvcrt

                self._handle.seek(0)
                msvcrt.locking(self._handle.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl

                fcntl.flock(self._handle.fileno(), fcntl.LOCK_UN)
        except OSError:
            pass
        finally:
            self._handle.close()
            self._handle = None

    def __enter__(self) -> "LibraryOperationLock":
        return self.acquire()

    def __exit__(self, exc_type, exc, tb) -> None:
        self.release()


def _snapshot_database(source: Path, destination: Path) -> None:
    src: sqlite3.Connection | None = None
    dst: sqlite3.Connection | None = None
    try:
        src = sqlite3.connect(source)
        dst = sqlite3.connect(destination)
        src.backup(dst)
    except sqlite3.Error as exc:
        raise _error(f"Could not create a consistent SQLite snapshot: {source}") from exc
    finally:
        if src is not None:
            src.close()
        if dst is not None:
            dst.close()
    _validate_database(destination)


def backup_library(
    library_path: Path | str | None = None,
    output_path: Path | str | None = None,
    backup_dir: Path | str | None = None,
) -> Path:
    library = _resolve_library_arg(library_path, create_default=False)
    _assert_active_library(library)
    output = Path(output_path).expanduser().absolute() if output_path is not None else _default_backup_path(library, Path(backup_dir).expanduser().absolute() if backup_dir else None)
    _assert_outside_library(output, library, label="Archive output")

    with LibraryOperationLock(library):
        if os.path.lexists(output):
            raise _error(f"Archive output already exists; choose a new path: {output}")
        output.parent.mkdir(parents=True, exist_ok=True)
        entries = _iter_payload_files(library)
        hashes = {relative: digest for relative, _, _, digest in entries}
        _, pending = _validate_database(library / "db.sqlite", library=library, hashes=hashes)
        missing = []
        for relative in sorted(pending):
            source = _staged_source(library, relative)
            if source is None:
                missing.append(relative)
                continue
            size, digest = _file_hash(source, limit=MAX_IMPORT_IMAGE_BYTES)
            hashes[relative] = digest
            entries.append((relative, source, size, digest))
        entries.sort(key=lambda entry: entry[0])
        total_payload = sum(size for _, _, size, _ in entries)
        if total_payload > MAX_TOTAL_UNCOMPRESSED_SIZE or len(entries) + 1 > MAX_MEMBER_COUNT:
            raise _error("Library payload exceeds the archive size or member-count limit")
        try:
            same_device = os.stat(library.parent).st_dev == os.stat(output.parent).st_dev
        except OSError as exc:
            raise _error("Could not compare backup staging and output filesystems") from exc
        cushion = 1024 * 1024
        _require_free_space(
            library.parent,
            total_payload * (2 if same_device else 1) + cushion,
            operation="backup",
        )
        if not same_device:
            _require_free_space(output.parent, total_payload + cushion, operation="backup output")
        # Stage the DB snapshot and media files in a sibling temporary directory
        # so the tar stream is internally consistent and never enters library/.
        with tempfile.TemporaryDirectory(prefix=f".{library.name}.archive-", dir=str(library.parent)) as temp_name:
            stage = Path(temp_name)
            staged_entries: list[tuple[str, Path, int, str]] = []
            for relative, source, size, digest in entries:
                staged = stage / Path(*PurePosixPath(relative).parts)
                staged.parent.mkdir(parents=True, exist_ok=True)
                if relative == "db.sqlite":
                    _snapshot_database(source, staged)
                    size, digest = _file_hash(staged)
                else:
                    if relative in pending and _staged_source(library, relative) != source:
                        raise _error("Staged import image changed during backup")
                    _stage_file(source, staged, size, digest)
                staged_entries.append((relative, staged, size, digest))
            ledger, snapshot_pending = _validate_database(stage / "db.sqlite", library=stage, hashes=hashes)
            if snapshot_pending != pending or any(_staged_source(library, path) is not None for path in missing):
                raise _error("Pending imports changed during backup")
            _validate_import_images(stage, snapshot_pending, hashes, missing)
            manifest = {
                "format": ARCHIVE_FORMAT,
                "format_version": ARCHIVE_VERSION if pending else 1,
                **({"missing_import_images": missing} if pending else {}),
                "app_version": config.APP_VERSION,
                "created_at": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
                "required_storage_roots": list(REQUIRED_STORAGE_ROOTS),
                "migrations": ledger,
                "total_size": sum(size for _, _, size, _ in staged_entries),
                "files": [
                    {"path": f"{LIBRARY_PREFIX}/{relative}", "size": size, "sha256": digest}
                    for relative, _, size, digest in staged_entries
                ],
            }
            manifest_payload = _manifest_bytes(manifest)
            temp_archive = output.with_name(f".{output.name}.{uuid.uuid4().hex}.tmp")
            with _claim_archive_output(output):
                try:
                    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0)
                    archive_fd = os.open(temp_archive, flags, 0o600)
                    with os.fdopen(archive_fd, "wb") as raw:
                        with gzip.GzipFile(fileobj=raw, mode="wb", mtime=0) as compressed:
                            with tarfile.open(fileobj=compressed, mode="w", format=tarfile.PAX_FORMAT) as tar:
                                _add_bytes(tar, MANIFEST_NAME, manifest_payload)
                                for relative, staged, size, digest in staged_entries:
                                    _add_file(tar, f"{LIBRARY_PREFIX}/{relative}", staged, size, digest)
                        raw.flush()
                        os.fsync(raw.fileno())
                    os.replace(temp_archive, output)
                    _sync_directory(output.parent)
                except LibraryArchiveError:
                    raise
                except (OSError, tarfile.TarError) as exc:
                    raise _error(f"Could not write archive: {output}") from exc
                finally:
                    try:
                        temp_archive.unlink(missing_ok=True)
                    except OSError:
                        pass
    return output


def _read_archive_members(archive: Path) -> tuple[dict[str, tarfile.TarInfo], bytes]:
    members: dict[str, tarfile.TarInfo] = {}
    folded: dict[str, str] = {}
    ancestor_keys: set[str] = set()
    total = 0
    manifest_data: bytes | None = None
    with ExitStack() as stack:
        try:
            raw = stack.enter_context(archive.open("rb"))
            compressed = stack.enter_context(_TrackedGzipReader(fileobj=raw, mode="rb"))
            tar = stack.enter_context(tarfile.open(fileobj=compressed, mode="r:"))
        except (OSError, tarfile.TarError) as exc:
            raise _error(f"Could not open backup archive: {archive}") from exc
        try:
            all_members = tar.getmembers()
            first_end_block = compressed.last_tar_block
            trailing = compressed.read(tarfile.RECORDSIZE + 1)
        except (gzip.BadGzipFile, EOFError, zlib.error) as exc:
            raise _error("Backup archive has invalid or incomplete gzip data") from exc
        except OSError as exc:
            raise _error(f"Could not read backup archive: {archive}") from exc
        except tarfile.TarError as exc:
            raise _error("Backup archive has invalid tar structure") from exc
        _validate_tar_end(first_end_block, trailing)
        if len(all_members) > MAX_MEMBER_COUNT:
            raise _error("Backup archive exceeds the member-count limit")
        for member in all_members:
            name = member.name
            canonical = _canonical_member(name)
            key = _collision_key(canonical)
            if key in folded:
                raise _error(f"Backup archive contains duplicate/case-colliding member: {member.name}")
            folded[key] = canonical
            if member.issym() or member.islnk() or not member.isfile():
                raise _error(f"Backup archive contains a non-regular member: {member.name}")
            ancestors = canonical.split("/")
            for index in range(1, len(ancestors)):
                ancestor = "/".join(ancestors[:index])
                ancestor_key = _collision_key(ancestor)
                if ancestor_key in folded:
                    raise _error(f"Backup archive contains a file/directory conflict: {member.name}")
                ancestor_keys.add(ancestor_key)
            if key in ancestor_keys:
                raise _error(f"Backup archive contains a file/directory conflict: {member.name}")
            if member.size < 0 or member.size > MAX_FILE_SIZE:
                raise _error(f"Backup archive member exceeds the per-file size limit: {member.name}")
            total += member.size
            if total > MAX_TOTAL_UNCOMPRESSED_SIZE:
                raise _error("Backup archive exceeds the total uncompressed size limit")
            if canonical == MANIFEST_NAME:
                if member.size > MAX_MANIFEST_BYTES:
                    raise _error("Backup manifest exceeds the size limit")
                try:
                    handle = tar.extractfile(member)
                    manifest_data = handle.read(MAX_MANIFEST_BYTES + 1) if handle else b""
                except (OSError, KeyError, tarfile.TarError) as exc:
                    raise _error("Could not read backup manifest") from exc
                if len(manifest_data) > MAX_MANIFEST_BYTES:
                    raise _error("Backup manifest exceeds the size limit")
            elif canonical == MANIFEST_NAME or canonical in members:
                raise _error(f"Backup archive contains duplicate member: {member.name}")
            members[canonical] = member
    if manifest_data is None:
        raise _error("Legacy or invalid archive: manifest.json is required; create a new backup with the current command")
    return members, manifest_data


def _parse_manifest(manifest_data: bytes, members: dict[str, tarfile.TarInfo]) -> dict[str, Any]:
    try:
        manifest = json.loads(manifest_data.decode("utf-8"), object_pairs_hook=_json_no_duplicate_pairs)
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise _error("Backup manifest is not valid UTF-8 JSON") from exc
    if not isinstance(manifest, dict):
        raise _error("Backup manifest must be a JSON object")
    if manifest.get("format") != ARCHIVE_FORMAT:
        raise _error("Backup manifest has an unsupported format identity")
    version = manifest.get("format_version")
    if type(version) is not int or version not in (1, ARCHIVE_VERSION):
        raise _error(f"Backup manifest version is unsupported: {version!r}")
    expected_keys = MANIFEST_KEYS if version == 1 else MANIFEST_KEYS | {"missing_import_images"}
    if set(manifest) != expected_keys:
        raise _error("Backup manifest has an invalid top-level schema")
    if version == ARCHIVE_VERSION:
        missing = manifest["missing_import_images"]
        if not isinstance(missing, list) or missing != sorted({_import_image_path(path) for path in missing}):
            raise _error("Backup manifest has an invalid missing import image list")
    if not isinstance(manifest.get("app_version"), str) or not manifest["app_version"].strip():
        raise _error("Backup manifest app_version is invalid")
    if not isinstance(manifest.get("created_at"), str) or not manifest["created_at"].strip():
        raise _error("Backup manifest created_at is invalid")
    roots = manifest.get("required_storage_roots")
    if roots != list(REQUIRED_STORAGE_ROOTS):
        raise _error("Backup manifest required storage roots do not match this application")
    migrations = manifest.get("migrations")
    if not isinstance(migrations, list) or any(not isinstance(item, str) for item in migrations):
        raise _error("Backup manifest migration ledger is invalid")
    if len(migrations) > len(db.MIGRATIONS) or migrations != db.MIGRATIONS[: len(migrations)]:
        raise _error("Backup manifest migration ledger is not an exact known prefix")
    files = manifest.get("files")
    if not isinstance(files, list) or not files:
        raise _error("Backup manifest must contain a non-empty files list")
    if len(files) > MAX_MEMBER_COUNT:
        raise _error("Backup manifest exceeds the member-count limit")
    expected: dict[str, tuple[int, str]] = {}
    folded: set[str] = set()
    total = 0
    for item in files:
        if not isinstance(item, dict) or set(item) != {"path", "size", "sha256"}:
            raise _error("Backup manifest file entry has an invalid schema")
        path = item["path"]
        if not isinstance(path, str) or not path.startswith(f"{LIBRARY_PREFIX}/"):
            raise _error("Backup manifest file path is outside library/")
        relative = path.removeprefix(f"{LIBRARY_PREFIX}/")
        staged = version == ARCHIVE_VERSION and relative.startswith(IMPORT_STAGING_ROOT + "/")
        relative = _import_image_path(relative) if staged else _canonical_relative(relative)
        canonical = f"{LIBRARY_PREFIX}/{relative}"
        if _collision_key(canonical) in folded:
            raise _error(f"Backup manifest contains duplicate/case-colliding path: {path}")
        folded.add(_collision_key(canonical))
        size = item["size"]
        digest = item["sha256"]
        limit = min(MAX_IMPORT_IMAGE_BYTES, MAX_FILE_SIZE) if staged else MAX_FILE_SIZE
        if type(size) is not int or size < 0 or size > limit:
            raise _error(f"Backup manifest has an invalid file size: {path}")
        if not isinstance(digest, str) or len(digest) != 64 or any(ch not in "0123456789abcdef" for ch in digest):
            raise _error(f"Backup manifest has an invalid SHA256: {path}")
        total += size
        if total > MAX_TOTAL_UNCOMPRESSED_SIZE:
            raise _error("Backup manifest exceeds the total uncompressed size limit")
        expected[canonical] = (size, digest)
    if not isinstance(manifest.get("total_size"), int) or isinstance(manifest["total_size"], bool) or manifest["total_size"] != total:
        raise _error("Backup manifest total_size does not match its file entries")
    if "library/db.sqlite" not in expected:
        raise _error("Backup manifest is missing the required library/db.sqlite payload")
    actual_files = {name for name, member in members.items() if name.startswith("library/") and member.isfile()}
    if actual_files != set(expected):
        raise _error("Backup archive files do not exactly match manifest files")
    extras = {
        name
        for name, member in members.items()
        if member.isfile() and name not in expected and name != MANIFEST_NAME
    }
    if extras:
        raise _error(f"Backup archive contains files not listed in manifest: {sorted(extras)[0]}")
    return manifest


def _extract_and_validate(archive: Path, stage_library: Path) -> dict[str, Any]:
    """Unpack into an empty, private directory created by the caller."""
    members, manifest_data = _read_archive_members(archive)
    manifest = _parse_manifest(manifest_data, members)
    _require_free_space(
        stage_library.parent,
        int(manifest["total_size"]) + 1024 * 1024,
        operation="backup verification",
    )
    expected = {
        entry["path"]: (entry["size"], entry["sha256"])
        for entry in manifest["files"]
    }
    try:
        with tarfile.open(archive, mode="r:gz") as tar:
            for name, member in sorted(members.items()):
                if name == MANIFEST_NAME or not member.isfile():
                    continue
                size, expected_hash = expected[name]
                relative = name.removeprefix(f"{LIBRARY_PREFIX}/")
                destination = stage_library / Path(*PurePosixPath(relative).parts)
                if not _within(destination, stage_library):
                    raise _error("Backup archive member escapes staging")
                destination.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
                try:
                    source = tar.extractfile(member)
                except (OSError, KeyError, tarfile.TarError) as exc:
                    raise _error(f"Could not read backup archive member: {name}") from exc
                if source is None:
                    raise _error(f"Could not read backup archive member: {name}")
                digest = hashlib.sha256()
                written = 0
                try:
                    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0)
                    destination_fd = os.open(destination, flags, 0o600)
                    with os.fdopen(destination_fd, "wb") as handle:
                        while True:
                            chunk = source.read(1024 * 1024)
                            if not chunk:
                                break
                            written += len(chunk)
                            if written > MAX_FILE_SIZE:
                                raise _error(f"Backup archive member exceeds the per-file size limit: {name}")
                            digest.update(chunk)
                            handle.write(chunk)
                except LibraryArchiveError:
                    raise
                except (OSError, tarfile.TarError) as exc:
                    raise _error(f"Could not extract backup archive member: {name}") from exc
                if written != size or digest.hexdigest() != expected_hash:
                    raise _error(f"Backup archive checksum/size mismatch: {name}")
            payload_end = max(
                member.offset_data
                + ((member.size + tarfile.BLOCKSIZE - 1) // tarfile.BLOCKSIZE) * tarfile.BLOCKSIZE
                for member in members.values()
            )
            try:
                tar.fileobj.seek(payload_end)
                complete_tail = tar.fileobj.read(tarfile.BLOCKSIZE + tarfile.RECORDSIZE + 1)
            except (gzip.BadGzipFile, EOFError, zlib.error) as exc:
                raise _error("Backup archive has invalid or incomplete gzip data") from exc
            except OSError as exc:
                raise _error(f"Could not read backup archive: {archive}") from exc
            _validate_tar_end(complete_tail[: tarfile.BLOCKSIZE], complete_tail[tarfile.BLOCKSIZE :])
        for root_name in REQUIRED_STORAGE_ROOTS:
            root = stage_library / root_name
            root.mkdir(mode=0o700, parents=True, exist_ok=True)
            _assert_directory(root, label=f"Staged storage root {root_name}")
        _assert_active_library(stage_library)
        hashes = _manifest_hashes(manifest)
        ledger, pending = _validate_database(stage_library / "db.sqlite", library=stage_library, hashes=hashes)
        _validate_import_images(stage_library, pending, hashes, manifest.get("missing_import_images"))
        if ledger != manifest["migrations"]:
            raise _error("Backup manifest migration ledger does not match the staged database")
        return manifest
    except Exception:
        raise


def _manifest_hashes(manifest: dict) -> dict[str, str]:
    return {entry["path"].removeprefix(f"{LIBRARY_PREFIX}/"): entry["sha256"] for entry in manifest["files"]}


def _verify_to_temp(archive: Path, temp_parent: Path) -> tuple[dict[str, Any], Path]:
    stage_library = temp_parent / "library"
    stage_library.mkdir(mode=0o700)
    manifest = _extract_and_validate(archive, stage_library)
    return manifest, stage_library


def verify_backup(archive_path: Path | str, library_path: Path | str | None = None) -> dict[str, Any]:
    archive = Path(archive_path).expanduser().absolute()
    if not archive.is_file() or _is_reparse_or_link(archive):
        raise _error(f"Backup archive does not exist or is unsafe: {archive}")
    library = _resolve_library_arg(library_path) if library_path is not None else None
    if library is not None:
        _assert_outside_library(archive, library, label="Backup archive")
    with tempfile.TemporaryDirectory(prefix=".library-archive-verify-") as temp_name:
        manifest, _ = _verify_to_temp(archive, Path(temp_name))
    return manifest


def _repair_owner(conn, job_id):
    """Capture stable ownership, not mutable execution state, before dropping the backup copy."""
    retry = ()
    if re.fullmatch(r"gen_retry_[a-f0-9]{64}", job_id):
        link = _archive_job(conn, job_id).metadata["agentRetry"]
        retry = tuple(link[key] for key in ("retryId", "sourceJobId", "rootSourceJobId",
                                            "sourceRequestId", "payloadFingerprint"))
        if not all(isinstance(value, str) and value for value in retry):
            raise ValueError()
        job_id = link["rootSourceJobId"]
    mapping = conn.execute(
        """SELECT t.request_id,t.step,t.call_id,t.item_id,t.name,t.job_id,
                  r.round_id,r.conversation_id,r.fingerprint
           FROM agent_tool_jobs t LEFT JOIN agent_requests r ON r.id=t.request_id
           WHERE t.job_id=?""", (job_id,),
    ).fetchone()
    if mapping is None:
        if retry:
            raise ValueError()
        return None
    if None in tuple(mapping):
        raise ValueError()
    return tuple(mapping), retry


def _check_repair_target(conn, library, job_id, kind, raw, archived_owner):
    """A portable copy proves its own consistency, not ownership in this library."""
    from backend.services.agent_native_result_recovery import validate_native_receipt
    from backend.services.generation_jobs import GenerationJobRepository
    from backend.services.generation_result_recovery import require_native_success_compatible, validate_receipt

    # A pre-INSERT Native backup can legitimately precede creation of the
    # job and mapping. The validated proof below binds the exact new slot.
    if (kind != "native" or archived_owner is not None) and _repair_owner(conn, job_id) != archived_owner:
        raise ValueError()
    if kind == "native":
        proof = validate_native_receipt(library, job_id, connection=conn, _receipt_data=raw, for_registration=True)
        owner = conn.execute(
            """SELECT r.stop_requested, r.state, a.deleted, c.deleted
               FROM agent_requests r JOIN agent_rounds a ON a.id=r.round_id
               JOIN agent_conversations c ON c.id=r.conversation_id
               WHERE r.id=? AND a.request_id=r.id AND a.conversation_id=r.conversation_id""",
            (proof["requestId"],),
        ).fetchone()
        if not owner or owner[0] or owner[1] == "stopped" or owner[2] or owner[3]:
            raise ValueError()
        if not conn.execute("SELECT 1 FROM generation_jobs WHERE id=?", (job_id,)).fetchone():
            return proof  # Native may have stopped before the first job INSERT.

    job = _archive_job(conn, job_id)
    if (job.status not in {"queued", "running", "failed", "succeeded", "accepted"}
            or job.metadata.get("_generation_accept_claim") or job.metadata.get("retried_by_generation_job_id")):
        raise ValueError()
    GenerationJobRepository._assert_result_owner_active(conn, job)
    require_native_success_compatible(job.provider, job.id, job.metadata)
    agent = job.metadata.get("agent") or {}
    if kind == "local":
        proof = validate_receipt(library, job, _receipt_data=raw)
    else:
        if (job.provider != "agent_native" or agent.get("requestId") != proof["requestId"]
                or agent.get("toolCallId") != proof["callId"] or job.edited_prompt_text is not None
                or agent.get("roundId") != proof["roundId"]
                or job.result_path and job.prompt_text != proof["prompt"]):
            raise ValueError()
    if job.result_path or job.status in {"succeeded", "accepted"}:
        if job.result_path != proof["result"]["path"] or job.result_sha256 != proof["result"]["sha256"]:
            raise ValueError()
    return proof


def _repair_root(library_path):
    # Path.absolute() retains '..'. Validate the input before resolving it,
    # then derive every sibling (including the lock) from the real root.
    supplied = _resolve_library_arg(library_path, create_default=False)
    _assert_active_library(supplied)
    try:
        library = supplied.resolve(strict=True)
        lexical, resolved = _path_identities(supplied)
        _assert_directory(lexical, label="Active library")
        if resolved != library or any(p.name == ".." and _is_reparse_or_link(p.parent)
                                      for p in (supplied, *supplied.parents)):
            raise _error("Cannot use a redirected relative repair path")
        _assert_active_library(library)
        _assert_outside_library(library.parent, library, label="Repair staging directory")
        return library
    except (OSError, RuntimeError) as exc:
        raise _error("Cannot verify the library root for receipt repair") from exc


def _same_json(a, b):
    # Python container equality otherwise treats True, 1 and 1.0 as equivalent.
    if type(a) is not type(b):
        return False
    if isinstance(a, dict):
        return a.keys() == b.keys() and all(_same_json(a[k], b[k]) for k in a)
    if isinstance(a, list):
        return len(a) == len(b) and all(_same_json(x, y) for x, y in zip(a, b))
    return a == b


def repair_receipt(archive_path, library_path, job_id: str, kind: str, *, confirm=False) -> str:
    """Check or restore one damaged marker. Never import an image or mutate a job."""
    from backend.services import image_store
    from backend.services.agent_native_result_recovery import (
        NATIVE_RECEIPT_NAME, MAX_NATIVE_RECEIPT_BYTES, validate_native_registration,
    )
    from backend.services.generation_result_recovery import (
        RECEIPT_NAME, MAX_RECEIPT_BYTES, _read_regular, _receipt_json, job_directory, require_native_success_compatible,
    )

    if kind not in ("local", "native") or not _RECOVERY_JOB_ID.fullmatch(job_id):
        raise _error("Expected a generated job ID and a local or native receipt")
    name, limit = ((RECEIPT_NAME, MAX_RECEIPT_BYTES) if kind == "local"
                   else (NATIVE_RECEIPT_NAME, MAX_NATIVE_RECEIPT_BYTES))
    library = _repair_root(library_path)
    archive = Path(archive_path).expanduser().absolute()
    _assert_outside_library(archive, library, label="Backup archive")
    if not archive.is_file() or _is_reparse_or_link(archive):
        raise _error("Choose an existing, non-linked portable backup")

    with LibraryOperationLock(library):
        _assert_active_library(library)
        _assert_outside_library(library.parent, library, label="Repair staging directory")
        # Validate the entire archive before taking bytes from the private staging copy.
        with tempfile.TemporaryDirectory(prefix=".receipt-check-", dir=library.parent) as tmp:
            _assert_outside_library(Path(tmp), library, label="Repair staging directory")
            _, stage = _verify_to_temp(archive, Path(tmp))
            try:
                raw = _read_regular(job_directory(stage, job_id) / name, limit)
                with closing(sqlite3.connect((stage / "db.sqlite").as_uri() + "?mode=ro", uri=True)) as stored:
                    stored.row_factory = sqlite3.Row
                    archived_owner = _repair_owner(stored, job_id)
                    if kind == "native":
                        validate_native_registration(stored, _receipt_json(raw))
                    else:
                        source = _archive_job(stored, job_id)
                        require_native_success_compatible(source.provider, job_id, source.metadata)
            except _RECEIPT_ERRORS:
                raise _error(f"The backup has no usable {name} for {job_id}") from None
        database = library / "db.sqlite"
        try:
            marker = job_directory(library, job_id) / name
            for path in (database, marker):
                if not stat.S_ISREG(path.lstat().st_mode) or path.lstat().st_nlink != 1 or _is_reparse_or_link(path):
                    raise ValueError()
            before = _read_regular(marker, limit)
            with closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True)) as conn:
                conn.row_factory = sqlite3.Row
                conn.execute("PRAGMA query_only=ON")
                conn.execute("BEGIN")
                proof = _check_repair_target(conn, library, job_id, kind, raw, archived_owner)
                if before == raw:
                    return f"Matching {name} already present for {job_id}. No changes."
                # Repair unreadable JSON or missing fields. Never choose between
                # contradictory evidence, even if one version fails validation.
                try:
                    existing = _receipt_json(before)
                except (json.JSONDecodeError, UnicodeDecodeError):
                    pass
                else:
                    if not isinstance(existing, dict) or any(
                        key not in proof or not _same_json(value, proof[key])
                        for key, value in existing.items()
                    ):
                        raise ValueError()
                    if existing.keys() == proof.keys():
                        _check_repair_target(conn, library, job_id, kind, before, archived_owner)
                        return f"Matching {name} already present for {job_id}. No changes."
                if not confirm:
                    return f"Verified {name} for {job_id}. No changes. Repeat with --yes to repair only this receipt."
                # Keep untrusted bytes outside the library and out of future archives.
                saved = library.parent / f".receipt-original-{job_id}-{uuid.uuid4().hex}"
                _assert_outside_library(saved, library, label="Private receipt copy")
                fd = os.open(saved, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0), 0o600)
                with os.fdopen(fd, "wb") as stream:
                    stream.write(before)
                    stream.flush()
                    os.fsync(stream.fileno())
                _sync_directory(saved.parent)
                # Release the old WAL snapshot before the final ownership check.
                conn.rollback()
                conn.execute("BEGIN")
                if (_read_regular(saved, limit) != before or job_directory(library, job_id) != marker.parent
                        or _read_regular(marker, limit) != before or _check_repair_target(
                            conn, library, job_id, kind, raw, archived_owner) != proof):
                    raise ValueError()
                image_store._atomic_write_bytes(marker, raw)
        except _RECEIPT_ERRORS:
            raise _error(f"Could not safely repair {name} for {job_id}. Check the existing marker, "
                         "task ownership, result image and write permissions. Preserve all evidence.") from None
        return (f"Restored {name} for {job_id}. Original retained beside the library as {saved.name}. "
                "Retry backup and use local result recovery. No generation requested.")


def _hold_restored_work(library: Path) -> None:
    """A historical queue cannot prove that work has not run since the backup.

    Only the unpublished restore copy changes. In particular, leave receipts,
    job identities, and local recovery sources intact. Normal startup recovers
    validated local results before dispatch and never replays these holds.
    """
    from backend.repositories import now
    from backend.services.agent_repository import ACTIVE_STATES, AgentRepository

    message = "历史备份中的任务未重发，请核对备份后原请求是否已完成。"
    timestamp = now()
    organizers = ("capture_organizer_jobs", "gallery_title_jobs")
    pending = "status IN ('pending','running')"
    automated = "provider!='manual_upload' AND status IN ('queued','running')"
    active = tuple(sorted(ACTIVE_STATES))
    active_requests = f"state IN ({','.join('?' for _ in active)})"
    try:
        agent = AgentRepository(library)
        with db.connect(library) as conn:
            conn.execute("BEGIN IMMEDIATE")
            for table in organizers:
                conn.execute(f"UPDATE {table} SET status='uncertain', category='interrupted', completed_at=? "
                             f"WHERE {pending}", (timestamp,))
            # Unknown historical provider IDs may be automated by a later
            # release. Only a purely local manual upload may remain queued.
            conn.execute(f"""
                UPDATE generation_jobs SET status='failed', error=?, completed_at=?, updated_at=?,
                   metadata=json_set(metadata,
                       '$.restored_outcome_unknown',json('true'),
                       '$.error_diagnostics',json_object('category','incomplete_stream'),
                       '$.failure',json_object('kind','unknown','outcomeUnknown',json('true'),'message',?))
                WHERE {automated}
                """, (message, timestamp, timestamp, message))
            rows = conn.execute(f"SELECT * FROM agent_requests WHERE {active_requests}", active).fetchall()
            for row in rows:
                agent._update_request(conn, row, state="unknown", outcome="unknown",
                                      error={"code": "upstream_outcome_unknown", "message": message})
            # A trigger can silently ignore an UPDATE. Require the actual
            # no-dispatch invariant before publishing the staged database.
            if (conn.execute(f"SELECT 1 FROM generation_jobs WHERE {automated} LIMIT 1").fetchone()
                    or conn.execute(f"SELECT 1 FROM agent_requests WHERE {active_requests} LIMIT 1", active).fetchone()
                    or any(conn.execute(f"SELECT 1 FROM {table} WHERE {pending} LIMIT 1").fetchone()
                           for table in organizers)):
                raise _error("Could not secure outstanding work in the staged restore")
    except (sqlite3.Error, OSError, ValueError, TypeError, KeyError) as exc:
        raise _error("Could not secure outstanding work in the staged restore") from exc


def _restore_directory(path: Path) -> os.stat_result:
    info = path.lstat()
    if not stat.S_ISDIR(info.st_mode) or getattr(info, "st_file_attributes", 0) & _REPARSE_POINT:
        raise OSError(f"Restore directory is unsafe: {path}")
    return info


def _require_restore_directory(path: Path, created: os.stat_result | None) -> None:
    if created is None or not created.st_ino or not _same_file_identity(created, _restore_directory(path)):
        raise OSError(f"Restore directory changed or its identity is unknown: {path}")


def _missing(path: Path) -> bool:
    """A broken link or an inaccessible path is not a free publication slot."""
    try:
        path.lstat()
    except FileNotFoundError:
        return True
    except OSError:
        pass
    return False


@contextmanager
def _verified_restore(
    archive: Path, library: Path, preserve: Path | None,
) -> Iterator[tuple[dict, Path, os.stat_result]]:
    # Explicit cleanup avoids a TemporaryDirectory finalizer removing a swapped
    # path or masking the publication/rollback failure with a sharing violation.
    temp = Path(tempfile.mkdtemp(prefix=f".{library.name}.restore-", dir=str(library.parent)))
    original = _restore_directory(temp)
    stage = temp / "library"
    created = None
    failure = None
    try:
        stage.mkdir(mode=0o700)
        created = _restore_directory(stage)
        manifest = _extract_and_validate(archive, stage)
        _require_restore_directory(stage, created)
        yield manifest, stage, created
    except BaseException as exc:
        failure = exc
        raise
    finally:
        try:
            _require_restore_directory(temp, original)
            if failure is not None and not _missing(stage):
                _require_restore_directory(stage, created)
                shutil.rmtree(stage)
            temp.rmdir()
        except OSError as cleanup:
            if failure is not None:
                status = f"Restore did not publish a library. {failure}"
            else:
                status = f"Restored library was published at {library}"
                if preserve is not None:
                    status += f". The original remains at: {preserve}"
            message = f"{status}. Cleanup failed ({cleanup}). Inspect remaining staging path: {temp}"
            raise _error(message) from (failure or cleanup)


def _windows_publication_state(stage: Path, library: Path) -> tuple | None:
    """Snapshot only stable, ordinary local paths eligible for a Windows retry."""
    if os.name != "nt" or library.drive.startswith("\\\\"):
        return None
    try:
        from ctypes import windll

        # A drive letter can also denote a mapped network share.
        if windll.kernel32.GetDriveTypeW(library.anchor) not in (2, 3):  # removable or fixed disk
            return None
        entries = [_restore_directory(path) for path in (library.parent, stage.parent, stage)]
        database = (stage / "db.sqlite").lstat()
        if (not stat.S_ISREG(database.st_mode) or database.st_nlink != 1
                or getattr(database, "st_file_attributes", 0) & _REPARSE_POINT):
            return None
        entries.append(database)
        # Even a read-only SQLite connection can create WAL sidecars.
        if not all(_missing(stage / f"db.sqlite-{suffix}") for suffix in ("wal", "shm", "journal")):
            return None
        if not all(entry.st_ino for entry in entries) or not _missing(library):
            return None
        return tuple((entry.st_dev, entry.st_ino, entry.st_mtime_ns, entry.st_size) for entry in entries)
    except (ImportError, OSError):
        return None


def _restore_payload_matches(stage: Path, manifest: dict) -> bool:
    """Recheck the extracted files against the verified archive before a retry."""
    files = {Path(item["path"].removeprefix(f"{LIBRARY_PREFIX}/")): (item["size"], item["sha256"])
             for item in manifest["files"]}
    directories = {Path(root) for root in REQUIRED_STORAGE_ROOTS}
    for path in files:
        directories.update(path.parents)
    directories.discard(Path())
    # Only descend into expected directories. Include import staging and
    # receipts, and reject extra files even inside a nested media directory.
    pending = [Path()]
    try:
        while pending:
            parent = pending.pop()
            _restore_directory(stage / parent)
            with os.scandir(stage / parent) as entries:
                for entry in entries:
                    relative = parent / entry.name
                    if relative in directories:
                        directories.remove(relative)
                        pending.append(relative)
                        continue
                    expected = files.pop(relative, None)
                    if expected is None:
                        return False
                    # Migrations and work holds deliberately change the DB.
                    # Its post-validation identity is checked separately.
                    if relative != Path("db.sqlite") and _file_hash(stage / relative, limit=expected[0]) != expected:
                        return False
    except (OSError, LibraryArchiveError):
        return False
    return not files and not directories


def _publish_restored_copy(stage: Path, library: Path, manifest: dict) -> None:
    if not _missing(library):
        raise FileExistsError(f"Active path is no longer available: {library}")
    state = _windows_publication_state(stage, library)
    try:
        os.replace(stage, library)
    except PermissionError as exc:
        if state is None or getattr(exc, "winerror", None) not in {5, 32}:
            raise
        # A reader of a staged file can briefly block moving its directory.
        # Only retry this move, still under the lock. On Windows rename also
        # refuses a destination that appears after the last identity check.
        for delay in (0.01, 0.04):
            time.sleep(delay)
            if _windows_publication_state(stage, library) != state:
                raise
            if not _restore_payload_matches(stage, manifest):
                raise OSError(f"Staged restore files changed or could not be verified after {exc}") from exc
            if _windows_publication_state(stage, library) != state:
                raise
            try:
                os.rename(stage, library)
                return
            except PermissionError as retry:
                if getattr(retry, "winerror", None) not in {5, 32}:
                    raise
        raise


def restore_library(
    archive_path: Path | str,
    library_path: Path | str | None = None,
    *,
    confirm: bool = False,
) -> Path:
    global LAST_PRESERVED_PATH
    LAST_PRESERVED_PATH = None
    if not confirm:
        raise _error("Restore publishes the archived library at the active path; pass --yes to confirm")
    archive = Path(archive_path).expanduser().absolute()
    if not archive.is_file() or _is_reparse_or_link(archive):
        raise _error(f"Backup archive does not exist or is unsafe: {archive}")
    library = _resolve_library_arg(library_path, create_default=False)
    _assert_active_library(library, must_exist=False)
    _assert_outside_library(archive, library, label="Backup archive")
    with LibraryOperationLock(library):
        active_exists = _assert_active_library(library, must_exist=False)
        preflight_members, preflight_data = _read_archive_members(archive)
        preflight_manifest = _parse_manifest(preflight_data, preflight_members)
        required_space = int(preflight_manifest["total_size"]) + 1024 * 1024
        _require_free_space(library.parent, required_space, operation="restore")
        preserve = (
            library.parent
            / f".{library.name}.pre-restore-{datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')}-{uuid.uuid4().hex[:8]}"
            if active_exists
            else None
        )
        with _verified_restore(archive, library, preserve) as (manifest, stage_library, stage_identity):
            ledger = manifest["migrations"]
            hashes = _manifest_hashes(manifest)
            if len(ledger) < len(db.MIGRATIONS):
                try:
                    db.init_db(stage_library)
                except (OSError, sqlite3.Error, ValueError) as exc:
                    raise _error("Could not upgrade the restored database using known migrations") from exc
                for root_name in REQUIRED_STORAGE_ROOTS:
                    (stage_library / root_name).mkdir(parents=True, exist_ok=True)
                upgraded_ledger, _ = _validate_database(stage_library / "db.sqlite", library=stage_library, hashes=hashes)
                if upgraded_ledger != db.MIGRATIONS:
                    raise _error("Restored database did not reach the current known migration ledger")
            _hold_restored_work(stage_library)
            final_ledger, _ = _validate_database(stage_library / "db.sqlite", library=stage_library, hashes=hashes)
            if final_ledger != db.MIGRATIONS:
                raise _error("Restored database migration ledger is not current")
            if _assert_active_library(library, must_exist=False) != active_exists:
                raise _error("Active library appeared or disappeared during restore; nothing was replaced")
            if preserve is not None and os.path.lexists(preserve):
                raise _error(f"Restore preservation path already exists: {preserve}")
            moved = False
            try:
                # sqlite3.Connection's context manager commits but does not
                # close the handle; collect short-lived fixture/app setup
                # connections before Windows directory replacement.
                gc.collect()
                _require_restore_directory(stage_library, stage_identity)
                if preserve is not None:
                    os.replace(library, preserve)
                    moved = True
                    _sync_directory(library.parent)
                    _require_restore_directory(stage_library, stage_identity)
                _publish_restored_copy(stage_library, library, manifest)
                _sync_directory(library.parent)
                LAST_PRESERVED_PATH = preserve
            except OSError as exc:
                message = f"Could not publish restored library ({exc})"
                if preserve is not None and not moved:
                    raise _error(f"{message}; the active library was not moved") from exc
                if not _missing(library):
                    message += "; the active path is occupied or inaccessible"
                    if preserve is not None:
                        message += f". The original remains at: {preserve}"
                    raise _error(message) from exc
                if preserve is None:
                    raise _error(f"{message}; the active path remains empty") from exc
                try:
                    os.replace(preserve, library)
                    _sync_directory(library.parent)
                except OSError as rollback:
                    raise _error(f"{message}; automatic rollback also failed ({rollback}). "
                                 f"The original remains at: {preserve}") from exc
                raise _error(f"{message}; the active library was rolled back") from exc
    return library


# Short aliases make the service convenient for app integration without
# exposing implementation-specific helpers.
backup = backup_library
verify = verify_backup
restore = restore_library


__all__ = [
    "ARCHIVE_FORMAT",
    "ARCHIVE_VERSION",
    "LibraryArchiveError",
    "LibraryOperationLock",
    "backup_library",
    "verify_backup",
    "restore_library",
    "backup",
    "verify",
    "restore",
]
