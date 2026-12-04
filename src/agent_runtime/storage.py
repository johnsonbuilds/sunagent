"""One place that decides where the runtime keeps what it writes.

Everything the runtime persists lives under one root (``<home>/``):

    sessions/   one JSON document per browser conversation
    traces/     one JSONL file per agent turn
    metrics/    one JSONL index of run-level measurements
    memory/     persistent cross-session memory (AGENT_RUNTIME_MEMORY)
    plugins/    per-plugin data, one directory per plugin name
    board.json  the single web UI task board
    board_events.jsonl  board lifecycle events (append-only history)

``<home>`` is ``AGENT_RUNTIME_HOME`` when set, and ``~/.sunagent/home``
otherwise.  The default is deliberately neither the repository nor the venv:
a source checkout, a wheel install and a git-tag install all resolve the same
path, so a rebuild cannot delete run state and a read-only install cannot
raise.  The file tools' root follows the same rule — ``AGENT_RUNTIME_WORKSPACE``
when set, ``~/.sunagent/workspace`` otherwise — so the agent's sandbox never
silently becomes whatever directory the runtime happened to start in.
Persistent memory sits here rather than in the sandbox because it must survive
a change of sandbox; the model is still told a sandbox-relative path, because
the file tools refuse to write anything outside it.

Not owned here: the agent's sandbox (``AGENT_RUNTIME_WORKSPACE`` with its
``.outputs/`` spills and ``.scripts/``) and the versioned research artefacts
(``harnesses/``, ``evaluation/records/``) — the sandbox is part of the
model's contract, the artefacts are meant to be committed and compared.
"""

from __future__ import annotations

import os
from pathlib import Path


#: Directory under the user's home that holds everything the runtime owns.
DEFAULT_ROOT_DIRNAME = ".sunagent"
#: Subdirectory of the root holding sessions, traces, metrics and memory.
DEFAULT_HOME_DIRNAME = "home"
#: Subdirectory of the root the file tools are rooted at by default.
DEFAULT_WORKSPACE_DIRNAME = "workspace"


def user_root() -> Path:
    """``~/.sunagent``: the one directory the runtime owns on this host."""
    return Path.home() / DEFAULT_ROOT_DIRNAME


def runtime_home() -> Path:
    """The root directory of everything the runtime persists.

    ``AGENT_RUNTIME_HOME`` overrides it; the default is ``~/.sunagent/home``.
    Read per call so the environment can change at runtime.
    """
    raw = os.getenv("AGENT_RUNTIME_HOME")
    if raw:
        return Path(raw).expanduser()
    return user_root() / DEFAULT_HOME_DIRNAME


def default_workspace_root() -> Path:
    """The file tools' root when ``AGENT_RUNTIME_WORKSPACE`` is unset.

    ``~/.sunagent/workspace``, not the process cwd: the agent's sandbox must
    not silently become whatever directory the runtime happened to start in.
    """
    raw = os.getenv("AGENT_RUNTIME_WORKSPACE")
    if raw:
        return Path(raw).expanduser()
    return user_root() / DEFAULT_WORKSPACE_DIRNAME


def sessions_dir() -> Path:
    """Where browser conversations are stored (one JSON document each)."""
    return runtime_home() / "sessions"


def traces_dir() -> Path:
    """Where run traces are stored (one JSONL file per agent turn)."""
    return runtime_home() / "traces"


def trace_path(run_id: str) -> Path:
    """The trace file for one agent turn."""
    return traces_dir() / f"{run_id}.jsonl"


def board_path() -> Path:
    """Where the web UI task board is stored."""
    return runtime_home() / "board.json"


def board_events_path() -> Path:
    """Append-only stream of board lifecycle events."""
    return runtime_home() / "board_events.jsonl"


def metrics_dir() -> Path:
    """Where run-level measurement records are stored."""
    return runtime_home() / "metrics"


def metrics_path() -> Path:
    """The append-only index of one metrics record per run."""
    return metrics_dir() / "runs.jsonl"


def plugin_dir(name: str) -> Path:
    """Where a plugin keeps its own data, under the runtime home.

    One place decides the path, so a plugin never assembles ``runtime_home()``
    itself.  It stays outside the agent sandbox on purpose: plugin state (an
    audit log, mutable selector overrides) must not be writable by the model
    it describes.
    """
    if not name or name in {".", ".."} or "/" in name or "\\" in name:
        raise ValueError(f"invalid plugin name: {name!r}")
    return runtime_home() / "plugins" / name


__all__ = [
    "DEFAULT_HOME_DIRNAME", "DEFAULT_ROOT_DIRNAME", "DEFAULT_WORKSPACE_DIRNAME",
    "default_workspace_root", "runtime_home", "user_root",
    "board_path", "board_events_path", "metrics_dir",
    "metrics_path", "plugin_dir",
    "sessions_dir", "trace_path", "traces_dir",
]
