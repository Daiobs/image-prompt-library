"""Durable local receipts. A retry never calls the provider or rewrites the original recipe."""
from dataclasses import dataclass
import hashlib
import json
import sqlite3

from backend.db import connect
from backend.repositories import now
from backend.schemas import GenerationJobAcceptResult
from .generation_jobs import GenerationJobConflict


def _id_digest(request_id: str) -> str:
    return hashlib.sha256(request_id.encode("utf-8")).hexdigest()


class ReceiptExists(Exception):
    """Another transaction committed the same action while inputs were being prepared."""


@dataclass(frozen=True)
class Submission:
    request_id: str
    kind: str
    fingerprint: str

    @classmethod
    def for_action(cls, request_id, kind, payload):
        encoded = json.dumps([kind, payload], sort_keys=True, separators=(",", ":"), ensure_ascii=False)
        return cls(_id_digest(request_id), kind, hashlib.sha256(encoded.encode("utf-8")).hexdigest())

    def record(self, conn, resource_id):
        # Same write transaction as the resource. No payloads, paths or credentials.
        inserted = conn.execute(
            """INSERT INTO generation_submissions(request_id,kind,fingerprint,resource_id,created_at)
               VALUES (?,?,?,?,?) ON CONFLICT(request_id) DO NOTHING""",
            (self.request_id, self.kind, self.fingerprint, resource_id, now()),
        )
        if not inserted.rowcount:
            raise ReceiptExists()


def lookup(repository, request_id, expected=None):
    with connect(repository.library_path) as conn:
        row = conn.execute("SELECT * FROM generation_submissions WHERE request_id=?", (_id_digest(request_id),)).fetchone()
    if row is None:
        return None
    if expected and (row["kind"] != expected.kind or row["fingerprint"] != expected.fingerprint):
        raise GenerationJobConflict("This submission ID already belongs to a different action")
    resource = row["resource_id"]
    try:
        if row["kind"] == "job":
            return repository.get_job(resource)
        if row["kind"] == "set":
            return repository.get_generation_set(resource, original_only=True)
        if row["kind"] == "accept":
            # Distinct jobs can deduplicate to the same image on an existing item.
            pair = json.loads(resource)
            if not isinstance(pair, list) or len(pair) != 2 or not all(isinstance(v, str) for v in pair):
                raise GenerationJobConflict("Invalid acceptance receipt")
            job_id, image_id = pair
            job = repository.get_job(job_id)
            image = repository.items.get_image(image_id)
            item = repository.items.get_item(image.item_id)
            if (job.status == "accepted" and job.accepted_image_id == image_id
                    and any(entry.id == image_id for entry in item.images)):
                return GenerationJobAcceptResult(job=job, item=item)
    except (KeyError, json.JSONDecodeError):
        pass
    raise GenerationJobConflict("The original result is no longer available. Check history before starting a new action.")


def perform(repository, request_id, kind, payload, create):
    if request_id is None:
        return create(None), True
    action = Submission.for_action(request_id, kind, payload)
    previous = lookup(repository, request_id, action)
    if previous is not None:
        return previous, False
    try:
        return create(action), True
    except sqlite3.Error:
        # A commit error can arrive after the receipt and jobs are durable.
        # Verify the same action on a new connection. Never repeat creation.
        if kind not in {"job", "set"}:
            raise
        previous = lookup(repository, request_id, action)
        if previous is None:
            raise
        jobs = [previous] if kind == "job" else previous.jobs
        return previous, any(job.status == "queued" and job.started_at is None for job in jobs)
    except (ReceiptExists, GenerationJobConflict, KeyError) as error:
        # Includes the case where the winning acceptance already finalized
        # between our lookup and acquiring its lease.
        previous = lookup(repository, request_id, action)
        if previous is not None:
            return previous, False
        if isinstance(error, ReceiptExists):
            raise GenerationJobConflict("Submission changed. Check the original result.") from None
        raise
