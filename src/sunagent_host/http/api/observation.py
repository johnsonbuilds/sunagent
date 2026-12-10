"""``/api/observation*``: run records, one session's detail, index refresh."""

from __future__ import annotations

import asyncio
from typing import Any, Callable

from fastapi import APIRouter, HTTPException, Query

from ...observation import (
    DEFAULT_RANGE,
    ObservationError,
    ObservationNotFound,
    ObservationStore,
)


def _parse_origins(raw: str | None) -> tuple[str, ...] | None:
    """Read a comma-separated ``origin`` filter."""
    if not raw:
        return None
    parts = tuple(part.strip() for part in raw.split(",") if part.strip())
    return parts or None


def _observation_call(call: Callable[..., Any], *args: Any,
                      **kwargs: Any) -> Any:
    """Run one observation query, mapping its failures to HTTP."""
    try:
        return call(*args, **kwargs)
    except ObservationNotFound as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ObservationError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


def create_router(observation: ObservationStore) -> APIRouter:
    """Build the observation router for one store."""
    router = APIRouter()

    @router.get("/api/observation/sessions")
    async def observation_sessions(
            range_: str = Query(DEFAULT_RANGE, alias="range"),
            origin: str | None = None,
            harness: str | None = None,
            model: str | None = None,
            q: str | None = None,
            sort: str = "updated_at",
            order: str = "desc",
            page: int = 1,
            page_size: int = 50) -> dict[str, Any]:
        """One row per session: tools, time spent, tokens and cache hits."""
        return await asyncio.to_thread(
            _observation_call, observation.sessions,
            range_=range_, origins=_parse_origins(origin), harness=harness,
            model=model, query=q, sort=sort, order=order,
            page=page, page_size=page_size)

    @router.get("/api/observation/sessions/{session_id}")
    async def observation_session_detail(session_id: str) -> dict[str, Any]:
        """Runs, tool table, context events and the run timeline."""
        return await asyncio.to_thread(
            _observation_call, observation.session_detail, session_id)

    @router.post("/api/observation/refresh")
    async def observation_refresh() -> dict[str, Any]:
        """Rebuild the in-memory index from disk."""
        return await asyncio.to_thread(
            observation.refresh, force=True)

    return router


__all__ = ["create_router"]
