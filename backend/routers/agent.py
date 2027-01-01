import asyncio
import sqlite3
import time
from copy import copy

from fastapi import APIRouter, File, Form, HTTPException, Query, Request, UploadFile
from fastapi.encoders import jsonable_encoder
from fastapi.responses import JSONResponse, StreamingResponse
from starlette.concurrency import run_in_threadpool

from backend.agent_schemas import AgentConfigSave, AgentConversationCreate, AgentConversationPatch, AgentEditingTaskPatch, AgentTaskContextPatch, AgentPromptExecutionCreate, AgentResume, AgentRoundCreate
from backend.services.agent_execution import schedule_request, stop_request
from backend.services.agent_repository import ACTIVE_STATES, MAX_REFERENCE_BYTES, AgentError, AgentRepository, encoded
from backend.services.agent_progress import ProgressLimit, ProgressSession

router = APIRouter(prefix="/agent", tags=["agent"])
PROGRESS_INTERVAL = 0.15
PROGRESS_HEARTBEAT = 10.0


def repo(request):
    return AgentRepository(request.app.state.library_path)


@router.get("/config")
def get_config(request: Request):
    return repo(request).config()


@router.put("/config")
def save_config(payload: AgentConfigSave, request: Request):
    return repo(request).save_config(payload)


@router.get("/conversations")
def list_conversations(request: Request, limit: int = Query(50, ge=1, le=100),
                       cursor: str | None = Query(None, pattern=r"^\d+$", max_length=19),
                       q: str | None = Query(None, max_length=200)):
    if cursor and int(cursor) > 2**63 - 1:
        raise HTTPException(status_code=422, detail="Conversation cursor is out of range")
    return repo(request).list_conversations(limit, cursor, q)


@router.post("/conversations")
def create_conversation(payload: AgentConversationCreate, request: Request):
    return repo(request).create_conversation(payload)


def _snapshot_response(snapshot):
    # Public snapshots already contain JSON values. Encode in the sync route's
    # worker, avoiding a second traversal on the event loop for large chats.
    response = JSONResponse(snapshot)
    # Preserve FastAPI's default nested _sa* key filtering for legacy metadata.
    # A matching string value just selects the slower, equivalent encoder.
    if b'"_sa' in response.body:
        return JSONResponse(jsonable_encoder(snapshot))
    return response


@router.get("/conversations/{conversation_id}")
def get_conversation(conversation_id: str, request: Request):
    return _snapshot_response(repo(request).snapshot(conversation_id))


@router.patch("/conversations/{conversation_id}")
def patch_conversation(conversation_id: str, payload: AgentConversationPatch, request: Request):
    return repo(request).patch_conversation(conversation_id, payload)


@router.patch('/conversations/{conversation_id}/editing-task')
def patch_editing_task(conversation_id: str, payload: AgentEditingTaskPatch, request: Request):
    return repo(request).patch_editing_task(conversation_id, payload)


@router.patch('/conversations/{conversation_id}/task-context')
def patch_task_context(conversation_id: str, payload: AgentTaskContextPatch, request: Request):
    return repo(request).patch_task_context(conversation_id, payload)


@router.delete("/conversations/{conversation_id}")
def delete_conversation(conversation_id: str, request: Request):
    return repo(request).delete(conversation_id)


@router.post("/conversations/{conversation_id}/rounds")
def create_round(conversation_id: str, payload: AgentRoundCreate, request: Request):
    result, created = repo(request).create_round(conversation_id, payload, on_commit=schedule_request)
    return JSONResponse(result, status_code=202 if created else 200)


@router.post('/conversations/{conversation_id}/prompt-executions')
def create_prompt_execution(conversation_id: str, payload: AgentPromptExecutionCreate, request: Request):
    result, created = repo(request).create_prompt_execution(conversation_id, payload, on_commit=schedule_request)
    return JSONResponse(result, status_code=202 if created else 200)


@router.get('/prompt-executions/{request_id}')
def get_prompt_execution(request_id: str, request: Request, conversation_id: str = Query(..., min_length=1, max_length=100)):
    return repo(request).prompt_execution_receipt(request_id, conversation_id)


@router.delete("/conversations/{conversation_id}/rounds/{round_id}")
def delete_round(conversation_id: str, round_id: str, request: Request):
    return repo(request).delete(conversation_id, round_id)


@router.get("/requests/{request_id}")
def get_request(request_id: str, request: Request):
    return _snapshot_response(repo(request).snapshot(request_id=request_id))


def _initial_frame(snapshot):
    """Encode the full history off the event loop, before the final marker check."""
    session = ProgressSession(snapshot)
    frame = 'event: snapshot\nid: ' + session.identity['epoch'] + ':0\ndata: ' + encoded(session.initial(snapshot)) + '\n\n'
    return session, frame


def _pending_update(repository, request_id, session):
    """Prepare a patch without advancing the browser's last published cursor."""
    view = repository.progress_view(request_id)
    # patch replaces the cursor and view, never mutating the previous view.
    # A shallow copy avoids copying messages and keeps a rejected patch local.
    pending = copy(session)
    patch = pending.patch(view)
    frame = None
    if patch:
        frame = f"event: patch\nid: {pending.identity['epoch']}:{pending.sequence}\ndata: {encoded(patch)}\n\n"
    return pending, frame, view['request']['state'] not in ACTIVE_STATES


async def progress_events(request, repository, request_id, token, snapshot, structure=None):
    """Observe durable progress only; retain one bounded current-round view."""
    if structure is None:
        structure = await run_in_threadpool(repository.progress_structure, request_id)
    if await request.is_disconnected():
        return
    session, initial = await run_in_threadpool(_initial_frame, snapshot)
    terminal = snapshot['request']['state'] not in ACTIVE_STATES
    snapshot = None
    if await request.is_disconnected():
        return
    if terminal:
        # A safe resume can commit while reading or encoding the history.
        # Don't stop the observer with an obsolete terminal snapshot.
        try:
            if await run_in_threadpool(repository.progress_markers, request_id) != (token, structure):
                yield 'event: resync\ndata: {"reason":"structure_changed"}\n\n'
                return
        except AgentError:
            yield 'event: fallback\ndata: {"reason":"unavailable"}\n\n'
            return
    yield initial
    initial = None
    if terminal:
        return
    if session.view is None:
        yield 'event: fallback\ndata: {"reason":"view_limit"}\n\n'
        return
    last_sent = time.monotonic()
    while not await request.is_disconnected():
        if time.monotonic() - last_sent >= PROGRESS_HEARTBEAT:
            yield "event: heartbeat\ndata: {}\n\n"
            last_sent = time.monotonic()
        await asyncio.sleep(PROGRESS_INTERVAL)
        if await request.is_disconnected():
            return
        try:
            current, current_structure = await run_in_threadpool(repository.progress_markers, request_id)
            if current_structure != structure:
                yield 'event: resync\ndata: {"reason":"structure_changed"}\n\n'
                return
            if current != token:
                # Capture before assembly, never stamp an older view with a
                # newer marker. Concurrent writes are picked up next iteration.
                token = current
                pending, frame, terminal = await run_in_threadpool(_pending_update, repository, request_id, session)
                # A branch/history change while projecting must be a resync,
                # not a patch that silently updates only part of the history.
                if terminal:
                    latest, current_structure = await run_in_threadpool(repository.progress_markers, request_id)
                    if latest != token and current_structure == structure:
                        # A safe resume raced the read or serialization. Retain
                        # the last delivered sequence for the next patch.
                        continue
                else:
                    current_structure = await run_in_threadpool(repository.progress_structure, request_id)
                if current_structure != structure:
                    yield 'event: resync\ndata: {"reason":"structure_changed"}\n\n'
                    return
                if frame:
                    session = pending
                    yield frame
                    last_sent = time.monotonic()
                if terminal:
                    return
        except ProgressLimit as exc:
            yield 'event: fallback\ndata: ' + encoded({'reason': str(exc)}) + '\n\n'
            return
        except AgentError:
            yield 'event: fallback\ndata: {"reason":"unavailable"}\n\n'
            return
        except ValueError:
            yield 'event: resync\ndata: {"reason":"structure_changed"}\n\n'
            return


@router.get("/requests/{request_id}/events")
async def get_request_events(request_id: str, request: Request):
    repository = await run_in_threadpool(repo, request)
    token, structure = await run_in_threadpool(repository.progress_markers, request_id)
    snapshot = await run_in_threadpool(repository.snapshot, request_id=request_id)
    # Every GET begins a new epoch/snapshot, including an expired Last-Event-ID.
    # Reconnecting restores observation and never schedules provider work.
    return StreamingResponse(progress_events(request, repository, request_id, token, snapshot, structure),
                             media_type="text/event-stream",
                             headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"})


@router.get("/requests/{request_id}/local-result-recovery")
def get_local_result_recovery(request_id: str, request: Request, cursor: str | None = Query(default=None, max_length=160)):
    try:
        value = repo(request).local_result_recovery_status(request_id, cursor=cursor)
        return JSONResponse(value, headers={'Cache-Control': 'no-store'})
    except (sqlite3.Error, OSError):
        raise AgentError('local_result_pending', '本地登记暂时不可用；原图片已保留，不会重新请求供应商。', 503) from None
    except ValueError:
        raise AgentError('local_result_scan_invalid', '本地检查位置无效；请重新检查原结果。', 400) from None


@router.post("/requests/{request_id}/recover-results")
def recover_request_results(request_id: str, request: Request):
    """Restore this request's obtained images without resuming model execution."""
    try:
        return repo(request).recover_request_results(request_id)
    except (sqlite3.Error, OSError):
        raise AgentError('local_result_pending', '本地登记暂时不可用；原图片已保留，不会重新请求供应商。', 503) from None


@router.post("/requests/{request_id}/stop")
def stop(request_id: str, request: Request):
    return stop_request(request.app.state.library_path, request_id)


@router.post("/requests/{request_id}/resume")
def resume(request_id: str, payload: AgentResume, request: Request):
    repository = repo(request)
    created = repository.resume(request_id, payload.resumeId)
    if created:
        schedule_request(request.app.state.library_path, request_id)
    return JSONResponse(repository.snapshot(request_id=request_id), status_code=202 if created else 200)


@router.post("/uploads")
async def upload(request: Request, file: UploadFile = File(...), kind: str = Form("reference")):
    if kind not in {"reference", "mask"}:
        raise HTTPException(400, detail={"code": "invalid_reference", "message": "上传用途无效。"})
    image = repo(request).store_asset(await file.read(MAX_REFERENCE_BYTES + 1), None, kind)
    return {"uploadId": image["id"], "image": image}
