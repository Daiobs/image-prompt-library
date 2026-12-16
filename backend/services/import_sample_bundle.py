from __future__ import annotations

import argparse
import hashlib
import json
import tempfile
from pathlib import Path
from typing import Any

from backend.config import resolve_library_storage_path
from backend.db import connect
from backend.repositories import ItemRepository, StoredImageInput, new_id, now, slugify
from backend.schemas import ImportResult, ItemCreate, ItemDetail, PromptIn
from backend.services.image_store import _file_sha256, store_image
from backend.services.library_cleanup import publish_missing_media


_SAMPLE_REVISION = "sample_bundle_sha256"


def _clean_text(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _load_manifest(path: Path) -> dict[str, Any]:
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError("Sample manifest must be a JSON object")
    if data.get("schema_version") not in {1, 2}:
        raise ValueError("Unsupported sample manifest schema_version")
    if not isinstance(data.get("items"), list):
        raise ValueError("Sample manifest must contain an items list")
    if not isinstance(data.get("collections"), list):
        raise ValueError("Sample manifest must contain a collections list")
    return data


def _collections_by_id(manifest: dict[str, Any]) -> dict[str, dict[str, Any]]:
    collections: dict[str, dict[str, Any]] = {}
    for collection in manifest.get("collections", []):
        if not isinstance(collection, dict):
            continue
        cid = _clean_text(collection.get("id"))
        if cid:
            collections[cid] = collection
    return collections


def _collection_name(collection: dict[str, Any] | None, language: str) -> str:
    if not collection:
        return "Sample prompts"
    names = collection.get("names") if isinstance(collection.get("names"), dict) else {}
    return (
        _clean_text(names.get(language))
        or _clean_text(names.get("en"))
        or _clean_text(collection.get("name"))
        or "Sample prompts"
    )


def _collection_names(collection: dict[str, Any] | None) -> dict[str, str]:
    if not collection:
        return {}
    names = collection.get("names") if isinstance(collection.get("names"), dict) else {}
    out = {str(key): str(value).strip() for key, value in names.items() if str(value).strip()}
    fallback = _clean_text(collection.get("name"))
    if fallback and not out:
        out["en"] = fallback
    return out


def _prompts(item: dict[str, Any]) -> list[PromptIn]:
    prompts: list[PromptIn] = []
    for index, prompt in enumerate(item.get("prompts", [])):
        if not isinstance(prompt, dict):
            continue
        language = _clean_text(prompt.get("language")) or "en"
        text = _clean_text(prompt.get("text"))
        if not text:
            continue
        provenance = prompt.get("provenance") if isinstance(prompt.get("provenance"), dict) else {}
        prompts.append(PromptIn(
            language=language,
            text=text,
            is_primary=bool(prompt.get("is_primary", index == 0)),
            is_original=bool(prompt.get("is_original")),
            provenance=provenance,
        ))
    if not prompts:
        title = _clean_text(item.get("title")) or "Untitled sample prompt"
        prompts.append(PromptIn(
            language="en",
            text=title,
            is_primary=True,
            is_original=True,
            provenance={"kind": "manual", "source_language": "en", "derived_from": None, "method": None},
        ))
    if not any(prompt.is_primary for prompt in prompts):
        prompts[0].is_primary = True
    if not any(prompt.is_original for prompt in prompts):
        prompts[0].is_original = True
    original_language = next(prompt.language for prompt in prompts if prompt.is_original)
    original_seen = False
    for prompt in prompts:
        if prompt.is_original and not original_seen:
            original_seen = True
            prompt.provenance = {
                **prompt.provenance,
                "kind": prompt.provenance.get("kind") or "source",
                "source_language": prompt.provenance.get("source_language") or prompt.language,
                "derived_from": prompt.provenance.get("derived_from"),
                "method": prompt.provenance.get("method"),
            }
        else:
            prompt.is_original = False
            prompt.provenance = {
                **prompt.provenance,
                "kind": prompt.provenance.get("kind") or "manual",
                "source_language": prompt.provenance.get("source_language") or original_language,
                "derived_from": prompt.provenance.get("derived_from") or original_language,
                "method": prompt.provenance.get("method"),
            }
    return prompts


def _sample_revision(item: ItemDetail, manifest_id: str, entry_id: str) -> str:
    """Fingerprint the stored, sanitized content, independent of generated IDs and dates."""
    fields = item.model_dump(include={
        "slug", "title", "model", "source_name", "source_url", "author", "notes", "rating", "favorite", "archived",
    })
    fields["collection"] = item.cluster.name if item.cluster else None
    fields["tags"] = [tag.name for tag in item.tags]
    fields["images"] = [(image.file_sha256, image.role, image.sort_order) for image in item.images]
    fields["prompts"] = [prompt.model_dump(include=set(PromptIn.model_fields)) for prompt in item.prompts]
    for prompt in fields["prompts"]:
        if prompt["is_original"]:
            prompt["provenance"].pop(_SAMPLE_REVISION, None)
    encoded = json.dumps([manifest_id, entry_id, fields], sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def _refresh_sample(conn, repo: ItemRepository, item_id: str, payload: ItemCreate) -> None:
    timestamp = now()
    conn.execute(
        """UPDATE items SET title=?, model=?, source_name=?, source_url=?, author=?, notes=?, updated_at=?
           WHERE id=?""",
        (payload.title, payload.model, payload.source_name, payload.source_url, payload.author,
         payload.notes, timestamp, item_id),
    )
    # Like preserve_prompts on creation, keep exactly the languages supplied.
    conn.execute("DELETE FROM prompts WHERE item_id=?", (item_id,))
    for index, prompt in enumerate(payload.prompts):
        repo._insert_prompt(conn, item_id, prompt, prompt.is_primary or index == 0, timestamp)
    repo.rebuild_search(conn, item_id)


def _notes(manifest: dict[str, Any], item: dict[str, Any]) -> str:
    source = manifest.get("source") if isinstance(manifest.get("source"), dict) else {}
    manifest_id = _clean_text(manifest.get("id")) or "sample-data"
    source_name = _clean_text(item.get("source_name")) or _clean_text(source.get("name"))
    license_name = _clean_text(item.get("license")) or _clean_text(source.get("license"))
    if source_name and license_name:
        return f"Sample demo item from {source_name} ({license_name}); preserve attribution when publishing screenshots or fixtures. Manifest: {manifest_id}."
    if license_name:
        return f"Sample demo item ({license_name}); preserve attribution when publishing screenshots or fixtures. Manifest: {manifest_id}."
    return f"Sample demo item. Manifest: {manifest_id}."


def _sample_asset(asset_root: Path, item: dict[str, Any], slug: str, log: list[str]) -> Path | None:
    image_value = _clean_text(item.get("image"))
    if not image_value:
        log.append(f"Missing image field for {slug}")
        return None
    image_path = (asset_root / image_value).resolve()
    if not image_path.is_relative_to(asset_root):
        log.append(f"Image path escapes sample asset root for {slug}: {image_value}")
        return None
    if not image_path.is_file():
        log.append(f"Missing image for {slug}: {image_value}")
        return None
    return image_path


def _store_sample(library: Path, image_path: Path) -> StoredImageInput:
    # Even distinct slugs can share an original or just its derivatives.
    with tempfile.TemporaryDirectory(dir=library) as staging:
        stored = store_image(staging, image_path.read_bytes(), image_path.name)
        for relative in (stored.original_path, stored.thumb_path, stored.preview_path):
            target = resolve_library_storage_path(library, relative)
            if target != library.resolve() / relative:
                raise ValueError("Sample media destination is redirected")
            added = publish_missing_media(Path(staging) / relative, target)
            if not added and relative == stored.original_path and _file_sha256(target) != stored.file_sha256:
                raise ValueError("Existing original does not match the sample image")
        return StoredImageInput(**vars(stored))


def _install_sample(repo: ItemRepository, manifest: dict, item: dict, collection: dict | None,
                    asset_root: Path, log: list[str]) -> tuple[int, int]:
    manifest_id = _clean_text(manifest.get("id"))
    title = _clean_text(item.get("title")) or "Untitled sample prompt"
    slug = slugify(_clean_text(item.get("slug")) or _clean_text(item.get("id")) or title)
    entry_id = _clean_text(item.get("id")) or slug
    language = _clean_text(manifest.get("language")) or "en"
    source_name = _clean_text((manifest.get("source") or {}).get("name"))
    with connect(repo.library_path) as conn:
        # Check ownership and edits under the same writer lock as the refresh.
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute("SELECT id,deleted_at,imported_at FROM items WHERE slug=?", (slug,)).fetchone()
        existing = None
        if row:
            if row["deleted_at"] is not None:
                log.append(f"Skipped trashed sample {slug}")
                return 0, 0
            existing = repo.get_item_in_transaction(conn, row["id"])
            original = next((p for p in existing.prompts if p.is_original), None)
            if (not row["imported_at"] or not manifest_id or not original
                    or original.provenance.get(_SAMPLE_REVISION) != _sample_revision(existing, manifest_id, entry_id)):
                # A slug, attribution note or imported_at alone cannot prove that
                # this is an unchanged sample, including for older installations.
                log.append(f"Skipped local or modified item {slug}")
                return 0, 0

        payload = ItemCreate(
            title=title, slug=slug, model=_clean_text(item.get("model")) or "GPT Image 2 sample",
            cluster_name=_collection_name(collection, language),
            tags=list(dict.fromkeys(str(tag).strip() for tag in item.get("tags", []) if str(tag).strip())),
            prompts=_prompts(item),
            source_name=_clean_text(item.get("source_name")) or source_name,
            source_url=_clean_text(item.get("source_url")),
            author=_clean_text(item.get("author")) or source_name,
            notes=_notes(manifest, item),
        )
        if row:
            item_id = row["id"]
            _refresh_sample(conn, repo, item_id, payload)
        else:
            known_cluster = conn.execute("SELECT 1 FROM clusters WHERE name=?", (payload.cluster_name,)).fetchone()
            item_id = repo.create_item_in_transaction(conn, payload, imported=True, preserve_prompts=True)
            names = _collection_names(collection)
            if names and not known_cluster:
                conn.execute("UPDATE clusters SET names=? WHERE name=?",
                             (json.dumps(names, ensure_ascii=False), payload.cluster_name))

        added_image = 0
        if existing is None or not existing.images:
            image_path = _sample_asset(asset_root, item, slug, log)
            if image_path:
                repo.add_image_in_transaction(conn, item_id, _store_sample(repo.library_path, image_path))
                added_image = 1

        if manifest_id:
            saved = repo.get_item_in_transaction(conn, item_id)
            original = next(p for p in saved.prompts if p.is_original)
            provenance = {**original.provenance, _SAMPLE_REVISION: _sample_revision(saved, manifest_id, entry_id)}
            conn.execute("UPDATE prompts SET provenance=? WHERE id=?",
                         (json.dumps(provenance, ensure_ascii=False), original.id))
        return int(row is None), added_image


def import_sample_bundle(manifest_path: Path | str, assets_dir: Path | str, library: Path | str) -> ImportResult:
    manifest_file = Path(manifest_path).resolve()
    asset_root = Path(assets_dir).resolve()
    library_path = Path(library)
    manifest = _load_manifest(manifest_file)
    collections = _collections_by_id(manifest)

    repo = ItemRepository(library_path)
    batch_id = new_id("imp")
    item_count = 0
    image_count = 0
    log: list[str] = []

    with connect(library_path) as conn:
        conn.execute(
            "INSERT INTO imports(id,source_name,source_path,status,started_at,log) VALUES(?,?,?,?,?,?)",
            (batch_id, "sample-data", str(manifest_file), "running", now(), ""),
        )

    status = "failed"
    try:
        for item in manifest["items"]:
            if not isinstance(item, dict):
                continue
            collection = collections.get(_clean_text(item.get("collection_id")) or "")
            added, images = _install_sample(repo, manifest, item, collection, asset_root, log)
            item_count += added
            image_count += images
        status = "completed"
    finally:
        with connect(library_path) as conn:
            conn.execute(
                "UPDATE imports SET status=?, item_count=?, image_count=?, finished_at=?, log=? WHERE id=?",
                (status, item_count, image_count, now(), "\n".join(log), batch_id),
            )
    return ImportResult(id=batch_id, item_count=item_count, image_count=image_count, status=status, log="\n".join(log))


def main() -> None:
    parser = argparse.ArgumentParser(description="Install a curated Image Prompt Library sample-data manifest into a local library.")
    parser.add_argument("--manifest", required=True, help="Path to sample-data manifest JSON")
    parser.add_argument("--assets", required=True, help="Directory containing sample image assets referenced by the manifest")
    parser.add_argument("--library", default="library", help="Image Prompt Library data path")
    args = parser.parse_args()
    print(import_sample_bundle(args.manifest, args.assets, args.library).model_dump_json(indent=2))


if __name__ == "__main__":
    main()
