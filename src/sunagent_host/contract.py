"""The frozen contract between the host and a domain App.

A domain App (a browser console, a quoting workbench, a native shell) talks to
the host through three things only: HTTP commands, the event frames a session
streams, and the session record the host persists.  This module names them so
both sides can agree on one version instead of importing each other's
internals.

The frame vocabulary itself stays in the runtime
(:mod:`agent_runtime.channels.webui`): it is a channel, not a host feature.
This module re-exports it under one name so the host can assert that what it
relays is still what it promised.
"""

from __future__ import annotations

from importlib.metadata import PackageNotFoundError, version

from agent_runtime.channels.webui import (
    FRAME_DELTA,
    FRAME_RUN_COMPLETED,
    FRAME_RUN_ERROR,
    FRAME_RUN_STARTED,
    FRAME_SEGMENT,
    FRAME_TOOL_COMPLETED,
    FRAME_TOOL_FAILED,
    FRAME_TOOL_STARTED,
)


#: Bumped on any breaking change to the commands, frames, or session record.
CONTRACT_VERSION = 1

FRAME_TYPES = frozenset({
    FRAME_RUN_STARTED,
    FRAME_DELTA,
    FRAME_TOOL_STARTED,
    FRAME_TOOL_COMPLETED,
    FRAME_TOOL_FAILED,
    FRAME_SEGMENT,
    FRAME_RUN_COMPLETED,
    FRAME_RUN_ERROR,
})

#: Fields a persisted session record carries.  A domain App may read these;
#: it never needs to understand ``agent_runtime.agent.Conversation``.
SESSION_RECORD_FIELDS = (
    "id",
    "title",
    "created_at",
    "updated_at",
    "segments",
    "messages",
    "model",
    "harness",
    "origin",
    "pinned",
    "summary",
    "summary_boundary",
)

#: Fields of one session summary (``GET /api/sessions``).
SESSION_SUMMARY_FIELDS = (
    "id",
    "title",
    "created_at",
    "updated_at",
    "busy",
    "model",
    "harness",
    "harness_locked",
    "origin",
    "pinned",
)


def runtime_version() -> str:
    """The installed ``sunagent`` version, or ``"unknown"`` from a source tree."""
    try:
        return version("sunagent")
    except PackageNotFoundError:  # pragma: no cover - installed packages have it
        return "unknown"


def version_payload() -> dict[str, object]:
    """Body of ``GET /api/version``."""
    return {"contract": CONTRACT_VERSION, "runtime": runtime_version()}


__all__ = [
    "CONTRACT_VERSION",
    "FRAME_DELTA",
    "FRAME_RUN_COMPLETED",
    "FRAME_RUN_ERROR",
    "FRAME_RUN_STARTED",
    "FRAME_SEGMENT",
    "FRAME_TOOL_COMPLETED",
    "FRAME_TOOL_FAILED",
    "FRAME_TOOL_STARTED",
    "FRAME_TYPES",
    "SESSION_RECORD_FIELDS",
    "SESSION_SUMMARY_FIELDS",
    "runtime_version",
    "version_payload",
]
