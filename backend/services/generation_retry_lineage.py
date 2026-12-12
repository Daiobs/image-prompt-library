"""Read the two historical retry link formats without rewriting stored jobs."""
from __future__ import annotations

import json
import re
from types import SimpleNamespace

from .agent_diagnostics import image_job_outcome_unknown
from .generation_result_recovery import evidence


PARENT = 'retry_of_generation_job_id'
CHILD = 'retried_by_generation_job_id'
_MAX_DEPTH = 1000


def _agent_marker(provider, metadata):
    # A hand-uploaded result may have arbitrary scalar provenance labels.
    return (provider in {'agent_native', 'agent_native_batch'} or 'latestRetryJobId' in metadata
            or any(key in metadata and (provider != 'manual_upload' or isinstance(metadata[key], (dict, list)))
                   for key in ('agent', 'agentRetry')))


def gallery_blocked(conn, job_id, provider, metadata, *, library=None):
    """Follow only reciprocal Gallery edges. A dangling edge cannot grant a retry."""
    visited = set()
    while True:
        if (not isinstance(metadata, dict) or job_id in visited or len(visited) >= _MAX_DEPTH
                or _agent_marker(provider, metadata) or re.fullmatch(r'gen_retry_[a-f0-9]{64}', job_id)
                or conn.execute('SELECT 1 FROM agent_tool_jobs WHERE job_id=?', (job_id,)).fetchone()):
            return True
        if PARENT not in metadata:
            return 'retry_reason' in metadata
        visited.add(job_id)
        parent_id = metadata[PARENT]
        if not isinstance(parent_id, str) or not parent_id:
            return True
        parent = conn.execute('''SELECT id,provider,status,metadata,started_at,error,result_path
            FROM generation_jobs WHERE id=?''', (parent_id,)).fetchone()
        if not parent or parent['provider'] != provider or parent['status'] not in {'failed', 'discarded'}:
            return True
        metadata = json.loads(parent['metadata'])
        if (not isinstance(metadata, dict) or metadata.get(CHILD) != job_id
                or image_job_outcome_unknown(parent['status'], provider, metadata,
                                             started_at=parent['started_at'], error=parent['error'])
                or library and evidence(library, SimpleNamespace(id=parent_id, result_path=parent['result_path']))):
            return True
        job_id = parent_id


def agent_attempts(conn, cid, *, round_id=None, exclude_round=None):
    """Project original jobs, all Agent retries, and verified Gallery descendants.

    The roots use the conversation and agentRetry indexes. Only explicit legacy
    forward pointers need extra primary-key lookups, never a scan of all jobs.
    A broken edge is reported separately so another round's job is never shown.
    """
    root_filter = ' AND r.id=:rid' if round_id is not None else ''
    retry_filter = ' AND round_id=:rid' if round_id is not None else ''
    rows = conn.execute(f"""
        SELECT t.job_id AS id,r.id AS round_id,t.job_id AS root_id,0 AS retry,j.created_at,
               json_extract(j.metadata,'$.retried_by_generation_job_id') AS child,
               json_extract(j.metadata,'$.latestRetryJobId') AS latest,j.provider
        FROM agent_rounds r JOIN agent_tool_jobs t ON t.request_id=r.request_id
        JOIN generation_jobs j ON j.id=t.job_id
        WHERE r.conversation_id=:cid {root_filter} AND (:exclude IS NULL OR r.id!=:exclude)
        UNION ALL
        SELECT id,json_extract(metadata,'$.agentRetry.roundId') AS round_id,
               json_extract(metadata,'$.agentRetry.rootSourceJobId'),1,created_at,
               json_extract(metadata,'$.retried_by_generation_job_id'),
               json_extract(metadata,'$.latestRetryJobId'),provider
        FROM generation_jobs WHERE json_extract(metadata,'$.agentRetry.conversationId')=:cid
            {retry_filter} AND (:exclude IS NULL OR round_id!=:exclude)
        """, {'cid': cid, 'rid': round_id, 'exclude': exclude_round}).fetchall()
    attempts = {row['id']: dict(row) for row in rows}
    invalid = set()
    for source in rows:
        root = source['root_id']
        if source['latest'] is not None:
            latest = attempts.get(source['latest'])
            if (not latest or latest['root_id'] != root or latest['round_id'] != source['round_id']
                    or not latest['retry'] or latest['id'] == source['id']):
                invalid.add(root)
        current = source
        for _ in range(_MAX_DEPTH):
            child_id = current['child']
            if child_id is None:
                break
            if not isinstance(child_id, str) or child_id in attempts:
                invalid.add(root)
                break
            child = conn.execute("""SELECT id,created_at,provider,metadata FROM generation_jobs
                WHERE id=? AND NOT EXISTS (SELECT 1 FROM agent_tool_jobs WHERE job_id=generation_jobs.id)""",
                (child_id,)).fetchone()
            metadata = json.loads(child['metadata']) if child else None
            if (not isinstance(metadata, dict) or metadata.get(PARENT) != current['id']
                    or child['provider'] != source['provider'] or _agent_marker(child['provider'], metadata)):
                invalid.add(root)
                break
            current = {**dict(source), 'retry': 1, 'id': child_id, 'created_at': child['created_at'], 'latest': None,
                       'child': metadata.get(CHILD)}
            attempts[child_id] = current
        else:
            invalid.add(root)
    return attempts, invalid


def progress_jobs(conn, cid, *, round_id=None, exclude_round=None):
    """Observe exactly the rows projected by the snapshot, including old retries."""
    attempts, _ = agent_attempts(conn, cid, round_id=round_id, exclude_round=exclude_round)
    if not attempts:
        return []
    extra = ',error,metadata' if round_id else ''
    return [tuple(row) for row in conn.execute(f'''SELECT id,status,updated_at,result_path,accepted_image_id{extra}
        FROM generation_jobs WHERE id IN (SELECT value FROM json_each(?)) ORDER BY id''',
        (json.dumps(list(attempts)),))]


def project_retries(conn, cid, rounds, *, round_id=None):
    attempts, _ = agent_attempts(conn, cid, round_id=round_id)
    by_id = {r['id']: r for r in rounds}
    for value in rounds:
        value['retryTaskIds'] = []
    for row in sorted(attempts.values(), key=lambda r: (r['created_at'], r['id'])):
        if row['retry'] and row['round_id'] in by_id:
            by_id[row['round_id']]['retryTaskIds'].append(row['id'])


def retry_dispatch_blocked(conn, jobs, job_id, provider, metadata):
    """Queue scans and the atomic worker claim must agree on retry eligibility."""
    if PARENT not in metadata and 'retry_reason' not in metadata and not job_id.startswith('gen_retry_'):
        return False
    link = metadata.get('agentRetry')
    if not isinstance(link, dict) or metadata.get('retry_reason') != 'agent_current_config':
        return gallery_blocked(conn, job_id, provider, metadata, library=jobs.library_path)
    root = link.get('rootSourceJobId')
    if (not all(isinstance(link.get(key), str) and link[key] for key in
                ('conversationId', 'roundId', 'rootSourceJobId', 'sourceJobId'))
            or link['sourceJobId'] != metadata.get(PARENT)):
        return True
    attempts, invalid = agent_attempts(conn, link['conversationId'], round_id=link['roundId'])
    if (root in invalid or root not in attempts or attempts[root]['latest'] != job_id
            or attempts.get(link['sourceJobId'], {}).get('root_id') != root):
        return True
    for jid, attempt in attempts.items():
        if attempt['root_id'] != root or jid == job_id:
            continue
        row = conn.execute('SELECT status,provider,metadata,result_path,started_at,error FROM generation_jobs WHERE id=?',
                           (jid,)).fetchone()
        if not row or row['status'] not in {'failed', 'succeeded', 'accepted', 'discarded'}:
            return True
        previous = json.loads(row['metadata'])
        if (previous.get('restored_outcome_unknown')
                or image_job_outcome_unknown(row['status'], row['provider'], previous,
                                             started_at=row['started_at'], error=row['error'])):
            return True
        if evidence(jobs.library_path, SimpleNamespace(id=jid, result_path=row['result_path'])):
            # A committed result whose marker survived cleanup is conclusive
            # only after the existing full-identity check also passes.
            if row['status'] not in {'succeeded', 'accepted'} or jobs.local_result_recovery(jid) is not None:
                return True
    return False
