"""Small, read-only pages for Library and Gallery reference pickers."""
from contextlib import closing
from pathlib import Path
import sqlite3
from typing import Literal

from pydantic import BaseModel

from backend.db import BUSY_TIMEOUT_SECONDS
from backend.repositories import ItemRepository, _IMAGE_ORDER


ReferenceSource = Literal["library", "gallery"]


class ReferenceImage(BaseModel):
    id: str
    label: str
    image_id: str | None
    preview_path: str
    result_path: str | None


class ReferenceImagePage(BaseModel):
    items: list[ReferenceImage]
    total: int
    offset: int
    limit: int


def _library_page(conn, query, limit, offset):
    where, params = ItemRepository.item_filter_sql(q=query, archived=None)
    # Even an explicit archived:true search must respect the picker's visibility rules.
    matches = f"""FROM items i LEFT JOIN clusters c ON c.id=i.cluster_id
        {where} AND i.archived=0 AND EXISTS (
            SELECT 1 FROM images WHERE item_id=i.id AND trim(original_path)<>''
        )"""
    total = conn.execute(f"SELECT count(*) {matches}", params).fetchone()[0]
    rows = conn.execute(f"""
        WITH page AS (
            SELECT i.id, i.title, i.updated_at {matches}
            ORDER BY i.updated_at DESC, i.id ASC LIMIT ? OFFSET ?
        )
        SELECT page.id, page.title AS label, img.id AS image_id, NULL AS result_path,
               coalesce(nullif(img.thumb_path,''), nullif(img.preview_path,''), img.original_path) AS preview_path
        FROM page JOIN images img ON img.rowid=(
            SELECT rowid FROM images WHERE item_id=page.id AND trim(original_path)<>''
            ORDER BY {_IMAGE_ORDER} LIMIT 1
        )
        ORDER BY page.updated_at DESC, page.id ASC
    """, (*params, limit, offset))
    return total, rows


def _gallery_page(conn, query, limit, offset):
    matches = """FROM generation_jobs j
        WHERE j.status IN ('succeeded','accepted') AND trim(j.result_path)<>''"""
    params = []
    if query:
        # Retain literal substring search, including punctuation in the prompt.
        pattern = "%" + query.replace("^", "^^").replace("%", "^%").replace("_", "^_") + "%"
        matches += " AND (j.prompt_text LIKE ? ESCAPE '^' OR j.edited_prompt_text LIKE ? ESCAPE '^')"
        params = [pattern, pattern]
    total = conn.execute(f"SELECT count(*) {matches}", params).fetchone()[0]
    # Sort keys only. Opening a picker must never load full recipes or repair legacy inputs.
    rows = conn.execute(f"""
        WITH page AS (
            SELECT j.id, j.created_at {matches}
            ORDER BY j.created_at DESC, j.id ASC LIMIT ? OFFSET ?
        )
        SELECT j.id, NULL AS image_id, j.result_path,
               coalesce(nullif(img.thumb_path,''), j.result_path) AS preview_path,
               substr(CASE WHEN trim(j.edited_prompt_text, char(9,10,13,32))<>''
                           THEN j.edited_prompt_text ELSE j.prompt_text END, 1, 160) AS label
        FROM page JOIN generation_jobs j ON j.id=page.id
        LEFT JOIN images img ON j.status='accepted' AND img.id=j.accepted_image_id
            AND (img.file_sha256 IS NULL OR j.result_sha256 IS NULL OR img.file_sha256=j.result_sha256)
        ORDER BY page.created_at DESC, page.id ASC
    """, (*params, limit, offset))
    return total, rows


def list_reference_images(library: Path, source: ReferenceSource, q: str, limit: int, offset: int) -> ReferenceImagePage:
    database = (library / "db.sqlite").resolve()
    read_page = _library_page if source == "library" else _gallery_page
    with closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True, timeout=BUSY_TIMEOUT_SECONDS)) as conn:
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA query_only=ON")
        conn.execute("BEGIN")  # Count and page must see the same snapshot.
        total, rows = read_page(conn, q.strip(), limit, offset)
        items = [ReferenceImage(**dict(row)) for row in rows]
    return ReferenceImagePage(items=items, total=total, offset=offset, limit=limit)
