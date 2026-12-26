"""Durable Agent conversations, frozen requests and references in the main library."""
from __future__ import annotations

import copy
import hashlib
import json
import re
import time
from contextlib import ExitStack, contextmanager
from io import BytesIO
from pathlib import Path
from urllib.parse import quote
from uuid import uuid4

from PIL import Image

from backend.agent_schemas import ASTRA_MODEL, TERRA_MODEL, AgentConfig, AgentRoundCreate, reasoning_effort_issue
from backend.db import connect
from backend.schemas import GenerationJobCreate
from backend.services.generation_jobs import (
    GenerationJobRepository, GenerationImageValidationError, resolve_generation_input_image_path,
    resolve_generation_write_path, _validate_storeable_image_bytes,
)
from backend.services.image_store import _atomic_write_bytes
from backend.services.openai_compatible import OpenAICompatibleConfig, OpenAICompatibleError, normalize_image_parameters
from backend.services import agent_execution_timing as timing
from backend.services import agent_editing_task as editing
from backend.services.agent_context_scope import addressed_rounds, freeze_addresses
from backend.services import agent_task_state as task_state
from backend.services import generation_retry_lineage as lineage
from backend.services.generation_presentation import public_job
from backend.services.agent_diagnostics import MISSING_FINAL_ANSWER, classify_failure, image_job_outcome_unknown, response_rejected, safe_diagnostics
from backend.services.api_network import NETWORK_DEFAULTS, network_identity

ACTIVE_STATES = {"queued", "running", "waiting_for_jobs", "stop_requested"}
# Agent reads use p for the columns before history and r for its small
# indexed receipt. Drive a single request by its known id, then read r
# by its owner/id pair without traversing the frozen transcript.
_RECEIPT_JOIN = "CROSS JOIN agent_requests r ON r.conversation_id=p.conversation_id AND r.id=p.id"
_SNAPSHOT_COLUMNS = """r.id,r.conversation_id,p.round_id,r.state,r.stop_requested,r.updated_at,
                       r.upstream_outcome,p.body,r.error,p.frozen,r.usage"""
MAX_REFERENCE_BYTES = 30 * 1024 * 1024
# stage_result derives these extensions from verified bytes. Pillow's MIME
# registry may still be empty when the first request opens a saved chat.
_RESULT_MIME = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg",
                ".webp": "image/webp", ".gif": "image/gif"}
ROUND_MENTION = re.compile(r"@(?:第)?(\d+)轮图(\d+)")
REF_TAG = re.compile(r'<ref\b[^>]*\bid=[\"\'](round-\d+-(?:image|reference)-\d+)[\"\'][^>]*\s*/?>')


def _request_outcome(request, round_data=None, *, last_completed_step=None):
    """Read old Native failures conservatively without changing stored history."""
    error = request.get('error') or {}
    diagnostics = safe_diagnostics(error.get('diagnostics'))
    if diagnostics and classify_failure(diagnostics)['outcomeUnknown']:
        return 'unknown'
    stored = request['upstream_outcome']
    if (stored != 'known' or request.get('state') != 'failed' or error.get('code') != 'upstream_error'
            or error.get('responseTerminal') is True):
        return stored
    frozen = request['frozen']
    if (frozen.get('apiConfigMode') not in ('native', 'off') or frozen.get('_executionKind') == 'prompt_execution'
            or not request['body'].get('authorization', {}).get('allowImageGeneration')
            or diagnostics.get('category') == 'local_validation'
            or diagnostics.get('http_status', 0) >= 400 or response_rejected(diagnostics)):
        return stored

    # 'sending' and a placeholder responseDetails entry both precede the
    # network call. Look for actual transport or response evidence, including
    # zero-duration measurements. Earlier completed steps cannot settle this one.
    turn = round_data or request['round']
    step = (request.get('usage') or {}).get('responseStepsStarted')
    timings = (turn.get('execution') or {}).get('modelSteps', [])
    last = next((s for s in timings if s['step'] == step), {})
    if (last.get('state') == 'completed' or (step is not None and last_completed_step == step)
            or any(s['step'] == step and s['state'] == 'completed' for s in request.get('steps', []))):
        return stored
    receipts = (turn.get('responseDetails') or {}).get('steps', [])
    # Old preflight errors could have only a preparation measurement. A
    # transport observation, even a zero value, invalidates that inference.
    if any(diagnostics.get(key) is not None for key in ('error', 'request_id', 'http_status', 'response_transport')):
        return 'unknown'
    if any(last.get(key) is not None for key in
           (*timing.TRANSPORT_TIMINGS, 'requestBytes', 'headersMs', 'firstEventMs', 'responseMs')):
        return 'unknown'
    for receipt in receipts:
        if receipt.get('id') != f'model:{step}':
            continue
        usage = receipt.get('usage')
        if (receipt.get('responseId') or receipt.get('model') or receipt.get('summaries') or 'reasoningRemoved' in receipt
                or (isinstance(usage, dict) and any(v is not None for v in usage.values()))):
            return 'unknown'
    if step == 0 or (last.get('state') == 'interrupted' and last.get('preparationMs') is not None):
        return stored
    return 'unknown'


def _legacy_missing_answers(conn, rounds, requests):
    """Read only definitive last-step receipts from old, completed text turns."""
    from backend.services.agent_responses import has_answer_text, merge_output

    candidates = {}
    for row in rounds:
        request = requests.get(row['requestId'])
        if (not request or request['state'] != 'completed' or request.get('error') or request.get('stop_requested')
                or request['upstream_outcome'] != 'known' or row.get('kind') == 'prompt_execution'
                or row.get('outputTaskIds') or row.get('status') != 'done'):
            continue
        usage = request.get('usage') or {}
        step = usage.get('responseStepsStarted')
        if type(step) is int and step > 0 and not usage.get('imageJobsCreated'):
            candidates[row['requestId']] = step
    if not candidates:
        return set()
    # One indexed lookup per candidate in a single query. A missing step, a
    # later attempt or a malformed receipt cannot establish a missing answer.
    missing = set()
    for rid, raw in conn.execute("""SELECT s.request_id, s.output FROM json_each(?) c
            CROSS JOIN agent_steps s ON s.request_id=c.key AND s.step=c.value AND s.state='completed'
            WHERE NOT EXISTS (SELECT 1 FROM agent_steps n WHERE n.request_id=s.request_id AND n.step>s.step)""",
            (encoded(candidates),)):
        try:
            output = json.loads(raw)
            if not isinstance(output, list) or not all(isinstance(i, dict) and isinstance(i.get('type'), str) for i in output):
                continue
            messages = merge_output([], [i for i in output if i['type'] == 'message'])
            if any(not isinstance(m.get('content'), list)
                   or any(not isinstance(p, dict) or p.get('type') not in ('output_text', 'text', 'refusal')
                          or not isinstance(p.get('refusal' if p['type'] == 'refusal' else 'text'), str)
                          for p in m['content']) for m in messages):
                continue
            if not has_answer_text(messages):
                missing.add(rid)
        except (ValueError, TypeError):
            continue
    return missing


def milliseconds():
    return int(time.time() * 1000)


def encoded(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), sort_keys=True)


def fingerprint(value):
    return hashlib.sha256(encoded(value).encode("utf-8")).hexdigest()


def profile_digest(profile):
    return fingerprint({**{k: v for k, v in profile.items() if k not in NETWORK_DEFAULTS
                            and not (k == 'protocol' and v == 'openai_compatible')
                            and not (k == 'service_preset' and v == 'generic')
                            and not (k == 'service_preset_mode' and v == 'auto')},
                        **network_identity(profile)})


class AgentError(ValueError):
    def __init__(self, code, message, status=409, *, diagnostics=None):
        self.code, self.message, self.status = code, message, status
        self.diagnostics = safe_diagnostics(diagnostics)
        super().__init__(message)


def require_responses_profile(profile):
    """Guard new Responses calls, including forced Native image retries."""
    if profile.get('protocol', 'openai_compatible') != 'openai_compatible':
        raise AgentError('capability_unsupported', 'Agent 文字主控需要 OpenAI Responses 连接；原生 Gemini/Seedream 连接仅用于 Hybrid 图片。', 400)
    if profile.get('service_preset') == 'muse':
        raise AgentError('capability_unsupported', 'Muse Spark 的 Responses 不支持本项目所需的视觉输入和工具调用；请为 Agent 文字主控选择其他 Responses 连接，Muse 用于 Hybrid 图片。', 400)


def public_profile_digest(profile):
    values = {k: profile.get(k) for k in ("id", "base_url", "model", "timeout")}
    if profile.get('protocol', 'openai_compatible') != 'openai_compatible':
        values['protocol'] = profile['protocol']
    if profile.get('service_preset', 'generic') != 'generic':
        values['service_preset'] = profile['service_preset']
    if profile.get('service_preset_mode', 'auto') != 'auto':
        values['service_preset_mode'] = profile['service_preset_mode']
    return fingerprint(values)


def safe_model_label(value, secrets=()):
    """Keep only bounded display text; model metadata must never echo credentials."""
    if not isinstance(value, str):
        return None
    for secret in secrets:
        if secret:
            value = value.replace(secret, "[redacted]")
    return "".join(character for character in value if character.isprintable()).strip()[:256] or None


def model_info(frozen, round_data):
    saved = round_data.get("modelInfo", {})
    return {"requestedModel": safe_model_label(frozen.get("textModel")),
            "providerName": safe_model_label(frozen.get("_textProviderName")),
            "returnedModels": [label for value in saved.get("returnedModels", [])
                               if (label := safe_model_label(value))][:50]}


TOKEN_FIELDS = ("inputTokens", "outputTokens", "totalTokens", "cachedInputTokens", "reasoningTokens", "cacheWriteTokens")


def response_usage(payload):
    """Only numeric provider token counts belong in public response details."""
    usage = payload.get("usage") if isinstance(payload, dict) else None
    usage = usage if isinstance(usage, dict) else {}
    inputs = usage.get("input_tokens_details")
    outputs = usage.get("output_tokens_details")
    values = (usage.get("input_tokens"), usage.get("output_tokens"), usage.get("total_tokens"),
              inputs.get("cached_tokens") if isinstance(inputs, dict) else None,
              outputs.get("reasoning_tokens") if isinstance(outputs, dict) else None,
              inputs.get("cache_write_tokens") if isinstance(inputs, dict) else None)
    return {key: value if type(value) is int and 0 <= value <= 2 ** 53 - 1 else None
            for key, value in zip(TOKEN_FIELDS, values)}


def reasoning_counts(payload):
    """Only count explicit removal receipts. Missing or malformed isn't zero."""
    changes = payload.get("input_transformations")
    if not isinstance(changes, list) or len(changes) > 4096:
        return {}
    mismatches = 0
    for item in changes:
        if (not isinstance(item, dict) or item.get("type") != "reasoning"
                or item.get("action") != "removed" or not isinstance(item.get("reason"), str)
                or not item["reason"]):
            return {}
        mismatches += item["reason"] == "prefix_mismatch"
    return {"reasoningRemoved": len(changes), "prefixMismatch": mismatches}


def public_reasoning_summaries(payload, secrets=()):
    """Expose explicit provider summaries, never reasoning content or opaque state."""
    output = payload.get("output") if isinstance(payload, dict) else None
    summaries = []
    shortened = "\n（摘要过长，仅显示部分）"
    for item in output if isinstance(output, list) else []:
        if not isinstance(item, dict) or item.get("type") != "reasoning":
            continue
        parts = item.get("summary")
        for part in parts if isinstance(parts, list) else []:
            if not isinstance(part, dict) or part.get("type") != "summary_text" or not isinstance(part.get("text"), str):
                continue
            text = part["text"]
            for secret in secrets:
                if secret:
                    text = text.replace(secret, "[redacted]")
            text = "".join(c for c in text if c.isprintable() or c in "\n\t").strip()
            if len(text) > 4000:
                text = text[:4000 - len(shortened)] + shortened
            if text and text not in summaries:
                if len(summaries) >= 8:
                    if not summaries[-1].endswith(shortened):
                        summaries[-1] = summaries[-1][:4000 - len(shortened)] + shortened
                    return summaries
                summaries.append(text)
    return summaries


def aggregate_response_usage(steps):
    # An unknown counter is not zero, including a started call without a receipt.
    counts = [item["usage"] for item in steps]
    totals = {}
    for field in TOKEN_FIELDS:
        values = [item.get(field) for item in counts]
        total = sum(values) if counts and all(value is not None for value in values) else None
        totals[field] = total if total is not None and total <= 2 ** 53 - 1 else None
    return {**totals, "reportedSteps": sum(any(value is not None for value in item.values()) for item in counts),
            "totalSteps": len(steps), "complete": bool(steps) and all(totals[field] is not None for field in TOKEN_FIELDS[:3])}


class AgentRepository:
    def __init__(self, library_path):
        self.library = Path(library_path)
        self.jobs = GenerationJobRepository(self.library)

    def config(self):
        with connect(self.library) as conn:
            row = conn.execute("SELECT * FROM agent_config WHERE singleton=1").fetchone()
        # Supply a starter model only on first use. Preserve saved blanks and custom models.
        config = AgentConfig.model_validate(json.loads(row["config"]) if row else {"textModel": TERRA_MODEL}).model_dump()
        profiles = OpenAICompatibleConfig(library_path=self.library).public_profiles()["profiles"]
        issues = []
        if not config["textModel"].strip():
            issues.append({"code": "configuration_incomplete", "field": "textModel", "message": "请选择 Responses 文本模型。"})
        if problem := reasoning_effort_issue(config["textModel"], config["reasoningEffort"]):
            issues.append({"code": "invalid_reasoning_effort", "field": "reasoningEffort", "message": problem})
        selected = next((p for p in profiles if p["id"] == config["textProfileId"]), None)
        if config["apiConfigMode"] != "off" and (not selected or not selected["configured"]):
            issues.append({"code": "configuration_incomplete", "field": "textProfileId", "message": "请选择已配置的文本 API 配置。"})
        image_issues = []
        if config["apiConfigMode"] == "hybrid":
            image = next((p for p in profiles if p["id"] == config["imageProfileId"]), None)
            if not image or not image["configured"]:
                image_issues.append({"code": "configuration_incomplete", "field": "imageProfileId", "message": "请选择已配置的图片 API 配置；仍可发送纯文本消息。"})
            elif not (config["imageModel"].strip() or image["model"].strip()):
                image_issues.append({"code": "configuration_incomplete", "field": "imageModel", "message": "请选择图片模型，或设置该图片 API 配置的默认模型。"})
        # A confirmed Hybrid recipe goes straight to the Images queue. Only
        # the text request consumes reasoning effort, including in old profiles.
        image_blocked = any(issue['field'] != 'reasoningEffort' or config['apiConfigMode'] != 'hybrid'
                            for issue in issues)
        return {"revision": row["revision"] if row else 0, "config": config, "profiles": profiles,
                "ready": not issues, "issues": issues,
                "imageReady": not image_blocked and not image_issues, "imageIssues": image_issues,
                "capabilities": {"modes": ["off", "native", "hybrid"], "maxInputImages": 4,
                                 "maxToolRounds": 50, "maxImageJobs": 20, "webSearch": True,
                                 "masks": config["apiConfigMode"] != "hybrid", "progressTransport": "sse"}}

    def save_config(self, payload):
        with connect(self.library) as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute("SELECT revision FROM agent_config WHERE singleton=1").fetchone()
            revision = row[0] if row else 0
            if revision != payload.expectedRevision:
                raise AgentError("revision_conflict", "设置已改变，请重新加载。")
            if problem := reasoning_effort_issue(payload.config.textModel, payload.config.reasoningEffort):
                raise AgentError("invalid_reasoning_effort", problem, 400)
            conn.execute("INSERT INTO agent_config VALUES(1,?,?) ON CONFLICT(singleton) DO UPDATE SET revision=excluded.revision,config=excluded.config",
                         (revision + 1, encoded(payload.config.model_dump())))
        return self.config()

    def _conversation(self, conn, cid):
        row = conn.execute("SELECT * FROM agent_conversations WHERE id=? AND deleted=0", (cid,)).fetchone()
        if row is None:
            raise AgentError("not_found", "对话不存在。", 404)
        return row

    def _touch(self, conn, cid):
        conn.execute("UPDATE agent_conversations SET revision=revision+1,updated_at=? WHERE id=?", (milliseconds(), cid))

    def _rounds(self, conn, cid):
        rounds = [json.loads(r[0]) for r in conn.execute("SELECT data FROM agent_rounds WHERE conversation_id=? AND deleted=0 ORDER BY rowid", (cid,))]
        lineage.project_retries(conn, cid, rounds)
        return rounds

    def _save_round(self, conn, value):
        conn.execute("UPDATE agent_rounds SET data=?,parent_round_id=? WHERE id=?",
                     (encoded(value), value["parentRoundId"], value["id"]))
        # Every round mutation, including late timing/diagnostic receipts, must
        # advance its observation marker in the same transaction. Millisecond
        # wall time alone can alias two writes and hide a historical change.
        conn.execute('UPDATE agent_requests SET updated_at=MAX(updated_at+1,?) WHERE round_id=?',
                     (milliseconds(), value['id']))

    def create_conversation(self, payload):
        now = milliseconds()
        context = task_state.new('', None)
        context['revision'] = 0
        drafts = {editing.branch_key(None): task_state.envelope(None, context)}
        with connect(self.library) as conn:
            conn.execute("INSERT OR IGNORE INTO agent_conversations(id,title,created_at,updated_at,editing_tasks) VALUES(?,?,?,?,?)",
                         (payload.id, payload.title, now, now, encoded(drafts)))
        return self.snapshot(payload.id)

    def list_conversations(self, limit=50, cursor=None, q=None):
        offset = int(cursor or 0)
        query = (q or "").strip()
        where, parameters = "c.deleted=0", []
        if query:
            # Search only visible prose; tool arguments and internal response JSON
            # must not make an otherwise unrelated conversation match.
            pattern = "%" + query.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
            where += """ AND (c.title LIKE ? ESCAPE '\\' OR EXISTS (
                SELECT 1 FROM agent_rounds r WHERE r.conversation_id=c.id AND r.deleted=0
                AND (json_extract(r.data, '$.prompt') LIKE ? ESCAPE '\\'
                  OR json_extract(r.data, '$.assistantContent') LIKE ? ESCAPE '\\')
            ))"""
            parameters.extend([pattern, pattern, pattern])
        with connect(self.library) as conn:
            conn.execute("BEGIN")
            rows = conn.execute(f"""
                WITH page AS (
                    SELECT c.id,c.title,c.active_round_id,c.created_at,c.updated_at,c.revision
                    FROM agent_conversations c WHERE {where}
                    ORDER BY c.updated_at DESC,c.id LIMIT ? OFFSET ?
                )
                SELECT page.*, (SELECT COUNT(*) FROM agent_rounds r
                    WHERE r.conversation_id=page.id AND r.deleted=0) AS round_count
                FROM page ORDER BY updated_at DESC,id
            """, (*parameters, limit + 1, offset)).fetchall()
            running = {}
            if rows:
                for cid, rid in conn.execute("""SELECT conversation_id,id FROM agent_requests
                        WHERE state IN ('queued','running','waiting_for_jobs','stop_requested')
                        AND conversation_id IN (SELECT value FROM json_each(?))""",
                        (encoded([row["id"] for row in rows[:limit]]),)):
                    running.setdefault(cid, rid)
            values = [{"id": row["id"], "title": row["title"], "activeRoundId": row["active_round_id"],
                       "createdAt": row["created_at"], "updatedAt": row["updated_at"], "revision": row["revision"],
                       "roundCount": row["round_count"], "runningRequestId": running.get(row["id"])}
                      for row in rows[:limit]]
        return {"conversations": values, "nextCursor": str(offset + limit) if len(rows) > limit else None}

    def patch_conversation(self, cid, payload):
        with connect(self.library) as conn:
            conn.execute("BEGIN IMMEDIATE")
            current = self._conversation(conn, cid)
            if current["revision"] != payload.expectedRevision:
                raise AgentError("revision_conflict", "对话已改变，请重新加载。")
            if "activeRoundId" in payload.model_fields_set:
                if payload.activeRoundId and not any(r["id"] == payload.activeRoundId for r in self._rounds(conn, cid)):
                    raise AgentError("not_found", "分支不存在。", 404)
                conn.execute("UPDATE agent_conversations SET active_round_id=? WHERE id=?", (payload.activeRoundId, cid))
            if payload.title is not None:
                conn.execute("UPDATE agent_conversations SET title=? WHERE id=?", (payload.title, cid))
            self._touch(conn, cid)
        return self.snapshot(cid)

    def patch_editing_task(self, cid, payload):
        with connect(self.library) as conn:
            conversation = self._conversation(conn, cid)
            rounds = self._rounds(conn, cid)
        if payload.branchRoundId and not any(r['id'] == payload.branchRoundId for r in rounds):
            raise AgentError('not_found', '编辑任务分支不存在。', 404)
        if conversation['revision'] != payload.expectedRevision:
            raise AgentError('revision_conflict', '对话已改变，请重新加载。')
        value = None
        if payload.task is not None:
            branch_history = self.path(rounds, payload.branchRoundId)
            allowed_round_ids = {row['id'] for row in branch_history}
            known_assets = self._legacy_frozen_assets(branch_history)
            current_task = editing.current_task(conversation, rounds, payload.branchRoundId)
            for image in ([current_task['target']] if current_task and current_task.get('target') else []) + (current_task.get('auxiliaries', []) if current_task else []):
                known_assets[encoded(image['source'])] = image['assetId']
            def selected(ref):
                source_key = encoded(ref.model_dump(exclude_none=True))
                known = known_assets.get(source_key)
                aid = self._check_frozen_asset(self.asset(known), source_key) if known else self.resolve_ref(ref)
                if ref.kind == 'upload':
                    with connect(self.library) as conn:
                        owners = conn.execute("""SELECT id FROM agent_rounds WHERE deleted=0 AND (
                            EXISTS(SELECT 1 FROM json_each(data,'$.inputImageIds') WHERE value=?) OR
                            EXISTS(SELECT 1 FROM json_each(data,'$.taskImageIds') WHERE value=?))""", (aid, aid)).fetchall()
                    if owners and not any(owner['id'] in allowed_round_ids for owner in owners):
                        raise AgentError('invalid_reference', '此上传图片不属于当前分支；请通过图库明确导入或重新添加。', 400)
                return editing.asset_selection(self, aid)
            value = {'version': 1, 'conversationId': cid, 'branchRoundId': payload.branchRoundId,
                     'target': selected(payload.task.target) if payload.task.target else None,
                     'auxiliaries': [{**selected(item.ref), 'role': item.role} for item in payload.task.auxiliaries],
                     'requirements': payload.task.requirements, 'constraints': payload.task.constraints,
                     'workflow': payload.task.workflow, 'needsTargetSelection': payload.task.target is None,
                     'configIdentity': None}
            images = editing.required_asset_ids(value)
            if len(images) != len(value['auxiliaries']) + (1 if value['target'] else 0):
                raise AgentError('invalid_reference', '编辑对象和辅助参考不能重复。', 400)
        with connect(self.library) as conn:
            conn.execute('BEGIN IMMEDIATE')
            current = self._conversation(conn, cid)
            if current['revision'] != payload.expectedRevision:
                raise AgentError('revision_conflict', '对话已改变，请重新加载。')
            if conn.execute("SELECT 1 FROM agent_requests WHERE conversation_id=? AND state IN ('queued','running','waiting_for_jobs','stop_requested')", (cid,)).fetchone():
                raise AgentError('request_active', '请等待本轮完成后再修改编辑任务。')
            drafts = json.loads(current['editing_tasks'])
            context = task_state.current(current, rounds, payload.branchRoundId)
            # Existing editing controls remain compatible, while new state
            # cannot retain a stale target or erase branch-local provenance.
            if context is not None:
                context = task_state.advance(context, value, prompt=payload.task.requirements if payload.task else '',
                                             branch_id=payload.branchRoundId, boundary=payload.task is None, explicit_target=True,
                                             history=self.path(rounds, payload.branchRoundId))
                if payload.task:
                    context['constraints'] = [{'id': task_state.identifier('constraint'), 'text': text, 'status': 'active',
                                                'source': task_state.source('user', payload.branchRoundId)}
                                               for text in payload.task.constraints]
                archive = self._task_prompt_archive(current, payload.branchRoundId)
                if context['taskId'] != (task_state.current(current, rounds, payload.branchRoundId) or {}).get('taskId'):
                    archive = {}
                drafts[editing.branch_key(payload.branchRoundId)] = task_state.envelope(value, context, archive)
            else:
                drafts[editing.branch_key(payload.branchRoundId)] = value
            conn.execute('UPDATE agent_conversations SET editing_tasks=? WHERE id=?', (encoded(drafts), cid))
            self._touch(conn, cid)
        return self.snapshot(cid)

    def _task_asset_selector(self, cid, rounds, branch_id, context=None, *, frozen_refs=None):
        """Validate branch ownership and frozen bytes before a state mutation."""
        branch_history = self.path(rounds, branch_id)
        allowed_round_ids = {row['id'] for row in branch_history}
        known_assets = self._legacy_frozen_assets(branch_history)
        for image in ([context['target']] if context and context.get('target') else []) + (context.get('auxiliaries', []) if context else []):
            known_assets[encoded(image['source'])] = image['assetId']

        def selected(ref):
            if isinstance(ref, str):
                if frozen_refs is None or ref not in frozen_refs:
                    raise AgentError('reference_missing', '图片不在本轮冻结引用中。', 400)
                asset_id = frozen_refs[ref]
                asset = self.asset(asset_id)
                self._check_frozen_asset(asset, asset['source'])
                return editing.asset_selection(self, asset_id)
            from backend.agent_schemas import AgentRef
            from pydantic import ValidationError
            try:
                parsed = AgentRef.model_validate(ref)
            except ValidationError:
                raise AgentError('invalid_reference', '图片引用无效。', 400) from None
            source_key = encoded(parsed.model_dump(exclude_none=True))
            known = known_assets.get(source_key)
            asset_id = self._check_frozen_asset(self.asset(known), source_key) if known else self.resolve_ref(parsed)
            if frozen_refs is not None and asset_id not in frozen_refs.values():
                raise AgentError('invalid_reference', '模型只能选择本轮冻结引用。', 400)
            if parsed.kind == 'upload':
                with connect(self.library) as conn:
                    owners = conn.execute("""SELECT id FROM agent_rounds WHERE deleted=0 AND (
                        EXISTS(SELECT 1 FROM json_each(data,'$.inputImageIds') WHERE value=?) OR
                        EXISTS(SELECT 1 FROM json_each(data,'$.taskImageIds') WHERE value=?))""", (asset_id, asset_id)).fetchall()
                if owners and not any(owner['id'] in allowed_round_ids for owner in owners):
                    raise AgentError('invalid_reference', '此上传图片不属于当前分支。', 400)
            return editing.asset_selection(self, asset_id)
        return selected

    def _task_source_validator(self, rounds, branch_id, *, existing_recipe=False):
        allowed = {row['id']: row for row in self.path(rounds, branch_id)}

        def validate(provenance, text, *, candidate=None):
            if (not isinstance(provenance, dict) or set(provenance) - {'kind', 'roundId', 'messageId'}
                    or not isinstance(provenance.get('kind'), str) or provenance['kind'] not in {'user', 'model'}
                    or not isinstance(provenance.get('roundId'), str)
                    or provenance['roundId'] not in allowed):
                raise AgentError('invalid_task_source', 'Prompt 来源不属于当前分支。', 400)
            row = allowed[provenance['roundId']]
            kind = provenance['kind']
            message_id = row['userMessageId'] if kind == 'user' else row['assistantMessageId']
            if provenance.get('messageId') and provenance['messageId'] != message_id:
                raise AgentError('invalid_task_source', 'Prompt 来源消息不匹配。', 400)
            original = row['prompt'] if kind == 'user' else row.get('assistantContent', '')
            if kind == 'model' and not existing_recipe:
                with connect(self.library) as conn:
                    receipt = conn.execute("""SELECT state,error,stop_requested,upstream_outcome,usage
                        FROM agent_requests WHERE id=? AND round_id=?""", (row['requestId'], row['id'])).fetchone()
                    if receipt:
                        own = dict(receipt, usage=json.loads(receipt['usage']), error=json.loads(receipt['error'] or 'null'))
                        if ((own['error'] or {}).get('code') == 'missing_final_answer'
                                or _legacy_missing_answers(conn, [row], {row['requestId']: own})):
                            raise AgentError('invalid_task_source', '该轮未收到最终回答，不能选用过程草稿。', 400)
                # Tool candidates need not be quoted in a visible answer, but
                # a matching progress-only draft cannot bypass the message gate.
                output = row.get('responseOutput') or []
                drafts = [m for m in output if m.get('phase') == 'commentary' or m.get('unverifiedCommentary')]
                if drafts:
                    from backend.services.agent_responses import output_text
                    original = output_text(output)
                    if candidate and candidate not in original and any(
                            candidate in p.get('text', '') for m in drafts for p in m.get('content', [])
                            if isinstance(p, dict) and isinstance(p.get('text'), str)):
                        raise AgentError('invalid_task_source', '该候选仅出现在过程说明中，无法作为最终回答选用。', 400)
            if text is not None and text not in original:
                raise AgentError('invalid_task_source', '所选 Prompt 必须保留来源消息原文。', 400)
            return {**provenance, 'messageId': message_id}
        return validate

    @staticmethod
    def _task_prompt_archive(conversation, branch_id):
        draft = json.loads(conversation['editing_tasks']).get(editing.branch_key(branch_id))
        return dict(draft.get('_taskPromptArchive', {})) if isinstance(draft, dict) else {}

    def _task_prompt_restorer(self, conversation, rounds, branch_id, context):
        task_id = (context or {}).get('taskId')
        versions = {}
        for row in self.path(rounds, branch_id):
            if (row.get('taskContext') or {}).get('taskId') == task_id:
                versions.update({p['id']: p for p in row['taskContext']['promptVersions']})
                versions.update(row.get('_taskPromptArchive', {}))
            draft = json.loads(conversation['editing_tasks']).get(editing.branch_key(row['id']))
            if isinstance(draft, dict) and (draft.get('taskContext') or {}).get('taskId') == task_id:
                versions.update(draft.get('_taskPromptArchive', {}))
        versions.update(self._task_prompt_archive(conversation, branch_id))
        return versions.get

    def patch_task_context(self, cid, payload):
        with connect(self.library) as conn:
            conversation = self._conversation(conn, cid)
            rounds = self._rounds(conn, cid)
        if payload.branchRoundId and not any(row['id'] == payload.branchRoundId for row in rounds):
            raise AgentError('not_found', '任务分支不存在。', 404)
        if conversation['revision'] != payload.expectedRevision:
            raise AgentError('revision_conflict', '对话已改变，请重新加载。')
        old = task_state.current(conversation, rounds, payload.branchRoundId)
        self._check_task_revision(old, payload.taskRevision)
        prompt_archive = self._task_prompt_archive(conversation, payload.branchRoundId)
        value = task_state.apply(old, payload.operations, actor='user', branch_id=payload.branchRoundId,
                                 select_asset=self._task_asset_selector(cid, rounds, payload.branchRoundId, old),
                                 validate_source=self._task_source_validator(rounds, payload.branchRoundId),
                                 prompt_archive=prompt_archive,
                                 restore_prompt=self._task_prompt_restorer(conversation, rounds, payload.branchRoundId, old),
                                 history=self.path(rounds, payload.branchRoundId))
        if old and value['taskId'] != old['taskId']:
            prompt_archive = {}
        old_edit = editing.current_task(conversation, rounds, payload.branchRoundId)
        edit = task_state.project_editing(value, old_edit)
        with connect(self.library) as conn:
            conn.execute('BEGIN IMMEDIATE')
            current = self._conversation(conn, cid)
            if current['revision'] != payload.expectedRevision:
                raise AgentError('revision_conflict', '对话已改变，请重新加载。')
            self._check_task_revision(task_state.current(current, self._rounds(conn, cid), payload.branchRoundId),
                                      payload.taskRevision)
            if conn.execute("SELECT 1 FROM agent_requests WHERE conversation_id=? AND state IN ('queued','running','waiting_for_jobs','stop_requested')", (cid,)).fetchone():
                raise AgentError('request_active', '请等待本轮完成后再修改当前任务。')
            drafts = json.loads(current['editing_tasks'])
            drafts[editing.branch_key(payload.branchRoundId)] = task_state.envelope(edit, value, prompt_archive)
            conn.execute('UPDATE agent_conversations SET editing_tasks=? WHERE id=?', (encoded(drafts), cid))
            self._touch(conn, cid)
        return self.snapshot(cid)

    @staticmethod
    def _check_task_revision(context, revision):
        if revision is not None and (context or {}).get('revision', 0) != revision:
            raise AgentError('task_revision_conflict', '当前任务已改变，请重新读取任务状态。')

    @staticmethod
    def _bind_legacy_round_sources(conn, rows):
        """Resolve only referenced positions in the original frozen branches.

        A legacy conversation may already have been renumbered. Its current
        ancestor order cannot prove which source the old message referred to.
        """
        missing = {}
        for row in rows:
            if '_roundSources' in row or '第' not in row['prompt'] or row.get('kind') == 'prompt_execution':
                continue
            numbers = addressed_rounds(row['prompt'])
            if numbers:
                row['_roundSources'] = {str(n): None for n in numbers}
                missing[row['requestId']] = row
        if not missing:
            return
        positions = [[rid, int(n)] for rid, row in missing.items() for n in row['_roundSources'] if int(n) > 0]
        for rid, number, source in conn.execute("""
            WITH positions(rid, n) AS (
                SELECT json_extract(value, '$[0]'), json_extract(value, '$[1]') FROM json_each(?)
            )
            SELECT r.id, p.n,
                   CASE WHEN json_array_length(r.history) + 1 = p.n THEN r.round_id
                        WHEN p.n BETWEEN 1 AND json_array_length(r.history)
                        THEN json_extract(r.history, '$[' || (p.n - 1) || '].id') END
              FROM positions p JOIN agent_requests r ON r.id=p.rid
        """, (encoded(positions),)):
            missing[rid]['_roundSources'][str(number)] = source

    def delete(self, cid, round_id=None):
        with connect(self.library) as conn:
            conn.execute("BEGIN IMMEDIATE")
            active = conn.execute("SELECT 1 FROM agent_requests WHERE conversation_id=? AND state IN ('queued','running','waiting_for_jobs','stop_requested')", (cid,)).fetchone()
            if active:
                raise AgentError("request_active", "请先停止当前对话请求。")
            if round_id is None:
                conn.execute("UPDATE agent_conversations SET deleted=1 WHERE id=?", (cid,))
                return {"id": cid, "deleted": True}
            self._conversation(conn, cid)
            rounds = self._rounds(conn, cid)
            target = next((r for r in rounds if r["id"] == round_id), None)
            if target:
                conn.execute("UPDATE agent_rounds SET deleted=1 WHERE id=?", (round_id,))
                old_paths = {r["id"]: self.path(rounds, r["id"]) for r in rounds}
                remaining = [r for r in rounds if r["id"] != round_id]
                self._bind_legacy_round_sources(conn, remaining)
                for r in remaining:
                    if r["parentRoundId"] == round_id:
                        r["parentRoundId"] = target["parentRoundId"]
                for r in remaining:
                    new_path = self.path(remaining, r["id"])
                    indices = {part["id"]: i + 1 for i, part in enumerate(new_path)}
                    old_path = old_paths[r["id"]]
                    def remap(match):
                        old = int(match[1]) - 1
                        if old >= len(old_path):
                            return match[0]
                        index = indices.get(old_path[old]["id"])
                        return f"@第{index}轮图{match[2]}" if index else f"@已删除轮次图{match[2]}"
                    r["prompt"] = ROUND_MENTION.sub(remap, r["prompt"])
                    r["index"] = len(new_path)
                    self._save_round(conn, r)
                conn.execute("UPDATE agent_conversations SET active_round_id=? WHERE id=? AND active_round_id=?", (remaining[-1]["id"] if remaining else None, cid, round_id))
                draft_row = self._conversation(conn, cid)
                drafts = json.loads(draft_row['editing_tasks'])
                drafts.pop(editing.branch_key(round_id), None)
                conn.execute('UPDATE agent_conversations SET editing_tasks=? WHERE id=?', (encoded(drafts), cid))
                self._touch(conn, cid)
        return self.snapshot(cid)

    @staticmethod
    def path(rounds, round_id):
        by_id = {r["id"]: r for r in rounds}
        result, seen = [], set()
        while round_id and round_id not in seen:
            seen.add(round_id)
            value = by_id.get(round_id)
            if not value:
                break
            result.insert(0, value)
            round_id = value["parentRoundId"]
        return result

    def store_asset(self, data, source, kind="reference"):
        if len(data) > MAX_REFERENCE_BYTES:
            # The router only reads limit+1 bytes; the complete file size is
            # deliberately unknown here. Report the limit, never a guessed size.
            raise AgentError("image_file_too_large", "参考图片超过 30 MiB 上限；原文件未修改。", 413)
        try:
            fmt, width, height = _validate_storeable_image_bytes(data, allowed_formats={"PNG", "JPEG", "WEBP"})
        except GenerationImageValidationError as exc:
            raise AgentError(exc.code, str(exc), exc.status) from None
        asset_id = "agentimg_" + uuid4().hex
        if source is None:
            source = {"kind": "upload", "uploadId": asset_id}
        suffix = {"PNG": "png", "JPEG": "jpg", "WEBP": "webp"}[fmt]
        relative = f"generation-references/agent/{asset_id}.{suffix}"
        path = resolve_generation_write_path(self.library, relative, allowed_root="generation-references")
        path.parent.mkdir(parents=True, exist_ok=True)
        _atomic_write_bytes(path, data)
        with connect(self.library) as conn:
            conn.execute("INSERT INTO agent_assets VALUES(?,?,?,?,?,?,?,?,?)", (asset_id, encoded(source), relative,
                         Image.MIME[fmt], width, height, hashlib.sha256(data).hexdigest(), milliseconds(), kind))
        return self.image(asset_id)

    def asset(self, asset_id):
        with connect(self.library) as conn:
            return self._read_asset(conn, asset_id)

    @contextmanager
    def asset_reader(self):
        """One lazy connection per pass. Each SELECT sees new commits, even on cache hits."""
        with ExitStack() as stack:
            conn = None

            def read(asset_id):
                nonlocal conn
                if conn is None:
                    conn = stack.enter_context(connect(self.library))
                return self._read_asset(conn, asset_id)

            yield read

    @staticmethod
    def _read_asset(conn, asset_id):
        row = conn.execute("SELECT * FROM agent_assets WHERE id=?", (asset_id,)).fetchone()
        if row is None:
            raise AgentError("reference_missing", "参考图片不存在。", 404)
        return dict(row)

    def image(self, asset_id):
        if asset_id.startswith("output_"):
            try:
                job = self.jobs.get_job(asset_id[7:])
            except KeyError:
                job = None
            return self._output_image(asset_id, job, self.image)
        return self._asset_image(self.asset(asset_id))

    def _output_image(self, asset_id, job, resolve_image):
        source = {"kind": "job", "jobId": asset_id[7:]}
        if job is None:
            return {"id": asset_id, "source": source, "status": "removed",
                    "url": None, "thumbnailUrl": None, "width": None, "height": None, "sha256": None, "mimeType": None}
        path = job.result_path if job.status in {"succeeded", "accepted"} else None
        available = bool(path and (self.library / path).is_file())
        partial = (job.metadata or {}).get("agent", {}).get("partialImageId")
        preview = resolve_image(partial) if partial and job.status in {"queued", "running"} else None
        return {"id": asset_id, "source": source,
                "status": "available" if available else "pending" if job.status in {"queued", "running"} else "removed",
                "url": "/media/" + quote(path, safe="/") if available else preview["url"] if preview else None, "thumbnailUrl": None,
                "width": job.result_width, "height": job.result_height, "sha256": job.result_sha256,
                "mimeType": _RESULT_MIME.get(Path(path or "").suffix.lower())}

    def _asset_image(self, asset):
        asset_id = asset["id"]
        available = (self.library / asset["path"]).is_file()
        return {"id": asset_id, "source": json.loads(asset["source"]), "status": "available" if available else "removed",
                "url": "/media/" + quote(asset["path"], safe="/") if available else None, "thumbnailUrl": None,
                "width": asset["width"], "height": asset["height"], "mimeType": asset["mime_type"], "sha256": asset["sha256"]}

    def _check_frozen_asset(self, asset, source_key):
        """Never repair an established snapshot from a possibly changed source."""
        try:
            if not asset or encoded(json.loads(asset["source"])) != source_key or asset["kind"] != "reference":
                raise ValueError("snapshot identity mismatch")
            path, _ = resolve_generation_input_image_path(
                self.library, asset["path"], allowed_roots={"generation-references"})
            if hashlib.sha256(path.read_bytes()).hexdigest() != asset["sha256"]:
                raise ValueError("snapshot bytes changed")
        except (ValueError, OSError, KeyError):
            raise AgentError("frozen_reference_invalid", "已冻结的参考图片缺失或损坏；不会用其他图片替换。", 400) from None
        return asset["id"]

    def _freeze_source(self, ref, legacy_asset_id=None):
        source_key = encoded(ref)
        # Serialize the first freeze across threads/processes. Atomic file replace
        # precedes the transaction commit, so a visible mapping always has complete
        # bytes. A crash before commit leaves one deterministic, unreferenced file;
        # retry validates the original source and uses that same path, not a new UUID.
        with connect(self.library) as conn:
            lookup = "SELECT a.* FROM agent_frozen_sources f JOIN agent_assets a ON a.id=f.asset_id WHERE f.source_key=?"
            mapped = conn.execute(lookup, (source_key,)).fetchone()
            if mapped:
                return self._check_frozen_asset(mapped, source_key)
            # Most reads reuse immutable snapshots without taking a writer lock.
            # On a miss, another request may win before this transaction starts.
            conn.execute("BEGIN IMMEDIATE")
            mapped = conn.execute(lookup, (source_key,)).fetchone()
            if mapped:
                return self._check_frozen_asset(mapped, source_key)
            if legacy_asset_id:
                legacy = conn.execute("SELECT * FROM agent_assets WHERE id=?", (legacy_asset_id,)).fetchone()
                asset_id = self._check_frozen_asset(legacy, source_key)
                conn.execute("INSERT INTO agent_frozen_sources(source_key,asset_id) VALUES(?,?)", (source_key, asset_id))
                return asset_id
            try:
                if ref["kind"] == "library":
                    image, path, _ = self.jobs.resolve_library_reference(ref["imageId"])
                    expected_digest = image.file_sha256
                else:
                    job = self.jobs.get_job(ref["jobId"])
                    if job.status not in {"succeeded", "accepted"} or not job.result_path:
                        raise KeyError(ref["jobId"])
                    path, _ = resolve_generation_input_image_path(self.library, job.result_path)
                    expected_digest = job.result_sha256
                with path.open("rb") as source:
                    data = source.read(MAX_REFERENCE_BYTES + 1)
            except (KeyError, ValueError, OSError):
                raise AgentError("reference_missing", "参考图片已删除或尚未生成。", 400) from None
            if len(data) > MAX_REFERENCE_BYTES:
                raise AgentError("image_file_too_large", "参考图片超过 30 MiB 上限；原文件未修改。", 413)
            # Report byte, pixel and format limits first. A valid but replaced
            # file must still match the original digest before any write.
            try:
                fmt, width, height = _validate_storeable_image_bytes(data, allowed_formats={"PNG", "JPEG", "WEBP"})
                suffix = {"PNG": "png", "JPEG": "jpg", "WEBP": "webp"}[fmt]
            except GenerationImageValidationError as exc:
                raise AgentError(exc.code, str(exc), exc.status) from None
            except (ValueError, KeyError, OSError):
                raise AgentError("invalid_reference", "参考图片不是有效的 PNG、JPEG 或 WebP。", 400) from None
            digest = hashlib.sha256(data).hexdigest()
            if expected_digest and expected_digest.lower() != digest:
                raise AgentError("frozen_reference_invalid", "参考图片与原始记录不符，无法冻结。", 400)
            source_digest = hashlib.sha256(source_key.encode("utf-8")).hexdigest()
            asset_id = "agentimg_frozen_" + source_digest
            relative = f"generation-references/agent/frozen/{source_digest}.{suffix}"
            frozen_path = resolve_generation_write_path(self.library, relative, allowed_root="generation-references")
            frozen_path.parent.mkdir(parents=True, exist_ok=True)
            _atomic_write_bytes(frozen_path, data)
            conn.execute("INSERT INTO agent_assets VALUES(?,?,?,?,?,?,?,?,?)", (asset_id, source_key, relative,
                         Image.MIME[fmt], width, height, digest, milliseconds(), "reference"))
            conn.execute("INSERT INTO agent_frozen_sources(source_key,asset_id) VALUES(?,?)", (source_key, asset_id))
            return asset_id

    def _legacy_frozen_assets(self, history):
        """Adopt only proven snapshots from this parent's already-frozen ancestry.

        Native previews have the same source job ID, so searching agent_assets by
        source alone is unsafe. One parent-history read supplies all candidates;
        no startup rewrite or scan of every conversation/request is necessary.
        """
        if not history:
            return {}
        candidates = {}
        with connect(self.library) as conn:
            row = conn.execute("SELECT history FROM agent_requests WHERE id=?", (history[-1]["requestId"],)).fetchone()
            # Persisted input IDs are also proven references, including Library
            # images whose originals have since been deleted. Uploads and masks
            # retain their separate ownership and never become source mappings.
            input_ids = list({aid for item in history for aid in editing.all_input_ids(item)})
            for asset in conn.execute("SELECT a.id,a.source FROM agent_assets a JOIN json_each(?) i ON i.value=a.id WHERE a.kind='reference' ORDER BY a.created_at,a.id",
                                      (encoded(input_ids),)):
                source = json.loads(asset["source"])
                if source.get("kind") in {"job", "library"}:
                    candidates.setdefault(encoded(source), asset["id"])
        if not row:
            return candidates
        candidates.update(self._output_snapshot_candidates(history, [json.loads(row[0])]))
        return candidates

    @staticmethod
    def _output_snapshot_candidates(history, snapshots):
        ancestors = {item["id"]: item for item in history}
        candidates = {}
        for item in (item for snapshot in snapshots for item in snapshot):
            ancestor = ancestors.get(item.get("id"))
            if not ancestor:
                continue
            for index, asset_id in enumerate(item.get("frozenOutputImages") or []):
                jobs = editing.all_output_ids(ancestor)
                old_jobs = editing.all_output_ids(item)
                if asset_id and index < len(jobs) and index < len(old_jobs) and jobs[index] == old_jobs[index]:
                    candidates.setdefault(encoded({"kind": "job", "jobId": jobs[index]}), asset_id)
        return candidates

    def _legacy_ancestor_outputs(self, cid, history):
        # Only used after a missing live source and a cheap matching-asset check.
        # An old parent may have lost its snapshot after Gallery cleanup, while
        # an earlier request on this exact branch still owns the original bytes.
        # Fetch the ancestry in ONE query, never all conversations/per-source scans.
        request_ids = encoded([item["requestId"] for item in history])
        with connect(self.library) as conn:
            rows = conn.execute("SELECT history FROM agent_requests WHERE conversation_id=? AND id IN (SELECT value FROM json_each(?)) ORDER BY created_at DESC,id DESC",
                                (cid, request_ids)).fetchall()
        return self._output_snapshot_candidates(history, [json.loads(row[0]) for row in rows])

    def resolve_ref(self, ref, *, legacy_asset_id=None):
        ref = ref.model_dump(exclude_none=True) if hasattr(ref, "model_dump") else ref
        key = {"library": "imageId", "job": "jobId", "upload": "uploadId"}.get(ref.get("kind"))
        if not key or set(ref) != {"kind", key} or not ref.get(key):
            raise AgentError("invalid_reference", "参考图片标识无效。", 400)
        if ref["kind"] == "upload":
            asset = self.asset(ref[key])
            if json.loads(asset["source"]).get("kind") != "upload":
                raise AgentError("invalid_reference", "上传图片标识无效。", 400)
            resolve_generation_input_image_path(self.library, asset["path"])
            return asset["id"]
        return self._freeze_source(ref, legacy_asset_id)

    def data_url(self, asset_id):
        from backend.services.agent_image_inputs import ImageInputSession
        return ImageInputSession(self).data_url(asset_id)

    def resolve_config(self, body):
        document = self.config()
        if document["revision"] != body.configRevision:
            raise AgentError("config_revision_conflict", "设置已改变，请重新加载。")
        config = dict(document["config"])
        if config["textModel"].strip() in (ASTRA_MODEL, TERRA_MODEL):
            config["textModel"] = config["textModel"].strip()
        store = OpenAICompatibleConfig(library_path=self.library)
        text_id = body.activeProfileId if config["apiConfigMode"] == "off" else config["textProfileId"]
        if not text_id or not config["textModel"].strip():
            raise AgentError("configuration_incomplete", "请选择文本 API 配置和 Responses 模型。", 400)
        try:
            text = store.read(text_id)
        except (ValueError, OpenAICompatibleError):
            raise AgentError("configuration_incomplete", "所选文本 API 配置不存在。", 400) from None
        require_responses_profile(text)
        if not text["api_key"] or not text["base_url"]:
            raise AgentError("configuration_incomplete", "文本 API 配置不完整。", 400)
        auth = body.authorization
        if auth.allowImageGeneration and body.imageCount > config['maxImageJobs']:
            raise AgentError('authorization_denied', f'本轮希望生成 {body.imageCount} 张图片，超过当前设置的图片上限 {config["maxImageJobs"]} 张。', 400)
        if auth.maxToolRounds > config["maxToolRounds"] or auth.maxImageJobs > config["maxImageJobs"]:
            raise AgentError("authorization_denied", "请求额度超过当前设置。", 400)
        if auth.allowWebSearch and not config["webSearch"]:
            raise AgentError("authorization_denied", "当前设置未启用网络搜索。", 400)
        if (not auth.allowImageGeneration and auth.maxImageJobs != 0) or (auth.allowImageGeneration and auth.maxImageJobs < 1):
            raise AgentError("authorization_denied", "生图授权与图片额度不一致。", 400)
        if auth.allowImageGeneration and body.imageCount > auth.maxImageJobs:
            raise AgentError('authorization_denied', f'本轮希望生成 {body.imageCount} 张图片，超过本轮可生成的 {auth.maxImageJobs} 张。', 400)
        selection = body.imageConfig
        if selection is not None:
            if config["apiConfigMode"] != "hybrid" and selection.profileId is not None:
                raise AgentError("capability_unsupported", "原生生图使用文本 API 配置，不能指定独立图片供应商。", 400)
            if selection.profileId is not None:
                config["imageProfileId"] = selection.profileId
            config["imageModel"] = selection.model.strip()
        image = text if config["apiConfigMode"] != "hybrid" else None
        # A turn-local selection is validated and frozen even for text-only
        # requests; it never grants permission to create an image job.
        if (auth.allowImageGeneration or selection is not None) and config["apiConfigMode"] == "hybrid":
            if not config["imageProfileId"]:
                raise AgentError("configuration_incomplete", "请选择图片 API 配置。", 400)
            try:
                image = store.read(config["imageProfileId"])
            except (ValueError, OpenAICompatibleError):
                raise AgentError("configuration_incomplete", "所选图片 API 配置不存在。", 400) from None
            model = config["imageModel"].strip() or image["model"].strip()
            if not image["api_key"] or not image["base_url"] or not model:
                raise AgentError("configuration_incomplete", "图像 API 配置不完整。", 400)
            config["imageModel"] = model
        digests = {text["id"]: profile_digest(text)}
        if image:
            digests[image["id"]] = profile_digest(image)
        config.update(textProfileId=text["id"], imageProfileId=image["id"] if image else None,
                      textProfileFingerprint=public_profile_digest(text),
                      imageProfileFingerprint=public_profile_digest(image) if image else None,
                      _textProviderName=safe_model_label(text.get("display_name"), [text["api_key"]]),
                      _profileDigests=digests)
        return config

    def verified_profile(self, request, image=False):
        frozen = request["frozen"]
        pid = frozen["imageProfileId" if image else "textProfileId"]
        if not pid:
            raise AgentError("configuration_incomplete", "本轮未配置此 API，不能回退到其他供应商。")
        try:
            profile = OpenAICompatibleConfig(library_path=self.library).read(pid)
        except (ValueError, OpenAICompatibleError):
            raise AgentError("profile_changed", "本轮 API 配置已删除，请明确发起新请求。") from None
        if profile_digest(profile) != frozen["_profileDigests"].get(pid):
            raise AgentError("profile_changed", "本轮 API 配置已改变，请明确发起新请求。")
        return profile

    def reasoning_sources(self, history, frozen):
        """Reuse opaque items only with the same frozen text connection and model."""
        sources = [r['requestId'] for r in history if r.get('requestId') and
                   any(item.get('type') == 'reasoning' for item in r.get('responseOutput') or [])]
        profile = frozen.get('textProfileId')
        digest = frozen.get('_profileDigests', {}).get(profile)
        if not sources or not digest:
            return set()
        with connect(self.library) as conn:
            rows = conn.execute("SELECT id, frozen FROM agent_requests WHERE id IN (SELECT value FROM json_each(?))",
                                (encoded(sources),)).fetchall()
        allowed = set()
        for row in rows:
            original = json.loads(row['frozen'])
            if (original.get('textProfileId') == profile and original.get('textModel') == frozen['textModel']
                    and original.get('_profileDigests', {}).get(profile) == digest):
                allowed.add(row['id'])
        return allowed

    def create_round(self, cid, body: AgentRoundCreate, *, on_commit=None):
        preparation_started = timing.monotonic()
        serialized = body.model_dump(exclude_none=True)
        digest_body = {k: v for k, v in serialized.items() if k != "expectedRevision"}
        # Preserve idempotency for bodies saved before task context existed.
        for field, default in (('contextScope', 'task'), ('historyRoundIds', [])):
            if digest_body.get(field) == default:
                digest_body.pop(field, None)
        if body.imageCount == 1:
            # The compatible default must preserve receipts created before the
            # explicit count field existed; omitted and explicit one are equal.
            digest_body.pop('imageCount', None)
        digest_body["conversationId"] = cid
        digest = fingerprint(digest_body)
        with connect(self.library) as conn:
            old = conn.execute("SELECT * FROM agent_requests WHERE id=?", (body.requestId,)).fetchone()
            if old:
                if old["fingerprint"] != digest:
                    raise AgentError("request_id_conflict", "此 requestId 已用于不同请求。")
                return self.snapshot(cid, body.requestId), False
            conversation = self._conversation(conn, cid)
            rounds = self._rounds(conn, cid)
            history = self.path(rounds, body.parentRoundId)
            self._bind_legacy_round_sources(conn, history)
        frozen = self.resolve_config(body)
        if problem := reasoning_effort_issue(frozen["textModel"], frozen["reasoningEffort"]):
            raise AgentError("invalid_reasoning_effort", problem, 400)
        try:
            if frozen['apiConfigMode'] == 'hybrid' and frozen['imageProfileId']:
                from backend.services.providers.profiles import normalize_profile_parameters
                image_settings = OpenAICompatibleConfig(library_path=self.library).read(frozen['imageProfileId'])
                normalize_profile_parameters(body.params.model_dump(exclude_none=True), image_settings,
                                             default_model=frozen['imageModel'])
            elif frozen['apiConfigMode'] != 'hybrid':
                normalize_image_parameters(body.params.model_dump(exclude_none=True), default_model=frozen["imageModel"] or "native-image-generation")
        except OpenAICompatibleError as exc:
            raise AgentError("invalid_parameters", str(exc), 400) from None
        if not body.prompt.strip():
            raise AgentError("invalid_reference", "请输入消息。", 400)
        if body.parentRoundId and not any(r["id"] == body.parentRoundId for r in rounds):
            raise AgentError("not_found", "父轮次不存在。", 404)
        if body.origin != "send":
            original = next((r for r in rounds if r["id"] == body.derivedFromRoundId), None)
            if not original or original["parentRoundId"] != body.parentRoundId:
                raise AgentError("invalid_reference", "编辑或重新生成的源分支不匹配。", 400)
            if body.origin == "regenerate" and original["prompt"] != body.prompt:
                raise AgentError("invalid_reference", "更改提示词请使用编辑分支。", 400)
        reuse_inputs = False
        original_request = None
        if body.derivedFromRoundId:
            original = next((r for r in rounds if r["id"] == body.derivedFromRoundId), None)
            if original:
                original_request = self.request(original["requestId"])
                if body.origin == 'regenerate':
                    if (original_request.get('error') or {}).get('code') == 'local_result_pending':
                        raise AgentError('local_result_pending','图片已取得，本地保存记录待恢复；请检查原结果，不要重新生成。')
                    if (_request_outcome(original_request) == 'unknown'
                            and original_request['body'].get('authorization',{}).get('allowImageGeneration')):
                        raise AgentError('upstream_outcome_unknown','原图片请求结果尚未确认；请先检查原请求，不会重新收费提交。')
                    with connect(self.library) as conn:
                        self._check_regeneration(conn, cid, original)
                reuse_inputs = original_request["body"].get("refs", []) == serialized["refs"]
        recipe_refs = None
        if original_request and (original.get('kind') == 'prompt_execution'
                                 or original_request['frozen'].get('_executionKind') == 'prompt_execution'):
            from backend.services.agent_recipe_execution import recipe_fork
            history = [dict(row) for row in history]
            recipe_refs = recipe_fork(self, cid, body, original_request, history)
            # Direct submissions store their references on the recipe, not on
            # the generic body. Explicitly removing them must not reuse inputs.
            reuse_inputs = False
        elif body.origin != 'send' and original_request is not None:
            original_history = original_request['history']
            if [r['id'] for r in original_history] != [r['id'] for r in history]:
                raise AgentError('invalid_reference', '原请求的祖先分支已改变，不能混入其他历史。', 400)
            for source, historical in zip(history, original_history):
                if '_roundSources' in source:
                    historical.setdefault('_roundSources', source['_roundSources'])
            history = original_history
        # The immutable per-source seed is read from agent_rounds, not copied
        # recursively inside every future request's ancestor transcript.
        for historical in history:
            historical.pop('_taskInputState', None)
        branch_ids = {row['id'] for row in history}
        if len(set(body.historyRoundIds)) != len(body.historyRoundIds) or any(rid not in branch_ids for rid in body.historyRoundIds):
            raise AgentError('invalid_context_scope', '所选历史轮次必须属于当前分支。', 400)
        if body.contextScope != 'selected' and body.historyRoundIds:
            raise AgentError('invalid_context_scope', '只有指定历史范围时才能选择历史轮次。', 400)
        legacy_outputs = self._legacy_frozen_assets(history)
        ancestral_outputs = None

        def resolve_frozen(ref):
            nonlocal ancestral_outputs
            ref = ref.model_dump(exclude_none=True) if hasattr(ref, "model_dump") else ref
            source_key = encoded(ref)
            try:
                return self.resolve_ref(ref, legacy_asset_id=legacy_outputs.get(source_key))
            except AgentError as exc:
                if exc.code != "reference_missing" or ref.get("kind") != "job" or not history:
                    raise
                if ancestral_outputs is None:
                    with connect(self.library) as conn:
                        possible = conn.execute("SELECT 1 FROM agent_assets WHERE source=? AND kind='reference' LIMIT 1", (source_key,)).fetchone()
                    if not possible:
                        raise
                    ancestral_outputs = self._legacy_ancestor_outputs(cid, history)
                candidate = ancestral_outputs.get(source_key)
                if not candidate:
                    raise
                return self.resolve_ref(ref, legacy_asset_id=candidate)

        if recipe_refs is not None:
            inputs = []
            for ref in serialized['refs']:
                source_key = encoded(ref)
                image = recipe_refs.get(source_key)
                if image:
                    asset = self.asset(image['assetId'])
                    if asset['path'] != image['path'] or asset['sha256'] != image['sha256']:
                        raise AgentError('frozen_reference_invalid', '配方图片身份已改变。', 400)
                    inputs.append(self._check_frozen_asset(asset, source_key))
                elif ref['kind'] == 'upload':
                    select = self._task_asset_selector(cid, history, body.parentRoundId)
                    inputs.append(select(ref)['assetId'])
                else:
                    inputs.append(resolve_frozen(ref))
        else:
            inputs = list(original["inputImageIds"]) if reuse_inputs else [
                resolve_frozen(ref) for ref in body.refs]
        for aid in inputs:
            asset = self.asset(aid)
            resolve_generation_input_image_path(self.library, asset["path"])
        if any(int(match[1]) < 1 or int(match[1]) > len(inputs) for match in re.finditer(r"@图(\d+)", body.prompt)):
            raise AgentError("reference_missing", "引用的当前图片不存在。", 400)
        mask_id = None
        if body.mask:
            if frozen["apiConfigMode"] == "hybrid":
                raise AgentError("capability_unsupported", "当前混合图片接口尚不支持遮罩。", 400)
            if body.mask.targetRefIndex >= len(inputs):
                raise AgentError("invalid_reference", "遮罩目标不存在。", 400)
            mask_id = self.resolve_ref({"kind": "upload", "uploadId": body.mask.uploadId})
            target, mask = self.asset(inputs[body.mask.targetRefIndex]), self.asset(mask_id)
            if (target["width"], target["height"]) != (mask["width"], mask["height"]):
                raise AgentError("invalid_reference", "遮罩和目标图片尺寸必须一致。", 400)
            with Image.open(self.library / mask["path"]) as mask_image:
                if "A" not in mask_image.getbands() and "transparency" not in mask_image.info:
                    raise AgentError("invalid_reference", "遮罩必须包含透明通道。", 400)
        for historical in history:
            historical["frozenOutputImages"] = []
            for jid in editing.all_output_ids(historical):
                try:
                    ref = {"kind": "job", "jobId": jid}
                    historical["frozenOutputImages"].append(resolve_frozen(ref))
                except AgentError as exc:
                    if exc.code != "reference_missing":
                        raise
                    historical["frozenOutputImages"].append(None)
        for match in ROUND_MENTION.finditer(body.prompt):
            index, slot = int(match[1]) - 1, int(match[2]) - 1
            if index < 0 or index >= len(history) or slot < 0 or slot >= len(history[index]["frozenOutputImages"]) or not history[index]["frozenOutputImages"][slot]:
                raise AgentError("reference_missing", "引用的历史图片不在当前分支或已删除。", 400)
        from backend.services import agent_branch_context as branches
        checked_context = task_state.current(conversation, rounds, branches.source_branch(body))
        self._check_task_revision(checked_context, body.taskRevision)
        inherited_task, inherited_context = branches.submission_seed(conversation, rounds, body, original_request)
        manual_branch = editing.branch_key(body.parentRoundId) in json.loads(conversation['editing_tasks'])
        addresses = addressed_rounds(body.prompt)
        explicit_locator = bool(editing._TAG.search(body.prompt) or editing._ROUND.search(body.prompt)
                                or editing._CURRENT.search(body.prompt) or addresses)
        if (body.origin == 'send' and body.contextScope == 'task' and not inputs and not body.mask
                and not explicit_locator and not manual_branch and not editing.task_boundary(body.prompt)
                and not (inherited_context or {}).get('targetExplicit')
                and not (inherited_context or {}).get('pendingUserTask')):
            if inherited_context:
                # Resolve existing, locally proven role receipts against their
                # original binding before advancing to its derived result.
                inherited_context = task_state.reconcile(copy.deepcopy(inherited_context),
                    history=self._task_history_role_evidence(history, inherited_context))
            inherited_task = editing.working_result_task(self, inherited_task, inherited_context, history)
            if inherited_context and inherited_task and inherited_task.get('workingResult'):
                # Freeze the chosen pre-answer working binding, not the source
                # answer's later model updates, into edit/regenerate seeds too.
                inherited_context = dict(inherited_context, target=inherited_task.get('target'),
                                         auxiliaries=inherited_task.get('auxiliaries', []))
        frozen_task_input = branches.input_state(inherited_task, inherited_context)
        pending_selection = bool(inherited_context and inherited_context.get('pendingUserTask') and inherited_task)
        # A recipe may bind only auxiliary images (no edit target). The branch
        # seed retains those roles only for the exact verified attachment order.
        bound_recipe = recipe_refs is not None and editing.required_asset_ids(inherited_context) == inputs
        if pending_selection or (inputs and (bound_recipe or (inherited_context or {}).get('targetExplicit'))
                                 and not editing.task_boundary(body.prompt)):
            task = inherited_task
        else:
            task = editing.infer_task(self, inherited_task, conversation_id=cid, parent_id=body.parentRoundId,
                                      prompt=body.prompt, inputs=inputs, history=history, config=frozen)
        historical_assets = {aid for row in history for aid in [*editing.all_input_ids(row), *row.get('frozenOutputImages', [])] if aid}
        task_inputs = [aid for aid in editing.required_asset_ids(task) if aid not in inputs and aid not in historical_assets]
        for aid in task_inputs:
            # Freeze the stable identity into this request. Missing originals
            # never silently redirect to a different Gallery/Library picture.
            asset = self.asset(aid)
            resolve_generation_input_image_path(self.library, asset['path'])
        if len(set(inputs) | set(editing.required_asset_ids(task))) > 4:
            raise AgentError('invalid_reference', '当前编辑对象与参考图片合计最多 4 张；请调整当前任务。', 400)
        now, rid = milliseconds(), "round_" + uuid4().hex
        if task:
            task['branchRoundId'] = rid
        requirements_history = []
        if task and task.get('requirementsInHistory'):
            requirements_history = [row['id'] for row in history if (row.get('editingTask') or {}).get('requirementsInHistory')
                                    or (row.get('editingTask') or {}).get('target') == task.get('target')]
        context = task_state.advance(inherited_context, task, prompt=body.prompt, branch_id=rid,
                                     boundary=editing.task_boundary(body.prompt), requirements_history=requirements_history,
                                     explicit_target=body.contextScope == 'selected',
                                     history=self._task_history_role_evidence(history, inherited_context))
        if task:
            task['taskId'] = context['taskId']
        if (not inherited_context and history and not editing.task_boundary(body.prompt)
                and not (inputs and task and not task.get('continuesTask'))):
            for historical in history:
                task_state.dependency(context, historical['id'], 'legacy_context_missing')
            task_state.refresh(context)
        if body.contextScope == 'selected':
            # A user-selected history scope supersedes implicit carryover of
            # ordinary chat additions. Proven overflow/legacy evidence remains
            # required; compact context must never pretend it was reconciled.
            selected_rounds = set(body.historyRoundIds)
            context['historyDependencies'] = [item for item in context['historyDependencies']
                if item['reason'] != 'unreconciled_user_addition' or item['roundId'] in selected_rounds]
            task_state.refresh(context)
        if inherited_context and inherited_context.get('targetExplicit') and inputs and task and task.get('target'):
            if any(aid not in editing.required_asset_ids(task) for aid in inputs):
                context['unresolvedItems'] = [*context['unresolvedItems'], '新增附件尚未指定角色；当前明确选择的编辑对象保持不变。']
                task_state.refresh(context)
        round_data = {"id": rid, "index": len(history) + 1, "parentRoundId": body.parentRoundId,
                      "userMessageId": "user_" + uuid4().hex, "assistantMessageId": "assistant_" + uuid4().hex,
                      "prompt": body.prompt, "inputImageIds": inputs, "maskTargetImageId": inputs[body.mask.targetRefIndex] if body.mask else None,
                      "maskImageId": mask_id, "outputTaskIds": [], "responseOutput": [], "status": "running", "error": None,
                      "createdAt": now, "finishedAt": None, "requestId": body.requestId, "derivedFromRoundId": body.derivedFromRoundId,
                      "assistantContent": "", "execution": timing.empty_execution(timing.elapsed(preparation_started)),
                      "editingTask": task, "taskImageIds": task_inputs, "imageCount": body.imageCount,
                      "taskContext": context, "contextScope": body.contextScope, "historyRoundIds": body.historyRoundIds,
                      "_taskInputState": frozen_task_input}
        if addresses:
            round_data['_roundSources'] = freeze_addresses(addresses, [*history, round_data])
        with connect(self.library) as conn:
            conn.execute("BEGIN IMMEDIATE")
            replay = conn.execute("SELECT fingerprint FROM agent_requests WHERE id=?", (body.requestId,)).fetchone()
            if replay:
                if replay[0] != digest:
                    raise AgentError("request_id_conflict", "此 requestId 已用于不同请求。")
            else:
                current = self._conversation(conn, cid)
                if current["revision"] != body.expectedRevision:
                    raise AgentError("revision_conflict", "对话已改变，请重新加载。")
                current_context = task_state.current(current, self._rounds(conn, cid), branches.source_branch(body))
                self._check_task_revision(current_context, body.taskRevision)
                if body.origin == 'regenerate':
                    # Legacy Gallery updates do not advance conversation revision.
                    self._check_regeneration(conn, cid, original)
                if conn.execute("SELECT 1 FROM agent_requests WHERE conversation_id=? AND state IN ('queued','running','waiting_for_jobs','stop_requested')", (cid,)).fetchone():
                    raise AgentError("request_active", "当前对话已有进行中的请求。")
                conn.execute("INSERT INTO agent_rounds(id,conversation_id,parent_round_id,request_id,data) VALUES(?,?,?,?,?)", (rid, cid, body.parentRoundId, body.requestId, encoded(round_data)))
                conn.execute("INSERT INTO agent_requests(id,conversation_id,round_id,fingerprint,body,frozen,history,state,created_at,updated_at) VALUES(?,?,?,?,?,?,?,'queued',?,?)",
                             (body.requestId, cid, rid, digest, encoded(serialized), encoded(frozen), encoded(history), now, now))
                conn.execute("UPDATE agent_conversations SET active_round_id=? WHERE id=?", (rid, cid))
                self._touch(conn, cid)
        # Only the committing writer wakes the worker. The presentation read
        # can fail independently and neither replay nor GET may dispatch work.
        if not replay and on_commit is not None:
            on_commit(self.library, body.requestId)
        return self.snapshot(cid, body.requestId), not bool(replay)

    def _check_regeneration(self, conn, cid, original):
        # Older planning receipts may say "known" despite a lost image response.
        attempts, invalid = lineage.agent_attempts(conn, cid, round_id=original['id'])
        if invalid or not set(editing.all_output_ids(original)).issubset(attempts):
            raise AgentError('upstream_outcome_unknown', '原图片任务记录缺失，请先核对原请求。')
        for jid in attempts:
            try:
                child = self.jobs.get_job(jid)
                if self.jobs.local_result_recovery(jid) is not None:
                    raise AgentError('local_result_pending','图片已取得，本地保存记录待恢复；请检查原结果，不要重新生成。')
            except KeyError:
                raise AgentError('upstream_outcome_unknown', '原图片任务记录缺失，请先核对原请求。') from None
            if (child.status in {'queued', 'running'}
                    or image_job_outcome_unknown(child.status, child.provider, child.metadata,
                                                started_at=child.started_at, error=child.error)):
                raise AgentError('upstream_outcome_unknown','原图片请求结果尚未确认；请先检查原请求，不会重新收费提交。')

    def request(self, request_id):
        with connect(self.library) as conn:
            # The worker commits the state, answer and step together. Do
            # not combine a pre-commit state with the post-commit answer.
            conn.execute("BEGIN")
            row = conn.execute("SELECT * FROM agent_requests WHERE id=?", (request_id,)).fetchone()
            if not row:
                raise AgentError("not_found", "请求不存在。", 404)
            current = conn.execute("SELECT data FROM agent_rounds WHERE id=?", (row["round_id"],)).fetchone()
            steps = conn.execute("SELECT * FROM agent_steps WHERE request_id=? ORDER BY step", (request_id,)).fetchall()
        value = dict(row)
        for key in ("body", "frozen", "history", "usage", "error"):
            value[key] = json.loads(value[key]) if value[key] else None
        value["round"] = json.loads(current[0])
        value["steps"] = [dict(r) for r in steps]
        return value

    def create_prompt_execution(self, cid, body, *, on_commit=None):
        from backend.services.agent_recipe_execution import create_execution
        return create_execution(self, cid, body, on_commit=on_commit)

    @staticmethod
    def _local_recovery_hint(round_data, own, jobs):
        """Cheap round-owned hint, not permission to adopt a local file."""
        if not own:
            return None
        error = own.get('error') or {}
        marker = round_data.get('localResultRecovery') or {}
        outputs = [jobs[jid] for jid in round_data.get('outputTaskIds', []) if jid in jobs]
        if (error.get('code') != 'local_result_pending' and not marker
                and not any(job.get('metadata', {}).get('local_result_recovery') for job in outputs)):
            return None
        stopped = own.get('stop_requested') or own.get('state') == 'stopped'
        state = 'stopped' if stopped else 'recovered' if marker.get('state') == 'recovered' else 'check_required'
        version = fingerprint([own['id'], own.get('updated_at'), own.get('state'),
            error.get('code'), marker, [(job['id'], job['status'], job.get('updated_at')) for job in outputs]])
        return {'requestId': own['id'], 'marker': version, 'state': state, 'canRecover': False,
                'complete': state != 'check_required', 'nextCursor': None,
                'message': '本轮已停止；保留的结果不会覆盖已提交操作。' if stopped else
                           '本轮本地结果已恢复。' if state == 'recovered' else '正在核对本轮保留的本地结果。'}

    def local_result_recovery_status(self, request_id, *, cursor=None):
        """Read one bounded page on demand; never scan during token projection."""
        from backend.services.agent_native_result_recovery import native_receipts_for_request
        with connect(self.library) as conn:
            row = conn.execute('''SELECT r.updated_at,r.state,r.stop_requested,a.deleted AS round_deleted,
                c.deleted AS conversation_deleted FROM agent_requests r
                JOIN agent_rounds a ON a.id=r.round_id JOIN agent_conversations c ON c.id=r.conversation_id
                WHERE r.id=?''', (request_id,)).fetchone()
        view = {'requestId': request_id, 'marker': str(row['updated_at']) if row else 'missing',
                'state': 'unavailable', 'canRecover': False, 'message': '原请求不可用。',
                'complete': True, 'nextCursor': None, 'foundJobIds': [], 'registeredJobIds': [], 'blocked': False}
        if row is None:
            return view
        if row['round_deleted'] or row['conversation_deleted']:
            return {**view, 'state': 'deleted', 'message': '原轮次或会话已删除；不会恢复其图片。'}
        if row['stop_requested'] or row['state'] == 'stopped':
            return {**view, 'state': 'stopped', 'message': '本轮已停止；保留的图片不会覆盖已提交操作。'}
        if row['state'] in ACTIVE_STATES:
            return {**view, 'message': '原请求仍在处理，请等待结束后检查本地结果。'}
        request = self.request(request_id)
        direct = (request['round'].get('kind') == 'prompt_execution'
                  or request['frozen'].get('_executionKind') == 'prompt_execution')
        with connect(self.library) as conn:
            if direct:
                from backend.services.agent_recipe_execution import verify_recipe_batch
                try:
                    linked = verify_recipe_batch(conn, request_id, request['round'])
                except AgentError as exc:
                    return {**view, 'state': 'blocked', 'blocked': True, 'message': exc.message}
            else:
                linked = [entry[0] for entry in conn.execute('SELECT job_id FROM agent_tool_jobs WHERE request_id=?', (request_id,))]
        # Direct execution creates every job before dispatch, including Native
        # batches. Native pre-job receipts belong only to conversational calls.
        native = ({'job_ids': [], 'blocked': False, 'complete': True, 'next_cursor': None} if direct else
                  native_receipts_for_request(self.jobs, request_id, cursor=cursor))
        found, registered, blocked = [], [], bool(native['blocked'])
        candidates = list(dict.fromkeys([*(linked if direct or cursor is None else []), *native['job_ids']]))
        for jid in candidates:
            try:
                try:
                    job = self.jobs.get_job(jid)
                except KeyError:
                    if jid in native['job_ids']:
                        found.append(jid)
                        continue
                    raise
                if job.status in {'cancelled', 'discarded'} or job.edited_prompt_text is not None:
                    blocked = True
                elif job.status in {'succeeded', 'accepted'} and job.result_path:
                    self.jobs._prepare_result_image(job)
                    registered.append(jid)
                elif jid in native['job_ids']:
                    link = job.metadata.get('agent', {})
                    if (link.get('requestId') != request_id or job.provider != 'agent_native'
                            or job.metadata.get('retried_by_generation_job_id')
                            or job.metadata.get('_generation_accept_claim')):
                        blocked = True
                    else:
                        found.append(jid)
                else:
                    status = self.jobs.local_result_recovery(jid)
                    if status and status['can_recover']:
                        found.append(jid)
                    else:
                        blocked = True
            except (OSError, ValueError, KeyError):
                blocked = True
        complete = native['complete']
        state = 'checking' if not complete else 'blocked' if blocked else 'pending' if found else 'recovered' if registered else 'unavailable'
        # The client aggregates page results. An empty final page is not proof
        # that earlier pages contained no results, damaged records or conflicts.
        return {**view, 'state': state, 'canRecover': complete and bool(found) and not blocked,
                'message': '本地结果仍在检查中。' if not complete else
                           '本地结果需核对；文件已保留，不会重新生成。' if blocked else
                           '图片已取得，可恢复本轮本地结果。' if found else
                           '本轮本地结果已登记。' if registered else '未找到可核验的本地结果；不会重新生成。',
                'complete': complete, 'nextCursor': native['next_cursor'], 'foundJobIds': found,
                'registeredJobIds': registered, 'blocked': blocked,
                'expectsLocalResult': (request.get('error') or {}).get('code') == 'local_result_pending'}

    def recover_request_results(self, request_id):
        """Repair only this request's retained finals, never resume its model."""
        self._recover_request_results(request_id)
        return self.snapshot(request_id=request_id)

    def _recover_request_results(self, request_id):
        from backend.services.agent_native_result_recovery import native_receipts_for_request
        from backend.services.agent_recipe_execution import verify_recipe_batch
        request = self.request(request_id)
        direct = (request['round'].get('kind') == 'prompt_execution'
                  or request['frozen'].get('_executionKind') == 'prompt_execution')
        if request['stop_requested'] or request['state'] == 'stopped':
            raise AgentError('local_result_conflict','本轮已停止；保留的图片不会自动替代已提交操作。')
        if request['state'] in ACTIVE_STATES:
            raise AgentError('request_active','本轮仍在处理，请等待原请求结束后检查本地结果。')
        with connect(self.library) as conn:
            self._conversation(conn,request['conversation_id'])
            visible = conn.execute('SELECT 1 FROM agent_rounds WHERE id=? AND deleted=0',(request['round_id'],)).fetchone()
            if not visible:
                raise AgentError('not_found','原轮次已删除，不能自动恢复其结果。',404)
            linked = (verify_recipe_batch(conn, request_id, request['round']) if direct else
                      [row[0] for row in conn.execute('SELECT job_id FROM agent_tool_jobs WHERE request_id=?',(request_id,))])
        native = {'job_ids': [], 'blocked': False}
        cursor = None
        for _ in range(4096):
            if direct:
                break
            page = native_receipts_for_request(self.jobs, request_id, cursor=cursor)
            native['job_ids'].extend(page['job_ids'])
            native['blocked'] = native['blocked'] or page['blocked']
            if page['complete']:
                break
            if not page['next_cursor'] or page['next_cursor'] == cursor:
                raise AgentError('local_result_scan_incomplete', '本地记录检查尚未完成；文件已保留，不会重新生成。')
            cursor = page['next_cursor']
        else:
            raise AgentError('local_result_scan_incomplete', '本地记录检查尚未完成；请继续检查原结果，不会重新生成。')
        recovered, blocked = [], bool(native['blocked'])
        verified = {}
        candidates = list(dict.fromkeys([*linked,*native['job_ids']]))
        for jid in candidates:
            try:
                try:
                    job = self.jobs.get_job(jid)
                except KeyError:
                    job = None
                if jid in native['job_ids'] or job is not None and self.jobs.local_result_recovery(jid) is not None:
                    result = self.jobs.recover_local_result(jid)
                    if result.status in {'succeeded','accepted'}:
                        recovered.append(jid)
                        verified[jid] = (result.result_path, result.result_sha256)
                elif job is not None and job.status in {'succeeded','accepted'} and job.result_path:
                    if direct:
                        self.jobs._prepare_result_image(job)
                        verified[jid] = (job.result_path, job.result_sha256)
                    recovered.append(jid)
            except (OSError,ValueError,KeyError):
                blocked = True
        if blocked or not recovered:
            raise AgentError('local_result_pending','部分本地结果仍无法核验；文件已保留，不会重新请求供应商。')
        with connect(self.library) as conn:
            conn.execute('BEGIN IMMEDIATE')
            current = conn.execute('SELECT state,stop_requested,error FROM agent_requests WHERE id=?',(request_id,)).fetchone()
            if current is None or current['stop_requested'] or current['state'] in ACTIVE_STATES or current['state'] == 'stopped':
                raise AgentError('local_result_conflict','请求状态已改变；本地结果已保留，不会继续执行模型。')
            self._conversation(conn,request['conversation_id'])
            if not conn.execute('SELECT 1 FROM agent_rounds WHERE id=? AND deleted=0',(request['round_id'],)).fetchone():
                raise AgentError('local_result_conflict','原轮次已删除；本地结果不会覆盖用户操作。')
            round_data = json.loads(conn.execute('SELECT data FROM agent_rounds WHERE id=?',(request['round_id'],)).fetchone()[0])
            error = json.loads(current['error']) if current['error'] else None
            receipt = {'state':'recovered','jobIds':recovered}
            code = (error or {}).get('code')
            settle = code == 'local_result_pending' or (direct and current['state'] in {'unknown', 'interrupted'}
                      and code in {'upstream_outcome_unknown', 'interrupted'})
            if direct:
                verify_recipe_batch(conn, request_id, round_data, verified=verified)
            if round_data.get('localResultRecovery') == receipt and not settle:
                return
            round_data['localResultRecovery'] = receipt
            if settle:
                state = current['state']
                if direct:
                    state = 'completed'
                    round_data['status'] = 'done'
                    round_data['execution']['phase'] = 'completed'
                round_data.pop('error',None)
                conn.execute("UPDATE agent_requests SET state=?,error=NULL,upstream_outcome='known' WHERE id=?",
                             (state, request_id))
            self._save_round(conn,round_data)
            self._touch(conn,request['conversation_id'])
            conn.commit()

    def prompt_execution_receipt(self, request_id, cid):
        request = self.request(request_id)
        if request['conversation_id'] != cid or request['round'].get('kind') != 'prompt_execution':
            raise AgentError('not_found', '提示词执行回执不存在。', 404)
        return self.snapshot(cid, request_id)

    def _task_history_role_evidence(self, history, context):
        """Legacy tool selections require a locally created job, not upstream JSON."""
        if not context or not any(item['reason'] == task_state.ROLE_CHANGE for item in context['historyDependencies']):
            return history
        ids = {row['id'] for row in history}
        if not ids:
            return history
        with connect(self.library) as conn:
            links = conn.execute("SELECT r.round_id,j.call_id FROM agent_tool_jobs j JOIN agent_requests r ON r.id=j.request_id "
                                 "WHERE r.round_id IN (" + ','.join('?' for _ in ids) + ")", list(ids)).fetchall()
        allowed = {}
        for link in links:
            allowed.setdefault(link['round_id'], []).append(link['call_id'])
        return [{**row, '_verifiedImageCalls': allowed.get(row['id'], [])} for row in history]

    @staticmethod
    def _bind_task_references(context, task, history):
        """Apply an already validated selection to a disposable task projection."""
        context['target'] = task.get('target') if task else None
        context['auxiliaries'] = task.get('auxiliaries', []) if task else []
        if task:
            context['taskType'] = 'image_edit'
        elif context['taskType'] == 'image_edit':
            context['taskType'] = 'chat'
        # Clearing bindings does not undo an independently recorded generation,
        # analysis or Prompt task. Exact source prose still needs its own proof.
        context['revision'] += 1
        return task_state.reconcile(context, history=history, image_roles_resolved=True)

    def select_request_references(self, request_id, arguments, refs):
        request = self.request(request_id)
        task = editing.select_references(self, request, arguments, refs)
        with connect(self.library) as conn:
            conn.execute('BEGIN IMMEDIATE')
            stored = conn.execute('SELECT * FROM agent_requests WHERE id=?', (request_id,)).fetchone()
            if stored['stop_requested'] or stored['state'] not in ACTIVE_STATES:
                raise AgentError('stopped', '本轮已结束，不能继续修改图片选择。')
            conversation = self._conversation(conn, stored['conversation_id'])
            if conversation['active_round_id'] != stored['round_id']:
                raise AgentError('task_branch_conflict', '当前分支已改变，迟到的选择不会覆盖新分支。')
            current = json.loads(conn.execute('SELECT data FROM agent_rounds WHERE id=? AND deleted=0',
                                             (stored['round_id'],)).fetchone()[0])
            old_context = request['round'].get('taskContext')
            self._check_task_revision(current.get('taskContext'), (old_context or {}).get('revision'))
            if current.get('editingTask') != request['round'].get('editingTask'):
                raise AgentError('task_revision_conflict', '当前图片选择已改变，迟到的选择不会覆盖。')
            current['editingTask'] = task
            if current.get('taskContext'):
                self._bind_task_references(current['taskContext'], task, request['history'])
            self._save_round(conn, current)
            self._touch(conn, stored['conversation_id'])
        return editing.context_data(task, refs)

    def confirm_request_image_roles(self, request_id, refs):
        """Reconcile the frozen binding a validated image operation will use."""
        request = self.request(request_id)
        context = request['round'].get('taskContext')
        task = editing.execution_task(request['round'])
        if not context or not task or not task.get('target') or task.get('needsTargetSelection'):
            return
        if (not any(item['reason'] == task_state.ROLE_CHANGE for item in context['historyDependencies'])
                and not any(item in task_state.ROLE_UNRESOLVED for item in context['unresolvedItems'])):
            return
        binding = editing.context_data(task, refs)
        # Reuse the full frozen-asset, active-branch and task-revision checks;
        # never clear visual uncertainty merely because a Prompt was executed.
        self.select_request_references(request_id, {'targetRef': binding['targetRef'],
                                                    'auxiliaries': binding['auxiliaries']}, refs)

    @staticmethod
    def _task_receipt_key(receipt):
        if (not isinstance(receipt, dict) or set(receipt) != {'step', 'callId', 'argumentsSha256'}
                or type(receipt['step']) is not int or receipt['step'] < 1
                or not isinstance(receipt['callId'], str) or not 1 <= len(receipt['callId']) <= 200
                or not isinstance(receipt['argumentsSha256'], str)
                or re.fullmatch(r'[0-9a-f]{64}', receipt['argumentsSha256']) is None):
            raise AgentError('invalid_task_context', '任务工具回执身份无效。', 400)
        return str(receipt['step']) + ':' + receipt['callId']

    def _task_update_round(self, conn, request_id):
        """The same active-request fence protects lookup, dry-run and mutation."""
        stored = conn.execute('SELECT * FROM agent_requests WHERE id=?', (request_id,)).fetchone()
        if not stored:
            raise AgentError('not_found', '当前请求不存在。', 404)
        conversation = self._conversation(conn, stored['conversation_id'])
        if stored['stop_requested'] or stored['state'] not in ACTIVE_STATES:
            raise AgentError('stopped', '本轮已结束，不能继续修改任务状态。')
        if conversation['active_round_id'] != stored['round_id']:
            raise AgentError('task_branch_conflict', '当前分支已改变，迟到的状态不会覆盖新分支。')
        current_row = conn.execute('SELECT data FROM agent_rounds WHERE id=? AND deleted=0', (stored['round_id'],)).fetchone()
        if not current_row:
            raise AgentError('not_found', '当前轮次不存在。', 404)
        return stored, json.loads(current_row[0])

    def _recorded_task_update(self, current, receipt):
        key = self._task_receipt_key(receipt)
        recorded = current.get('_taskUpdateReceipts', {}).get(key)
        if recorded and recorded['argumentsSha256'] != receipt['argumentsSha256']:
            raise AgentError('task_tool_receipt_conflict', '同一任务工具调用的参数已改变，不会重放。')
        return recorded or False

    def task_update_receipt(self, request_id, receipt):
        """Read one applied inline update without bypassing stop/branch fences."""
        self._task_receipt_key(receipt)
        with connect(self.library) as conn:
            _, current = self._task_update_round(conn, request_id)
            return self._recorded_task_update(current, receipt)

    def update_task_context(self, request_id, arguments, refs, *, dry_run=False, tool_receipt=None, reference_selection=None):
        """Apply a normal same-response state tool under task and branch CAS."""
        from backend.agent_schemas import AgentTaskOperation
        from pydantic import ValidationError
        if not isinstance(arguments, dict) or set(arguments) != {'taskId', 'taskRevision', 'branchRoundId', 'operations'}:
            raise AgentError('invalid_task_context', '任务状态工具参数无效。', 400)
        if tool_receipt is not None:
            # A recovered image call carries its original CAS identity, even
            # when that very call already started a new task before a crash.
            # Only a locally supplied complete-call hash can waive that old CAS.
            self._task_receipt_key(tool_receipt)
            with connect(self.library) as conn:
                _, current = self._task_update_round(conn, request_id)
                if self._recorded_task_update(current, tool_receipt):
                    context = current.get('taskContext') or {}
                    return context if dry_run else {key: item for key, item in context.items() if not key.startswith('_')}
        request = self.request(request_id)
        old = request['round'].get('taskContext')
        try:
            if (not old or old['taskId'] != arguments['taskId'] or arguments['branchRoundId'] != request['round_id']
                    or type(arguments['taskRevision']) is not int):
                raise AgentError('task_revision_conflict', '任务标识或分支已改变。')
            self._check_task_revision(old, arguments['taskRevision'])
        except AgentError:
            # Another worker may commit this receipt after the first lookup but
            # before the current round is loaded. Recheck only this exact call.
            if tool_receipt is not None:
                with connect(self.library) as conn:
                    _, current = self._task_update_round(conn, request_id)
                    if self._recorded_task_update(current, tool_receipt):
                        context = current.get('taskContext') or {}
                        return context if dry_run else {key: item for key, item in context.items() if not key.startswith('_')}
            raise
        try:
            if not isinstance(arguments['operations'], list) or not 1 <= len(arguments['operations']) <= 24:
                raise ValueError()
            # String refs are frozen conversational labels. Convert them only
            # after validating the exact label against the supplied branch map.
            operations = []
            for item in arguments['operations']:
                operation = dict(item)
                def source_ref(ref):
                    if not isinstance(ref, str):
                        return ref
                    if ref not in refs:
                        raise AgentError('reference_missing', '图片不在本轮冻结引用中。', 400)
                    return json.loads(self.asset(refs[ref])['source'])
                if operation.get('ref'):
                    operation['ref'] = source_ref(operation['ref'])
                if operation.get('auxiliaries'):
                    operation['auxiliaries'] = [{**aux, 'ref': source_ref(aux['ref'])} for aux in operation['auxiliaries']]
                operations.append(AgentTaskOperation.model_validate(operation))
        except AgentError:
            raise
        except (ValidationError, ValueError, TypeError, KeyError):
            raise AgentError('invalid_task_context', '任务状态工具操作无效。', 400) from None
        with connect(self.library) as conn:
            conversation = self._conversation(conn, request['conversation_id'])
            rounds = self._rounds(conn, request['conversation_id'])
        prompt_archive = dict(request['round'].get('_taskPromptArchive', {}))
        value = task_state.apply(old, operations, actor='model', branch_id=request['round_id'],
                                 select_asset=self._task_asset_selector(request['conversation_id'], rounds, request['round_id'], old,
                                                                        frozen_refs=refs),
                                 validate_source=self._task_source_validator(rounds, request['round_id']),
                                 user_text=request['round']['prompt'], prompt_archive=prompt_archive,
                                 restore_prompt=self._task_prompt_restorer(conversation, rounds, request['round_id'], old),
                                 history=request['history'])
        if reference_selection is not None:
            # Validate against the candidate task before persisting anything.
            # The chosen bindings, task update and applied-call receipt must
            # commit together, so recovery cannot skip an unapplied selection.
            planned = {**request, 'round': {**request['round'], 'taskContext': value,
                'editingTask': task_state.project_editing(value, request['round'].get('editingTask'))}}
            selected_task = editing.select_references(self, planned, reference_selection, refs)
            self._bind_task_references(value, selected_task, request['history'])
        with connect(self.library) as conn:
            if not dry_run:
                conn.execute('BEGIN IMMEDIATE')
            stored, current = self._task_update_round(conn, request_id)
            # A concurrent recovery may have committed while validators ran.
            if tool_receipt is not None and self._recorded_task_update(current, tool_receipt):
                context = current.get('taskContext') or {}
                return context if dry_run else {key: item for key, item in context.items() if not key.startswith('_')}
            self._check_task_revision(current.get('taskContext'), arguments['taskRevision'])
            if (current.get('taskContext') or {}).get('taskId') != arguments['taskId']:
                raise AgentError('task_revision_conflict', '当前任务已改变。')
            if dry_run:
                # Preflight validates the live fence/CAS but never records an
                # applied receipt or mutates task, history or authorization.
                return value
            current['taskContext'] = value
            if prompt_archive:
                current['_taskPromptArchive'] = prompt_archive
            current['editingTask'] = (selected_task if reference_selection is not None else
                                      task_state.project_editing(value, current.get('editingTask')))
            if tool_receipt is not None:
                current.setdefault('_taskUpdateReceipts', {})[self._task_receipt_key(tool_receipt)] = {
                    **tool_receipt, 'taskId': value['taskId'], 'taskRevision': value['revision']}
            self._save_round(conn, current)
            self._touch(conn, stored['conversation_id'])
        return {key: item for key, item in value.items() if not key.startswith('_')}

    def record_task_execution(self, request_id, prompt):
        """Receipt only: this neither generates pixels nor confirms a draft."""
        with connect(self.library) as conn:
            conn.execute('BEGIN IMMEDIATE')
            request = conn.execute('SELECT * FROM agent_requests WHERE id=?', (request_id,)).fetchone()
            current = json.loads(conn.execute('SELECT data FROM agent_rounds WHERE id=?', (request['round_id'],)).fetchone()[0])
            if not current.get('taskContext'):
                return None
            conversation = self._conversation(conn, request['conversation_id'])
            if (request['stop_requested'] or request['state'] not in ACTIVE_STATES
                    or conversation['active_round_id'] != request['round_id']):
                return current['taskContext']
            prompt_archive = dict(current.get('_taskPromptArchive', {}))
            updated = task_state.record_execution(current['taskContext'], prompt, round_id=request['round_id'],
                                                  prompt_archive=prompt_archive)
            if updated == current['taskContext']:
                return updated
            current['taskContext'] = updated
            if prompt_archive:
                current['_taskPromptArchive'] = prompt_archive
            self._save_round(conn, current)
            self._touch(conn, request['conversation_id'])
            return current['taskContext']

    def update(self, request_id, *, state=None, output=None, text=None, response_id=None, error=None, outcome=None, returned_model=None):
        with connect(self.library) as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = self._request_for_update(conn, request_id)
            # stop() may have won the write lock after an event was parsed.
            # Keep its answer and terminal receipt. Late observations can
            # still identify the model or add evidence of an unknown outcome.
            if row["state"] == "stopped":
                uncertainty = outcome == "unknown" and row["upstream_outcome"] != "unknown"
                if uncertainty or returned_model is not None:
                    self._update_request(conn, row, returned_model=returned_model,
                                         outcome="unknown" if uncertainty else None)
                return
            self._update_request(conn, row, state=state, output=output, text=text,
                                 response_id=response_id, error=error, outcome=outcome, returned_model=returned_model)

    @staticmethod
    def _request_for_update(conn, request_id):
        row = conn.execute(f"""SELECT r.id,r.conversation_id,p.round_id,r.state,r.stop_requested,
                                      r.upstream_outcome,r.error,p.frozen,r.usage
                                 FROM agent_requests p {_RECEIPT_JOIN} WHERE p.id=?""", (request_id,)).fetchone()
        if row is None:
            raise AgentError("not_found", "请求不存在。", 404)
        return row

    def complete_response(self, request_id, step, *, output, response_id, combined, text):
        """A known model answer and its continuation must survive together."""
        with connect(self.library) as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = self._request_for_update(conn, request_id)
            if row["stop_requested"] or row["state"] not in ACTIVE_STATES:
                raise AgentError("interrupted", "本轮请求已停止，未继续执行。")
            # Standalone response parsing has no worker reservation. Every
            # started worker step must still own the current sending receipt.
            started = json.loads(row["usage"])["responseStepsStarted"]
            if started:
                if started != step or conn.execute(
                        "UPDATE agent_steps SET state='completed',output=?,response_id=? "
                        "WHERE request_id=? AND step=? AND state='sending'",
                        (encoded(output), response_id, request_id, step)).rowcount != 1:
                    raise AgentError("interrupted", "模型步骤记录已改变，不会自动重发。")
            self._update_request(conn, row, output=combined, text=text, response_id=response_id, outcome="known")

    def _update_request(self, conn, row, *, state=None, output=None, text=None, response_id=None, error=None, outcome=None, returned_model=None):
        """Persist request and round together under the caller's write transaction."""
        request_id = row['id']
        if row["stop_requested"] and row["upstream_outcome"] == "unknown" and state != "stopped":
            # A late worker update cannot authorize replay after stop.
            outcome = "unknown"
        if row["stop_requested"] and state not in {None, "stopped"}:
            state = "stopped"
        round_data = json.loads(conn.execute("SELECT data FROM agent_rounds WHERE id=?", (row["round_id"],)).fetchone()[0])
        if returned_model is not None:
            info = model_info(json.loads(row["frozen"]), round_data)
            label = safe_model_label(returned_model)
            if label and label not in info["returnedModels"]:
                info["returnedModels"] = (info["returnedModels"] + [label])[:50]
            round_data["modelInfo"] = info
        if output is not None:
            round_data["responseOutput"] = output
        if text is not None:
            round_data["assistantContent"] = text
        if response_id:
            round_data["responseId"] = response_id
        if state:
            round_data["status"] = "running" if state in ACTIVE_STATES else "done" if state == "completed" else "error"
            round_data["finishedAt"] = None if state in ACTIVE_STATES else milliseconds()
            if round_data.get('execution') and state not in ACTIVE_STATES:
                round_data['execution']['phase'] = state if state in {'completed', 'stopped', 'unknown'} else 'failed'
                for measured in round_data['execution']['modelSteps']:
                    if measured['state'] == 'running':
                        measured['state'] = 'interrupted'
        if error:
            round_data["error"] = error["message"]
        self._save_round(conn, round_data)
        # _save_round already advanced the request marker in this transaction.
        # A text-only delta has no other changes to the large request record.
        if state is not None or error is not None or outcome is not None:
            conn.execute("UPDATE agent_requests SET state=?,error=?,upstream_outcome=? WHERE id=?",
                         (state or row["state"], encoded(error) if error else row["error"], outcome or row["upstream_outcome"], request_id))
        self._touch(conn, row["conversation_id"])

    def record_context_diagnostics(self, request_id, summary):
        """Latest bounded composition receipt, part of the existing round backup."""
        with connect(self.library) as conn:
            conn.execute('BEGIN IMMEDIATE')
            row = conn.execute('SELECT round_id,conversation_id FROM agent_requests WHERE id=?', (request_id,)).fetchone()
            data = json.loads(conn.execute('SELECT data FROM agent_rounds WHERE id=?', (row['round_id'],)).fetchone()[0])
            data['contextDiagnostics'] = summary
            self._save_round(conn, data)
            self._touch(conn, row['conversation_id'])

    def record_execution(self, request_id, *, phase=None, step=None, state=None, add=False, **durations):
        """Finite phase boundaries only; never called for each text delta."""
        from backend.services.agent_diagnostics import record_measurement
        return record_measurement(self._record_execution, request_id, phase=phase, step=step, state=state, add=add, **durations)

    def _record_execution(self, request_id, *, phase=None, step=None, state=None, add=False, **durations):
        with connect(self.library) as conn:
            conn.execute('BEGIN IMMEDIATE')
            request = conn.execute('SELECT conversation_id,round_id,state FROM agent_requests WHERE id=?', (request_id,)).fetchone()
            if not request:
                raise AgentError('not_found', '请求不存在。', 404)
            data = json.loads(conn.execute('SELECT data FROM agent_rounds WHERE id=?', (request['round_id'],)).fetchone()[0])
            measured = data.setdefault('execution', timing.empty_execution())
            timing.apply_measurement(measured, phase=phase if request['state'] in ACTIVE_STATES else None,
                                     step=step, state=state, add=add, **durations)
            self._save_round(conn, data)
            self._touch(conn, request['conversation_id'])

    def record_response_details(self, request_id, step, payload=None, *, native_job_id=None, secrets=()):
        """Upsert one physical Responses call; duplicate SSE receipts cannot add usage."""
        identity = "image:" + native_job_id if native_job_id else f"model:{step}"
        payload = payload if isinstance(payload, dict) else {}
        with connect(self.library) as conn:
            conn.execute("BEGIN IMMEDIATE")
            request = conn.execute("SELECT conversation_id,round_id,usage,state FROM agent_requests WHERE id=?", (request_id,)).fetchone()
            round_data = json.loads(conn.execute("SELECT data FROM agent_rounds WHERE id=?", (request["round_id"],)).fetchone()[0])
            details = round_data.setdefault("responseDetails", {"version": 1, "steps": [], "skills": []})
            # A safe resume after an application update may have earlier steps
            # without receipts. Keep their usage unknown rather than claiming
            # that the newly instrumented calls cover the complete round.
            started = json.loads(request["usage"])["responseStepsStarted"]
            known = {item["id"] for item in details["steps"]}
            for index in range(1, started + 1):
                if f"model:{index}" not in known:
                    details["steps"].append({"id": f"model:{index}", "step": index, "kind": "model",
                                             "responseId": None, "model": None, "usage": response_usage({}), "summaries": []})
            previous = next((item for item in details["steps"] if item["id"] == identity), None)
            if previous is None:
                previous = {"id": identity, "step": step, "kind": "native_image" if native_job_id else "model",
                            "responseId": None, "model": None, "usage": response_usage({}), "summaries": []}
                details["steps"].append(previous)
            for key, value in response_usage(payload).items():
                if value is not None:
                    previous["usage"][key] = value
            previous.update(reasoning_counts(payload))
            for key in ("model", "responseId"):
                value = safe_model_label(payload.get("id" if key == "responseId" else key), secrets)
                if value:
                    previous[key] = value
            summaries = public_reasoning_summaries(payload, secrets)
            if summaries:
                previous["summaries"] = summaries
            details["usage"] = aggregate_response_usage(details["steps"])
            self._save_round(conn, round_data)
            # Native workers publish the image before recording usage. A late
            # usage-only write advances the request observation marker above,
            # but cannot invalidate a new edit of an already finished recipe.
            if not native_job_id or request["state"] in ACTIVE_STATES:
                self._touch(conn, request["conversation_id"])

    def record_skill_read(self, request_id, result, *, preloaded=False):
        # Only bundled attribution is public; preloads keep an authenticated,
        # finite application-guidance receipt separate from real tool history.
        fields = ("skill", "section", "title", "source", "revision", "license")
        value = {key: safe_model_label(result.get(key)) for key in fields}
        if not all(value.values()):
            return
        with connect(self.library) as conn:
            conn.execute("BEGIN IMMEDIATE")
            request = conn.execute("SELECT conversation_id,round_id FROM agent_requests WHERE id=?", (request_id,)).fetchone()
            round_data = json.loads(conn.execute("SELECT data FROM agent_rounds WHERE id=?", (request["round_id"],)).fetchone()[0])
            details = round_data.setdefault("responseDetails", {"version": 1, "steps": [], "skills": []})
            if value not in details["skills"]:
                details["skills"].append(value)
            if preloaded:
                from backend.services.agent_skills import validated_skill_preloads
                receipt = validated_skill_preloads([{'skillPreloads': [result]}])
                if receipt:
                    records = round_data.setdefault('skillPreloads', [])
                    if receipt[0] not in records:
                        records.append(receipt[0])
            details["usage"] = aggregate_response_usage(details["steps"])
            self._save_round(conn, round_data)
            self._touch(conn, request["conversation_id"])

    @staticmethod
    def _snapshot_fields(row):
        value = dict(row)
        for key in ('body', 'frozen', 'usage', 'error'):
            value[key] = json.loads(value[key]) if value[key] else None
        return value

    def _snapshot_request(self, conn, request_id):
        # Execution needs the frozen input history and all step outputs. A view
        # uses the round's public receipts and only the request fields below.
        row = conn.execute(f"SELECT {_SNAPSHOT_COLUMNS} FROM agent_requests p {_RECEIPT_JOIN} WHERE p.id=?",
                           (request_id,)).fetchone()
        if row is None:
            raise AgentError("not_found", "请求不存在。", 404)
        return self._snapshot_fields(row)

    def snapshot(self, cid=None, request_id=None):
        with connect(self.library) as conn:
            conn.execute("BEGIN")
            request = self._snapshot_request(conn, request_id) if request_id else None
            if request and cid is not None and request["conversation_id"] != cid:
                raise AgentError("not_found", "请求不存在。", 404)
            cid = cid or request["conversation_id"]
            conversation = self._conversation(conn, cid)
            rounds = self._rounds(conn, cid)
            # Read historical identities from their own request, never today's
            # profile. Older requests do not claim a provider name was recorded.
            visible = [r["requestId"] for r in rounds]
            historical_requests = {}
            if request:
                historical_requests[request_id] = request
            remaining = [rid for rid in visible if rid not in historical_requests]
            if remaining:
                # Read each small receipt from the snapshot index, then use the
                # same rowid for the three fields before history. Keeping this
                # join order avoids SQLite walking long overflow chains to find
                # status/error fields after the frozen transcript.
                historical_requests.update((row["id"], self._snapshot_fields(row)) for row in conn.execute(
                    f"""SELECT {_SNAPSHOT_COLUMNS}
                         FROM agent_requests r CROSS JOIN agent_requests p ON p.rowid=r.rowid
                        WHERE r.id IN (SELECT value FROM json_each(?)) AND r.conversation_id=?""",
                    (encoded(remaining), cid)))
            completed_text = dict(conn.execute("""
                SELECT request_id, MAX(step) FROM agent_steps
                WHERE request_id IN (SELECT value FROM json_each(?)) AND state='completed' GROUP BY request_id
            """, (encoded(visible),)))
            missing = _legacy_missing_answers(conn, rounds, historical_requests)
            task = editing.current_task(conversation, rounds, conversation['active_round_id'])
            for round_data in rounds:
                own = historical_requests.get(round_data["requestId"], {})
                round_data["modelInfo"] = model_info(own.get("frozen", {}), round_data)
            if request is None and rounds:
                current = next((r for r in rounds if r["id"] == conversation["active_round_id"]), rounds[-1])
                request = historical_requests.get(current["requestId"])
                if request is None:
                    raise AgentError("not_found", "请求不存在。", 404)
            if request:
                current = next((r for r in rounds if r["id"] == request["round_id"]), None)
                if current is None:
                    # A direct request lookup can outlive its visible round.
                    stored = conn.execute(
                        "SELECT data FROM agent_rounds WHERE id=? AND request_id=? AND conversation_id=?",
                        (request["round_id"], request["id"], cid),
                    ).fetchone()
                    if stored is None:
                        raise AgentError("not_found", "请求不存在。", 404)
                    current = json.loads(stored["data"])
                request = dict(request, round=current)
            return self._public_snapshot(conn, conversation, rounds, request, historical_requests, completed_text, task, missing)

    def _snapshot_media(self, conn, rounds, task, context):
        """Resolve each job and each local asset once, in first-reference order."""
        job_ids = dict.fromkeys(jid for row in rounds for jid in editing.all_output_ids(row))
        records = self.jobs.records_by_ids(conn, list(job_ids))
        image_ids = {}
        for row in rounds:
            for aid in editing.all_input_ids(row):
                image_ids[aid] = None
            if row["maskImageId"]:
                image_ids[row["maskImageId"]] = None
            for jid in editing.all_output_ids(row):
                job = records.get(jid)
                preview = job and (job.metadata or {}).get("agent", {}).get("partialImageId")
                if preview:
                    image_ids[preview] = None
                image_ids["output_" + jid] = None
        for aid in editing.required_asset_ids(task) + editing.required_asset_ids(context):
            image_ids[aid] = None

        # An older round may retain a reference to an output that isn't in
        # its tool list. Read it in the same transaction, but do not expose
        # its job or preview as a separate result of this conversation.
        inputs = self.jobs.records_by_ids(conn, [
            aid[7:] for aid in image_ids if aid.startswith("output_") and aid[7:] not in job_ids
        ])
        local = [aid for aid in image_ids if not aid.startswith("output_")]
        for job in inputs.values():
            preview = (job.metadata or {}).get("agent", {}).get("partialImageId")
            if preview and job.status in {"queued", "running"}:
                local.append(preview)
        images = {}
        if local:
            images = {row["id"]: self._asset_image(row) for row in conn.execute("""
                SELECT id,source,path,mime_type,width,height,sha256 FROM agent_assets
                WHERE id IN (SELECT value FROM json_each(?))
            """, (encoded(local),))}

        def resolve(aid):
            if aid not in images:
                if not aid.startswith("output_"):
                    raise AgentError("reference_missing", "参考图片不存在。", 404)
                jid = aid[7:]
                images[aid] = self._output_image(aid, records.get(jid) or inputs.get(jid), resolve)
            return images[aid]

        return records, [resolve(aid) for aid in image_ids]

    def _public_snapshot(self, conn, conversation, rounds, request, historical_requests, completed_text, task, missing):
        """Shared public projection for complete history and one observed round."""
        cid = conversation['id']
        context = task_state.current(conversation, rounds, conversation['active_round_id'])
        if context:
            context = {key: value for key, value in context.items() if not key.startswith('_')}
        from backend.services.agent_branch_context import branch_revision
        task_drafts = json.loads(conversation['editing_tasks'])
        records, images = self._snapshot_media(conn, rounds, task, context)
        jobs = {jid: job.model_dump() for jid, job in records.items()}
        messages = []
        for r in rounds:
            r['branchTaskRevision'] = branch_revision(task_drafts, r)
            r.pop('_taskInputState', None)
            r.pop('_roundSources', None)
            r.pop('_taskUpdateReceipts', None)
            if r.get('taskContext'):
                r['taskContext'] = {key: value for key, value in r['taskContext'].items() if not key.startswith('_')}
            r.pop('_taskPromptArchive', None)  # Exact old drafts remain restorable without bloating public context.
            own_request = historical_requests.get(r['requestId'])
            if own_request:
                outcome = _request_outcome(own_request, r, last_completed_step=completed_text.get(r['requestId']))
                if any(job['status'] == 'cancelled' and image_job_outcome_unknown(
                        job['status'], job['provider'], job['metadata'], started_at=job['started_at'])
                       for jid in r['outputTaskIds'] if (job := jobs.get(jid))):
                    outcome = 'unknown'
                own_request = dict(own_request, upstream_outcome=outcome)
                if r['requestId'] in missing:
                    # View-only correction. Preserve the stored terminal, tool
                    # receipts and draft, including already-confirmed recipes.
                    error = {'code': 'missing_final_answer', 'message': MISSING_FINAL_ANSWER}
                    own_request.update(state='failed', error=error)
                    r.update(status='error', error=MISSING_FINAL_ANSWER, assistantContent='')
                    if r.get('execution'):
                        r['execution']['phase'] = 'failed'
                if request and request['id'] == r['requestId']:
                    request = dict(request, upstream_outcome=outcome)
                    if r['requestId'] in missing and request['state'] == 'completed':
                        request.update(state='failed', error=own_request['error'])
            r['localRecovery'] = self._local_recovery_hint(r, own_request, jobs)
            r['resultSummary'] = timing.result_summary(r, own_request, jobs, r['requestId'] in completed_text)
            r['execution'] = r.get('execution')
            r.pop('skillPreloads', None)  # Public details expose attribution, not repeated guidance bodies.
            # The original continuation belongs to server-side history only.
            # The browser already receives sanitized summaries in responseDetails.
            r['responseOutput'] = [
                {k: v for k, v in item.items() if k != 'encrypted_content'}
                for item in r.get('responseOutput', []) if item.get('type') != 'reasoning']
            failures = [jobs[jid]['metadata']['failure']
                        if isinstance(jobs[jid]['metadata'].get('error_diagnostics'), dict) else classify_failure()
                        for jid in r['outputTaskIds'] if jid in jobs and jobs[jid]['status'] == 'failed']
            own_error = own_request.get('error') if own_request else None
            if own_error and own_request['upstream_outcome'] == 'unknown' and own_error.get('code') == 'upstream_error':
                own_error = {**own_error, 'code': 'upstream_outcome_unknown'}
            r['failure'] = next((failure for failure in failures if failure.get('outcomeUnknown')), None) or next(
                (failure for failure in failures if failure.get('kind') != 'unknown'), None) or (
                classify_failure(own_error.get('diagnostics'), code=own_error.get('code')) if own_error else failures[0] if failures else None)
            messages.extend([
                {"id": r["userMessageId"], "role": "user", "content": r["prompt"], "roundId": r["id"], "createdAt": r["createdAt"],
                 "inputImageIds": r["inputImageIds"], "maskImageId": r["maskImageId"], "maskTargetImageId": r["maskTargetImageId"]},
                {"id": r["assistantMessageId"], "role": "assistant", "content": r.pop("assistantContent", ""), "roundId": r["id"],
                 "createdAt": r["createdAt"], "outputTaskIds": r["outputTaskIds"]},
            ])
        request_view = None
        if request:
            links = conn.execute("SELECT * FROM agent_tool_jobs WHERE request_id=? ORDER BY step,rowid", (request["id"],))
            calls = {}
            for link in links:
                key = (link["step"], link["call_id"])
                call = calls.setdefault(key, {"id": f"{request['id']}:{link['step']}:{link['call_id']}", "step": link["step"],
                                             "callId": link["call_id"], "name": link["name"], "state": "completed", "itemIds": [], "jobIds": [], "error": None})
                call["itemIds"].append(link["item_id"])
                call["jobIds"].append(link["job_id"])
                job = jobs.get(link["job_id"])
                if job and job["status"] in {"queued", "running"}:
                    call["state"] = "running"
                elif not job or job["status"] in {"failed", "cancelled", "discarded"}:
                    call["state"], call["error"] = "failed", job.get("error") if job else "图片已删除"
            request_view = {"id": request["id"], "conversationId": request["conversation_id"], "roundId": request["round_id"],
                            "state": request["state"], "frozenConfig": {k: v for k, v in request["frozen"].items() if not k.startswith("_")},
                            "modelInfo": model_info(request["frozen"], request["round"]),
                            "params": request["body"]["params"], "imageCount": request["body"].get('imageCount', 1),
                            "authorization": request["body"]["authorization"], "usage": request["usage"], "toolCalls": list(calls.values()),
                            "canResume": request["state"] == "interrupted" and request["upstream_outcome"] != "unknown" and not request["stop_requested"]
                                         and any(r["id"] == request["round_id"] and r["requestId"] == request["id"] for r in rounds)
                                         and not self._receipts_block_resume(request['id'], connection=conn),
                            "recoveryReason": request["error"]["message"] if request["error"] else None,
                            "upstreamOutcome": request["upstream_outcome"], "stopRequested": bool(request["stop_requested"]),
                            "upstreamMayContinue": bool(request["stop_requested"] and request["upstream_outcome"] == "unknown"), "error": request["error"]}
        return {"schemaVersion": 1, "revision": conversation["revision"],
                "conversation": {"id": cid, "title": conversation["title"], "activeRoundId": conversation["active_round_id"],
                                 "createdAt": conversation["created_at"], "updatedAt": conversation["updated_at"], "rounds": rounds, "messages": messages},
                "request": request_view, "editingTask": task, "taskContext": context,
                "contextMode": 'task' if context else 'legacy',
                "jobs": [public_job(job).model_dump() for job in records.values()], "images": images}

    def progress_view(self, request_id):
        """Read only the observed round; never parse its frozen full history.

        Caller captures the progress token first so a concurrent write while
        resolving current jobs/images is observed again on the next poll.
        """
        from backend.services.agent_progress import limited_view
        with connect(self.library) as conn:
            conn.execute('BEGIN')
            request = self._snapshot_request(conn, request_id)
            conversation = self._conversation(conn, request['conversation_id'])
            if conversation['active_round_id'] != request['round_id']:
                raise AgentError('progress_branch_changed', '当前分支已改变，请重新读取状态。')
            stored = conn.execute('SELECT data FROM agent_rounds WHERE id=? AND deleted=0', (request['round_id'],)).fetchone()
            if stored is None:
                raise AgentError('not_found', '请求不存在。', 404)
            round_data = json.loads(stored['data'])
            lineage.project_retries(conn, request['conversation_id'], [round_data], round_id=request['round_id'])
            round_data['modelInfo'] = model_info(request['frozen'], round_data)
            request['round'] = round_data
            completed_text = dict(conn.execute(
                "SELECT request_id, MAX(step) FROM agent_steps WHERE request_id=? AND state='completed' GROUP BY request_id",
                (request_id,)))
            missing = _legacy_missing_answers(conn, [round_data], {request_id: request})
            task = editing.current_task(conversation, [round_data], request['round_id'])
            return limited_view(self._public_snapshot(conn, conversation, [round_data], request, {request_id: request},
                                                      completed_text, task, missing))

    def progress_markers(self, request_id):
        """Sample the current request and the rest of the chat at one commit."""
        with connect(self.library) as conn:
            conn.execute("BEGIN")
            return self._progress_token(conn, request_id), self._progress_structure(conn, request_id)

    def progress_structure(self, request_id):
        with connect(self.library) as conn:
            conn.execute("BEGIN")
            return self._progress_structure(conn, request_id)

    @staticmethod
    def _progress_structure(conn, request_id):
        """Small structural marker, excluding text and current-round progress.

        Old-round request/job changes require a complete resync. SQL reads only
        identities/status markers, never historical prompts, frozen inputs or
        image files. Ordinary current-request tokens keep this marker stable.
        """
        row = conn.execute('''SELECT c.id,c.title,c.active_round_id,c.editing_tasks,r.round_id
            FROM agent_requests r JOIN agent_conversations c ON c.id=r.conversation_id
            WHERE r.id=? AND c.deleted=0''', (request_id,)).fetchone()
        if row is None:
            raise AgentError('not_found', '请求不存在。', 404)
        # Include the owner in the join. The covering index provides the
        # marker without walking SQLite overflow pages for frozen history.
        structure = [tuple(row), [tuple(value) for value in conn.execute('''SELECT a.id,a.parent_round_id,a.deleted,
            CASE WHEN r.id!=? THEN r.updated_at ELSE NULL END
            FROM agent_rounds a CROSS JOIN agent_requests r ON r.conversation_id=a.conversation_id AND r.id=a.request_id
            WHERE a.conversation_id=? ORDER BY a.rowid''', (request_id, row['id']))]]
        structure.append(lineage.progress_jobs(conn, row['id'], exclude_round=row['round_id']))
        return fingerprint(structure)

    def progress_token(self, request_id):
        with connect(self.library) as conn:
            conn.execute("BEGIN")
            return self._progress_token(conn, request_id)

    @staticmethod
    def _progress_token(conn, request_id):
        """Read a small change marker without assembling images or full history."""
        row = conn.execute(f"""SELECT c.revision,r.state,r.updated_at,a.deleted,c.id AS cid,p.round_id
            FROM agent_requests p JOIN agent_conversations c ON c.id=p.conversation_id
            JOIN agent_rounds a ON a.id=p.round_id
            {_RECEIPT_JOIN}
            WHERE p.id=? AND c.deleted=0""", (request_id,)).fetchone()
        if row is None or row["deleted"]:
            raise AgentError("not_found", "请求不存在。", 404)
        jobs = lineage.progress_jobs(conn, row['cid'], round_id=row['round_id'])
        return tuple(row)[:4], tuple(jobs)

    def stop(self, request_id):
        request = self.request(request_id)
        if request["state"] not in ACTIVE_STATES:
            return self.snapshot(request_id=request_id)
        job_ids = []
        with connect(self.library) as conn:
            # Completion/local-recovery can commit after the initial snapshot.
            # Claim stop and persist its terminal receipt atomically; never write
            # another stopped state after cancellation of child jobs has waited.
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute("SELECT * FROM agent_requests WHERE id=?", (request_id,)).fetchone()
            if row is None:
                raise AgentError('not_found', '请求不存在。', 404)
            if row['state'] in ACTIVE_STATES:
                current = json.loads(conn.execute("SELECT data FROM agent_rounds WHERE id=?", (row['round_id'],)).fetchone()[0])
                job_ids = current['outputTaskIds']
                # Serialize with recipe dispatch and terminal job commits. A
                # success saved before stop is conclusive even if the waiting
                # parent has not yet consumed it.
                outcome = None
                for child in conn.execute('''SELECT j.status,j.provider,j.metadata,j.started_at,j.error
                        FROM agent_tool_jobs t JOIN generation_jobs j ON j.id=t.job_id WHERE t.request_id=?''', (request_id,)):
                    metadata = json.loads(child['metadata'])
                    if image_job_outcome_unknown(child['status'], child['provider'], metadata,
                                                 started_at=child['started_at'], error=child['error']):
                        outcome = 'unknown'
                        break
                    if metadata.get('recipeDispatch'):
                        outcome = 'known'
                conn.execute("UPDATE agent_requests SET stop_requested=1 WHERE id=?", (request_id,))
                self._update_request(conn, dict(row, stop_requested=1), state="stopped", outcome=outcome,
                                     error={"code": "stopped", "message": "已停止生成。"})
        for jid in job_ids:
            try:
                if self.jobs.get_job(jid).status in {"queued", "running"}:
                    self.jobs.cancel_job(jid)
            except (ValueError, KeyError):
                pass
        return self.snapshot(request_id=request_id)

    def _receipts_block_resume(self, request_id, *, connection=None):
        """Neither a partial model receipt nor a local repair authorizes a replay."""
        from contextlib import closing, nullcontext
        from types import SimpleNamespace
        from backend.services.generation_result_recovery import evidence
        manager = closing(connect(self.library)) if connection is None else nullcontext(connection)
        with manager as conn:
            marker = conn.execute('''SELECT r.conversation_id,r.round_id,json_extract(r.error,'$.code') AS error_code,
                json_extract(r.usage,'$.responseStepsStarted') AS started,
                json_extract(a.data,'$.localResultRecovery.state') AS recovery
                FROM agent_requests r JOIN agent_rounds a ON a.id=r.round_id WHERE r.id=?''',(request_id,)).fetchone()
            if marker and (marker['error_code'] == 'local_result_pending' or marker['recovery'] == 'recovered'):
                return True
            if marker:
                # Older workers could commit 'known' while the paid step was
                # still 'sending'. Never fall back to an earlier completed step.
                steps = conn.execute("SELECT step,state FROM agent_steps WHERE request_id=? ORDER BY step",
                                     (request_id,)).fetchall()
                if len(steps) != marker['started'] or any(
                        step != index or state != 'completed' for index, (step, state) in enumerate(steps, 1)):
                    return True
                attempts, invalid = lineage.agent_attempts(conn, marker['conversation_id'], round_id=marker['round_id'])
                if invalid or any(job['retry'] for job in attempts.values()):
                    # A later user retry supersedes an interrupted request.
                    return True
            rows = conn.execute('''SELECT j.id,j.provider,j.status,j.metadata,j.result_path,j.started_at,j.error,t.step
                FROM agent_tool_jobs t JOIN generation_jobs j ON j.id=t.job_id WHERE t.request_id=?''',(request_id,)).fetchall()
            for job in rows:
                metadata = json.loads(job['metadata'])
                if image_job_outcome_unknown(job['status'], job['provider'], metadata,
                                              started_at=job['started_at'], error=job['error']):
                    return True
                if metadata.get('local_result_recovered'):
                    return True
                if evidence(self.library,SimpleNamespace(id=job['id'],result_path=job['result_path'])):
                    return True
                if (job['provider'] == 'agent_native' and job['status'] in {'succeeded','accepted'}
                        and not conn.execute("SELECT 1 FROM agent_steps WHERE request_id=? AND step=? AND state='completed'",
                                             (request_id,job['step'])).fetchone()):
                    return True
        return False

    def resume(self, request_id, resume_id):
        with connect(self.library) as conn:
            conn.execute("BEGIN IMMEDIATE")
            old = conn.execute("SELECT request_id FROM agent_resumes WHERE id=?", (resume_id,)).fetchone()
            if old:
                if old[0] != request_id:
                    raise AgentError("request_id_conflict", "此恢复标识已用于其他请求。")
                return False
            row = conn.execute("SELECT * FROM agent_requests WHERE id=?", (request_id,)).fetchone()
            if (not row or row["state"] != "interrupted" or row["stop_requested"]
                    or _request_outcome(dict(row, error=json.loads(row['error']) if row['error'] else None)) == 'unknown'):
                raise AgentError("resume_not_safe", "无法安全恢复；原请求不会自动重发。")
            if self._receipts_block_resume(request_id, connection=conn):
                raise AgentError('resume_not_safe','本轮请求或图片结果需要核对；请检查原请求，原模型请求不会重新执行。')
            self._conversation(conn, row["conversation_id"])
            if not conn.execute("SELECT 1 FROM agent_rounds WHERE id=? AND deleted=0", (row["round_id"],)).fetchone():
                raise AgentError("resume_not_safe", "原轮次已删除，不能恢复请求。")
            if conn.execute("SELECT 1 FROM agent_requests WHERE conversation_id=? AND id!=? AND state IN ('queued','running','waiting_for_jobs','stop_requested')", (row["conversation_id"], request_id)).fetchone():
                raise AgentError("request_active", "当前对话已有进行中的请求。")
            conn.execute("INSERT INTO agent_resumes VALUES(?,?)", (resume_id, request_id))
            conn.execute("UPDATE agent_requests SET state='queued',error=NULL WHERE id=?", (request_id,))
            round_data = json.loads(conn.execute("SELECT data FROM agent_rounds WHERE id=?", (row["round_id"],)).fetchone()[0])
            round_data.update(status="running", error=None, finishedAt=None)
            self._save_round(conn, round_data)
            self._touch(conn, row["conversation_id"])
        return True
