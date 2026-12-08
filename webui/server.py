"""FastAPI application that serves the SunAgent web UI.

The server owns session bookkeeping and HTTP plumbing; the agent
channel translates runtime events into browser frames. Every route sits
behind HTTP basic authentication when credentials are configured.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import shlex
import signal
import time
import weakref
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, Callable

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import FileResponse, HTMLResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field, StrictBool

from dotenv import load_dotenv

from agent_runtime.agent import run_turn
from agent_runtime.model_catalog import ModelCatalog, ModelCatalogError
from agent_runtime.plugins import discover_plugins

from .auth import BasicAuthMiddleware, credentials_from_env
from .board import (
    BoardNotFoundError,
    BoardStorageError,
    BoardStore,
    BoardValidationError,
)
from .observation import (
    DEFAULT_RANGE,
    ObservationError,
    ObservationNotFound,
    ObservationStore,
)
from .orchestrator import (
    AgentRunner,
    OrchestrationError,
    WebUIService,
)
from .sessions import STREAM_STOP, Session, SessionStore
from .workspace import WorkspaceBrowser, WorkspaceError


logger = logging.getLogger(__name__)

FRONTEND_ROOT = Path(os.getenv("AGENT_RUNTIME_WEBUI_FRONTEND_DIR")
                     or Path(__file__).resolve().parent / "frontend" / "out").expanduser()

_BUILD_HINT = """<!DOCTYPE html>
<html lang="en" data-theme="dark">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>SunAgent — frontend not built</title>
<style>
  body { margin: 0; min-height: 100vh; display: grid; place-items: center;
         background: #0a0908; color: #eae0d5;
         font: 15px/1.7 -apple-system, BlinkMacSystemFont, "Segoe UI",
               system-ui, sans-serif; }
  main { max-width: 560px; padding: 32px; }
  h1 { margin: 0 0 12px; font-size: 20px; }
  code { display: block; margin-top: 16px; padding: 12px 14px;
         border: 1px solid #2c2a27; border-radius: 8px;
         background: #15130f; color: #c6ac8f;
         font-family: ui-monospace, Menlo, Consolas, monospace; }
</style>
</head>
<body>
<main>
  <h1>SunAgent frontend is not built</h1>
  <p>The Next.js UI has not been generated yet. Build it, then reload:</p>
  <code>cd webui/frontend &amp;&amp; npm install &amp;&amp; npm run build</code>
  <p>A wheel or git-tag install ships no frontend: the build output is not
  versioned. Build it from a source checkout, then point the server at it
  with <code>AGENT_RUNTIME_WEBUI_FRONTEND_DIR</code>.</p>
</main>
</body>
</html>
"""

_KEEPALIVE_SECONDS = 15.0

_RESTART_DELAY_SECONDS = 0.5

_APPS: "weakref.WeakSet[FastAPI]" = weakref.WeakSet()


def shutdown_active_sessions() -> None:
    """Close event streams and stop running turns of every app."""
    for app in list(_APPS):
        executor = getattr(app.state, "executor", None)
        if executor is not None:
            executor.request_stop()
        store = getattr(app.state, "sessions", None)
        if store is not None:
            store.shutdown()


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



class MessageRequest(BaseModel):
    message: str = Field(default="", max_length=100_000)


class CommentRequest(BaseModel):
    body: str = Field(default="", max_length=10_000)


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


class CreateTaskRequest(BaseModel):
    title: str = Field(min_length=1, max_length=200)
    description: str = Field(min_length=1, max_length=20_000)
    status: str = "backlog"
    priority: str = "normal"
    tags: list[str] = Field(default_factory=list)
    model: str | None = Field(default=None, max_length=200)
    harness: str | None = Field(default=None, max_length=200)
    # ``null`` lets the harness decide; an explicit value wins.  Strict:
    # a string boolean would silently flip whether a run is judged on
    # producing files at all.
    expects_artifact: StrictBool | None = None


class PatchTaskRequest(BaseModel):
    title: str | None = Field(default=None, max_length=200)
    description: str | None = Field(default=None, max_length=20_000)
    status: str | None = None
    position: int | None = Field(default=None, ge=0)
    priority: str | None = None
    tags: list[str] | None = None
    model: str | None = Field(default=None, max_length=200)
    harness: str | None = Field(default=None, max_length=200)
    expects_artifact: StrictBool | None = None


class ExecutorStateRequest(BaseModel):
    paused: bool


def _sse(frame: dict[str, Any]) -> str:
    """Render one frame as a server-sent event."""
    payload = json.dumps(frame, ensure_ascii=False, default=str)
    return f"id: {frame.get('seq', 0)}\ndata: {payload}\n\n"


def create_app(store: SessionStore | None = None,
               board: BoardStore | None = None, *,
               workspace: WorkspaceBrowser | None = None,
               enable_executor: bool = True) -> FastAPI:
    """Build the web UI FastAPI app."""
    load_dotenv(override=False)
    credentials = credentials_from_env()
    sessions = store if store is not None else SessionStore()
    sessions.load()
    tasks = board if board is not None else BoardStore()
    tasks.load()
    browser = workspace if workspace is not None else WorkspaceBrowser()
    service = WebUIService(
        sessions, tasks,
        plugins=discover_plugins(),
        enable_executor=enable_executor,
        run_turn_fn=run_turn,
    )
    runner = service.runner
    executor = service.executor

    # The observation index reads the run metrics and joins them to the
    # session store; it is refreshed lazily on the first query after a write.
    observation = ObservationStore(sessions)

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        _install_exit_handlers()
        service.start_executor()
        yield
        await service.stop_executor()
        # Backstop for the paths that do not run the entry point: the
        # streams are closed even if the server was stopped abruptly.
        shutdown_active_sessions()

    app = FastAPI(title="SunAgent Web UI", docs_url="/api/docs",
                  redoc_url=None, lifespan=lifespan)
    app.state.sessions = sessions
    app.state.board = tasks
    app.state.executor = executor
    app.state.runner = runner
    app.state.workspace = browser
    app.state.observation = observation
    _APPS.add(app)

    if credentials is not None:
        # The password covers the pages, the API, and the event stream
        # alike.
        app.add_middleware(BasicAuthMiddleware, credentials=credentials)
        logger.info("webui.auth.enabled user=%s", credentials.username)
    else:
        logger.info("webui.auth.disabled")

    if (FRONTEND_ROOT / "_next").is_dir():
        app.mount("/_next", StaticFiles(directory=str(FRONTEND_ROOT / "_next")),
                  name="next-assets")

    @app.api_route("/", methods=["GET", "HEAD"], include_in_schema=False)
    async def index() -> Any:
        page = FRONTEND_ROOT / "index.html"
        if page.is_file():
            return FileResponse(page)
        return HTMLResponse(_BUILD_HINT, status_code=503)

    @app.get("/api/health")
    async def health() -> dict[str, Any]:
        return {"ok": True, "sessions": len(sessions.list()),
                "tasks": len(tasks.list_all()),
                "executor": executor.status()}

    @app.get("/api/config")
    async def config() -> dict[str, Any]:
        return runner.status()

    @app.post("/api/system/restart")
    async def restart_system() -> dict[str, Any]:
        """Run ``./run.sh restart`` in the current directory."""
        script = Path.cwd() / "run.sh"
        if not script.is_file():
            raise HTTPException(status_code=500,
                                detail="run.sh not found in the current directory")

        # Land the restart script's output in webui.log. When it aborts (a
        # stale harness, a failed frontend build) the reason must stay
        # visible; the old server is already gone, so /dev/null made every
        # failed restart look like a silent death.
        log_path = (Path.cwd() / "webui.log").resolve()
        command = (
            f"exec >> {shlex.quote(str(log_path))} 2>&1; "
            f'echo "[restart] $(date -Is) ./run.sh restart"; '
            f"sleep {_RESTART_DELAY_SECONDS}; "
            f"exec ./run.sh restart"
        )
        try:
            await asyncio.create_subprocess_exec(
                "bash", "-c", command,
                cwd=str(Path.cwd()),
                stdin=asyncio.subprocess.DEVNULL,
                start_new_session=True,
            )
        except Exception as exc:
            logger.exception("webui.restart.failed")
            raise HTTPException(status_code=500,
                                detail=f"could not run ./run.sh restart: {exc}")
        return {"ok": True, "command": "./run.sh restart"}

    @app.get("/api/sessions")
    async def list_sessions() -> list[dict[str, Any]]:
        return [session.summary() for session in sessions.list()]

    @app.post("/api/sessions", status_code=201)
    async def create_session(
            payload: CreateSessionRequest | None = None) -> dict[str, Any]:
        title = payload.title if payload is not None else None
        model = payload.model if payload is not None else None
        harness = payload.harness if payload is not None else None
        if model:
            _require_model(runner.catalog, model)
        if harness:
            _require_harness(runner, harness)
        session = sessions.create(
            title or None,
            model=model or runner.catalog.default,
            harness=harness or runner.harness.id,
        )
        return session.summary()

    @app.get("/api/sessions/{session_id}")
    async def get_session(session_id: str) -> dict[str, Any]:
        return _session_detail(_require_session(sessions, session_id))

    @app.patch("/api/sessions/{session_id}")
    async def patch_session(session_id: str,
                            payload: PatchSessionRequest) -> dict[str, Any]:
        session = _require_session(sessions, session_id)
        harness_changed = bool(
            payload.harness and payload.harness != session.harness)
        if payload.model:
            _require_model(runner.catalog, payload.model)
        if harness_changed:
            if session.harness_locked:
                raise HTTPException(
                    status_code=409,
                    detail="harness is locked for this session")
            _require_harness(runner, payload.harness or "")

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

    @app.delete("/api/sessions/{session_id}")
    async def delete_session(session_id: str) -> dict[str, Any]:
        session = sessions.get(session_id)
        if session is None:
            raise HTTPException(status_code=404, detail="session not found")
        executor.cancel_session(session_id)
        await service.cancel_session_turn(session)
        if not sessions.delete(session_id):
            raise HTTPException(status_code=404, detail="session not found")
        try:
            tasks.unlink_session(session_id)
        except BoardStorageError:
            logger.warning("webui.board.unlink_failed session=%s", session_id)
        return {"ok": True}

    @app.post("/api/sessions/{session_id}/branch", status_code=201)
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

    @app.post("/api/sessions/{session_id}/messages")
    async def send_message(session_id: str,
                           payload: MessageRequest) -> dict[str, Any]:
        session = _require_session(sessions, session_id)
        message = payload.message.strip()
        if not message:
            raise HTTPException(status_code=400, detail="message is empty")
        if session.busy:
            raise HTTPException(status_code=409, detail="session is busy")

        try:
            run_id = service.start_chat_turn(session, message)
        except OrchestrationError as exc:
            raise _orchestration_http_error(exc) from exc
        return {"run_id": run_id}

    @app.post("/api/sessions/{session_id}/cancel")
    async def cancel_turn(session_id: str) -> dict[str, Any]:
        session = _require_session(sessions, session_id)
        task = session.task
        if task is None or task.done():
            return {"ok": False}
        task.cancel()
        return {"ok": True}

    @app.get("/api/sessions/{session_id}/events")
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

    @app.get("/api/board")
    async def get_board() -> dict[str, Any]:
        return service.board_snapshot()

    @app.patch("/api/board/executor")
    async def set_executor(payload: ExecutorStateRequest) -> dict[str, Any]:
        executor.set_paused(payload.paused)
        return service.board_snapshot()

    @app.post("/api/board/tasks", status_code=201)
    async def create_task(payload: CreateTaskRequest) -> dict[str, Any]:
        if payload.model:
            _require_model(runner.catalog, payload.model)
        if payload.harness:
            _require_harness(runner, payload.harness)
        try:
            tasks.create(payload.title, description=payload.description,
                         status=payload.status, priority=payload.priority,
                         tags=payload.tags,
                         model=payload.model, harness=payload.harness,
                         expects_artifact=payload.expects_artifact)
        except (BoardValidationError, BoardStorageError) as exc:
            raise _board_http_error(exc) from exc
        if payload.status == "todo":
            executor.wake()
        return service.board_snapshot()

    @app.patch("/api/board/tasks/{task_id}")
    async def patch_task(task_id: str,
                         payload: PatchTaskRequest) -> dict[str, Any]:
        before = tasks.get(task_id)
        if before is None:
            raise HTTPException(status_code=404, detail="task not found")
        patch = {key: value for key, value in
                 payload.model_dump(exclude_unset=True).items()
                 # ``expects_artifact: null`` is a real edit ("let the
                 # harness decide"), not "field omitted".
                 if value is not None or key == "expects_artifact"}
        if patch.get("model"):
            _require_model(runner.catalog, patch["model"])
        if patch.get("harness"):
            _require_harness(runner, patch["harness"])

        linked = sessions.get(before.session_id) if before.session_id else None
        harness_edit = ("harness" in patch
                        and patch["harness"] != before.harness)
        if linked is not None and harness_edit and linked.harness_locked:
            raise HTTPException(
                status_code=409,
                detail="harness is locked for this task's conversation")

        try:
            tasks.update(task_id, patch)
        except (BoardNotFoundError, BoardValidationError,
                BoardStorageError) as exc:
            raise _board_http_error(exc) from exc

        after = tasks.get(task_id)
        assert after is not None
        if linked is not None:
            changed = False
            if "model" in patch and linked.model != after.model:
                linked.model = after.model
                changed = True
            if ("harness" in patch and not linked.harness_locked
                    and linked.harness != after.harness):
                linked.harness = after.harness
                changed = True
            if changed:
                linked.updated_at = time.time()
                sessions.save(linked)
        if before.status == "doing" and after.status != "doing":
            executor.cancel_task(task_id)
        if after.status == "todo":
            executor.wake()
        return service.board_snapshot()

    @app.delete("/api/board/tasks/{task_id}")
    async def delete_task(task_id: str,
                          delete_session: bool = False) -> dict[str, Any]:
        task = tasks.get(task_id)
        if task is None:
            raise HTTPException(status_code=404, detail="task not found")
        if task.status == "doing":
            executor.cancel_task(task_id)
        deleted_session = False
        if delete_session and task.session_id:
            executor.cancel_session(task.session_id)
            session = sessions.get(task.session_id)
            if session is not None:
                await service.cancel_session_turn(session)
            deleted_session = sessions.delete(task.session_id)
        try:
            tasks.delete(task_id)
        except BoardStorageError as exc:
            raise _board_http_error(exc) from exc
        return {"board": service.board_snapshot(),
                "deleted_session": deleted_session}

    @app.post("/api/board/tasks/{task_id}/session")
    async def create_task_session(task_id: str) -> dict[str, Any]:
        try:
            session_id, created = service.ensure_board_session(task_id)
        except (BoardNotFoundError, BoardValidationError,
                BoardStorageError) as exc:
            raise _board_http_error(exc) from exc
        return {"board": service.board_snapshot(),
                "session_id": session_id, "created": created}

    @app.get("/api/board/tasks/{task_id}")
    async def get_task(task_id: str) -> dict[str, Any]:
        try:
            return tasks.detail(task_id, sessions)
        except (BoardNotFoundError, BoardStorageError) as exc:
            raise _board_http_error(exc) from exc

    @app.post("/api/board/tasks/{task_id}/comments", status_code=201)
    async def add_task_comment(task_id: str,
                               payload: CommentRequest) -> dict[str, Any]:
        try:
            _, deferred = tasks.add_comment(task_id, payload.body)
            detail = tasks.detail(task_id, sessions)
        except (BoardNotFoundError, BoardValidationError,
                BoardStorageError) as exc:
            raise _board_http_error(exc) from exc
        executor.wake()
        return {"board": service.board_snapshot(), "detail": detail,
                "deferred": deferred}

    @app.get("/api/observation/sessions")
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

    @app.get("/api/observation/sessions/{session_id}")
    async def observation_session_detail(session_id: str) -> dict[str, Any]:
        """Runs, tool table, context events and the run timeline."""
        return await asyncio.to_thread(
            _observation_call, observation.session_detail, session_id)

    @app.post("/api/observation/refresh")
    async def observation_refresh() -> dict[str, Any]:
        """Rebuild the in-memory index from disk."""
        return await asyncio.to_thread(
            observation.refresh, force=True)

    @app.get("/api/workspace/tree")
    async def workspace_tree(path: str = "",
                             ignored: bool = False) -> dict[str, Any]:
        try:
            return await asyncio.to_thread(browser.list_dir, path, ignored)
        except WorkspaceError as exc:
            raise _workspace_http_error(exc) from exc

    @app.get("/api/workspace/file")
    async def workspace_file(path: str) -> dict[str, Any]:
        try:
            return await asyncio.to_thread(browser.read_file, path)
        except WorkspaceError as exc:
            raise _workspace_http_error(exc) from exc

    @app.get("/api/workspace/repos")
    async def workspace_repos() -> dict[str, Any]:
        try:
            return await asyncio.to_thread(browser.discover_repos)
        except WorkspaceError as exc:
            raise _workspace_http_error(exc) from exc

    @app.get("/api/workspace/changes")
    async def workspace_changes(repo: str | None = None) -> dict[str, Any]:
        try:
            return await asyncio.to_thread(browser.changes, repo)
        except WorkspaceError as exc:
            raise _workspace_http_error(exc) from exc

    @app.get("/api/workspace/diff")
    async def workspace_diff(path: str,
                             old_path: str | None = None,
                             context: int = 3,
                             full: bool = False) -> dict[str, Any]:
        try:
            return await asyncio.to_thread(
                browser.diff, path, old_path, context, full)
        except WorkspaceError as exc:
            raise _workspace_http_error(exc) from exc

    @app.api_route("/{path:path}", methods=["GET", "HEAD"],
                   include_in_schema=False)
    async def frontend_file(path: str) -> FileResponse:
        """Serve remaining files from the static Next.js export."""
        root = FRONTEND_ROOT.resolve()

        def resolve_inside(relative: str) -> Path | None:
            candidate = (root / relative).resolve()
            try:
                candidate.relative_to(root)
            except ValueError:
                return None
            return candidate

        for relative in (
            path,
            f"{path.rstrip('/')}.html",
            f"{path.rstrip('/')}/index.html",
        ):
            candidate = resolve_inside(relative)
            if candidate is not None and candidate.is_file():
                return FileResponse(candidate)

        not_found = root / "404.html"
        if not_found.is_file():
            return FileResponse(not_found, status_code=404)
        raise HTTPException(status_code=404, detail="not found")

    return app


def _session_detail(session: Session) -> dict[str, Any]:
    return {**session.summary(), "segments": session.segments}


def _workspace_http_error(exc: WorkspaceError) -> HTTPException:
    """Map a workspace-browser failure to its response."""
    return HTTPException(status_code=exc.status, detail=exc.message)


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


def _board_http_error(exc: Exception) -> HTTPException:
    """Map a board failure to the response the browser should see."""
    if isinstance(exc, BoardNotFoundError):
        return HTTPException(status_code=404, detail=str(exc))
    if isinstance(exc, BoardValidationError):
        return HTTPException(status_code=400, detail=str(exc))
    logger.exception("webui.board.failed")
    return HTTPException(status_code=500, detail="could not save the board")


def _require_model(catalog: ModelCatalog, model_id: str) -> None:
    try:
        catalog.require(model_id)
    except ModelCatalogError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


def _require_harness(runner: AgentRunner, harness_id: str) -> None:
    try:
        runner.require_harness(harness_id)
    except OrchestrationError as exc:
        raise _orchestration_http_error(exc) from exc


def _orchestration_http_error(exc: OrchestrationError) -> HTTPException:
    """Map a turn-orchestration failure to its response."""
    return HTTPException(status_code=exc.status, detail=exc.message)


def _require_session(store: SessionStore, session_id: str) -> Session:
    session = store.get(session_id)
    if session is None:
        raise HTTPException(status_code=404, detail="session not found")
    return session


def _last_event_id(request: Request) -> int:
    raw = request.headers.get("last-event-id") or request.query_params.get("after")
    try:
        return int(raw)
    except (TypeError, ValueError):
        return 0




__all__ = ["AgentRunner", "create_app"]
