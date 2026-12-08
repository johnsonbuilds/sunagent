"""Local subprocess-backed shell execution and file workspace."""

from __future__ import annotations

import asyncio
import os
import subprocess
import time
from pathlib import Path
from typing import Any

from .base import paginate_lines, truncate_result
from .guard import CommandGuard, GuardDecision, guard_for_runtime

# Control-plane secrets that must never reach tool subprocesses.  Exact names
# cover the runtime's own credentials; the suffix rules also catch keys
# injected through the model catalog (``${DEEPSEEK_API_KEY}`` and friends)
# without enumerating every provider.
_SECRET_ENV_NAMES = frozenset({
    "LLM_API_KEY",
    "AGENT_RUNTIME_WEBUI_AUTH_USER",
    "AGENT_RUNTIME_WEBUI_AUTH_PASSWORD",
})
_SECRET_ENV_SUFFIXES = ("_API_KEY", "_SECRET", "_PASSWORD", "_TOKEN")


def _is_secret_env(name: str) -> bool:
    return name in _SECRET_ENV_NAMES or name.upper().endswith(_SECRET_ENV_SUFFIXES)


def _sanitized_env() -> dict[str, str]:
    """Process env minus control-plane secrets, for tool subprocesses.

    A blacklist rather than an empty environment: PATH, HOME, VIRTUAL_ENV,
    LANG and everything else must survive so python3, git and uv still work.
    """
    return {name: value for name, value in os.environ.items()
            if not _is_secret_env(name)}


def _text(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, bytes):
        return value.decode(errors="replace")
    return str(value)


def _error_result(started: float, exc: BaseException,
                  stdout: Any = "", stderr: Any = "") -> dict[str, Any]:
    return truncate_result({
        "stdout": _text(stdout),
        "stderr": _text(stderr),
        "exit_code": None,
        "duration": time.monotonic() - started,
        "error": {"type": type(exc).__name__, "message": str(exc)},
    })


class LocalShellExecutor:
    """Execute shell commands with the process environment minus secrets.

    Commands pass through a :class:`CommandGuard` first (policy from
    ``RuntimeConfig.command_guard_mode``, default ``blocklist``); a blocked
    command returns a structured ``CommandBlocked`` error instead of
    running.  The guard is fool-proofing against destructive mistakes,
    not a security boundary — see :mod:`agent_runtime.execution.guard`.
    """

    def __init__(self, guard: CommandGuard | None = None,
                 runtime: "RuntimeConfig | None" = None) -> None:
        if guard is None:
            guard = guard_for_runtime(runtime)
        self.guard = guard
        self.runtime = runtime

    async def execute(
        self,
        command: str,
        cwd: str | None = None,
        timeout: float | None = 30.0,
    ) -> dict[str, Any]:
        decision = self.guard.check(command)
        if not decision.allowed:
            started = time.monotonic()
            return {
                "stdout": "",
                "stderr": "",
                "exit_code": None,
                "duration": time.monotonic() - started,
                "error": {"type": "CommandBlocked",
                          "message": decision.reason or "command blocked"},
            }
        return await asyncio.to_thread(self._execute, command, cwd, timeout)

    def _execute(
        self,
        command: str,
        cwd: str | None = None,
        timeout: float | None = 30.0,
    ) -> dict[str, Any]:
        started = time.monotonic()
        try:
            completed = subprocess.run(
                command,
                cwd=cwd,
                timeout=timeout,
                capture_output=True,
                text=True,
                shell=True,
                check=False,
                env=_sanitized_env(),
            )
        except subprocess.TimeoutExpired as exc:
            return _error_result(started, exc, exc.stdout, exc.stderr)
        except (OSError, ValueError, TypeError) as exc:
            return _error_result(started, exc)

        return truncate_result({
            "stdout": completed.stdout,
            "stderr": completed.stderr,
            "exit_code": completed.returncode,
            "duration": time.monotonic() - started,
        })


__all__ = ["LocalShellExecutor", "LocalWorkspace"]


def _structured_error(exc: BaseException) -> dict[str, Any]:
    return {"error": {"type": type(exc).__name__, "message": str(exc)}}


class LocalWorkspace:
    """Workspace backed by the local filesystem, rooted and contained.

    The root defaults to ``RuntimeConfig.workspace_root`` (from the
    injected ``runtime``, else resolved here once) or
    ``storage.workspace_dir()`` (``<SUNAGENT_ROOT>/workspace``) — never
    the process cwd, so the sandbox does not depend on where the runtime was
    started.  Writes must stay inside the root, so ``../`` escapes and
    absolute paths pointing elsewhere are rejected with ``ValueError``.

    Reads are allowed outside the root unless ``allow_external_reads`` is
    off: plugin assets (``skills/``, ``references/``) are installed in
    ``site-packages``, which is never inside the sandbox.  That is a
    usability trade-off, not a security boundary — writes stay locked.
    """

    def __init__(self, root: str | Path | None = None,
                 runtime: "RuntimeConfig | None" = None,
                 allow_external_reads: bool | None = None) -> None:
        if root is None:
            if runtime is None:
                from agent_runtime.runtime_config import RuntimeConfig

                runtime = RuntimeConfig.from_env()
            raw = runtime.workspace_root
            if raw:
                base = Path(raw).expanduser()
            else:
                from agent_runtime.storage import workspace_dir

                base = workspace_dir()
        else:
            base = Path(root).expanduser()
        self.root: Path = base.resolve()
        if allow_external_reads is None:
            allow_external_reads = (runtime.allow_external_reads
                                    if runtime is not None else True)
        self.allow_external_reads = allow_external_reads

    def _resolve(self, path: str, *, write: bool = False) -> Path:
        candidate = Path(path)
        resolved = (candidate.resolve() if candidate.is_absolute()
                    else (self.root / candidate).resolve())
        if (write or not self.allow_external_reads) and not resolved.is_relative_to(self.root):
            raise ValueError(f"path escapes the workspace: {path}")
        return resolved

    def check_writable(self, path: str) -> None:
        """Raise ``ValueError`` when ``path`` is outside the root.

        Editing tools call this before reading, so an external path fails as
        ``path escapes the workspace`` instead of the misleading ``cannot
        read file``.
        """
        self._resolve(path, write=True)

    async def read_file(self, path: str, offset: int = 1,
                        limit: int | None = None) -> dict[str, Any]:
        target = self._resolve(path)
        return await asyncio.to_thread(self._read_file, path, target, offset, limit)

    def _read_file(self, display_path: str, target: Path, offset: int,
                   limit: int | None) -> dict[str, Any]:
        try:
            # bytes -> str instead of read_text: read_text applies universal
            # newlines (\r\n -> \n), so an edit round-trip would silently
            # rewrite every line ending in the file.  Normalization belongs
            # to comparison logic, never to the storage path.
            text = target.read_bytes().decode("utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            return {"path": display_path, **_structured_error(exc)}
        return {"path": display_path, **paginate_lines(text, offset, limit)}

    async def write_file(self, path: str, content: str) -> dict[str, Any]:
        target = self._resolve(path, write=True)
        return await asyncio.to_thread(self._write_file, path, target, content)

    def _write_file(self, display_path: str, target: Path,
                    content: str) -> dict[str, Any]:
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            with target.open("w", encoding="utf-8", newline="") as f:
                f.write(content)  # newline='' keeps \r\n exactly as given
        except OSError as exc:
            return {"path": display_path, **_structured_error(exc)}
        return {"path": display_path, "bytes_written": len(content.encode("utf-8"))}

    async def list_dir(self, path: str = ".") -> dict[str, Any]:
        target = self._resolve(path)
        return await asyncio.to_thread(self._list_dir, path, target)

    def _list_dir(self, display_path: str, target: Path) -> dict[str, Any]:
        try:
            items = list(target.iterdir())
        except OSError as exc:
            return {"path": display_path, **_structured_error(exc)}
        entries: list[dict[str, Any]] = []
        for item in items:
            try:
                is_dir = item.is_dir()
                size = item.stat().st_size
            except OSError:
                continue  # broken symlinks and other unreadable entries
            entries.append({"name": item.name,
                            "type": "dir" if is_dir else "file",
                            "size": size})
        entries.sort(key=lambda entry: (entry["type"] != "dir", entry["name"].lower()))
        return {"path": display_path, "entries": entries}
