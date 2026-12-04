"""One place that decides where the runtime keeps what it writes.

Everything the runtime persists lives under one root (``<home>/``):

    sessions/   one JSON document per browser conversation
    traces/     one JSONL file per agent turn
    metrics/    one JSONL index of run-level measurements
    memory/     persistent cross-session memory (AGENT_RUNTIME_MEMORY)
    plugins/    per-plugin data, one directory per plugin name
    board.json  the single web UI task board
    board_events.jsonl  board lifecycle events (append-only history)

``<home>`` is ``AGENT_RUNTIME_HOME`` when set.  Otherwise it depends on how
the runtime was installed: a source checkout keeps its state in
``workspace/`` next to the project root, while an installed package (wheel /
git tag, i.e. ``site-packages``) falls back to the user data directory
(``$XDG_DATA_HOME/sunagent``, default ``~/.local/share/sunagent``) so a
reinstall of the venv cannot delete it.  Persistent memory sits here rather
than in the sandbox because it must survive a change of sandbox; the model is
still told a sandbox-relative path, because the file tools refuse to write
anything outside it.

Not owned here: the agent's sandbox (``AGENT_RUNTIME_WORKSPACE`` with its
``.outputs/`` spills and ``.scripts/``) and the versioned research artefacts
(``harnesses/``, ``evaluation/records/``) — the sandbox is part of the
model's contract, the artefacts are meant to be committed and compared.
"""

from __future__ import annotations

import os
from pathlib import Path


# The project root, i.e. the directory that holds ``src/`` and ``webui/``.
# Anchored on this module so the default root ignores the process cwd.
_MODULE_PATH = Path(__file__).resolve()
_PROJECT_ROOT = _MODULE_PATH.parents[2]

DEFAULT_HOME_DIRNAME = "workspace"

#: Directory name under the user data dir when the runtime is installed.
INSTALLED_HOME_DIRNAME = "sunagent"


def _in_site_packages(path: Path) -> bool:
    return "site-packages" in path.parts or "dist-packages" in path.parts


def _default_home() -> Path:
    """``<repo>/workspace`` in a source checkout, user data dir when installed.

    ``parents[2]`` of this module is the project root in a checkout and the
    interpreter's ``lib/pythonX.Y`` once the package lives in ``site-packages``
    — writing there would put sessions and traces inside the venv, where a
    rebuild silently deletes them (or a read-only install raises).  The
    installed check looks at the module path itself, because ``parents[2]``
    sits one level *above* ``site-packages``.
    """
    if ((_PROJECT_ROOT / "pyproject.toml").is_file()
            and not _in_site_packages(_MODULE_PATH)):
        return _PROJECT_ROOT / DEFAULT_HOME_DIRNAME
    raw = os.getenv("XDG_DATA_HOME")
    base = Path(raw).expanduser() if raw else Path.home() / ".local" / "share"
    return base / INSTALLED_HOME_DIRNAME


def runtime_home() -> Path:
    """The root directory of everything the runtime persists.

    ``AGENT_RUNTIME_HOME`` overrides it; the default is ``workspace/`` inside a
    source checkout and the user data directory for an installed package.
    Read per call so the environment can change at runtime.
    """
    raw = os.getenv("AGENT_RUNTIME_HOME")
    if raw:
        return Path(raw).expanduser()
    return _default_home()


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
    "DEFAULT_HOME_DIRNAME", "INSTALLED_HOME_DIRNAME", "runtime_home",
    "board_path", "board_events_path", "metrics_dir",
    "metrics_path", "plugin_dir",
    "sessions_dir", "trace_path", "traces_dir",
]
