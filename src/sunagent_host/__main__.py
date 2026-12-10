"""Run the generic host: ``uv run sunagent-host``.

The host serves the API that any domain App can build on; it does not serve a
front end.  A domain App has its own launcher that composes this API with its
routers and UI.
"""

from __future__ import annotations

import argparse
import asyncio
import os
import sys
from typing import Any

from dotenv import load_dotenv

from .http.app import create_app
from .http.auth import (
    PASSWORD_ENV,
    USER_ENV,
    BasicAuth,
    BearerToken,
    DEFAULT_USER,
    auth_warning,
)
from .sessions import SessionStore
from .turns import TurnService


_GRACEFUL_TIMEOUT = 10


async def _serve(app: Any, host: str, port: int, log_level: str) -> None:
    import uvicorn

    config = uvicorn.Config(app, host=host, port=port, log_level=log_level,
                            timeout_graceful_shutdown=_GRACEFUL_TIMEOUT)
    server = uvicorn.Server(config)
    task = asyncio.create_task(server.serve())
    while not server.started and not task.done():
        await asyncio.sleep(0.05)
    if server.started:
        sockets = server.servers[0].sockets if server.servers else []
        if sockets:
            actual = sockets[0].getsockname()[1]
            print(f"sunagent-host: listening on http://{host}:{actual}",
                  flush=True)
    await task


def main() -> None:
    parser = argparse.ArgumentParser(
        prog="sunagent-host",
        description="Serve the generic SunAgent host API.")
    parser.add_argument("--host",
                        default=os.getenv("SUNAGENT_HOST_BIND", "127.0.0.1"),
                        help="interface to bind (default: 127.0.0.1)")
    parser.add_argument("--port", type=int,
                        default=int(os.getenv("SUNAGENT_HOST_PORT", "8000")),
                        help="port to bind (default: 8000; 0 picks one)")
    parser.add_argument("--log-level", default="info",
                        help="uvicorn log level (default: info)")
    parser.add_argument("--token", default=None,
                        help="require Authorization: Bearer <token>")
    parser.add_argument("--cors-origin", action="append", default=[],
                        dest="cors_origins",
                        help="allow this origin (repeatable; for native shells)")
    parser.add_argument("--harness", default=None,
                        help="harness manifest to run (file path, id under "
                             "harnesses/, or omit for the default harness; "
                             "also set via AGENT_RUNTIME_HARNESS)")
    args = parser.parse_args()

    harness = args.harness or os.getenv("AGENT_RUNTIME_HARNESS")
    if harness:
        os.environ["AGENT_RUNTIME_HARNESS"] = harness
        from agent_runtime.harness import HarnessError, resolve_harness
        from agent_runtime.plugins import resolve_runtime_config
        try:
            runtime = resolve_runtime_config()
            resolve_harness(harness, extra_dirs=runtime.harness_dirs)
        except HarnessError as exc:
            if args.harness:
                parser.error(str(exc))
            print(f"sunagent-host: AGENT_RUNTIME_HARNESS={harness!r} "
                  f"不可用（{exc}），回退到默认 harness", file=sys.stderr)
            os.environ.pop("AGENT_RUNTIME_HARNESS", None)

    try:
        import uvicorn  # noqa: F401
    except ImportError as exc:  # pragma: no cover - dependency guard
        raise SystemExit(
            "The host HTTP binding needs FastAPI and uvicorn: "
            "pip install 'sunagent[host]'") from exc

    load_dotenv(override=False)
    auth: Any = None
    if args.token:
        auth = BearerToken(args.token)
    else:
        auth = BasicAuth.from_env()
    if auth is None:
        print(f"sunagent-host: no authentication ({auth_warning()}). Anyone "
              f"who can reach this port can run the agent. Set "
              f"{USER_ENV}={DEFAULT_USER} and {PASSWORD_ENV} in .env, or pass "
              f"--token.", file=sys.stderr)
    else:
        print(f"sunagent-host: authentication enabled "
              f"({type(auth).__name__})")

    sessions = SessionStore()
    sessions.load()
    turns = TurnService(sessions)
    app = create_app(turns, auth=auth, cors_origins=args.cors_origins)

    try:
        asyncio.run(_serve(app, args.host, args.port, args.log_level))
    except KeyboardInterrupt:
        raise SystemExit(130)


if __name__ == "__main__":
    main()
