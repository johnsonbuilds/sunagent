"""Read-only directory listing and file preview for the ``/files`` page.

Everything here is read-only; no file is ever written.  Git awareness is
injected as callbacks so this module stays independent of
:mod:`sunagent_host.inspect.git_inspector`: the facade in :mod:`sunagent_host.inspect.workspace` wires the
two together.
"""

from __future__ import annotations

import fnmatch
import os
import re
from pathlib import Path, PurePosixPath
from typing import Any, Callable

# Directory entry and payload limits.  They keep one click from reading a
# multi-gigabyte tree into memory; the flags in the response tell the UI
# that it is looking at a prefix.
MAX_TREE_ENTRIES = 1000
MAX_TREE_SCAN = 5000
MAX_PREVIEW_BYTES = 2 * 1024 * 1024
PREVIEW_BYTES = 512 * 1024
MAX_PREVIEW_LINES = 5000

# Never listed, even when ignored files are shown: these are either huge,
# generated, or (in the case of .git) not something the page should read.
HARD_SKIP = {
    ".git",
    ".venv",
    "node_modules",
    "__pycache__",
    ".next",
}

# Used outside a git repository, and as a fallback when git is unavailable.
FALLBACK_IGNORE = {
    "workspace",
    "jobs",
    ".outputs",
    ".scripts",
    "out",
    "dist",
}

_PROTECTED_NAMES = {".env", ".netrc", "model.json"}
_PROTECTED_SUFFIXES = {".pem", ".key", ".p12"}
_PROTECTED_GLOBS = ("id_rsa*", "credentials*")
_ENV_PREFIX = ".env."


class WorkspaceError(Exception):
    """Base class for browser failures the API turns into a response."""

    status = 400

    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.message = message


class InvalidPath(WorkspaceError):
    status = 400


class WorkspaceNotFound(WorkspaceError):
    status = 404


class ProtectedFile(WorkspaceError):
    status = 403


def _default_root() -> Path:
    from agent_runtime import storage

    return storage.workspace_dir().expanduser().resolve()


def is_protected_name(name: str) -> bool:
    """Whether a file name is on the never-read list."""
    lowered = name.lower()
    if name in _PROTECTED_NAMES or lowered in _PROTECTED_NAMES:
        return True
    if lowered.startswith(_ENV_PREFIX):
        return True
    if Path(lowered).suffix in _PROTECTED_SUFFIXES:
        return True
    return any(fnmatch.fnmatchcase(lowered, pattern)
               for pattern in _PROTECTED_GLOBS)


def _decode_text(raw: bytes, *, allow_incomplete_tail: bool = False) -> str | None:
    """Decode UTF-8, treating binary data as ``None``.

    A cut in the middle of a multi-byte character is our own doing when a
    large file is truncated; only that trailing case is salvaged.
    """
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        if allow_incomplete_tail and exc.start >= len(raw) - 3:
            return raw[:exc.start].decode("utf-8", errors="ignore")
        return None


def _has_nul(raw: bytes) -> bool:
    return b"\x00" in raw[:8192]


def _entry_type(path: Path) -> str:
    try:
        if path.is_symlink():
            return "symlink"
        if path.is_dir():
            return "dir"
        return "file"
    except OSError:
        return "file"


def _tail(value: bytes | str, limit: int = 500) -> str:
    if isinstance(value, bytes):
        text = value.decode("utf-8", errors="replace")
    else:
        text = value
    text = text.strip()
    return text[-limit:]


def _fallback_ignored(rel_paths: list[str]) -> set[str]:
    """Runtime/output directories this deployment does not want listed.

    Older ``jobs/`` runs are tracked in this repository, so git does
    not report them as ignored; the page still treats them as such,
    and the "show ignored" switch reveals them.
    """
    return {
        rel for rel in rel_paths
        if any(part in FALLBACK_IGNORE for part in PurePosixPath(rel).parts)
    }


class FileBrowser:
    """Read-only view of the tree and files under one root."""

    def __init__(self, root: Callable[[], Path], *,
                 ignore: Callable[[list[str], Path | None], set[str]] | None = None,
                 repo_for: Callable[[Path], Path | None] | None = None) -> None:
        self._root = root
        self._ignore = ignore
        self._repo_for = repo_for

    @property
    def root(self) -> Path:
        return self._root()

    # -- paths -----------------------------------------------------------

    def _resolve(self, path: str | None, *, want: str = "any") -> Path:
        """Resolve an API path, refusing escapes, hard skips and symlinks.

        ``want`` is ``"dir"`` or ``"file"`` when the caller knows what it
        expects; a mismatched kind is an invalid request, not a 404.
        """
        rel = "" if path is None else path
        if "\x00" in rel:
            raise InvalidPath("path contains a NUL byte")
        if rel.startswith("/") or re.match(r"^[A-Za-z]:[\\/]", rel):
            raise InvalidPath("path must be relative to the workspace root")
        pure = PurePosixPath(rel.replace("\\", "/"))
        if any(part == ".." for part in pure.parts):
            raise InvalidPath("path escapes the workspace")
        if any(part in HARD_SKIP for part in pure.parts):
            raise WorkspaceNotFound("path is not browsable")
        root = self.root
        target = (root / pure).resolve()
        if not target.is_relative_to(root):
            raise InvalidPath("path escapes the workspace")
        if target != root and (root / pure).is_symlink():
            raise InvalidPath("symbolic links are not followed")
        if target == root:
            if want == "file":
                raise InvalidPath("path is a directory")
            return target
        if not target.exists():
            raise WorkspaceNotFound(f"path does not exist: {pure.as_posix()}")
        if want == "dir" and not target.is_dir():
            raise InvalidPath("path is not a directory")
        if want == "file" and not target.is_file():
            raise InvalidPath("path is not a file")
        return target

    def _resolve_loose(self, path: str) -> Path:
        """Validate a path without requiring it to exist.

        Used for a rename's old path: git may report it after the file is
        gone, and diff still needs it as a pathspec.
        """
        rel = path
        if "\x00" in rel:
            raise InvalidPath("path contains a NUL byte")
        if rel.startswith("/") or re.match(r"^[A-Za-z]:[\\/]", rel):
            raise InvalidPath("path must be relative to the workspace root")
        pure = PurePosixPath(rel.replace("\\", "/"))
        if any(part == ".." for part in pure.parts):
            raise InvalidPath("path escapes the workspace")
        if any(part in HARD_SKIP for part in pure.parts):
            raise WorkspaceNotFound("path is not browsable")
        root = self.root
        target = (root / pure).resolve()
        if not target.is_relative_to(root):
            raise InvalidPath("path escapes the workspace")
        return target

    @staticmethod
    def _rel(target: Path, root: Path) -> str:
        return "" if target == root else target.relative_to(root).as_posix()

    @staticmethod
    def _nearest_existing_dir(target: Path) -> Path:
        """The closest directory that exists for a possibly deleted path."""
        current = target if target.is_dir() else target.parent
        while not current.exists() and current != current.parent:
            current = current.parent
        return current

    # -- tree ------------------------------------------------------------

    def list_dir(self, path: str = "", include_ignored: bool = False) -> dict[str, Any]:
        root = self.root
        target = self._resolve(path, want="dir")
        rel_dir = self._rel(target, root)
        repo = self._repo_for(target) if self._repo_for is not None else None

        candidates: list[tuple[str, str, Path]] = []
        truncated = False
        scanned = 0
        try:
            with os.scandir(target) as entries:
                for entry in entries:
                    name = entry.name
                    if name in HARD_SKIP:
                        continue
                    scanned += 1
                    if scanned > MAX_TREE_SCAN:
                        truncated = True
                        break
                    rel = f"{rel_dir}/{name}" if rel_dir else name
                    candidates.append((name, rel, Path(entry.path)))
        except PermissionError as exc:
            raise InvalidPath(f"permission denied: {rel_dir or '.'}") from exc
        except OSError as exc:
            raise InvalidPath(str(exc)) from exc

        rel_paths = [rel for _, rel, _ in candidates]
        ignored = (self._ignore(rel_paths, target)
                   if self._ignore is not None else _fallback_ignored(rel_paths))

        entries = []
        hidden_ignored = 0
        for name, rel, child in candidates:
            is_ignored = rel in ignored
            if is_ignored and not include_ignored:
                hidden_ignored += 1
                continue
            kind = _entry_type(child)
            try:
                info = child.stat(follow_symlinks=False)
                size = None if kind == "dir" else info.st_size
                mtime = info.st_mtime
            except OSError:
                size, mtime = None, 0.0
            entries.append({
                "name": name,
                "path": rel,
                "type": kind,
                "size": size,
                "mtime": mtime,
                "ignored": is_ignored,
                "protected": kind != "dir" and is_protected_name(name),
            })

        entries.sort(key=lambda item: (item["type"] != "dir",
                                       item["name"].lower(),
                                       item["name"]))
        if len(entries) > MAX_TREE_ENTRIES:
            entries = entries[:MAX_TREE_ENTRIES]
            truncated = True
        return {
            "root": str(root),
            "repo_root": str(repo) if repo is not None else None,
            "is_git": repo is not None,
            "path": rel_dir,
            "entries": entries,
            "hidden_ignored": hidden_ignored,
            "truncated": truncated,
        }

    # -- file preview ----------------------------------------------------

    def read_file(self, path: str) -> dict[str, Any]:
        root = self.root
        target = self._resolve(path, want="file")
        rel = self._rel(target, root)
        if is_protected_name(target.name):
            raise ProtectedFile("this file is not readable from the web UI")

        try:
            info = target.stat()
            size, mtime = info.st_size, info.st_mtime
            with target.open("rb") as handle:
                raw = handle.read(MAX_PREVIEW_BYTES)
        except OSError as exc:
            raise WorkspaceNotFound(f"could not read {rel}: {exc}") from exc

        truncated = size > MAX_PREVIEW_BYTES
        if truncated:
            raw = raw[:PREVIEW_BYTES]
        text = None if _has_nul(raw) else _decode_text(
            raw, allow_incomplete_tail=truncated)
        if text is None:
            return {
                "path": rel,
                "size": size,
                "mtime": mtime,
                "binary": True,
                "truncated": truncated,
                "lines": None,
                "encoding": None,
                "content": None,
            }

        # ``keepends`` preserves CRLF and a missing final newline exactly;
        # the editor round-trip is not part of this page, but the preview
        # should still show what is on disk.
        lines = text.splitlines(keepends=True)
        if len(lines) > MAX_PREVIEW_LINES:
            lines = lines[:MAX_PREVIEW_LINES]
            truncated = True
        return {
            "path": rel,
            "size": size,
            "mtime": mtime,
            "binary": False,
            "truncated": truncated,
            "lines": len(lines),
            "encoding": "utf-8",
            "content": "".join(lines),
        }


__all__ = [
    "FileBrowser",
    "HARD_SKIP",
    "FALLBACK_IGNORE",
    "InvalidPath",
    "ProtectedFile",
    "WorkspaceError",
    "WorkspaceNotFound",
    "is_protected_name",
]
