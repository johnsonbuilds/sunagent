"""Run the SunAgent web UI: ``uv run webui``."""

from __future__ import annotations

import argparse
import asyncio
import os
import sys
from typing import Any

from dotenv import load_dotenv

from .auth import DEFAULT_USER, PASSWORD_ENV, USER_ENV, auth_warning
from .server import FRONTEND_ROOT, create_app


_GRACEFUL_TIMEOUT = 10


async def _serve(app: Any, host: str, port: int, log_level: str,
                 reload: bool) -> None:
    import uvicorn

    if reload:
        config = uvicorn.Config("webui.server:create_app", factory=True,
                                host=host, port=port, log_level=log_level,
                                timeout_graceful_shutdown=_GRACEFUL_TIMEOUT)
    else:
        config = uvicorn.Config(app, host=host, port=port,
                                log_level=log_level,
                                timeout_graceful_shutdown=_GRACEFUL_TIMEOUT)
    await uvicorn.Server(config).serve()


def main() -> None:
    parser = argparse.ArgumentParser(
        prog="uv run webui",
        description="Serve the SunAgent web UI.")
    parser.add_argument("--host",
                        default=os.getenv("AGENT_RUNTIME_WEBUI_HOST", "127.0.0.1"),
                        help="interface to bind (default: 127.0.0.1)")
    parser.add_argument("--port", type=int,
                        default=int(os.getenv("AGENT_RUNTIME_WEBUI_PORT", "8000")),
                        help="port to bind (default: 8000)")
    parser.add_argument("--reload", action="store_true",
                        help="restart the server when the source changes")
    parser.add_argument("--log-level", default="info",
                        help="uvicorn log level (default: info)")
    parser.add_argument("--harness", default=None,
                        help="harness manifest to run (file path, id under "
                             "harnesses/, or omit for the default harness; "
                             "also set via AGENT_RUNTIME_HARNESS)")
    args = parser.parse_args()

    # An explicit --harness that does not resolve is a user error: fail fast.
    # A value inherited from AGENT_RUNTIME_HARNESS may point at a manifest
    # that was deleted since the environment was set; warn and fall back to
    # the default harness instead of refusing to boot.
    harness = args.harness or os.getenv("AGENT_RUNTIME_HARNESS")
    if harness:
        # AgentRunner reads AGENT_RUNTIME_HARNESS from the environment, so
        # publish the CLI flag there. This also covers --reload, where the
        # reloader child builds the app itself and inherits the environment.
        os.environ["AGENT_RUNTIME_HARNESS"] = harness
        # Resolve through the same composition root as the app: a plugin
        # harness lives in a directory the plugin declares, so validating
        # with ``extra_dirs=None`` would only work by accident.
        from agent_runtime.harness import HarnessError, resolve_harness
        from agent_runtime.plugins import resolve_runtime_config
        try:
            runtime = resolve_runtime_config()
            resolve_harness(harness, extra_dirs=runtime.harness_dirs)
        except HarnessError as exc:
            if args.harness:
                parser.error(str(exc))
            print(f"webui: AGENT_RUNTIME_HARNESS={harness!r} 不可用（{exc}），"
                  f"回退到默认 harness", file=sys.stderr)
            os.environ.pop("AGENT_RUNTIME_HARNESS", None)

    try:
        import uvicorn  # noqa: F401
    except ImportError as exc:  # pragma: no cover - dependency guard
        raise SystemExit("The web UI needs uvicorn: pip install fastapi uvicorn") from exc

    load_dotenv(override=False)
    warning = auth_warning()
    if warning is None:
        print("webui: authentication enabled")
    else:
        print(f"webui: no authentication ({warning}). Anyone who can reach "
              f"this port can run the agent. Set {USER_ENV}={DEFAULT_USER} "
              f"and {PASSWORD_ENV} in .env to lock it down.",
              file=sys.stderr)
    if not (FRONTEND_ROOT / "index.html").is_file():
        # A wheel / git-tag install carries no build output (it is not
        # versioned), so say so up front instead of serving a 503 page.
        print(f"webui: frontend not built ({FRONTEND_ROOT}); the API works, "
              f"but / serves a build hint. Build it from a source checkout: "
              f"cd webui/frontend && npm install && npm run build",
              file=sys.stderr)

    app = None if args.reload else create_app()

    try:
        asyncio.run(_serve(app, args.host, args.port, args.log_level,
                           args.reload))
    except KeyboardInterrupt:
        raise SystemExit(130)


if __name__ == "__main__":
    main()
