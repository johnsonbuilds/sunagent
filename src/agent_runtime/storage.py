"""One place that decides where the runtime keeps what it writes.

Everything the runtime persists lives under one root, ``SUNAGENT_ROOT``
(``~/.sunagent`` by default), split into two children with different access
rules:

    state/                      the run ledger: readable, never writable
        sessions/               one JSON document per browser conversation
        traces/                 one JSONL file per agent turn
        metrics/runs.jsonl      append-only run index
        board.json              the single web UI task board
        board_events.jsonl      board lifecycle events (append-only history)
        plugins/<name>/         per-plugin data (audit logs live here)
    workspace/                  the agent sandbox: the only writable root
        memory/                 persistent cross-session memory
        ...                     whatever else the model writes

One configuration knob moves the whole tree: a source checkout, a wheel
install and a git-tag install all default to ``~/.sunagent``, so a rebuild
cannot delete run state and a read-only install cannot raise.  The default is
deliberately neither the repository nor the venv — the repository layout is
not part of the contract.  ``state/`` stays outside the sandbox because the
write lock is the sandbox: the model can read its own ledger but not rewrite
it, which is what makes traces and audit logs evidence.

Not owned here: the versioned research artefacts (``harnesses/``,
``evaluation/records/``) — they are meant to be committed and compared.
"""

from __future__ import annotations

import os
from pathlib import Path


#: Environment variable that moves the whole runtime root.
ENV_ROOT = "SUNAGENT_ROOT"
#: Directory under the user's home used when ``SUNAGENT_ROOT`` is unset.
DEFAULT_ROOT_DIRNAME = ".sunagent"
#: Subdirectory of the root holding the run ledger (model cannot write it).
DEFAULT_STATE_DIRNAME = "state"
#: Subdirectory of the root the file tools are rooted at (model writes here).
DEFAULT_WORKSPACE_DIRNAME = "workspace"


def sunagent_root() -> Path:
    """``SUNAGENT_ROOT``, else ``~/.sunagent``.

    Read per call so the environment can change at runtime (tests, the web UI
    turn executor).  ``state/`` and ``workspace/`` are its only children.
    """
    raw = os.getenv(ENV_ROOT)
    if raw and raw.strip():
        return Path(raw.strip()).expanduser()
    return Path.home() / DEFAULT_ROOT_DIRNAME


def state_dir() -> Path:
    """The run ledger: sessions, traces, metrics, board and plugin data.

    Outside the agent sandbox on purpose, so the model can read it but never
    rewrite it.
    """
    return sunagent_root() / DEFAULT_STATE_DIRNAME


def workspace_dir() -> Path:
    """The agent sandbox: the file tools' root and the only writable root.

    ``<root>/workspace``, not the process cwd: the sandbox must not silently
    become whatever directory the runtime happened to start in.
    """
    return sunagent_root() / DEFAULT_WORKSPACE_DIRNAME


def sessions_dir() -> Path:
    """Where browser conversations are stored (one JSON document each)."""
    return state_dir() / "sessions"


def traces_dir() -> Path:
    """Where run traces are stored (one JSONL file per agent turn)."""
    return state_dir() / "traces"


def trace_path(run_id: str) -> Path:
    """The trace file for one agent turn."""
    return traces_dir() / f"{run_id}.jsonl"


def board_path() -> Path:
    """Where the web UI task board is stored."""
    return state_dir() / "board.json"


def board_events_path() -> Path:
    """Append-only stream of board lifecycle events."""
    return state_dir() / "board_events.jsonl"


def metrics_dir() -> Path:
    """Where run-level measurement records are stored."""
    return state_dir() / "metrics"


def metrics_path() -> Path:
    """The append-only index of one metrics record per run."""
    return metrics_dir() / "runs.jsonl"


def plugin_dir(name: str) -> Path:
    """Where a plugin keeps its own data: ``state/plugins/<name>``.

    One place decides the path, so a plugin never assembles the root itself.
    It stays outside the agent sandbox on purpose: plugin state (an audit log,
    mutable selector overrides) must not be writable by the model it describes.
    """
    if not name or name in {".", ".."} or "/" in name or "\\" in name:
        raise ValueError(f"invalid plugin name: {name!r}")
    return state_dir() / "plugins" / name


__all__ = [
    "DEFAULT_ROOT_DIRNAME", "DEFAULT_STATE_DIRNAME", "DEFAULT_WORKSPACE_DIRNAME",
    "ENV_ROOT", "state_dir", "sunagent_root", "workspace_dir",
    "board_path", "board_events_path", "metrics_dir",
    "metrics_path", "plugin_dir",
    "sessions_dir", "trace_path", "traces_dir",
]
