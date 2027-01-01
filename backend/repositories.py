from __future__ import annotations
import hashlib, json, re, uuid
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from itertools import islice
from pathlib import Path
from contextlib import suppress
from .db import connect, init_db
from .config import resolve_library_storage_path
from .schemas import ClusterRecord, ImageRecord, ItemBatchRequest, ItemBatchResult, ItemCreate, ItemDetail, ItemImagesUpdate, ItemList, ItemSummary, ItemUpdate, PromptIn, PromptRecord, TagRecord
from .services.credential_safety import sanitize_structured_credentials
from .services.search_query import parse_item_search_query
from .services.text_normalize import to_traditional

TEMPLATE_TAG_NAME = "template"
IMAGE_MEDIA_ROOTS = ("originals", "thumbs", "previews")
_PROMPT_TEMPLATE_RE = re.compile(r"{{([^{}]*)}}")
# Prompts created together share a timestamp. Keep their insertion order on ties.
_PROMPT_ORDER = "is_primary DESC, created_at, rowid"
_IMAGE_ORDER = "CASE role WHEN 'result_image' THEN 0 ELSE 1 END, sort_order, created_at, rowid"
_SUMMARY_BATCH_SIZE = 500  # Also works with SQLite's older 999-parameter limit.


def prompt_has_template_variables(text: str) -> bool:
    for match in _PROMPT_TEMPLATE_RE.finditer(text or ""):
        if match.start() > 0 and text[match.start() - 1] == "\\":
            continue
        previous_open = text.rfind("{{", 0, match.start())
        previous_close = text.rfind("}}", 0, match.start())
        if previous_open > previous_close:
            continue
        if match.group(1).strip():
            return True
    return False


def _sync_template_tag_names(tags: list[str], prompts: list[PromptIn]) -> list[str]:
    clean_tags = [tag.strip() for tag in tags if tag and tag.strip() and tag.strip() != TEMPLATE_TAG_NAME]
    if any(prompt_has_template_variables(prompt.text) for prompt in prompts):
        clean_tags.append(TEMPLATE_TAG_NAME)
    return list(dict.fromkeys(clean_tags))


def now() -> str:
    return datetime.now(timezone.utc).isoformat()

def new_id(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex[:16]}"

def slugify(text: str) -> str:
    slug = re.sub(r"[^a-zA-Z0-9\u4e00-\u9fff]+", "-", text.strip().lower()).strip("-")
    return slug or uuid.uuid4().hex[:8]

@dataclass
class StoredImageInput:
    original_path: str
    thumb_path: str | None = None
    preview_path: str | None = None
    remote_url: str | None = None
    width: int | None = None
    height: int | None = None
    file_sha256: str | None = None
    generation_provider: str | None = None
    generation_model: str | None = None
    role: str = "result_image"

class ItemImagesConflict(ValueError):
    """The editor cannot account for all images currently owned by the item."""


class ItemImageFileMissing(ValueError):
    """Stored media disappeared before its database reference could be committed."""


class ItemRepository:
    def __init__(self, library_path: Path | str):
        self.library_path = Path(library_path)
        init_db(self.library_path)

    def _unique_slug(self, conn, base: str, current_id: str | None = None) -> str:
        slug = slugify(base)
        candidate = slug
        i = 2
        while True:
            row = conn.execute("SELECT id FROM items WHERE slug=?", (candidate,)).fetchone()
            if not row or row["id"] == current_id:
                return candidate
            candidate = f"{slug}-{i}"
            i += 1

    def ensure_cluster(self, conn, name: str | None, cluster_id: str | None = None):
        if cluster_id:
            if not conn.execute("SELECT id FROM clusters WHERE id=?", (cluster_id,)).fetchone():
                raise ValueError("Cluster not found")
            return cluster_id
        if not name:
            return None
        existing = conn.execute("SELECT id FROM clusters WHERE name=?", (name,)).fetchone()
        if existing:
            return existing["id"]
        cid = new_id("clu")
        ts = now()
        conn.execute("INSERT INTO clusters(id,name,created_at,updated_at) VALUES(?,?,?,?)", (cid, name, ts, ts))
        return cid

    def update_cluster_names(self, cluster_id: str | None, names: dict[str, str] | None) -> None:
        if not cluster_id or not names:
            return
        clean = {str(key): str(value).strip() for key, value in names.items() if str(value).strip()}
        if not clean:
            return
        with connect(self.library_path) as conn:
            conn.execute("UPDATE clusters SET names=?, updated_at=? WHERE id=?", (json.dumps(clean, ensure_ascii=False), now(), cluster_id))
            conn.commit()

    def _cluster_names_from_row(self, row) -> dict[str, str]:
        raw = row["cluster_names"] if "cluster_names" in row.keys() else row["names"] if "names" in row.keys() else None
        if isinstance(raw, str) and raw.strip():
            try:
                parsed = json.loads(raw)
                if isinstance(parsed, dict):
                    return {str(key): str(value) for key, value in parsed.items() if str(value).strip()}
            except json.JSONDecodeError:
                return {}
        return {}

    def ensure_tag(self, conn, name: str, kind: str = "general") -> str:
        clean = name.strip()
        row = conn.execute("SELECT id FROM tags WHERE name=?", (clean,)).fetchone()
        if row:
            return row["id"]
        tid = new_id("tag")
        conn.execute("INSERT INTO tags(id,name,kind,created_at) VALUES(?,?,?,?)", (tid, clean, kind, now()))
        return tid

    def delete_empty_clusters(self, conn):
        # Archived and trashed cards still own their collection. Visibility in
        # the sidebar must not determine whether the relationship is retained.
        conn.execute("""DELETE FROM clusters
            WHERE NOT EXISTS (SELECT 1 FROM items WHERE items.cluster_id=clusters.id)""")

    def _normalized_prompts(self, prompts: list[PromptIn], *, strict_original: bool = False) -> list[PromptIn]:
        normalized = list(prompts)
        languages = {p.language for p in normalized}
        if strict_original:
            self._validate_explicit_original(normalized)
        zh_hans = next((p for p in normalized if p.language == "zh_hans" and p.text.strip()), None)
        if zh_hans and "zh_hant" not in languages:
            provenance = {
                "kind": "conversion",
                "source_language": zh_hans.language,
                "derived_from": zh_hans.language,
                "method": "opencc-s2t",
            }
            normalized.insert(0, PromptIn(
                language="zh_hant",
                text=to_traditional(zh_hans.text),
                is_primary=zh_hans.is_primary,
                is_original=False,
                provenance=provenance,
            ))
            if zh_hans.is_primary:
                zh_hans.is_primary = False
        return self._with_single_original(normalized)

    def _validate_explicit_original(self, prompts: list[PromptIn]) -> None:
        usable = [prompt for prompt in prompts if prompt.text.strip()]
        has_explicit_provenance = any(bool(prompt.provenance) for prompt in usable)
        has_explicit_original_marker = any("is_original" in getattr(prompt, "model_fields_set", set()) for prompt in usable)
        if not (has_explicit_provenance or has_explicit_original_marker):
            return
        if sum(1 for prompt in usable if prompt.is_original) != 1:
            raise ValueError("Exactly one prompt must be marked as source/original")

    def _with_single_original(self, prompts: list[PromptIn]) -> list[PromptIn]:
        usable = [prompt for prompt in prompts if prompt.text.strip()]
        if not usable:
            return prompts
        originals = [prompt for prompt in usable if prompt.is_original]
        source_language = (originals[0] if originals else next((p for p in usable if p.is_primary), usable[0])).language
        original_assigned = False
        for prompt in usable:
            is_original = bool(prompt.is_original and prompt.language == source_language and not original_assigned)
            if not originals and prompt.language == source_language and not original_assigned:
                is_original = True
            prompt.is_original = is_original
            if is_original:
                original_assigned = True
                prompt.provenance = {
                    **({} if not prompt.provenance else prompt.provenance),
                    "kind": prompt.provenance.get("kind") or "manual",
                    "source_language": prompt.provenance.get("source_language") or prompt.language,
                    "derived_from": prompt.provenance.get("derived_from"),
                    "method": prompt.provenance.get("method"),
                }
            else:
                prompt.provenance = {
                    **({} if not prompt.provenance else prompt.provenance),
                    "kind": prompt.provenance.get("kind") or "manual",
                    "source_language": prompt.provenance.get("source_language") or source_language,
                    "derived_from": prompt.provenance.get("derived_from") or source_language,
                    "method": prompt.provenance.get("method"),
                }
        return prompts

    def _insert_prompt(self, conn, item_id: str, prompt: PromptIn, is_primary: bool, timestamp: str) -> None:
        conn.execute(
            """INSERT INTO prompts(id,item_id,language,text,is_primary,is_original,provenance,created_at,updated_at)
                VALUES(?,?,?,?,?,?,?,?,?)""",
            (
                new_id("prm"),
                item_id,
                prompt.language,
                prompt.text,
                int(is_primary),
                int(prompt.is_original),
                json.dumps(
                    sanitize_structured_credentials(prompt.provenance or {}, redact_image_data=True),
                    ensure_ascii=False,
                ),
                timestamp,
                timestamp,
            ),
        )

    def create_item(self, payload: ItemCreate, imported: bool = False, forced_id: str | None = None) -> ItemDetail:
        with connect(self.library_path) as conn:
            iid = self.create_item_in_transaction(conn, payload, imported=imported, forced_id=forced_id)
            conn.commit()
        return self.get_item(iid)

    def create_item_in_transaction(self, conn, payload: ItemCreate, *, imported: bool = False,
                                   forced_id: str | None = None, preserve_prompts: bool = False) -> str:
        """Insert through the caller's transaction; capture can keep one exact original."""
        iid = forced_id or new_id("itm")
        ts = now()
        cluster_id = self.ensure_cluster(conn, payload.cluster_name, payload.cluster_id)
        slug = self._unique_slug(conn, payload.slug or payload.title)
        conn.execute("""INSERT INTO items(id,title,slug,model,media_type,source_name,source_url,author,cluster_id,rating,favorite,archived,notes,created_at,updated_at,imported_at)
            VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (iid, payload.title, slug, payload.model, payload.media_type, payload.source_name, payload.source_url, payload.author, cluster_id, payload.rating, int(payload.favorite), int(payload.archived), payload.notes, ts, ts, ts if imported else None))
        if preserve_prompts:
            self._validate_explicit_original(payload.prompts)
            normalized_prompts = payload.prompts
        else:
            normalized_prompts = self._normalized_prompts(payload.prompts, strict_original=not imported)
        for idx, prompt in enumerate(normalized_prompts):
            self._insert_prompt(conn, iid, prompt, prompt.is_primary or idx == 0, ts)
        for tag in _sync_template_tag_names(payload.tags, normalized_prompts):
            if tag.strip():
                tid = self.ensure_tag(conn, tag)
                conn.execute("INSERT OR IGNORE INTO item_tags(item_id,tag_id) VALUES(?,?)", (iid, tid))
        self.rebuild_search(conn, iid)
        return iid

    def update_item(self, item_id: str, payload: ItemUpdate, *,
                    image_edit: ItemImagesUpdate | None = None) -> ItemDetail:
        data = payload.model_dump(exclude_unset=True)
        scalar = {k:v for k,v in data.items() if k in {"title","model","source_name","source_url","author","rating","notes"}}
        with connect(self.library_path) as conn:
            conn.execute("BEGIN IMMEDIATE")
            existing_item = conn.execute("SELECT cluster_id FROM items WHERE id=? AND deleted_at IS NULL", (item_id,)).fetchone()
            if existing_item is None:
                raise KeyError(item_id)
            removed_paths = self._apply_image_edit(conn, item_id, image_edit) if image_edit else set()
            previous_cluster_id = existing_item["cluster_id"]
            if "cluster_name" in data or "cluster_id" in data:
                scalar["cluster_id"] = self.ensure_cluster(conn, data.get("cluster_name"), data.get("cluster_id"))
            for bool_key in ("favorite","archived"):
                if bool_key in data: scalar[bool_key] = int(data[bool_key])
            if scalar:
                scalar["updated_at"] = now()
                sets = ", ".join(f"{k}=?" for k in scalar)
                conn.execute(f"UPDATE items SET {sets} WHERE id=?", (*scalar.values(), item_id))
            prompts_for_template_tag = None
            if "prompts" in data and data["prompts"] is not None:
                raw_prompts = [PromptIn.model_validate(prompt) if isinstance(prompt, dict) else prompt for prompt in (payload.prompts or [])]
                if conn.execute("SELECT 1 FROM capture_requests WHERE item_id=?", (item_id,)).fetchone():
                    # Captured originals are edited as supplied; do not silently
                    # introduce a translated variant when the full editor saves.
                    self._validate_explicit_original(raw_prompts)
                    prompts_for_template_tag = self._with_single_original(raw_prompts)
                else:
                    prompts_for_template_tag = self._normalized_prompts(raw_prompts, strict_original=True)
            if prompts_for_template_tag is None:
                prompts_for_template_tag = self._prompts(conn, item_id)
            if "tags" in data and data["tags"] is not None:
                conn.execute("DELETE FROM item_tags WHERE item_id=?", (item_id,))
                for tag in _sync_template_tag_names(data["tags"], prompts_for_template_tag):
                    if tag.strip():
                        conn.execute("INSERT OR IGNORE INTO item_tags(item_id,tag_id) VALUES(?,?)", (item_id, self.ensure_tag(conn, tag)))
            elif "prompts" in data and data["prompts"] is not None:
                existing_tags = [row["name"] for row in conn.execute("SELECT t.name FROM tags t JOIN item_tags it ON it.tag_id=t.id WHERE it.item_id=?", (item_id,)).fetchall()]
                conn.execute("DELETE FROM item_tags WHERE item_id=?", (item_id,))
                for tag in _sync_template_tag_names(existing_tags, prompts_for_template_tag):
                    conn.execute("INSERT OR IGNORE INTO item_tags(item_id,tag_id) VALUES(?,?)", (item_id, self.ensure_tag(conn, tag)))
            if "prompts" in data and data["prompts"] is not None:
                conn.execute("DELETE FROM prompts WHERE item_id=?", (item_id,))
                ts = now()
                for idx, prompt in enumerate(prompts_for_template_tag):
                    self._insert_prompt(conn, item_id, prompt, prompt.is_primary or idx == 0, ts)
            self.rebuild_search(conn, item_id)
            if "cluster_id" in scalar and scalar["cluster_id"] != previous_cluster_id:
                self.delete_empty_clusters(conn)
            conn.commit()
        if removed_paths:
            self._remove_unreferenced_media_files(removed_paths)
        return self.get_item(item_id)

    def batch_items(self, payload: ItemBatchRequest) -> ItemBatchResult:
        tags = [tag.strip() for tag in payload.tags or [] if tag and tag.strip()]
        if payload.action in {"add_tags", "remove_tags"} and not tags:
            raise ValueError("Tags are required for tag batch actions")
        if payload.action == "move_collection" and not (payload.cluster_id or payload.cluster_name):
            raise ValueError("cluster_id or cluster_name is required")

        changed: list[str] = []
        errors: dict[str, str] = {}
        # These flags are not part of the full-text index. Preserve per-ID
        # results and timestamps without rebuilding or loading each card.
        if payload.action in {"archive", "unarchive", "favorite", "unfavorite"}:
            column = "archived" if payload.action in {"archive", "unarchive"} else "favorite"
            value = int(payload.action in {"archive", "favorite"})
            with connect(self.library_path) as conn:
                conn.execute("BEGIN IMMEDIATE")
                for item_id in payload.item_ids:
                    updated = conn.execute(
                        f"UPDATE items SET {column}=?, updated_at=? WHERE id=? AND deleted_at IS NULL",
                        (value, now(), item_id),
                    )
                    if updated.rowcount:
                        changed.append(item_id)
                    else:
                        errors[item_id] = "Item not found"
        else:
            for item_id in payload.item_ids:
                try:
                    if payload.action == "delete":
                        self.delete_item(item_id)
                    elif payload.action == "add_tags":
                        existing = [tag.name for tag in self.get_item(item_id).tags]
                        self.update_item(item_id, ItemUpdate(tags=list(dict.fromkeys([*existing, *tags]))))
                    elif payload.action == "remove_tags":
                        remove = set(tags)
                        existing = [tag.name for tag in self.get_item(item_id).tags]
                        self.update_item(item_id, ItemUpdate(tags=[tag for tag in existing if tag not in remove]))
                    elif payload.action == "move_collection":
                        self.update_item(item_id, ItemUpdate(cluster_id=payload.cluster_id, cluster_name=payload.cluster_name))
                    changed.append(item_id)
                except KeyError:
                    errors[item_id] = "Item not found"
        return ItemBatchResult(
            requested=len(payload.item_ids),
            changed=len(changed),
            skipped=0,
            failed=len(errors),
            item_ids=changed,
            errors=errors,
        )

    def set_archived(self, item_id: str, archived: bool=True) -> ItemDetail:
        return self.update_item(item_id, ItemUpdate(archived=archived))

    def _safe_library_file(self, rel_path: str | None) -> Path | None:
        # Image rows may only own files in the library media roots. Never unlink
        # the database, backups or any other library file named by a stored path.
        if not rel_path or Path(rel_path).parts[:1] not in {(root,) for root in IMAGE_MEDIA_ROOTS}:
            return None
        try:
            return resolve_library_storage_path(self.library_path, rel_path)
        except ValueError:
            return None

    def _remove_unreferenced_media_files(self, paths: set[str]) -> None:
        paths = {path for path in paths if path}
        if not paths:
            return
        # Media is content-addressed and shared. Re-check references under the
        # write lock, so a concurrent upload of the same bytes keeps its file.
        with connect(self.library_path) as conn:
            conn.execute("BEGIN IMMEDIATE")
            for rel_path in sorted(paths):
                if conn.execute(
                    """SELECT 1 FROM images
                       WHERE original_path=? OR thumb_path=? OR preview_path=?
                       LIMIT 1""",
                    (rel_path, rel_path, rel_path),
                ).fetchone() is not None:
                    continue
                file_path = self._safe_library_file(rel_path)
                if not file_path or not file_path.is_file():
                    continue
                with suppress(OSError):
                    file_path.unlink()
            conn.commit()

    def delete_item(self, item_id: str) -> ItemDetail:
        # Keep rows, relationships and media intact until an explicit purge.
        with connect(self.library_path) as conn:
            if conn.execute("SELECT 1 FROM items WHERE id=?", (item_id,)).fetchone() is None:
                raise KeyError(item_id)
            conn.execute("UPDATE items SET deleted_at=COALESCE(deleted_at, ?) WHERE id=?", (now(), item_id))
            conn.commit()
        return self.get_item(item_id, include_trashed=True)

    def restore_item(self, item_id: str) -> ItemDetail:
        with connect(self.library_path) as conn:
            if conn.execute("SELECT 1 FROM items WHERE id=?", (item_id,)).fetchone() is None:
                raise KeyError(item_id)
            conn.execute("UPDATE items SET deleted_at=NULL WHERE id=?", (item_id,))
            self.rebuild_search(conn, item_id)
            conn.commit()
        return self.get_item(item_id)

    def purge_item(self, item_id: str, *, require_trashed: bool = True) -> ItemDetail:
        # The bypass is only for compensating a newly-created incomplete item.
        # User-facing permanent deletion removes records, not shared media files:
        # another upload may have stored the same bytes before adding its row.
        detail = self.get_item(item_id, include_trashed=True)
        if require_trashed and detail.deleted_at is None:
            raise ValueError("Move this item to the recycle bin before permanently deleting it")
        candidate_paths = {
            path
            for image in detail.images
            for path in (image.original_path, image.thumb_path, image.preview_path)
            if path
        } if not require_trashed else set()
        with connect(self.library_path) as conn:
            # Serialize the final state check with restore before any deletion.
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute("SELECT deleted_at FROM items WHERE id=?", (item_id,)).fetchone()
            if row is None:
                raise KeyError(item_id)
            if require_trashed and row["deleted_at"] is None:
                raise ValueError("Item is no longer in the recycle bin")
            conn.execute("DELETE FROM item_search WHERE item_id=?", (item_id,))
            conn.execute("DELETE FROM items WHERE id=?", (item_id,))
            self.delete_empty_clusters(conn)
            still_used = set()
            for rel_path in candidate_paths:
                row = conn.execute(
                    """SELECT 1 FROM images
                       WHERE original_path=? OR thumb_path=? OR preview_path=?
                       LIMIT 1""",
                    (rel_path, rel_path, rel_path),
                ).fetchone()
                if row is not None:
                    still_used.add(rel_path)
            conn.commit()
        if not require_trashed:
            self._remove_unreferenced_media_files(candidate_paths - still_used)
        return detail

    def toggle_favorite(self, item_id: str) -> ItemDetail:
        with connect(self.library_path) as conn:
            conn.execute("BEGIN IMMEDIATE")
            updated = conn.execute(
                "UPDATE items SET favorite=NOT favorite, updated_at=? WHERE id=? AND deleted_at IS NULL",
                (now(), item_id),
            )
            if not updated.rowcount:
                raise KeyError(item_id)
            return self.get_item_in_transaction(conn, item_id)

    def add_image(self, item_id: str, image: StoredImageInput) -> ImageRecord:
        with connect(self.library_path) as conn:
            iid = self.add_image_in_transaction(conn, item_id, image)
            conn.commit()
        return self._image_by_id(iid)

    def add_image_in_transaction(self, conn, item_id: str, image: StoredImageInput) -> str:
        if not conn.in_transaction:
            # Take the write lock before checking files, so cleanup cannot remove
            # a shared content-addressed original between the check and INSERT.
            conn.execute("BEGIN IMMEDIATE")
        if conn.execute("SELECT 1 FROM items WHERE id=? AND deleted_at IS NULL", (item_id,)).fetchone() is None:
            raise KeyError(item_id)
        if image.role not in {"result_image", "reference_image"}:
            raise ValueError("Invalid image role")
        # The same JPEG can have different original suffixes while sharing
        # both derivatives. Check each declared file under the writer lock.
        paths = [image.original_path]
        paths.extend(path for path in (image.thumb_path, image.preview_path) if path is not None)
        for path in paths:
            resolved = self._safe_library_file(path)
            if resolved is None:
                raise ValueError("Image path must be inside the library media folders")
            if image.file_sha256 and not resolved.is_file():
                raise ItemImageFileMissing("Image file is missing. Retry saving the image.")
        iid = new_id("img")
        ts = now()
        order = conn.execute("SELECT COALESCE(MAX(sort_order),-1)+1 FROM images WHERE item_id=?", (item_id,)).fetchone()[0]
        conn.execute("""INSERT INTO images(id,item_id,original_path,thumb_path,preview_path,remote_url,width,height,file_sha256,generation_provider,generation_model,role,sort_order,created_at)
            VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)""", (iid,item_id,image.original_path,image.thumb_path,image.preview_path,image.remote_url,image.width,image.height,image.file_sha256,image.generation_provider,image.generation_model,image.role,order,ts))
        return iid

    def _cluster_from_row(self, row) -> ClusterRecord | None:
        if not row or not row["cluster_id"]: return None
        return ClusterRecord(id=row["cluster_id"], name=row["cluster_name"], names=self._cluster_names_from_row(row), description=row["cluster_description"], sort_order=row["cluster_sort_order"] or 0)

    def _image_by_id(self, image_id: str) -> ImageRecord:
        with connect(self.library_path) as conn:
            row = conn.execute("SELECT * FROM images WHERE id=?", (image_id,)).fetchone()
            if row is None:
                raise KeyError(image_id)
            return ImageRecord(**dict(row))

    def get_image(self, image_id: str, *, include_trashed: bool = False) -> ImageRecord:
        image = self._image_by_id(image_id)
        self.get_item(image.item_id, include_trashed=include_trashed)
        return image

    def update_images(self, item_id: str, payload: ItemImagesUpdate) -> ItemDetail:
        return self.update_item(item_id, payload.item_update or ItemUpdate(), image_edit=payload)

    def _apply_image_edit(self, conn, item_id: str, payload: ItemImagesUpdate) -> set[str]:
        image_ids = [image.id for image in payload.images]
        image_id_set = set(image_ids)
        if len(image_ids) != len(image_id_set):
            raise ValueError("Image ids must be unique")
        if not any(image.role == "result_image" for image in payload.images):
            raise ValueError("An item must keep at least one result image")

        # Use the same role-first order as GET. An appended image need not
        # advance items.updated_at, so a timestamp is not an adequate guard.
        existing = self._images(conn, item_id)
        current = [(image.id, image.role) for image in existing]
        existing_ids = {image.id for image in existing}
        if payload.expected_images is not None:
            if [(image.id, image.role) for image in payload.expected_images] != current:
                raise ItemImagesConflict("The item images changed. Reload the list and review your edits.")
        if image_id_set - existing_ids:
            raise ValueError("Image does not belong to this item")
        if payload.expected_images is None:
            # Old clients cannot express the difference between an explicit
            # removal and an unseen concurrent addition. Permit only a no-op.
            if ([(image.id, image.role) for image in payload.images] == current
                    and not payload.removed_ids and payload.item_update is None):
                return set()
            raise ItemImagesConflict("Reload the editor before changing item images.")
        removed = existing_ids - image_id_set
        if set(payload.removed_ids) != removed or len(payload.removed_ids) != len(removed):
            raise ItemImagesConflict("Only explicitly removed images may be omitted.")
        conn.executemany(
            "UPDATE images SET role=?, sort_order=? WHERE id=? AND item_id=?",
            [(image.role, position, image.id, item_id) for position, image in enumerate(payload.images)],
        )
        conn.executemany("DELETE FROM images WHERE id=? AND item_id=?",
                         [(image_id, item_id) for image_id in removed])
        conn.execute("UPDATE items SET updated_at=? WHERE id=?", (now(), item_id))
        # File cleanup runs only after commit and rechecks all shared paths
        # under a new write lock, including uploads since the edit committed.
        return {path for image in existing if image.id in removed
                for path in (image.original_path, image.thumb_path, image.preview_path) if path}

    def _tags(self, conn, item_id: str) -> list[TagRecord]:
        rows = conn.execute("SELECT t.id,t.name,t.kind,0 as count FROM tags t JOIN item_tags it ON it.tag_id=t.id WHERE it.item_id=? ORDER BY t.name", (item_id,)).fetchall()
        return [TagRecord(**dict(r)) for r in rows]

    def _prompts(self, conn, item_id: str) -> list[PromptRecord]:
        rows = conn.execute(f"SELECT * FROM prompts WHERE item_id=? ORDER BY {_PROMPT_ORDER}", (item_id,))
        return [self._prompt_from_row(row) for row in rows]

    def _prompt_from_row(self, row) -> PromptRecord:
        data = dict(row)
        provenance = data.get("provenance")
        if isinstance(provenance, str) and provenance.strip():
            try:
                data["provenance"] = sanitize_structured_credentials(
                    json.loads(provenance),
                    redact_image_data=True,
                )
            except json.JSONDecodeError:
                data["provenance"] = {}
        else:
            data["provenance"] = {}
        data["is_primary"] = bool(data.get("is_primary"))
        data["is_original"] = bool(data.get("is_original"))
        return PromptRecord(**data)

    def _images(self, conn, item_id: str) -> list[ImageRecord]:
        rows = conn.execute(f"SELECT * FROM images WHERE item_id=? ORDER BY {_IMAGE_ORDER}", (item_id,))
        return [ImageRecord(**dict(row)) for row in rows]

    def _summary_from_row(self, row, *, prompts: list[PromptRecord], tags: list[TagRecord],
                          first_image: ImageRecord | None) -> ItemSummary:
        return ItemSummary(
            id=row["id"], title=row["title"], slug=row["slug"], model=row["model"],
            source_name=row["source_name"], source_url=row["source_url"], cluster=self._cluster_from_row(row),
            tags=tags, prompts=prompts, prompt_snippet=prompts[0].text[:220] if prompts else None,
            first_image=first_image, rating=row["rating"], favorite=bool(row["favorite"]),
            archived=bool(row["archived"]), deleted_at=row["deleted_at"],
            updated_at=row["updated_at"], created_at=row["created_at"],
        )

    def _list_summaries(self, conn, rows) -> list[ItemSummary]:
        summaries = []
        for start in range(0, len(rows), _SUMMARY_BATCH_SIZE):
            batch = rows[start:start + _SUMMARY_BATCH_SIZE]
            ids = [row["id"] for row in batch]
            placeholders = ",".join("?" for _ in ids)
            prompts = {item_id: [] for item_id in ids}
            tags = {item_id: [] for item_id in ids}
            for row in conn.execute(f"""SELECT * FROM prompts WHERE item_id IN ({placeholders})
                    ORDER BY item_id, {_PROMPT_ORDER}""", ids):
                prompts[row["item_id"]].append(self._prompt_from_row(row))
            for row in conn.execute(f"""SELECT it.item_id, t.id, t.name, t.kind
                    FROM item_tags it JOIN tags t ON t.id=it.tag_id
                    WHERE it.item_id IN ({placeholders}) ORDER BY it.item_id, t.name""", ids):
                tags[row["item_id"]].append(TagRecord(id=row["id"], name=row["name"], kind=row["kind"], count=0))

            # Rank only this page's image keys, then fetch the full first image for each item.
            first_images = {}
            for row in conn.execute(f"""SELECT img.* FROM images img JOIN (
                        SELECT rowid AS image_rowid,
                               ROW_NUMBER() OVER (PARTITION BY item_id ORDER BY {_IMAGE_ORDER}) AS position
                        FROM images WHERE item_id IN ({placeholders})
                    ) ranked ON ranked.image_rowid=img.rowid WHERE ranked.position=1""", ids):
                first_images[row["item_id"]] = ImageRecord(**dict(row))
            for row in batch:
                item_id = row["id"]
                summaries.append(self._summary_from_row(
                    row, prompts=prompts[item_id], tags=tags[item_id], first_image=first_images.get(item_id),
                ))
        return summaries

    def get_item(self, item_id: str, *, include_trashed: bool = False) -> ItemDetail:
        with connect(self.library_path) as conn:
            conn.execute("BEGIN")  # Keep the item, images, prompts and tags on one read snapshot.
            return self.get_item_in_transaction(conn, item_id, include_trashed=include_trashed)

    def get_item_in_transaction(self, conn, item_id: str, *, include_trashed: bool = False) -> ItemDetail:
        row = conn.execute("""SELECT i.*, c.id cluster_id, c.name cluster_name, c.names cluster_names, c.description cluster_description, c.sort_order cluster_sort_order FROM items i LEFT JOIN clusters c ON c.id=i.cluster_id WHERE i.id=?""", (item_id,)).fetchone()
        if not row or (row["deleted_at"] is not None and not include_trashed): raise KeyError(item_id)
        images = self._images(conn, item_id)
        summary = self._summary_from_row(
            row, prompts=self._prompts(conn, item_id), tags=self._tags(conn, item_id),
            first_image=images[0] if images else None,
        )
        return ItemDetail(**summary.model_dump(), images=images, notes=row["notes"], author=row["author"])

    @staticmethod
    def _date_filter_window(value: str) -> tuple[str, str | None]:
        current = datetime.now(timezone.utc)
        today = current.replace(hour=0, minute=0, second=0, microsecond=0)
        if value == "today":
            return today.isoformat(), None
        if value == "yesterday":
            return (today - timedelta(days=1)).isoformat(), today.isoformat()
        days = 7 if value == "7d" else 30
        return (current - timedelta(days=days)).isoformat(), None

    @classmethod
    def item_filter_sql(cls, *, q: str | None = None, cluster: str | None = None, tag: str | None = None,
                        favorite: bool | None = None, archived: bool | None = False,
                        trashed: bool = False) -> tuple[str, list[object]]:
        """Shared WHERE clause for items i joined to clusters c."""
        parsed_query = parse_item_search_query(q or "")
        if parsed_query.archived is not None:
            archived = parsed_query.archived
        where=["i.deleted_at IS NOT NULL" if trashed else "i.deleted_at IS NULL"]; params=[]
        if trashed: archived = None
        if archived is not None: where.append("i.archived=?"); params.append(int(archived))
        if cluster:
            # Most cards are visible. Without ANALYZE, SQLite can prefer
            # scanning every unarchived item to using the cluster index.
            if not trashed and archived is False:
                where = [f"likely({condition})" for condition in where]
            where.append("(i.cluster_id=? OR i.cluster_id=(SELECT id FROM clusters WHERE name=?))")
            params += [cluster, cluster]
        if tag:
            where.append("""EXISTS (SELECT 1 FROM item_tags it WHERE it.item_id=i.id
                AND it.tag_id IN (SELECT id FROM tags WHERE id=? OR name=?))""")
            params += [tag, tag]
        if favorite is not None: where.append("i.favorite=?"); params.append(int(favorite))
        if parsed_query.favorite is not None: where.append("i.favorite=?"); params.append(int(parsed_query.favorite))
        if parsed_query.created:
            start, end = cls._date_filter_window(parsed_query.created)
            where.append("i.created_at>=?"); params.append(start)
            if end: where.append("i.created_at<?"); params.append(end)
        if parsed_query.updated:
            start, end = cls._date_filter_window(parsed_query.updated)
            where.append("i.updated_at>=?"); params.append(start)
            if end: where.append("i.updated_at<?"); params.append(end)
        # For narrow views probe the item's own tag index instead of scanning
        # the entire link table. The CAST keeps a broad LIKE from expanding
        # into one item_id + tag_id lookup per matching tag per item.
        if cluster or tag or archived or trashed or favorite or parsed_query.favorite or parsed_query.collections:
            tag_match = """EXISTS (SELECT 1 FROM item_tags it WHERE it.item_id=i.id
                AND CAST(it.tag_id AS TEXT) IN (SELECT id FROM tags WHERE name LIKE ?))"""
        else:
            tag_match = """i.id IN (SELECT item_id FROM item_tags
                WHERE tag_id IN (SELECT id FROM tags WHERE name LIKE ?))"""
        for tag_filter in parsed_query.tags:
            where.append(tag_match)
            params.append(f"%{tag_filter}%")
        for collection_filter in parsed_query.collections:
            where.append("c.name LIKE ?")
            params.append(f"%{collection_filter}%")
        for model_filter in parsed_query.models:
            where.append("i.model LIKE ?")
            params.append(f"%{model_filter}%")
        for source_filter in parsed_query.sources:
            where.append("(i.source_name LIKE ? OR i.source_url LIKE ?)")
            params += [f"%{source_filter}%", f"%{source_filter}%"]
        for has_filter in parsed_query.has:
            if has_filter == "image":
                where.append("EXISTS (SELECT 1 FROM images img WHERE img.item_id=i.id)")
            elif has_filter == "result":
                where.append("EXISTS (SELECT 1 FROM images img WHERE img.item_id=i.id AND img.role='result_image')")
            elif has_filter == "reference":
                where.append("EXISTS (SELECT 1 FROM images img WHERE img.item_id=i.id AND img.role='reference_image')")
            elif has_filter == "prompt":
                where.append("EXISTS (SELECT 1 FROM prompts p WHERE p.item_id=i.id AND p.text!='')")
        if parsed_query.keyword:
            tokens = re.findall(r"[\w\u4e00-\u9fff]+", parsed_query.keyword)
            like = f"%{parsed_query.keyword}%"
            # Keep the substring fallback for partial words and unindexed items.
            # Test each relation independently, without multiplying prompts by tags.
            matches = []
            if tokens:
                matches.append("i.id IN (SELECT item_id FROM item_search WHERE item_search MATCH ?)")
                # Input is plain text. FTS operators such as OR are also valid search words.
                params.append(' '.join(f'"{part}"*' for part in tokens))
            matches.extend([
                "i.title LIKE ?", "c.name LIKE ?", "i.notes LIKE ?",
                "EXISTS (SELECT 1 FROM prompts p WHERE p.item_id=i.id AND p.text LIKE ?)",
                tag_match,
            ])
            where.append("(" + " OR ".join(matches) + ")")
            params += [like] * 5
        return "WHERE " + " AND ".join(where), params

    def list_item_choices(self, *, limit: int, offset: int) -> dict:
        """The Gallery destination picker only displays active item titles."""
        where, params = self.item_filter_sql()
        with connect(self.library_path) as conn:
            conn.execute("BEGIN")
            total = conn.execute(f"SELECT COUNT(*) FROM items i {where}", params).fetchone()[0]
            # Equal counts can hide a swap on an earlier page. Stream the ordered
            # prefix in this snapshot and return only the next page of choices.
            rows = conn.execute(
                f"SELECT i.id, i.title FROM items i {where} ORDER BY i.updated_at DESC, i.id ASC LIMIT ?",
                [*params, min(total, offset + limit)],
            )
            digest = hashlib.sha256()
            for row in islice(rows, min(total, offset)):
                digest.update(json.dumps(tuple(row), ensure_ascii=False).encode())
            previous = digest.hexdigest()
            items = []
            for row in rows:
                digest.update(json.dumps(tuple(row), ensure_ascii=False).encode())
                items.append(dict(row))
            return {"items": items, "total": total, "previous": previous, "through": digest.hexdigest()}

    def list_items(self, q: str | None=None, cluster: str | None=None, tag: str | None=None, favorite: bool | None=None, archived: bool | None=False, sort: str="updated_desc", limit: int=100, offset: int=0, trashed: bool=False) -> ItemList:
        where_sql, params = self.item_filter_sql(
            q=q, cluster=cluster, tag=tag, favorite=favorite, archived=archived, trashed=trashed,
        )
        order = {
            "created_desc": "i.created_at DESC", "created_asc": "i.created_at ASC",
            "title_asc": "i.title COLLATE NOCASE ASC", "title_desc": "i.title COLLATE NOCASE DESC",
            "source_asc": "i.source_name COLLATE NOCASE ASC", "model_asc": "i.model COLLATE NOCASE ASC",
            "rating_desc": "i.rating DESC, i.updated_at DESC",
        }.get(sort, "i.updated_at DESC")
        matches = f"FROM items i LEFT JOIN clusters c ON c.id=i.cluster_id {where_sql}"
        with connect(self.library_path) as conn:
            if limit == 0:
                # Only free-text and structured search can reference the joined cluster name.
                source = matches if q else f"FROM items i {where_sql}"
                total = conn.execute(f"SELECT COUNT(*) {source}", params).fetchone()[0]
                return ItemList(items=[], total=total, limit=limit, offset=offset)
            conn.execute("BEGIN")  # The page and its related rows must share one snapshot.
            # Each item has at most one cluster. Count matches once, sort only keys,
            # then load summary fields for the requested page.
            rows = conn.execute(f"""
                WITH page AS (
                    SELECT i.rowid AS item_rowid, COUNT(*) OVER () AS total {matches}
                    ORDER BY {order}, i.id ASC LIMIT ? OFFSET ?
                )
                SELECT page.total, i.id, i.title, i.slug, i.model, i.source_name, i.source_url,
                       i.rating, i.favorite, i.archived, i.deleted_at, i.updated_at, i.created_at,
                       c.id AS cluster_id, c.name AS cluster_name, c.names AS cluster_names,
                       c.description AS cluster_description, c.sort_order AS cluster_sort_order
                FROM page JOIN items i ON i.rowid=page.item_rowid
                LEFT JOIN clusters c ON c.id=i.cluster_id
                ORDER BY {order}, i.id ASC
            """, (*params, limit, offset)).fetchall()
            total = rows[0]["total"] if rows else 0
            if not rows and offset > 0:
                # An empty page past the end carries no window count.
                total = conn.execute(f"SELECT COUNT(*) {matches}", params).fetchone()[0]
            return ItemList(items=self._list_summaries(conn, rows), total=total, limit=limit, offset=offset)

    def list_clusters(self) -> list[ClusterRecord]:
        with connect(self.library_path) as conn:
            conn.execute("BEGIN")
            rows = conn.execute("""
                SELECT c.*, visible.count FROM clusters c JOIN (
                    SELECT cluster_id, COUNT(*) AS count FROM items
                    WHERE archived=0 AND deleted_at IS NULL AND cluster_id IS NOT NULL
                    GROUP BY cluster_id
                ) visible ON visible.cluster_id=c.id
                ORDER BY c.sort_order, c.name
            """)
            clusters = {
                r["id"]: ClusterRecord(
                    id=r["id"],
                    name=r["name"],
                    names=self._cluster_names_from_row(r),
                    description=r["description"],
                    sort_order=r["sort_order"],
                    count=r["count"],
                ) for r in rows
            }
            if not clusters:
                return []
            # Use the detail view's first image, including its tie-breaker. Rank
            # cards, not images, so one card can fill only one of the four slots.
            previews = conn.execute(f"""
                WITH ranked AS (
                    SELECT i.cluster_id, i.id AS item_id,
                           COALESCE(NULLIF(img.thumb_path,''), NULLIF(img.preview_path,''), img.original_path) AS preview_path,
                           ROW_NUMBER() OVER (
                               PARTITION BY i.cluster_id
                               ORDER BY CASE img.role WHEN 'result_image' THEN 0 ELSE 1 END,
                                        img.sort_order, i.rowid
                           ) AS position
                    FROM items i JOIN images img ON img.rowid=(
                        SELECT rowid FROM images WHERE item_id=i.id ORDER BY {_IMAGE_ORDER} LIMIT 1
                    )
                    WHERE i.archived=0 AND i.deleted_at IS NULL AND i.cluster_id IS NOT NULL
                )
                SELECT cluster_id, item_id, preview_path FROM ranked
                WHERE position<=4 ORDER BY cluster_id, position
            """)
            for row in previews:
                cluster = clusters.get(row["cluster_id"])
                if cluster and row["preview_path"]:
                    cluster.preview_images.append(row["preview_path"])
                    cluster.preview_item_ids.append(row["item_id"])
            return list(clusters.values())

    def list_tags(self) -> list[TagRecord]:
        with connect(self.library_path) as conn:
            rows = conn.execute("""
                WITH counts AS (
                    SELECT it.tag_id, COUNT(*) AS count FROM items i JOIN item_tags it ON it.item_id=i.id
                    WHERE i.archived=0 AND i.deleted_at IS NULL GROUP BY it.tag_id
                )
                SELECT t.id, t.name, t.kind, COALESCE(counts.count,0) AS count
                FROM tags t LEFT JOIN counts ON counts.tag_id=t.id ORDER BY t.name
            """)
            return [TagRecord(**dict(r)) for r in rows]

    def rebuild_search(self, conn, item_id: str):
        conn.execute("DELETE FROM item_search WHERE item_id=?", (item_id,))
        row = conn.execute("SELECT i.title,i.source_name,i.source_url,i.notes,c.name cluster FROM items i LEFT JOIN clusters c ON c.id=i.cluster_id WHERE i.id=?", (item_id,)).fetchone()
        if not row: return
        prompts = "\n".join(r[0] for r in conn.execute("SELECT text FROM prompts WHERE item_id=?", (item_id,)).fetchall())
        tags = " ".join(r[0] for r in conn.execute("SELECT t.name FROM tags t JOIN item_tags it ON it.tag_id=t.id WHERE it.item_id=?", (item_id,)).fetchall())
        source = " ".join(x or "" for x in (row["source_name"], row["source_url"]))
        conn.execute("INSERT INTO item_search(item_id,title,prompts,tags,cluster,source,notes) VALUES(?,?,?,?,?,?,?)", (item_id,row["title"],prompts,tags,row["cluster"] or "",source,row["notes"] or ""))
