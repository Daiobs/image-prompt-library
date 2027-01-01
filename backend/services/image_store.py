from __future__ import annotations
import hashlib
import os
import re
import sqlite3
import tempfile
from contextlib import closing, suppress
from dataclasses import dataclass
from datetime import datetime, timezone
from io import BytesIO
from pathlib import Path
from PIL import Image

from backend.config import resolve_library_storage_path

# Bounded decode budget covering documented 4K wide/tall outputs (up to
# 1536x12288). Originals are never resized; byte limits still apply separately.
MAX_IMAGE_PIXELS = 20_000_000  # Exact 4K square; still a strict decoded-pixel budget.

@dataclass
class StoredImage:
    original_path: str
    thumb_path: str
    preview_path: str
    width: int
    height: int
    file_sha256: str

def _rel(kind: str, sha: str, ext: str) -> Path:
    now = datetime.now(timezone.utc)
    return Path(kind) / f"{now.year:04d}" / f"{now.month:02d}" / f"{sha}{ext}"

def _atomic_write_bytes(path: Path, data: bytes) -> None:
    fd, temporary_name = tempfile.mkstemp(
        prefix=f".{path.name}.",
        suffix=".tmp",
        dir=str(path.parent),
    )
    temporary = Path(temporary_name)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
        with suppress(OSError):
            directory_fd = os.open(path.parent, os.O_RDONLY)
            try:
                os.fsync(directory_fd)
            finally:
                os.close(directory_fd)
    finally:
        temporary.unlink(missing_ok=True)

def _file_sha256(path: Path) -> str | None:
    try:
        with path.open("rb") as stream:
            digest = hashlib.sha256()
            for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                digest.update(chunk)
            return digest.hexdigest()
    except FileNotFoundError:
        return None

def gallery_card_path(library: Path, relative: str, original: Path) -> Path:
    """Reuse an accepted result's thumbnail only on a visible card read."""
    match = re.fullmatch(r"generation-results/([\w-]+)/result-([0-9a-f]{64})\.(png|jpg|webp)", relative)
    if not match:
        return original
    job_id, digest, extension = match.groups()
    try:
        # Let concurrent WAL readers finish opening the file, but do not
        # hold a card up for the full write timeout or create a new DB.
        database = (library / "db.sqlite").absolute().as_uri()
        with closing(sqlite3.connect(database + "?mode=ro", uri=True, timeout=0.1)) as conn:
            row = conn.execute("""
                SELECT i.thumb_path FROM generation_jobs j JOIN images i ON i.id=j.accepted_image_id
                WHERE j.id=? AND j.status='accepted' AND j.result_path=? AND j.result_sha256=?
                    AND i.file_sha256=j.result_sha256 AND i.role='result_image'
            """, (job_id, relative, digest)).fetchone()
        path = row and row[0]
        if not isinstance(path, str) or not re.fullmatch(r"thumbs/[0-9]{4}/[0-9]{2}/" + digest + r"\.webp", path):
            return original
        thumb = resolve_library_storage_path(library, path)
        if not thumb.is_file():
            return original
        # Static 8-bit thumbnails omit color profiles and EXIF orientation.
        # Pillow reads a whole WebP on open, so check VP8X flags directly.
        if extension == "webp":
            with original.open("rb") as stream:
                header = stream.read(21)
            if len(header) < 21 or (header[12:16] == b"VP8X" and header[20] & (0x20 | 0x08 | 0x02)):  # ICC, EXIF, animation
                return original
        else:
            with Image.open(original, formats=("PNG", "JPEG")) as image:
                if (getattr(image, "is_animated", False) or image.mode.startswith("I")
                        or "icc_profile" in image.info or "exif" in image.info):
                    return original
        return thumb
    except (OSError, ValueError, sqlite3.Error, Image.DecompressionBombError):
        return original


def store_image(library_path: Path | str, data: bytes, filename: str = "image.png") -> StoredImage:
    library = Path(library_path)
    sha = hashlib.sha256(data).hexdigest()
    suffix = Path(filename).suffix.lower()
    if suffix not in {".png", ".jpg", ".jpeg", ".webp", ".gif"}:
        suffix = ".png"
    with Image.open(BytesIO(data)) as im:
        width, height = im.size
        if width * height > MAX_IMAGE_PIXELS:
            raise ValueError(f"image too large: {width}x{height}")
        # PNG palette/tRNS and grayscale alpha need the same treatment as RGBA.
        # Keep transparency in derivatives; originals remain byte-for-byte intact.
        has_alpha = "A" in im.getbands() or "transparency" in im.info
        image = im.convert("RGBA" if has_alpha else "RGB")
    original_rel = _rel("originals", sha, suffix)
    thumb_rel = _rel("thumbs", sha, ".webp")
    preview_rel = _rel("previews", sha, ".webp")
    original_path = resolve_library_storage_path(library, original_rel)
    thumb_path = resolve_library_storage_path(library, thumb_rel)
    preview_path = resolve_library_storage_path(library, preview_rel)
    original_path.parent.mkdir(parents=True, exist_ok=True)
    thumb_path.parent.mkdir(parents=True, exist_ok=True)
    preview_path.parent.mkdir(parents=True, exist_ok=True)
    if _file_sha256(original_path) != sha:
        _atomic_write_bytes(original_path, data)
    thumb = image.copy(); thumb.thumbnail((420, 420))
    thumb_bytes = BytesIO()
    thumb.save(thumb_bytes, "WEBP", quality=82)
    _atomic_write_bytes(thumb_path, thumb_bytes.getvalue())
    preview = image.copy(); preview.thumbnail((1400, 1400))
    preview_bytes = BytesIO()
    preview.save(preview_bytes, "WEBP", quality=88)
    _atomic_write_bytes(preview_path, preview_bytes.getvalue())
    return StoredImage(original_rel.as_posix(), thumb_rel.as_posix(), preview_rel.as_posix(), width, height, sha)
