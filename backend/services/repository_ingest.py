from __future__ import annotations

import hashlib
import logging
import re
import sqlite3
import stat
import tempfile
from pathlib import Path
from urllib.parse import urlparse

from backend.db import connect
from backend.repositories import new_id
from backend.schemas import (
    ImportDraftCreate,
    ImportDraftMedia,
    PromptIn,
    RepositoryIngestRequest,
    RepositoryIngestResult,
)
from backend.services.import_drafts import (
    IMPORT_STAGING_ROOT, MAX_IMPORT_IMAGE_BYTES, ImportDraftConflict, ImportDraftRepository,
    _file_identity, inspect_import_image, resolve_import_staging_path,
)
from backend.services.image_store import _atomic_write_bytes

HEADING_RE = re.compile(r"^(?P<marks>#{1,6})\s+(?P<title>.+?)\s*$", re.MULTILINE)
IMAGE_RE = re.compile(r"!\[[^\]]*\]\((?P<path>[^)\s]+)(?:\s+\"[^\"]*\")?\)")
FENCE_RE = re.compile(r"```(?:text|prompt|markdown)?\s*\n(?P<text>.*?)\n```", re.DOTALL | re.IGNORECASE)
BACKTICK_IMAGE_RE = re.compile(r"`(?P<path>[^`]+\.(?:png|jpe?g|jfif|webp|gif))`", re.IGNORECASE)


def _clean_text(value: object) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _repo_name(path: Path, repo_url: str | None) -> str:
    if repo_url:
        parsed = urlparse(repo_url.rstrip("/"))
        name = Path(parsed.path).name.removesuffix(".git")
        if name:
            return name
    return path.name


def _source_url(repo_url: str | None, ref: str | None, relative: str) -> str | None:
    if not repo_url:
        return None
    clean = repo_url.rstrip("/").removesuffix(".git")
    branch = ref or "main"
    return f"{clean}/blob/{branch}/{relative}"


def _language_for_prompt(text: str) -> str:
    return "zh_hans" if re.search(r"[\u4e00-\u9fff]", text) else "en"


def _sections(markdown: str) -> list[dict[str, object]]:
    headings = list(HEADING_RE.finditer(markdown))
    top_title: str | None = None
    sections: list[dict[str, object]] = []
    for index, heading in enumerate(headings):
        level = len(heading.group("marks"))
        title = heading.group("title").strip()
        if level == 1 and top_title is None:
            top_title = title
            continue
        end = headings[index + 1].start() if index + 1 < len(headings) else len(markdown)
        body = markdown[heading.end():end]
        if FENCE_RE.search(body):
            sections.append({"title": title, "cluster": top_title, "body": body})
    if sections:
        return sections
    prompt = FENCE_RE.search(markdown)
    if prompt:
        return [{"title": top_title or "Untitled repository prompt", "cluster": top_title, "body": markdown}]
    return []


def _image_paths(body: str) -> list[str]:
    values = [match.group("path").strip() for match in IMAGE_RE.finditer(body)]
    values += [match.group("path").strip() for match in BACKTICK_IMAGE_RE.finditer(body)]
    return list(dict.fromkeys(value for value in values if value))


def _stage_image(temporary: Path, source_root: Path, image_value: str, batch_id: str, warnings: list[str]) -> ImportDraftMedia | None:
    source_path = (source_root / image_value).resolve()
    try:
        source_path.relative_to(source_root)
    except ValueError:
        warnings.append(f"Image path escapes repository root: {image_value}")
        return None
    if not source_path.is_file():
        warnings.append(f"Image file not found: {image_value}")
        return None
    with source_path.open("rb") as source:
        data = source.read(MAX_IMPORT_IMAGE_BYTES + 1)
    if len(data) > MAX_IMPORT_IMAGE_BYTES:
        raise ImportDraftConflict("Repository image exceeds the 30 MB file limit")
    extension, width, height = inspect_import_image(data)
    sha = hashlib.sha256(data).hexdigest()
    # Keep the source name only in metadata. Archive members need portable
    # names even when a repository uses unusual suffixes or a reserved stem.
    staged_rel = Path(IMPORT_STAGING_ROOT) / batch_id / f"{sha}{extension}"
    staged_abs = resolve_import_staging_path(temporary, staged_rel.as_posix(), require_file=False)
    staged_abs.parent.mkdir(parents=True, exist_ok=True)
    _atomic_write_bytes(resolve_import_staging_path(temporary, staged_rel.as_posix(), require_file=False), data)
    return ImportDraftMedia(
        original_path=image_value,
        staged_path=staged_rel.as_posix(),
        kind="local_file",
        role="result_image",
        width=width,
        height=height,
        file_sha256=sha,
    )


def _batch_identity(directory: Path) -> tuple:
    info = directory.lstat()
    # Rename preserves the directory ID but can change its ctime.
    return info.st_dev, info.st_ino, {p.name: _file_identity(p.lstat()) for p in directory.iterdir()}


def _reclaim_batch(library: Path, first: str, source: Path, identity: tuple) -> None:
    """Only undo our rename after a failed commit with no surviving owners."""
    with connect(library) as conn:
        conn.execute("BEGIN IMMEDIATE")
        target = resolve_import_staging_path(library, first).parent
        if not identity[1] or _batch_identity(target) != identity:
            return
        for name, saved in identity[2].items():
            if not stat.S_ISREG(saved[2]) or saved[3] > MAX_IMPORT_IMAGE_BYTES:
                return
            file = resolve_import_staging_path(library, (Path(first).parent / name).as_posix())
            with file.open("rb") as stream:
                data = stream.read(MAX_IMPORT_IMAGE_BYTES + 1)
            if _file_identity(file.lstat()) != saved or hashlib.sha256(data).hexdigest() != file.stem:
                return
        # Include discarded/accepted drafts and aliases of the directory.
        if conn.execute("""
            SELECT 1 FROM import_drafts d, json_each(d.media) m
            WHERE instr(lower(json_extract(m.value, '$.staged_path')), lower(?)) > 0 LIMIT 1
        """, (target.name,)).fetchone():
            return
        target.rename(source)


def ingest_repository_to_drafts(request: RepositoryIngestRequest, library_path: Path | str) -> RepositoryIngestResult:
    source_root = Path(request.path).expanduser().resolve()
    if not source_root.is_dir():
        raise FileNotFoundError(f"Repository path not found: {request.path}")
    library = Path(library_path)
    repo = ImportDraftRepository(library)
    batch_id = new_id("rimp")
    # A later section may contain an invalid image. Prepare the entire batch
    # privately so a rejected import leaves no earlier drafts or staged files.
    with tempfile.TemporaryDirectory(dir=library, prefix=".repository-") as folder:
        temporary = Path(folder)
        pending = _prepare_drafts(request, source_root, temporary, batch_id)
        first = next((image.staged_path for draft in pending for image in draft.media if image.staged_path), None)
        published = None
        try:
            with connect(library) as conn:
                conn.execute("BEGIN IMMEDIATE")
                drafts = [repo.insert_draft(conn, payload) for payload in pending]
                if first:
                    source = resolve_import_staging_path(temporary, first).parent
                    target = resolve_import_staging_path(library, first, require_file=False)
                    target.parent.parent.mkdir(exist_ok=True)
                    target = resolve_import_staging_path(library, first, require_file=False)
                    if target.parent.exists():
                        raise ImportDraftConflict("Repository import batch already exists")
                    identity = _batch_identity(source)
                    source.rename(target.parent)
                    published = (first, source, identity)
                conn.commit()
        except Exception:
            if published:
                try:
                    _reclaim_batch(library, *published)
                except (OSError, sqlite3.Error, ImportDraftConflict):
                    logging.getLogger(__name__).warning("Repository batch cleanup deferred for %s", batch_id)
            raise
    log = "" if drafts else "No markdown prompt sections found"
    return RepositoryIngestResult(id=batch_id, draft_count=len(drafts), status="completed", drafts=drafts, log=log)


def _prepare_drafts(request: RepositoryIngestRequest, source_root: Path, temporary: Path,
                    batch_id: str) -> list[ImportDraftCreate]:
    pending = []
    source_name = _repo_name(source_root, request.repo_url)

    for markdown_path in sorted(source_root.rglob("*.md")):
        if any(part.startswith(".") for part in markdown_path.relative_to(source_root).parts):
            continue
        relative = markdown_path.relative_to(source_root).as_posix()
        markdown = markdown_path.read_text(encoding="utf-8")
        section_counts: dict[str, int] = {}
        for section in _sections(markdown):
            body = str(section["body"])
            prompt_match = FENCE_RE.search(body)
            if not prompt_match:
                continue
            prompt_text = prompt_match.group("text").strip()
            if not prompt_text:
                continue
            warnings: list[str] = []
            media = [
                media_item
                for image_value in _image_paths(body)
                if (media_item := _stage_image(temporary, source_root, image_value, batch_id, warnings)) is not None
            ]
            language = _language_for_prompt(prompt_text)
            title = str(section["title"])
            section_counts[title] = section_counts.get(title, 0) + 1
            pending.append(ImportDraftCreate(
                source_type="repository",
                source_name=source_name,
                source_url=_source_url(request.repo_url, request.source_ref, relative),
                source_ref=request.source_ref,
                source_path=relative,
                title=title,
                suggested_cluster_name=_clean_text(section.get("cluster")) or source_name,
                prompts=[PromptIn(
                    language=language,
                    text=prompt_text,
                    is_primary=True,
                    is_original=True,
                    provenance={
                        "kind": "source",
                        "source_language": language,
                        "section_ordinal": section_counts[title],
                        "derived_from": None,
                        "method": None,
                    },
                )],
                media=media,
                warnings=warnings,
                confidence=0.85 if media else 0.65,
            ))
    return pending
