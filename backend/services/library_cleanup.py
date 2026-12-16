from __future__ import annotations

import hashlib
import json
import os
import stat
import tempfile
from contextlib import suppress
from functools import lru_cache
from pathlib import Path

from PIL import Image

from backend.db import connect
from backend.schemas import CleanupApplyResult, CleanupFileRecord, CleanupImageRecord, CleanupPreview
from backend.services.image_store import store_image

MEDIA_DIRS = ("originals", "thumbs", "previews")
IMAGE_PATH_COLUMNS = ("original_path", "thumb_path", "preview_path")
DERIVATIVE_DIRS = {"thumb_path": "thumbs", "preview_path": "previews"}
_IMAGE_ROWS = "SELECT id,item_id,original_path,thumb_path,preview_path,file_sha256 FROM images"
_REPARSE_POINT = 0x0400
_NAME_SURROGATE = 0x20000000


def publish_missing_media(staged: Path, target: Path) -> bool:
    """Publish a complete file on the same volume without replacing a concurrent upload."""
    target.parent.mkdir(parents=True, exist_ok=True)
    try:
        if os.name == "nt":
            staged.rename(target)  # Windows rename refuses an existing destination.
        else:
            target.hardlink_to(staged)
    except FileExistsError:
        return False
    return True


class LibraryCleanupService:
    def __init__(self, library_path: Path | str):
        self.library_path = Path(library_path)
        self.library_root = self.library_path.resolve()

    def preview(self) -> CleanupPreview:
        broken_records: list[CleanupImageRecord] = []
        with connect(self.library_path) as conn:
            rows = conn.execute(_IMAGE_ROWS + " ORDER BY created_at,id").fetchall()
            referenced_paths = self._media_owners(conn, rows)
            for row in rows:
                issue = self._image_issue(row)
                if issue:
                    broken_records.append(issue)

        unreferenced_files: list[CleanupFileRecord] = []
        for media_dir in MEDIA_DIRS:
            root = self.library_path / media_dir
            if not root.is_dir() or self._link_kind(root):
                continue
            for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
                dirnames[:] = [name for name in dirnames if not self._link_kind(Path(dirpath) / name)]
                for filename in filenames:
                    candidate = Path(dirpath) / filename
                    if self._link_kind(candidate) or not candidate.is_file():
                        continue
                    rel_path = self._relative_library_path(candidate)
                    if rel_path is None or self._normalize_rel_path(rel_path) in referenced_paths:
                        continue
                    unreferenced_files.append(CleanupFileRecord(path=rel_path, bytes=candidate.stat().st_size, reason="unreferenced_media_file"))

        unreferenced_files.sort(key=lambda record: record.path)
        preview = CleanupPreview(
            broken_image_records=broken_records,
            unreferenced_files=unreferenced_files,
            total_bytes=sum(record.bytes for record in unreferenced_files),
            preview_token="",
        )
        return preview.model_copy(update={"preview_token": self._preview_token(preview)})

    def apply(self, preview: CleanupPreview, *, remove_broken_image_records: bool, remove_unreferenced_files: bool,
              repair_missing_derivatives: bool | None = None) -> CleanupApplyResult:
        removed_records = 0
        removed_files = 0

        # Older callers used a single flag for all record maintenance.
        if repair_missing_derivatives is None:
            repair_missing_derivatives = remove_broken_image_records
        if repair_missing_derivatives and preview.broken_image_records:
            with connect(self.library_path) as conn:
                # Reuse one ownership scan across repairs only while no other
                # connection has committed. This connection only publishes files
                # until all repairs finish; broken rows are removed afterwards.
                @lru_cache(maxsize=1)
                def owners_for_version(version):
                    return self._media_owners(conn, conn.execute(_IMAGE_ROWS))

                for record in preview.broken_image_records:
                    if record.reason == "missing_derivative":
                        self._repair_derivatives(conn, record, owners_for_version)
                        conn.commit()
        if remove_broken_image_records and preview.broken_image_records:
            with connect(self.library_path) as conn:
                conn.execute("BEGIN IMMEDIATE")
                for record in preview.broken_image_records:
                    # A preview for a derivative never authorizes deleting the
                    # row, even if the original disappears before apply.
                    if record.reason not in {"missing_image_file", "unsafe_image_path"}:
                        continue
                    row = self._image_row(conn, record)
                    if row is None or self._image_issue(row) != record:
                        continue
                    removed_records += conn.execute("DELETE FROM images WHERE id=?", (record.image_id,)).rowcount
                conn.commit()

        if remove_unreferenced_files and preview.unreferenced_files:
            # Media paths are content-addressed, so an upload after the preview can
            # reference a previewed file again. Re-check references under the write
            # lock so no new image row can commit between the check and the unlink.
            with connect(self.library_path) as conn:
                conn.execute("BEGIN IMMEDIATE")
                referenced_paths = self._media_owners(conn, conn.execute(_IMAGE_ROWS))
                for record in preview.unreferenced_files:
                    if self._normalize_rel_path(record.path) in referenced_paths:
                        continue
                    candidate, _ = self._inspect_media_file(record.path)
                    if candidate is None or not candidate.is_file():
                        continue
                    with suppress(OSError):
                        if candidate.stat().st_size != record.bytes:
                            continue
                        candidate.unlink()
                        removed_files += 1
                conn.commit()

        after = self.preview()
        return CleanupApplyResult(
            **after.model_dump(),
            removed_broken_image_records=removed_records,
            removed_unreferenced_files=removed_files,
        )

    @staticmethod
    def _derivative_owner(row, column):
        # Without a digest a legacy row cannot vouch for any other row.
        digest = row["file_sha256"]
        return column, digest.lower() if digest else ("image", row["id"])

    def _media_owners(self, conn, rows) -> dict:
        # Collect every column, even after a missing file. None protects a
        # path from both repair and deletion. Only identical derivatives share.
        owners = {}
        for row in rows:
            for column in IMAGE_PATH_COLUMNS:
                if not row[column]:
                    continue
                path = self._normalize_rel_path(row[column])
                owner = self._derivative_owner(row, column) if column in DERIVATIVE_DIRS else None
                if owners.setdefault(path, owner) != owner:
                    owners[path] = None
        for row in conn.execute("""SELECT result_path FROM generation_jobs WHERE result_path IS NOT NULL
                                   UNION ALL SELECT path FROM agent_assets"""):
            owners[self._normalize_rel_path(row[0])] = None
        return owners

    @staticmethod
    def _image_row(conn, record: CleanupImageRecord):
        return conn.execute(
            _IMAGE_ROWS + " WHERE id=? AND item_id=?",
            (record.image_id, record.item_id),
        ).fetchone()

    def _image_issue(self, row) -> CleanupImageRecord | None:
        for column in IMAGE_PATH_COLUMNS:
            rel_path = row[column]
            if not rel_path:
                continue
            candidate, managed = self._inspect_media_file(rel_path)
            if managed or (candidate is not None and candidate.is_file()):
                continue
            if column == "original_path":
                reason = "unsafe_image_path" if candidate is None else "missing_image_file"
            else:
                reason = "unsafe_derivative" if candidate is None else "missing_derivative"
            return CleanupImageRecord(image_id=row["id"], item_id=row["item_id"], path=rel_path, reason=reason)
        return None

    def _repair_derivatives(self, conn, record: CleanupImageRecord, owners_for_version) -> None:
        row = self._image_row(conn, record)
        if row is None or self._image_issue(row) != record:
            return
        original, _ = self._inspect_media_file(row["original_path"])
        if original is None or not original.is_file():
            return
        # Reuse the normal decoder, pixel budget, transparency and WebP settings
        # in isolation. store_image writes *all* outputs, including the original.
        try:
            with tempfile.TemporaryDirectory(dir=self.library_path) as staging:
                before = original.stat()
                data = original.read_bytes()
                if row["file_sha256"] and hashlib.sha256(data).hexdigest() != row["file_sha256"].lower():
                    return
                stored = store_image(staging, data, original.name)
                # Encoding many large photos must not monopolize the writer.
                # Check ownership, paths and source again before publishing.
                conn.execute("BEGIN IMMEDIATE")
                if self._image_row(conn, record) != row or self._image_issue(row) != record:
                    return
                if self._inspect_media_file(row["original_path"])[0] != original:
                    return
                after = original.stat()
                if (not os.path.samestat(before, after) or before.st_size != after.st_size
                        or before.st_mtime_ns != after.st_mtime_ns):
                    return
                owners = owners_for_version(conn.execute("PRAGMA data_version").fetchone()[0])
                for column, directory in DERIVATIVE_DIRS.items():
                    relative = row[column]
                    if not relative or Path(relative).parts[:1] != (directory,):
                        continue
                    if owners.get(self._normalize_rel_path(relative)) != self._derivative_owner(row, column):
                        continue
                    target, _ = self._inspect_media_file(relative)
                    if target is None or target.suffix.lower() != ".webp" or target.exists():
                        continue
                    if len(target.stem) == 64 and target.stem.lower() != stored.file_sha256:
                        continue
                    publish_missing_media(Path(staging) / getattr(stored, column), target)
        except (OSError, ValueError, Image.DecompressionBombError):
            # Leave the record and its paths visible for another repair attempt.
            return

    def _inspect_media_file(self, rel_path: str) -> tuple[Path | None, bool]:
        """Return the ordinary path and whether a managed component prevents inspection."""
        rel = Path(rel_path)
        if (not rel.parts or os.path.normcase(rel.parts[0]) not in MEDIA_DIRS
                or rel.is_absolute() or ".." in rel.parts or ":" in rel_path):
            return None, False
        media_root = Path(os.path.abspath(self.library_path / rel.parts[0]))
        candidate = Path(os.path.abspath(self.library_path / rel))
        try:
            parts = candidate.relative_to(media_root).parts
        except ValueError:
            return None, False
        current = media_root
        for part in ("", *parts):
            current = current / part
            kind = self._link_kind(current)
            if kind:
                return None, kind == "managed"
        resolved_candidate = candidate.resolve()
        resolved_media_root = (self.library_path / rel.parts[0]).resolve()
        try:
            resolved_candidate.relative_to(self.library_root)
            resolved_candidate.relative_to(resolved_media_root)
        except ValueError:
            return None, False
        return resolved_candidate, False

    @staticmethod
    def _link_kind(path: Path) -> str | None:
        try:
            info = path.lstat()
        except (FileNotFoundError, NotADirectoryError):
            return None
        if stat.S_ISLNK(info.st_mode) or getattr(info, "st_reparse_tag", 0) & _NAME_SURROGATE:
            return "redirect"
        if getattr(info, "st_file_attributes", 0) & _REPARSE_POINT:
            # Cloud placeholders and unknown tags are not evidence of a
            # missing original. Do not traverse, repair, or delete them.
            return "managed"
        return None

    def _relative_library_path(self, path: Path) -> str | None:
        try:
            rel = path.resolve().relative_to(self.library_root)
        except ValueError:
            return None
        if not rel.parts or rel.parts[0] not in MEDIA_DIRS:
            return None
        return rel.as_posix()

    def _normalize_rel_path(self, rel_path: str) -> str:
        return os.path.normpath(rel_path.replace("\\", "/")).casefold()

    def _preview_token(self, preview: CleanupPreview) -> str:
        payload = {
            "broken_image_records": [record.model_dump() for record in preview.broken_image_records],
            "unreferenced_files": [record.model_dump() for record in preview.unreferenced_files],
            "total_bytes": preview.total_bytes,
        }
        encoded = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
        return hashlib.sha256(encoded).hexdigest()
