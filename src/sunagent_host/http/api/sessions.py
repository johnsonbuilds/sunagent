"""``/api/sessions*``: conversations, turns and the event stream."""

from __future__ import annotations

import asyncio
import json
import time
from typing import Any

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field

from ...runner import OrchestrationError
from ...sessions import STREAM_STOP, Session, SessionStore
from ...turns import TurnService
from ..errors import (
    orchestration_http_error,
    require_harness,
    require_model,
)


_KEEPALIVE_SECONDS = 15.0


class MessageRequest(BaseModel):
    message: str = Field(default="", max_length=100_000)
    # Replace a running turn: cancel and join it before starting this one.
    replace: bool = False


class PatchSessionRequest(BaseModel):
    title: str | None = Field(default=None, max_length=200)
    model: str | None = None
    harness: str | None = None
    pinned: bool | None = None


class CreateSessionRequest(BaseModel):
    title: str = Field(default="", max_length=200)
    model: str | None = None
    harness: str | None = None


class BranchSessionRequest(BaseModel):
    """Where to fork a conversation: one assistant block."""

    segment_id: str = Field(min_length=1, max_length=200)
    title: str | None = Field(default=None, max_length=200)


def _sse(frame: dict[str, Any]) -> str:
    """Render one frame as a server-sent event."""
    payload = json.dumps(frame, ensure_ascii=False, default=str)
    return f"id: {frame.get('seq', 0)}\ndata: {payload}\n\n"


def _last_event_id(request: Request) -> int:
    raw = request.headers.get("last-event-id") or request.query_params.get("after")
    try:
        return int(raw)
    except (TypeError, ValueError):
        return 0


def _session_detail(session: Session) -> dict[str, Any]:
    return {**session.summary(), "segments": session.segments}


def _require_session(store: SessionStore, session_id: str) -> Session:
    session = store.get(session_id)
    if session is None:
        raise HTTPException(status_code=404, detail="session not found")
    return session


def create_router(turns: TurnService) -> APIRouter:
    """Build the session router for one turn service."""
    sessions = turns.sessions
    runner = turns.runner
    router = APIRouter()

    @router.get("/api/sessions")
    async def list_sessions() -> list[dict[str, Any]]:
        return [session.summary() for session in sessions.list()]

    @router.post("/api/sessions", status_code=201)
    async def create_session(
            payload: CreateSessionRequest | None = None) -> dict[str, Any]:
        title = payload.title if payload is not None else None
        model = payload.model if payload is not None else None
        harness = payload.harness if payload is not None else None
        if model:
            require_model(runner.catalog, model)
        if harness:
            require_harness(runner, harness)
        session = sessions.create(
            title or None,
            model=model or runner.catalog.default,
            harness=harness or runner.harness.id,
        )
        return session.summary()

    @router.get("/api/sessions/{session_id}")
    async def get_session(session_id: str) -> dict[str, Any]:
        return _session_detail(_require_session(sessions, session_id))

    @router.patch("/api/sessions/{session_id}")
    async def patch_session(session_id: str,
                            payload: PatchSessionRequest) -> dict[str, Any]:
        session = _require_session(sessions, session_id)
        harness_changed = bool(
            payload.harness and payload.harness != session.harness)
        if payload.model:
            require_model(runner.catalog, payload.model)
        if harness_changed:
            if session.harness_locked:
                raise HTTPException(
                    status_code=409,
                    detail="harness is locked for this session")
            require_harness(runner, payload.harness or "")

        if payload.title is not None:
            session.title = payload.title.strip() or session.title
        if payload.model:
            session.model = payload.model
        if harness_changed:
            session.harness = payload.harness
        if payload.pinned is not None:
            session.pinned = payload.pinned
        # Pinning is not activity: it must not reorder the unpinned list.
        if payload.title is not None or payload.model or harness_changed:
            session.updated_at = time.time()
        sessions.save(session)
        return _session_detail(session)

    @router.delete("/api/sessions/{session_id}")
    async def delete_session(session_id: str) -> dict[str, Any]:
        session = sessions.get(session_id)
        if session is None:
            raise HTTPException(status_code=404, detail="session not found")
        # Domain workflows detach before the transcript disappears, then the
        # turn is cancelled and joined, and only then is the record unlinked.
        await turns.notify_session_deleting(session_id)
        await turns.cancel_session_turn(session)
        if not sessions.delete(session_id):
            raise HTTPException(status_code=404, detail="session not found")
        await turns.notify_session_deleted(session_id)
        return {"ok": True}

    @router.post("/api/sessions/{session_id}/branch", status_code=201)
    async def branch_session(session_id: str,
                             payload: BranchSessionRequest) -> dict[str, Any]:
        """Copy a conversation up to one of its answers into a new session."""
        session = _require_session(sessions, session_id)
        if session.busy:
            raise HTTPException(status_code=409, detail="session is busy")
        child = sessions.branch(session, payload.segment_id,
                                title=payload.title)
        if child is None:
            raise HTTPException(
                status_code=400,
                detail="this message cannot start a branch")
        return _session_detail(child)

    @router.post("/api/sessions/{session_id}/messages")
    async def send_message(session_id: str,
                           payload: MessageRequest) -> dict[str, Any]:
        session = _require_session(sessions, session_id)
        message = payload.message.strip()
        if not message:
            raise HTTPException(status_code=400, detail="message is empty")
        if session.busy:
            if not payload.replace:
                raise HTTPException(status_code=409, detail="session is busy")
            await turns.cancel_session_turn(session, quiet=True)
            if session.busy:
                raise HTTPException(status_code=409, detail="session is busy")

        try:
            run_id = turns.start_chat_turn(session, message)
        except OrchestrationError as exc:
            raise orchestration_http_error(exc) from exc
        return {"run_id": run_id}

    @router.post("/api/sessions/{session_id}/cancel")
    async def cancel_turn(session_id: str) -> dict[str, Any]:
        session = _require_session(sessions, session_id)
        task = session.task
        if task is None or task.done():
            return {"ok": False}
        task.cancel()
        return {"ok": True}

    @router.get("/api/sessions/{session_id}/events")
    async def session_events(session_id: str,
                             request: Request) -> StreamingResponse:
        session = _require_session(sessions, session_id)
        after = _last_event_id(request)
        queue = session.bus.subscribe()

        async def stream():
            try:
                for frame in session.bus.replay(after):
                    yield _sse(frame)
                while True:
                    if await request.is_disconnected():
                        break
                    try:
                        frame = await asyncio.wait_for(queue.get(),
                                                        timeout=_KEEPALIVE_SECONDS)
                    except asyncio.TimeoutError:
                        yield ": keepalive\n\n"
                        continue
                    if frame is STREAM_STOP:
                        break
                    yield _sse(frame)
            finally:
                session.bus.unsubscribe(queue)

        return StreamingResponse(stream(), media_type="text/event-stream",
                                 headers={"Cache-Control": "no-cache",
                                          "X-Accel-Buffering": "no",
                                          "Connection": "keep-alive"})

    return router


__all__ = ["create_router"]
