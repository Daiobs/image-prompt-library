"""Responses protocol receipts and output assembly, independent of execution.

The adapter does not schedule work, choose models or retry HTTP requests. Native
JSON/SSE finality and text identity are validated here; the executor owns durable
writes and the existing Gallery adapter owns image assets.
"""
from __future__ import annotations

import json
import re
import sqlite3
from contextlib import contextmanager, suppress
import httpx
from backend.services.agent_repository import AgentError, encoded
from backend.services.agent_diagnostics import response_rejected, safe_diagnostics

MAX_RESPONSE_BYTES = 80 * 1024 * 1024
_SSE_NEWLINE = re.compile(r"\r\n|\r|\n")


@contextmanager
def response_stream(client, *args, is_complete, text_provider=None, **kwargs):
    """A validated terminal receipt outranks subsequent transport teardown."""
    pending = None
    try:
        if text_provider is not None:
            if len(args) != 2 or args[0] != 'POST':
                raise ValueError('Responses providers require one explicit POST endpoint')
            stream = text_provider.complete(client, args[1], **kwargs)
        else:
            stream = client.stream(*args, **kwargs)
        with stream as response:
            try:
                yield response
            except AgentError as exc:
                # A second failure in stream.close() must not hide the
                # recovery action for a result already retained on disk.
                if exc.code == "local_result_pending":
                    pending = exc
                raise
    except httpx.TransportError:
        if pending is not None:
            raise pending from None
        if not is_complete():
            raise


class TerminalResponseError(AgentError):
    """Only the Responses parser can attest to a terminal failure or refusal."""


def response_failure(source, *, event_type=None, secrets=()):
    """A generic stream error or an acceptance receipt cannot release a paid replay."""
    error = source.get('error') or (source if event_type == 'error' else None)
    diagnostics = safe_diagnostics({'error': error}, secrets=secrets, allow_message=True)
    status = source.get('status')
    if status in ('failed', 'incomplete', 'cancelled') or (
            status is None and (event_type in ('response.failed', 'response.incomplete') or response_rejected(diagnostics))):
        return TerminalResponseError('upstream_error', 'Responses 未成功完成；不会自动重试。', diagnostics=diagnostics)
    return AgentError('upstream_outcome_unknown', '尚未收到 Responses 最终结果；请核对原请求，不会自动重试。',
                      diagnostics={**diagnostics, 'category': 'incomplete_stream'})


def validate_response_payload(payload, *, require_completed=False, secrets=()):
    if not isinstance(payload, dict) or not isinstance(payload.get("output", []), list):
        raise AgentError("upstream_outcome_unknown", "Responses 返回格式无效，无法确认最终结果。")
    status = payload.get("status")
    if payload.get("error") or status not in (("completed",) if require_completed else (None, "completed")):
        raise response_failure(payload, secrets=secrets)
    return payload


def _reject_partial_response(response):
    # These POSTs never request a range. Check framing before either reader
    # consumes bytes, even when a suffix could parse as a complete result.
    if response.status_code == 206 or "content-range" in response.headers:
        raise AgentError("upstream_outcome_unknown", "仅收到部分 Responses 数据；请核对原请求，不会自动重试。",
                         diagnostics={"category": "incomplete_stream"})


def _complete_body(response, size):
    """On interruption never read ahead to see whether a JSON prefix was final."""
    headers = response.headers
    if (not 0 < size <= MAX_RESPONSE_BYTES or "transfer-encoding" in headers
            or headers.get("content-encoding", "identity").lower() != "identity"):
        return False
    length = headers.get("content-length")
    if length is not None:
        if length.strip() != str(size):
            return False
        if response.num_bytes_downloaded == size:
            return True
    # Only a fully buffered HTTPX response can vouch for an unframed body.
    with suppress(httpx.ResponseNotRead):
        return response.is_closed and len(response.content) == size
    return False


def read_response_json(response, check_running, *, too_large, on_interrupted=None):
    """Check every chunk, but protect an already delivered final before unwinding."""
    _reject_partial_response(response)
    size = 0
    chunks = []
    try:
        for chunk in response.iter_bytes():
            size += len(chunk)
            if size > MAX_RESPONSE_BYTES:
                raise AgentError("upstream_error", too_large)
            chunks.append(chunk)
            check_running()
    except (AgentError, sqlite3.Error, OSError, httpx.TransportError, httpx.StreamClosed):
        if on_interrupted is not None and _complete_body(response, size):
            try:
                final = validate_response_payload(json.loads(b"".join(chunks)), require_completed=True)
            except (ValueError, RecursionError):
                pass  # Preserve the original stop/error for an invalid terminal.
            else:
                on_interrupted(final)
        raise
    return json.loads(b"".join(chunks))


def _sse_batches(response, too_large):
    """Yield an iterator of complete events per delivered chunk, with no lookahead.

    HTTPX iter_lines() can fetch another chunk while draining its iterator.
    Keeping framing here lets a stopped reader inspect only in-memory events.
    """
    size = 0
    fragments, data_lines = [], []
    event_id = None
    previous_cr = False

    def feed(text):
        nonlocal size, previous_cr, event_id
        start = int(previous_cr and text.startswith("\n"))
        previous_cr = text.endswith("\r")
        for end in _SSE_NEWLINE.finditer(text, start):
            fragment = text[start:end.start()]
            size += len(fragment.encode("utf-8"))
            if size > MAX_RESPONSE_BYTES:
                raise AgentError("upstream_error", too_large)
            fragments.append(fragment)
            start = end.end()
            line = "".join(fragments)
            fragments.clear()
            if line.startswith("data:"):
                data_lines.append(line[5:].lstrip(" "))
            elif line.startswith("id:"):
                event_id = line[3:].strip()
            elif not line and data_lines:
                data = "\n".join(data_lines)
                data_lines.clear()
                yield data, event_id
                event_id = None
        if start < len(text):
            fragment = text[start:]
            size += len(fragment.encode("utf-8"))
            if size > MAX_RESPONSE_BYTES:
                raise AgentError("upstream_error", too_large)
            fragments.append(fragment)

    for text in response.iter_text():
        if text:
            yield feed(text)
    # Only a clean EOF may finish the last line without a blank separator.
    yield feed("\n\n")


def _completed_event(event, *, require_status):
    payload = event.get("response")
    # Only the interactive Responses path accepts the event type as finality
    # for a gateway which omitted status. Forced single-image calls stay strict.
    if not require_status and isinstance(payload, dict) and "status" not in payload:
        return {**payload, "status": "completed"}
    return payload


def _buffered_final(event, rest, known_items, *, require_status):
    """Inspect the current batch only. A tool output alone is never a terminal."""
    items = dict(known_items)
    try:
        while True:
            if not isinstance(event, dict):
                return None
            kind = event.get("type")
            if kind in {"error", "response.failed", "response.incomplete", "response.cancelled"}:
                return None
            if kind == "response.output_item.done":
                item = event.get("item")
                if isinstance(item, dict) and item.get("id"):
                    items[item["id"]] = item
            if kind == "response.completed":
                payload = validate_response_payload(_completed_event(event, require_status=require_status),
                                                    require_completed=True)
                return payload if "output" in payload else {**payload, "output": list(items.values())}
            raw, _ = next(rest)
            event = json.loads(raw)
    except (StopIteration, TypeError, ValueError, RecursionError):
        return None


def read_sse_terminal(response, check_running, on_progress, *, too_large, known_items, on_interrupted, require_status):
    """Handle progress and its stop checks before leaving the delivered batch."""
    _reject_partial_response(response)
    for batch in _sse_batches(response, too_large):
        checked = False
        for raw, event_id in batch:
            if raw == "[DONE]":
                continue
            event = json.loads(raw)
            if not isinstance(event, dict):
                raise AgentError("upstream_outcome_unknown", "Responses 事件格式无效，无法确认最终结果。")
            if event.get("type") == "response.completed":
                return _completed_event(event, require_status=require_status)
            try:
                check_running()
                checked = True
                on_progress(event, event_id)
            except (AgentError, sqlite3.Error, OSError) as exc:
                # A stop can land after the first check but before a
                # progress job is created. Never read the next chunk or
                # reinterpret a refusal, invalid input or budget failure.
                if isinstance(exc, AgentError) and exc.code not in {"stopped", "interrupted", "not_found"}:
                    raise
                if on_interrupted is not None:
                    final = _buffered_final(event, batch, known_items, require_status=require_status)
                    if final is not None:
                        on_interrupted(final)
                raise
        if not checked:
            # A partial line or a heartbeat may be all the transport delivered.
            # Check before asking it to block again, without draining a prefix.
            check_running()
    message = ("原生图片流已断开，未收到最终结果；不会自动重试。" if require_status else
               "Responses 流已断开，未收到最终结果；不会自动重试。")
    raise AgentError("upstream_outcome_unknown", message)


def read_native_response(response, check_running, *, secrets=(), on_interrupted=None):
    """Read one bounded response without retrying or accepting partial images."""
    if "text/event-stream" not in response.headers.get("content-type", ""):
        payload = read_response_json(response, check_running, too_large="原生图片数据过大。",
                                     on_interrupted=on_interrupted)
        return validate_response_payload(payload, require_completed=True, secrets=secrets)

    output = {}

    def record_progress(event, _):
        kind = event.get("type")
        if kind in {"error", "response.failed", "response.incomplete", "response.cancelled"}:
            source = event.get('response') if isinstance(event.get('response'), dict) else event
            raise response_failure(source, event_type=kind, secrets=secrets)
        if kind == "response.output_item.done":
            item = event.get("item")
            if isinstance(item, dict) and item.get("id"):
                output[item["id"]] = item

    final = read_sse_terminal(response, check_running, record_progress, too_large="原生图片数据过大。",
                              known_items=output, on_interrupted=on_interrupted, require_status=True)
    payload = validate_response_payload(final, require_completed=True, secrets=secrets)
    if "output" not in payload:
        payload = {**payload, "output": list(output.values())}
    try:
        check_running()
    except (AgentError, sqlite3.Error, OSError):
        if on_interrupted is not None:
            on_interrupted(payload)
        raise
    return payload


def redact(value, secrets=()):
    if isinstance(value, str):
        for secret in secrets:
            if secret:
                value = value.replace(secret, "[redacted]")
        return value
    if isinstance(value, list):
        return [redact(item, secrets) for item in value]
    if isinstance(value, dict):
        return {redact(key, secrets): redact(item, secrets) for key, item in value.items()
                if str(key).lower() not in {"api_key", "apikey", "authorization", "headers"}}
    return value


def safe_output(items, secrets=(), *, error_secrets=()):
    result = []
    for raw in items if isinstance(items, list) else []:
        if not isinstance(raw, dict) or not isinstance(raw.get("type"), str):
            continue
        item = redact(dict(raw), secrets)
        if 'error' in item:
            item['error'] = safe_diagnostics({'error': item['error']}, secrets=(*secrets, *error_secrets), allow_message=True).get('error', {})
        if item["type"] == "image_generation_call":
            item.pop("result", None)
        if item["type"] == "function_call" and isinstance(item.get("arguments"), str):
            with suppress(ValueError, TypeError):
                # Tool arguments are JSON nested inside a string. Decode first
                # so escaped credential echoes cannot bypass exact redaction.
                item["arguments"] = encoded(redact(json.loads(item["arguments"]), secrets))
        result.append(item)
    return result


def merge_output(previous, updates):
    result = list(previous)
    for value in updates:
        identity = value.get("id") or value.get("call_id")
        index = next((i for i, old in enumerate(result) if identity and old.get("type") == value.get("type") and (old.get("id") or old.get("call_id")) == identity), None)
        if index is None:
            result.append(value)
        else:
            result[index] = value
    return result


def _message_parts(item):
    """Compare message bodies without changing the original receipt."""
    return [{k: v for k, v in part.items() if k != 'annotations' or v != []}
            if isinstance(part, dict) else part for part in item.get('content') or []]


def _draft_body(item):
    """Presentation metadata cannot turn known draft text into an answer."""
    return ''.join(p['text'] for p in item.get('content') or []
                   if isinstance(p, dict) and isinstance(p.get('text'), str)).strip()


def _is_answer(item):
    return (item.get("type") == "message" and item.get("phase") != "commentary"
            and not item.get("unverifiedCommentary"))


def has_answer_text(items):
    """Check actual message bodies before any citation Markdown is appended."""
    for item in items:
        if not _is_answer(item):
            continue
        for part in item.get("content", []):
            if not isinstance(part, dict) or part.get("type") not in ("output_text", "text", "refusal"):
                continue
            value = part.get("refusal" if part["type"] == "refusal" else "text")
            if isinstance(value, str) and value.strip():
                return True
    return False


def output_text(items):
    parts = []
    for item in items:
        if not _is_answer(item):
            continue
        for part in item.get("content", []):
            if not isinstance(part, dict):
                continue
            text = part.get("text") or part.get("refusal") or ""
            if not isinstance(text, str):
                continue
            # Keep the upstream citation alongside the corresponding text block.
            links = []
            for annotation in part.get("annotations", []):
                if isinstance(annotation, dict) and annotation.get("type") == "url_citation":
                    url = annotation.get("url", "")
                    if isinstance(url, str) and url.startswith(("https://", "http://")):
                        title = str(annotation.get("title") or url).replace("[", "\\[").replace("]", "\\]")
                        links.append(f"[{title}]({url.replace(')', '%29')})")
            parts.append(text + ("\n\n" + " · ".join(dict.fromkeys(links)) if links else ""))
    return "\n\n".join(parts)


class ResponseOutput:
    """One model step's sanitized stream, including provisional message identity."""

    def __init__(self, request_id, step, previous=(), secrets=(), *, error_secrets=()):
        self.request_id, self.step = request_id, step
        self.base_output = list(previous)
        self.secrets = secrets
        self.error_secrets = error_secrets
        self.current_output = []
        self.continuation = {}
        self.stream_item_ids = {}
        self.provisional_message_ids = set()
        self.seen_delta_events, self.completed_message_ids = set(), set()

    def _provider_output(self, items, *, terminal=False):
        # Client-owned function results are produced by execute_calls, never by
        # the provider. Validate the complete incoming batch before merging, so
        # a forged result cannot skip execution or replace a real base receipt.
        if any(isinstance(item, dict) and item.get('type') == 'function_call_output'
               for item in (items if isinstance(items, list) else [])):
            # A streamed item alone cannot attest to the final outcome.
            error = TerminalResponseError if terminal else AgentError
            raise error('upstream_error', '供应商返回了不受信任的工具回执；本轮已停止，不会自动执行或重发。')
        clean = safe_output(items, self.secrets, error_secrets=self.error_secrets)
        for item in clean:
            item.pop('unverifiedCommentary', None)  # Local review status, never a provider field.
        return clean

    def _continue_item(self, item):
        # Some SSE gateways emit these fields only on added/done. Carry them
        # across sparse receipts for that exact item, never across steps.
        kind, identity = item["type"], item.get("id")
        if not isinstance(identity, str) or not identity or kind not in ("message", "reasoning"):
            return
        field = "phase" if kind == "message" else "encrypted_content"
        key = (kind, identity)
        value = item.get(field)
        if isinstance(value, str) and value and (kind == "reasoning" or value in ("commentary", "final_answer")):
            self.continuation[key] = value
        elif value is None and key in self.continuation:
            item[field] = self.continuation[key]

    def _bind_message_id(self, slot, identity):
        provisional = self.stream_item_ids.get(slot)
        if not identity or provisional not in self.provisional_message_ids or identity in self.stream_item_ids.values():
            return
        # A late ID may arrive even on a duplicate delta. Move only the phase
        # of this slot's provisional message, never reasoning or another step.
        phase = self.continuation.pop(("message", provisional), None)
        if phase:
            self.continuation.setdefault(("message", identity), phase)
        self.current_output[:] = [{**o, "id": identity} if o["type"] == "message" and o.get("id") == provisional
                                  else o for o in self.current_output]
        self.provisional_message_ids.discard(provisional)
        self.stream_item_ids[slot] = identity

    def publish(self, items):
        clean = self._provider_output(items)
        for i, item in enumerate(clean):
            self._continue_item(item)
            if not item.get("id") and not item.get("call_id") and i < len(self.current_output) and self.current_output[i].get("type") == item.get("type"):
                if self.current_output[i].get("id"):
                    item["id"] = self.current_output[i]["id"]
                self.current_output[i] = item
            else:
                if not item.get("id") and not item.get("call_id"):
                    item["id"] = f"agent-output-{self.request_id}-{self.step}-{i}"
                self.current_output = merge_output(self.current_output, [item])
        combined = merge_output(self.base_output, self.current_output)
        return combined

    def delta(self, event, event_id=None):
        delta = str(event.get("delta", ""))
        slot = event.get("output_index", 0)
        index = event.get("content_index", 0)
        if not isinstance(slot, int) or isinstance(slot, bool) or not 0 <= slot < 4096:
            raise AgentError("upstream_error", "Responses 输出索引无效。")
        if not isinstance(index, int) or isinstance(index, bool) or not 0 <= index < 256:
            raise AgentError("upstream_error", "Responses 文本片段索引无效。")
        sequence = event.get("sequence_number")
        label = event_id or event.get("event_id")
        event_key = ("sequence", sequence, slot, index) if isinstance(sequence, int) and not isinstance(sequence, bool) and sequence >= 0 else (
            ("event", label, slot, index) if isinstance(label, str) and label else None)
        # Content is not an identity: two legitimate events may
        # contain the same words. Slots survive late message IDs.
        duplicate = event_key is not None and event_key in self.seen_delta_events
        if event_key is not None:
            self.seen_delta_events.add(event_key)
        identity = redact(event.get("item_id"), self.secrets) or self.stream_item_ids.get(slot)
        self._bind_message_id(slot, identity)
        if duplicate:
            # A retransmission can still establish a late ID.
            return self.publish([])
        if identity in self.completed_message_ids:
            return
        message = next((o for o in reversed(self.current_output) if o.get("type") == "message" and o.get("id") == identity), None)
        message = dict(message) if message else {"id": identity or f"agent-output-{self.request_id}-{self.step}-text-{slot}", "type": "message", "role": "assistant"}
        if not identity:
            self.provisional_message_ids.add(message["id"])
        self.stream_item_ids[slot] = message["id"]
        content = [dict(p) for p in message.get("content", [])]
        while len(content) <= index:
            content.append({"type": "output_text", "text": ""})
        content[index] = {**content[index], "type": "output_text", "text": content[index].get("text", "") + delta}
        message["content"] = content
        return self.publish([message])

    def item(self, event):
        item, kind = event['item'], event['type']
        item = self._provider_output([item])[0]
        slot = event.get("output_index", 0)
        provisional = self.stream_item_ids.get(slot)
        if (kind == "response.output_item.done" and item.get("type") in ("message", "reasoning")
                and not item.get("id") and not item.get("call_id") and "output_index" in event):
            if provisional and any(o.get("id") == provisional and o.get("type") == item["type"] for o in self.current_output):
                item["id"] = provisional
        if item.get("type") == "message" and kind == "response.output_item.added":
            if not item.get("id") and not item.get("call_id") and "output_index" in event:
                item["id"] = f"agent-output-{self.request_id}-{self.step}-text-{slot}"
                self.provisional_message_ids.add(item["id"])
            prior_ids = {item.get("id")}
            if provisional in self.provisional_message_ids:
                prior_ids.add(provisional)
            prior = next((o for o in self.current_output if o.get("id") in prior_ids and o.get("type") == "message"), {})
            if prior.get("content"):
                item = {**item, "content": prior["content"]}
        if item.get("type") == "message":
            self._bind_message_id(slot, item.get("id"))
        if item.get("id"):
            self.stream_item_ids[slot] = item["id"]
            if kind == "response.output_item.done" and item.get("type") == "message":
                self.completed_message_ids.add(item["id"])
        return self.publish([item])

    def complete(self, output):
        clean = self._provider_output(output, terminal=True)
        # Some streams withhold the message ID until response.completed.
        # Only a single unchanged provisional message can be bound this way.
        if len(clean) == len(self.current_output) == 1:
            item, prior = clean[0], self.current_output[0]
            if (item["type"] == prior["type"] == "message" and prior.get("content")
                    and _message_parts(prior) == _message_parts(item) and prior.get("id") == self.stream_item_ids.get(0)):
                self._bind_message_id(0, item.get("id"))
        # A compacted or reordered terminal list invalidates positional
        # inference even if a missing ID happens to have the right type.
        aligned = len(clean) == len(self.current_output)
        anonymous_messages = set()
        for item, prior in zip(clean, self.current_output):
            if not aligned or item["type"] != prior["type"] or (item.get("id") and item["id"] != prior.get("id")):
                aligned = False
                break
            if item["type"] == "message" and not item.get("id"):
                # Same-type messages can also be reordered. Content may veto
                # a slot match but must never identify a different slot.
                body = encoded(_message_parts(item))
                if body in anonymous_messages or (prior.get("content") and _message_parts(prior) != _message_parts(item)):
                    aligned = False
                    break
                anonymous_messages.add(body)
        # With reordered anonymous messages a matching body can rule out
        # publication, but cannot establish identity or a provider phase.
        drafts = {_draft_body(m) for m in self.current_output
                  if m['type'] == 'message' and m.get('phase') == 'commentary' and m.get('content')}
        drafts.discard('')
        for i, item in enumerate(clean):
            if not item.get("id") and not item.get("call_id"):
                candidate = self.current_output[i] if i < len(self.current_output) and self.current_output[i].get("type") == item.get("type") else None
                identity = candidate.get("id") if candidate else None
                if item["type"] in ("message", "reasoning") and (
                        not aligned or self.stream_item_ids.get(i) != identity):
                    identity = None
                if (not identity and drafts and item["type"] == "message" and item.get("phase") is None
                        and _draft_body(item) in drafts):
                    item['unverifiedCommentary'] = True
                item["id"] = identity or f"agent-output-{self.request_id}-{self.step}-{i}"
            self._continue_item(item)
        self.current_output = clean
        combined = merge_output(self.base_output, self.current_output)
        return combined
