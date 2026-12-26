"""Stateless validation of the page already held by an open Gallery.

Only completed, row-local projections may be reused. A revision is an opaque
cache hint scoped to one process, library, filter and offset, never a job
identity, permission, or proof of a successful generation.
"""
from __future__ import annotations

import hashlib
import json
import re
import secrets

from backend.services.generation_retry_lineage import PARENT


_KEY = secrets.token_bytes(32)


def _stable(row):
    if row["status"] not in ("succeeded", "accepted"):
        return False  # Live progress, errors and on-disk recovery can change independently.
    try:
        metadata = json.loads(row["metadata"] or "{}")
    except (TypeError, ValueError):
        return False
    # A retry's eligibility may change when its parent changes off-page.
    return isinstance(metadata, dict) and PARENT not in metadata


def gallery_delta(rows, *, revision, library, status, statuses, source_item_id, offset):
    """Return the new revision, optional reconstruction order and rows to project.

    Check the complete cached prefix even when loading more. A changed field
    invalidates it even if the writer did not bump updated_at. No history,
    credentials or client-controlled job lists are stored between reads.
    """
    previous = re.fullmatch(r"v1\.([1-9][0-9]{0,3})\.[a-f0-9]{32}", revision or "")
    length = int(previous[1]) if previous else 0
    digest = hashlib.blake2b(key=_KEY, digest_size=16)
    scope = (str(library.resolve()), status, statuses, source_item_id, offset)
    digest.update(json.dumps(scope, ensure_ascii=False).encode())
    reusable = set()
    matched = False
    for index, row in enumerate(rows, 1):
        stable = _stable(row)
        # Hash length-prefixed values separately so a large legacy inline
        # recipe never needs another escaped JSON representation.
        if stable:
            if index <= length:
                reusable.add(row["id"])
            digest.update(b"record")
            for value in row:
                if isinstance(value, str):
                    data = value.encode()
                    digest.update(b"s")
                elif isinstance(value, bytes):
                    data = value
                    digest.update(b"b")
                else:
                    data = repr(value).encode()
                    digest.update(b"n")
                digest.update(len(data).to_bytes(8, "big"))
                digest.update(data)
        else:
            digest.update(json.dumps([row["id"]]).encode())
        if index == length:
            matched = secrets.compare_digest(revision, f"v1.{length}.{digest.hexdigest()}")
    current = f"v1.{len(rows)}.{digest.hexdigest()}"
    if matched and reusable:
        return current, [row["id"] for row in rows], [row for row in rows if row["id"] not in reusable]
    return current, [], rows
