"""FastAPI application for the generic SunAgent host.

The host owns the commands that are the same for every domain App: sessions,
turns, the event stream, observation, workspace inspection and the system
endpoints.  Everything product-specific -- the board, a restart action, a
quoting workbench, the static front end -- arrives through ``routers`` and
``lifespan``; the host never imports it.

``create_app`` is the one extension point.  A domain App builds its
``SessionStore`` and ``TurnService``, wires its own callbacks, then calls this
function with its routers and lifespan.
"""

from __future__ import annotations

import logging
import signal
import weakref
from collections.abc import AsyncIterator, Callable, Sequence
from contextlib import asynccontextmanager
from typing import Any

from dotenv import load_dotenv
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from ..inspect.workspace import WorkspaceBrowser
from ..observation import ObservationStore
from ..turns import TurnService
from .api import observation as observation_api
from .api import sessions as sessions_api
from .api import system as system_api
from .api import workspace as workspace_api
from .auth import auth_warning


logger = logging.getLogger(__name__)

_APPS: "weakref.WeakSet[FastAPI]" = weakref.WeakSet()


def shutdown_active_sessions() -> None:
    """Close event streams and stop running turns of every app."""
    for app in list(_APPS):
        turns = getattr(app.state, "turns", None)
        if turns is not None:
            turns.shutdown()


def _install_exit_handlers() -> None:
    """Close event streams when the process is asked to stop."""
    previous: dict[int, Any] = {}

    def handle(signum: int, frame: Any) -> None:
        shutdown_active_sessions()
        handler = previous.get(signum)
        if handler not in (None, signal.SIG_DFL, signal.SIG_IGN):
            handler(signum, frame)
        elif signum == signal.SIGINT:
            raise KeyboardInterrupt

    for signum in (signal.SIGINT, signal.SIGTERM):
        try:
            previous[signum] = signal.getsignal(signum)
            signal.signal(signum, handle)
        except (OSError, ValueError):  # pragma: no cover - not the main thread
            previous.pop(signum, None)


def create_app(turns: TurnService, *,
               routers: Sequence[Any] = (),
               lifespan: Callable[[FastAPI], Any] | None = None,
               auth: Any = None,
               cors_origins: Sequence[str] = (),
               health_contributor: Callable[[], dict[str, Any]] | None = None,
               observation: ObservationStore | None = None,
               workspace: WorkspaceBrowser | None = None) -> FastAPI:
    """Build the host app around one turn service.

    ``routers`` is the only extension point for domain commands; ``lifespan``
    wraps the host's own startup/teardown so a domain App can start and stop
    its worker with the right ordering; ``auth`` is ``None``, ``BasicAuth`` or
    ``BearerToken``; ``cors_origins`` is for a native shell whose origin is
    not the host's.
    """
    load_dotenv(override=False)
    sessions = turns.sessions
    observation = observation if observation is not None else ObservationStore(sessions)
    browser = workspace if workspace is not None else WorkspaceBrowser()

    @asynccontextmanager
    async def host_lifespan(app: FastAPI) -> AsyncIterator[None]:
        _install_exit_handlers()
        try:
            if lifespan is None:
                yield
            else:
                async with lifespan(app):
                    yield
        finally:
            # Backstop for the paths that do not run the entry point.  The
            # domain lifespan has already stopped its worker above, so the
            # turns below cancel after it, not during it.
            turns.shutdown()

    app = FastAPI(title="SunAgent Host", docs_url="/api/docs",
                  redoc_url=None, lifespan=host_lifespan)
    app.state.turns = turns
    app.state.sessions = sessions
    app.state.runner = turns.runner
    app.state.observation = observation
    app.state.workspace = browser
    _APPS.add(app)

    if auth is not None:
        auth.install(app)
        logger.info("host.auth.enabled strategy=%s",
                    type(auth).__name__)
    else:
        logger.info("host.auth.disabled (%s)", auth_warning())
    if cors_origins:
        # Added last so it is the outermost layer: a preflight must not be
        # challenged by a Basic/Bearer middleware.
        app.add_middleware(CORSMiddleware,
                           allow_origins=list(cors_origins),
                           allow_methods=["*"],
                           allow_headers=["*"])

    app.include_router(system_api.create_router(
        turns, health_contributor=health_contributor))
    app.include_router(sessions_api.create_router(turns))
    app.include_router(observation_api.create_router(observation))
    app.include_router(workspace_api.create_router(browser))
    for router in routers:
        app.include_router(router)
    return app


__all__ = ["create_app", "shutdown_active_sessions"]
