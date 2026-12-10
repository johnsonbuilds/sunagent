"""SunAgent host: the generic backend shared by every domain App.

The host sits between the agent runtime and a product UI.  It owns the
sessions, the turns, the event stream, observation and workspace inspection --
the parts every domain App needs -- and nothing that is specific to one of
them.  A domain App (a browser console, a quoting workbench, a native desktop
shell) depends on ``sunagent[host]`` and supplies its own routers, front end
and workflow.

The package has two halves:

``sunagent_host`` (pure Python)
    sessions, turns, observation, trace reading and workspace inspection.
    A native shell can embed this in-process without FastAPI.

``sunagent_host.http`` (needs ``sunagent[host]``)
    the FastAPI binding: ``create_app(turns, ...)``, auth strategies and the
    command routers.  HTTP is the first transport, not the only one.
"""

from __future__ import annotations

from .contract import CONTRACT_VERSION
from .runner import AgentRunner, OrchestrationError
from .sessions import Session, SessionStore
from .turns import TurnOutcome, TurnService


__all__ = [
    "AgentRunner",
    "CONTRACT_VERSION",
    "OrchestrationError",
    "Session",
    "SessionStore",
    "TurnOutcome",
    "TurnService",
]


def __getattr__(name: str):
    """Expose ``create_app`` lazily: building the app needs FastAPI."""
    if name == "create_app":
        from .http.app import create_app
        return create_app
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
