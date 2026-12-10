"""``/api/version``, ``/api/health`` and ``/api/config``."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from fastapi import APIRouter

from ...contract import version_payload
from ...turns import TurnService


def create_router(turns: TurnService, *,
                  health_contributor: Callable[[], dict[str, Any]] | None = None,
                  ) -> APIRouter:
    """Build the system router.

    The host reports only what it owns.  A domain App appends its own fields
    (board size, executor state, …) through ``health_contributor`` instead of
    the host learning about it.
    """
    sessions = turns.sessions
    router = APIRouter()

    @router.get("/api/health")
    async def health() -> dict[str, Any]:
        payload: dict[str, Any] = {"ok": True,
                                   "sessions": len(sessions.list())}
        if health_contributor is not None:
            payload.update(health_contributor())
        return payload

    @router.get("/api/version")
    async def version() -> dict[str, Any]:
        return version_payload()

    @router.get("/api/config")
    async def config() -> dict[str, Any]:
        return turns.runner.status()

    return router


__all__ = ["create_router"]
