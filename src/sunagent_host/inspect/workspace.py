"""Read-only workspace browsing for the ``/files`` page.

The page shows the same tree the agent's file tools see:
``storage.workspace_dir()`` (``<SUNAGENT_ROOT>/workspace``).  Everything
here is read-only; no git index or file is ever written.

This module is the facade the API and tests import.  Directory listing and
file preview live in :mod:`sunagent_host.inspect.file_browser`; repository discovery,
status and diff live in :mod:`sunagent_host.inspect.git_inspector`.

Design notes:

* Every request re-reads the root from the environment, so changing
  ``SUNAGENT_ROOT`` does not need a server restart.
* Paths crossing the API are POSIX paths relative to the root; ``""``
  means the root itself.  Symlinks are shown but never followed outside
  the root.
* ``.gitignore`` is the source of truth for "ignored"; a small built-in
  list covers non-git directories and the directories that would make
  the page unusable (``.git``, ``node_modules``, …).
* Git runs as a subprocess at the repository root and every path is
  converted at the boundary.  A repository may contain the workspace or
  sit inside it, so one workspace can hold several independent checkouts.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from .file_browser import (
    FileBrowser,
    InvalidPath,
    ProtectedFile,
    WorkspaceError,
    WorkspaceNotFound,
    _default_root,
    is_protected_name,
)
from .git_inspector import (
    GitError,
    GitInspector,
    _parse_diff,
    _parse_status,
)


class WorkspaceBrowser:
    """Read-only view of one workspace root."""

    def __init__(self, root: str | Path | None = None) -> None:
        self._fixed_root = Path(root).expanduser().resolve() if root is not None else None
        # The callbacks resolve ``self._git`` on first use: the two modules
        # need each other, so the inspector is built after the browser.
        self._files = FileBrowser(
            self._root,
            ignore=lambda paths, directory: self._git.ignored_paths(paths, directory),
            repo_for=lambda directory: self._git.repo_for(directory),
        )
        self._git = GitInspector(self._root, self._files)

    def _root(self) -> Path:
        return self._fixed_root if self._fixed_root is not None else _default_root()

    @property
    def root(self) -> Path:
        return self._root()

    def repo_root(self) -> Path | None:
        """The repository enclosing the workspace root, or ``None``."""
        return self._git.repo_root()

    def repo_for(self, directory: Path | str | None = None) -> Path | None:
        """The nearest git repository containing ``directory``."""
        return self._git.repo_for(directory)

    def list_dir(self, path: str = "", include_ignored: bool = False) -> dict[str, Any]:
        return self._files.list_dir(path, include_ignored)

    def read_file(self, path: str) -> dict[str, Any]:
        return self._files.read_file(path)

    def changes(self, repo: str | None = None) -> dict[str, Any]:
        return self._git.changes(repo)

    def discover_repos(self) -> dict[str, Any]:
        return self._git.discover_repos()

    def diff(self, path: str, old_path: str | None = None,
             context: int = 3, full: bool = False) -> dict[str, Any]:
        return self._git.diff(path, old_path, context, full)


__all__ = [
    "GitError",
    "InvalidPath",
    "ProtectedFile",
    "WorkspaceBrowser",
    "WorkspaceError",
    "WorkspaceNotFound",
    "is_protected_name",
]
