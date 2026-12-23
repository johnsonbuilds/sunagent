# SunAgent Host Contract

`sunagent_host` is the generic layer between the engine and a domain app.  It
owns sessions, turns, the event stream, observation and workspace inspection;
it does not know about a board, a quoting workbench, a front end or any other
product surface.

```
domain app        console(web) · browser desktop(native) · quoting(web)
      │  Host API (commands + frames + session record)
sunagent_host     sessions · turns · event bus · observation · inspect · HTTP
      │  Python API (run_turn / AgentEvent / HarnessSpec / storage …)
agent_runtime     loop · context · tools · execution · harness · trace
```

Dependency direction is one-way and tested in `tests/test_import_graph.py`:

```
sunagent_host  ──imports──▶  agent_runtime
agent_runtime  ──✗ never ──▶  sunagent_host
```

The pure-Python core (`sessions`, `runner`, `turns`, `observation`, `inspect`)
has no FastAPI dependency.  Only `sunagent_host/http/` needs the `[host]`
extra.

## Install

```bash
pip install sunagent            # engine only
pip install 'sunagent[host]'    # engine + FastAPI/uvicorn binding
```

The generic launcher is `sunagent-host`:

```bash
uv run sunagent-host --port 8000
uv run sunagent-host --port 0                 # prints the chosen port
uv run sunagent-host --token <token>          # Bearer auth
uv run sunagent-host --cors-origin tauri://localhost
```

It serves the host API and no front end.  A domain app composes its own UI and
domain routes with `create_app`.

## Commands

Host routes are the stable surface every domain app gets:

| Method | Path | Notes |
|---|---|---|
| `GET` | `/api/version` | `{contract, runtime}` |
| `GET` | `/api/health` | `{ok, sessions}` plus `health_contributor` fields |
| `GET` | `/api/config` | default model/harness, catalogs, enabled tools |
| `GET` | `/api/sessions` | list sessions, newest first |
| `POST` | `/api/sessions` | create (optional `model` / `harness`) |
| `GET` | `/api/sessions/{id}` | one session with transcript and selection |
| `PATCH` | `/api/sessions/{id}` | rename / pin / model / harness |
| `DELETE` | `/api/sessions/{id}` | delete; fires `on_session_deleting` then `on_session_deleted` |
| `POST` | `/api/sessions/{id}/messages` | send a message, start a turn; `replace: true` cancels and joins a running turn first |
| `POST` | `/api/sessions/{id}/cancel` | cancel the running turn |
| `POST` | `/api/sessions/{id}/branch` | copy up to one answer into a new session |
| `GET` | `/api/sessions/{id}/events` | SSE frames (`Last-Event-ID` resumes) |
| `GET` | `/api/observation/sessions` | run index, filterable by origin/harness/model |
| `GET` | `/api/observation/sessions/{id}` | runs, tools, compaction, timeline |
| `POST` | `/api/observation/refresh` | rebuild the in-memory run index |
| `GET` | `/api/workspace/tree` | one directory level |
| `GET` | `/api/workspace/file` | text preview |
| `GET` | `/api/workspace/repos` | git repositories under the workspace |
| `GET` | `/api/workspace/changes` | git status |
| `GET` | `/api/workspace/diff` | one file's diff |

Domain apps add their own routes through `routers=[...]`.  They must not add
routes under the host's `/api/sessions`, `/api/observation` or
`/api/workspace` namespaces.

## Frames

`agent_runtime.channels.webui.WebUIChannel` produces the frame vocabulary; the
host only fans it out over a per-session `FrameBus`.

| Frame | Payload |
|---|---|
| `run.started` | `run_id`, `message` |
| `delta` | `id`, `channel`, `text` (`assistant` / `reasoning`) |
| `tool.started` | `id`, `call_id`, `tool`, `summary`, `arguments` |
| `tool.completed` | `id`, `call_id`, `tool`, `status`, `duration`, `output`, `exit_code` |
| `tool.failed` | `id`, `call_id`, `tool`, `status`, `error` |
| `segment` | `segment` (authoritative persistable block) |
| `run.completed` | `answer`, `iterations` |
| `run.error` | `stage`, `error` |

Every block has an `id`; clients upsert by id.  `segment` is the authoritative
form, so replay and live delivery use the same renderer.  `seq` is added by
`FrameBus` for resumable SSE.

## Session record

The session JSON document is the persistence contract:

```json
{
  "id": "s-...",
  "title": "...",
  "created_at": 0.0,
  "updated_at": 0.0,
  "segments": [],
  "messages": [],
  "model": "main",
  "harness": "general-v3",
  "origin": "browser",
  "pinned": false,
  "summary": null,
  "summary_boundary": null
}
```

`origin` names the surface/domain app that started the turn, not a transport.
A domain app sets it once:

```python
sessions = SessionStore(default_origin="browser")
```

`ObservationStore` accepts any non-empty origin by default; pass
`allowed_origins=(...)` to close the set.  Do not add domain origins to
`agent_runtime.run_records.ORIGINS`.

## Versioning

`sunagent_host/contract.py` defines `CONTRACT_VERSION = 1`.  `GET /api/version`
returns:

```json
{"contract": 1, "runtime": "3.6.3"}
```

A breaking change to a command, a frame, or the session record bumps
`CONTRACT_VERSION`.  Additive fields do not.  `tests/host/test_contract.py`
asserts the frame vocabulary, the session record fields and the version
payload.

## Auth and CORS

`auth` is a strategy, not a boolean:

| Value | Use |
|---|---|
| `None` | no auth (localhost development) |
| `BasicAuth(user, password)` | a browser console |
| `BearerToken(token)` | a native shell / sidecar |

`BasicAuth.from_env()` reads `SUNAGENT_HOST_AUTH_USER` /
`SUNAGENT_HOST_AUTH_PASSWORD` and falls back to the legacy
`AGENT_RUNTIME_WEBUI_AUTH_*` names.  `BasicAuth` challenges the page, the API
and the SSE stream; `BearerToken` expects `Authorization: Bearer <token>`.

A native shell whose origin is not the host's passes `cors_origins=...`; CORS
is added outside the auth middleware so a preflight is not challenged.  Use
Bearer tokens for native apps rather than Basic Auth.

## Lifecycle and hooks

`TurnService` owns turns and exposes four domain hooks:

```python
turns.on_turn_finished(callback)       # after every chat or board turn
turns.on_session_deleting(callback)    # before DELETE removes the session
turns.on_session_deleted(callback)     # after the session is gone
turns.on_shutdown(callback)            # process stop, before sessions close
```

`shutdown()` is idempotent.  Domain callbacks run before
`sessions.shutdown()`, so a worker can cancel and requeue its task before the
session store cancels turns underneath it.

`create_app` wraps a domain lifespan around the host's own:

```python
@asynccontextmanager
async def lifespan(_: FastAPI):
    service.start()
    try:
        yield
    finally:
        await service.stop()

app = host_create_app(turns, routers=[...], lifespan=lifespan,
                      auth=BasicAuth.from_env())
```

## Composition root

```python
sessions = SessionStore(default_origin="browser")
sessions.load()
turns = TurnService(sessions)
board = BoardStore(); board.load()
service = BoardService(board, sessions, turns)
turns.on_turn_finished(service.executor.wake)
turns.on_session_deleting(service.cancel_session)
turns.on_session_deleted(service.unlink_session)
turns.on_shutdown(service.executor.request_stop)

app = host_create_app(
    turns,
    routers=[board_router, restart_router],
    lifespan=console_lifespan(service),
    auth=BasicAuth.from_env(),
    health_contributor=lambda: {
        "tasks": len(board.list_all()),
        "executor": service.executor.status(),
    },
)
mount_frontend(app, FRONTEND_ROOT)
```

`routers` is the only extension point for commands; there is no feature
registry.  `health_contributor` appends domain fields without teaching the
host what a board is.  Static hosting is a domain feature: a native app can
skip it entirely.

## Tests

```bash
uv run pytest tests/host -q          # host core + HTTP binding
uv run pytest tests/test_import_graph.py -q
uv run pytest tests/test_packaging.py -q
uv run sunagent-host --port 0
```

A domain app keeps its own end-to-end test through its own `create_app`.
`sunagent-browser` is the first implementation; `sunagent-plugin-template` is
the copy-paste scaffold for the next one.
