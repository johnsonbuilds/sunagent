"""Git repository discovery, status and diff parsing for the ``/files`` page.

The inspector never writes to a repository or the index.  Path resolution
and file protection live in :mod:`sunagent_host.inspect.file_browser`; the facade in
:mod:`sunagent_host.inspect.workspace` composes the two.
"""

from __future__ import annotations

import os
import re
import subprocess
import time
from collections import deque
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any, Callable, Iterable

from .file_browser import (
    FileBrowser,
    HARD_SKIP,
    FALLBACK_IGNORE,
    InvalidPath,
    ProtectedFile,
    WorkspaceError,
    WorkspaceNotFound,
    _decode_text,
    _fallback_ignored,
    _has_nul,
    _tail,
    is_protected_name,
)

MAX_DIFF_BYTES = 2 * 1024 * 1024
MAX_DIFF_LINES = 4000
# A request may ask for any context in this range; "expand full file" uses
# the parser's line budget as its context, so the whole previewable file
# (up to 4000 lines) is included without generating an unbounded patch.
MAX_DIFF_CONTEXT = 2000
FULL_DIFF_CONTEXT = MAX_DIFF_LINES
MAX_CHANGES = 5000
MAX_UNTRACKED_BYTES = 2 * 1024 * 1024

GIT_STATUS_TIMEOUT = 5.0
GIT_DIFF_TIMEOUT = 10.0
GIT_TIMEOUT = 5.0

# Repository discovery is shallow on purpose: the workspace is a sandbox,
# not a project index.  A negative "no repository here" answer is cached
# briefly so a repository created by the agent appears without a restart.
REPO_CACHE_TTL = 5.0
MAX_REPOS = 50
MAX_REPO_SCAN = 5000
MAX_REPO_DEPTH = 3

_HUNK_RE = re.compile(
    r"^@@ -(?P<old_start>\d+)(?:,(?P<old_count>\d+))? "
    r"\+(?P<new_start>\d+)(?:,(?P<new_count>\d+))? @@(?P<tail>.*)$"
)

_STATUS_PRIORITY = {
    "conflicted": 0,
    "untracked": 1,
    "renamed": 2,
    "added": 3,
    "deleted": 4,
    "modified": 5,
    "typechange": 6,
    "copied": 7,
}

_COUNT_KEYS = ("total", "modified", "added", "deleted", "renamed",
               "untracked", "conflicted")


def _count_statuses(entries: Iterable[dict[str, Any]]) -> dict[str, int]:
    """The counts block shared by ``changes`` and repository discovery."""
    items = list(entries)
    counts = {key: 0 for key in _COUNT_KEYS}
    counts["total"] = len(items)
    for entry in items:
        status = entry["status"]
        if status in counts:
            counts[status] += 1
    return counts


class GitError(WorkspaceError):
    status = 500


@dataclass(frozen=True)
class _RepoScope:
    """A repository plus the path mapping between it and the workspace.

    Two topologies are supported: the workspace may sit inside a
    repository (a single checkout containing the sandbox) or a repository
    may sit inside the workspace (several checkouts under the sandbox).
    At most one of the two prefixes is non-empty.
    """

    repo: Path
    workspace_prefix: str
    repo_prefix: str

    def repo_path(self, rel: str) -> str | None:
        """Workspace-relative path -> repository-relative path."""
        if self.workspace_prefix:
            return f"{self.workspace_prefix}/{rel}" if rel else self.workspace_prefix
        if self.repo_prefix:
            if rel == self.repo_prefix:
                return ""
            marker = f"{self.repo_prefix}/"
            return rel[len(marker):] if rel.startswith(marker) else None
        return rel

    def local_path(self, repo_rel: str) -> str | None:
        """Repository-relative path -> workspace-relative path."""
        if self.workspace_prefix:
            if repo_rel == self.workspace_prefix:
                return ""
            marker = f"{self.workspace_prefix}/"
            return repo_rel[len(marker):] if repo_rel.startswith(marker) else None
        if self.repo_prefix:
            return f"{self.repo_prefix}/{repo_rel}" if repo_rel else self.repo_prefix
        return repo_rel


class GitInspector:
    """Read-only git queries scoped to one workspace root."""

    def __init__(self, root: Callable[[], Path], files: FileBrowser) -> None:
        self._root = root
        self._files = files
        # directory -> (repository or None, monotonic check time)
        self._repo_roots: dict[Path, tuple[Path | None, float]] = {}

    @property
    def root(self) -> Path:
        return self._root()

    def repo_root(self) -> Path | None:
        """The repository enclosing the workspace root, or ``None``."""
        return self.repo_for()

    def repo_for(self, directory: Path | str | None = None) -> Path | None:
        """The nearest git repository containing ``directory``.

        ``directory`` defaults to the workspace root.  Positive answers
        are cached for the browser's lifetime; a negative answer is cached
        for :data:`REPO_CACHE_TTL` so a repository created by the agent
        becomes visible without a server restart.
        """
        path = (self.root if directory is None else Path(directory)).resolve()
        if not path.is_relative_to(self.root):
            raise InvalidPath("path escapes the workspace")
        now = time.monotonic()
        cached = self._repo_roots.get(path)
        if cached is not None:
            repo, checked_at = cached
            if repo is not None or now - checked_at < REPO_CACHE_TTL:
                return repo
        repo = self._detect_repo(path)
        self._repo_roots[path] = (repo, now)
        return repo

    def _detect_repo(self, directory: Path) -> Path | None:
        """Ask git for the toplevel containing ``directory``."""
        completed = self._run_git(
            directory, ["rev-parse", "--show-toplevel"], timeout=GIT_TIMEOUT)
        if completed is None or completed.returncode != 0:
            return None
        raw = completed.stdout.decode("utf-8", errors="replace").strip()
        if not raw:
            return None
        candidate = Path(raw).resolve()
        return candidate if directory.is_relative_to(candidate) else None

    def _scope_for(self, directory: Path | None = None) -> _RepoScope | None:
        """Path mapping for the nearest repository of ``directory``."""
        repo = self.repo_for(directory)
        if repo is None:
            return None
        root = self.root
        if repo == root:
            return _RepoScope(repo, "", "")
        if repo.is_relative_to(root):
            return _RepoScope(repo, "", repo.relative_to(root).as_posix())
        if root.is_relative_to(repo):
            return _RepoScope(repo, root.relative_to(repo).as_posix(), "")
        return None

    def _has_head(self, repo: Path) -> bool:
        """Whether the repository has at least one commit."""
        completed = self._run_git(
            repo, ["rev-parse", "--verify", "HEAD"], timeout=GIT_TIMEOUT)
        return completed is not None and completed.returncode == 0

    # -- git -------------------------------------------------------------

    @staticmethod
    def _git_env() -> dict[str, str]:
        env = os.environ.copy()
        env.update({
            "GIT_OPTIONAL_LOCKS": "0",
            "GIT_TERMINAL_PROMPT": "0",
            "LC_ALL": "C",
        })
        return env

    def _run_git(self, cwd: Path | None, args: list[str], *,
                 timeout: float) -> subprocess.CompletedProcess[bytes] | None:
        """Run git without a shell; ``None`` means git is not installed."""
        try:
            return subprocess.run(
                ["git", "-C", str(cwd or self.root), "--no-pager", *args],
                capture_output=True,
                timeout=timeout,
                env=self._git_env(),
                check=False,
            )
        except FileNotFoundError:
            return None
        except subprocess.TimeoutExpired as exc:
            raise GitError(f"git timed out after {timeout:g}s") from exc
        except OSError as exc:
            raise GitError(f"could not run git: {exc}") from exc

    def _git(self, args: list[str], *, timeout: float = GIT_TIMEOUT,
             root: Path | None = None) -> subprocess.CompletedProcess[bytes]:
        completed = self._run_git(root or self.root, args, timeout=timeout)
        if completed is None:
            raise GitError("git is not installed")
        return completed

    def _git_text(self, args: list[str], *, timeout: float = GIT_TIMEOUT,
                  allow_codes: Iterable[int] = (0,),
                  root: Path | None = None) -> tuple[str, int]:
        completed = self._git(args, timeout=timeout, root=root)
        if completed.returncode not in set(allow_codes):
            raise GitError(
                f"git {' '.join(args[:2])} failed: {_tail(completed.stderr)}"
            )
        return completed.stdout.decode("utf-8", errors="replace"), completed.returncode

    # -- ignore ----------------------------------------------------------

    def ignored_paths(self, rel_paths: list[str],
                      directory: Path | None = None) -> set[str]:
        """Return the subset of workspace-relative paths git ignores.

        ``directory`` is the directory being listed; its nearest
        repository supplies the rules, which is not necessarily the
        workspace root once the sandbox holds several checkouts.
        """
        if not rel_paths:
            return set()
        scope = self._scope_for(directory)
        if scope is not None:
            repo_paths = []
            for rel in rel_paths:
                repo_rel = scope.repo_path(rel)
                if repo_rel:
                    repo_paths.append(repo_rel)
            if repo_paths:
                payload = "\0".join(repo_paths) + "\0"
                try:
                    completed = subprocess.run(
                        ["git", "-C", str(scope.repo), "--no-pager",
                         "check-ignore", "--stdin", "-z"],
                        input=payload.encode("utf-8"),
                        capture_output=True,
                        timeout=GIT_TIMEOUT,
                        env=self._git_env(),
                        check=False,
                    )
                except (OSError, subprocess.TimeoutExpired):
                    completed = None
                if completed is not None and completed.returncode in (0, 1):
                    raw = completed.stdout.decode("utf-8", errors="replace")
                    ignored = {
                        local
                        for item in raw.split("\0") if item
                        if (local := scope.local_path(item)) is not None
                    }
                    return ignored | _fallback_ignored(rel_paths)
        # Non-git directory (or git unavailable): the built-in list is the
        # only signal.  It never hides ordinary source files.
        return _fallback_ignored(rel_paths)

    # -- changes ---------------------------------------------------------

    def changes(self, repo: str | None = None) -> dict[str, Any]:
        """Uncommitted changes for one repository.

        ``repo`` is a workspace-relative path to a repository root.  When
        omitted, the repository enclosing the workspace root is used,
        which keeps the original single-checkout behaviour.
        """
        root = self.root
        empty = {
            "root": str(root),
            "repo_root": None,
            "is_git": False,
            "git_error": None,
            "branch": None,
            "head": None,
            "upstream": None,
            "ahead": 0,
            "behind": 0,
            "entries": [],
            "counts": _count_statuses([]),
            "truncated": False,
        }
        if repo is None:
            scope = self._scope_for()
        else:
            target = self._files._resolve(repo, want="dir")
            scope = self._scope_for(target)
            if scope is None or scope.repo != target:
                raise InvalidPath("path is not a git repository root")
        if scope is None:
            return empty
        repository = scope.repo

        # ``git status`` anchors paths at the repository root, so the call
        # runs there and every path is converted to workspace-relative.
        raw, _ = self._git_text(
            ["status", "--porcelain=v2", "--branch", "-z",
             "--untracked-files=all"],
            timeout=GIT_STATUS_TIMEOUT,
            root=repository,
        )
        branch, head, upstream, ahead, behind, parsed = _parse_status(raw)
        entries: list[dict[str, Any]] = []
        for entry in parsed:
            local = scope.local_path(entry["path"])
            if local is None:
                continue
            entry["path"] = local
            if entry["old_path"]:
                entry["old_path"] = scope.local_path(entry["old_path"])
            entries.append(entry)

        has_head = self._has_head(repository)
        stats = self._numstat(repository) if has_head else {}
        for entry in entries:
            path = entry["path"]
            if entry["status"] == "untracked" or not has_head:
                additions, deletions, binary = self._count_untracked(path)
            else:
                repo_rel = scope.repo_path(path) or ""
                additions, deletions, binary = stats.get(
                    repo_rel, (None, None, False))
            entry["additions"] = additions
            entry["deletions"] = deletions
            entry["binary"] = binary
            entry["protected"] = is_protected_name(Path(path).name)

        entries.sort(key=lambda item: item["path"])
        counts = _count_statuses(entries)

        truncated = len(entries) > MAX_CHANGES
        if truncated:
            entries = entries[:MAX_CHANGES]

        return {
            **empty,
            "repo_root": str(repository),
            "is_git": True,
            "branch": branch,
            "head": head,
            "upstream": upstream,
            "ahead": ahead,
            "behind": behind,
            "entries": entries,
            "counts": counts,
            "truncated": truncated,
        }

    def discover_repos(self) -> dict[str, Any]:
        """List the git repositories under the workspace root.

        The scan is shallow (``MAX_REPO_DEPTH``) and stops at the first
        repository on a path, so nested checkouts are not reported
        separately.  Every candidate is verified with ``rev-parse
        --show-toplevel`` and carries a cheap status summary: branch and
        change counts, but no numstat.
        """
        self._repo_roots.clear()
        root = self.root
        repos: list[dict[str, Any]] = []
        truncated = False
        scanned = 0
        queue: deque[tuple[Path, int]] = deque([(root, 0)])
        while queue:
            directory, depth = queue.popleft()
            scanned += 1
            if scanned > MAX_REPO_SCAN:
                truncated = True
                break
            if os.path.lexists(directory / ".git"):
                repo = self._detect_repo(directory)
                self._repo_roots[directory] = (repo, time.monotonic())
                if repo == directory:
                    repos.append(self._repo_summary(directory))
                    if len(repos) >= MAX_REPOS:
                        truncated = True
                        break
                continue
            if depth >= MAX_REPO_DEPTH:
                continue
            try:
                with os.scandir(directory) as entries:
                    for entry in entries:
                        if entry.name in HARD_SKIP or \
                                entry.name in FALLBACK_IGNORE:
                            continue
                        if entry.is_symlink() or not entry.is_dir():
                            continue
                        queue.append((Path(entry.path), depth + 1))
            except OSError:
                continue
        repos.sort(key=lambda item: item["path"])
        return {
            "root": str(root),
            "repos": repos,
            "truncated": truncated,
        }

    def _repo_summary(self, directory: Path) -> dict[str, Any]:
        """Branch and change counts for one repository, without numstat."""
        summary: dict[str, Any] = {
            "path": self._files._rel(directory, self.root),
            "name": directory.name or str(directory),
            "branch": None,
            "ahead": 0,
            "behind": 0,
            "counts": _count_statuses([]),
            "error": None,
        }
        try:
            raw, _ = self._git_text(
                ["status", "--porcelain=v2", "--branch", "-z",
                 "--untracked-files=all"],
                timeout=GIT_STATUS_TIMEOUT,
                root=directory,
            )
        except GitError as exc:
            summary["error"] = exc.message
            return summary
        branch, _head, _upstream, ahead, behind, parsed = _parse_status(raw)
        summary["branch"] = branch
        summary["ahead"] = ahead
        summary["behind"] = behind
        summary["counts"] = _count_statuses(parsed)
        return summary

    def _numstat(self, repo: Path) -> dict[str, tuple[int | None, int | None, bool]]:
        """Map repository-relative path -> additions/deletions/binary.

        ``-M20%`` pairs a rename even after the renamed file was edited;
        the default 50% threshold calls that pair a delete plus an add and
        loses the line counts.
        """
        raw, _ = self._git_text(
            ["diff", "HEAD", "--numstat", "-z", "-M20%"],
            timeout=GIT_DIFF_TIMEOUT,
            root=repo,
        )
        result: dict[str, tuple[int | None, int | None, bool]] = {}
        tokens = raw.split("\0")
        index = 0
        while index < len(tokens):
            token = tokens[index]
            index += 1
            if not token:
                continue
            parts = token.split("\t")
            if len(parts) < 3:
                continue
            added, removed, path = parts[0], parts[1], parts[2]
            if path == "" and index + 1 < len(tokens):
                # Rename form: "add\tdel\t\0old\0new\0".
                old = tokens[index]
                new = tokens[index + 1] if index + 1 < len(tokens) else ""
                index += 2
                path = new or old
            binary = added == "-" or removed == "-"
            try:
                additions = None if binary else int(added)
                deletions = None if binary else int(removed)
            except ValueError:
                additions, deletions, binary = None, None, True
            if path:
                result[path] = (additions, deletions, binary)
        return result

    def _count_untracked(self, path: str) -> tuple[int | None, int | None, bool]:
        root = self.root
        target = (root / PurePosixPath(path)).resolve()
        if not target.is_relative_to(root) or not target.is_file():
            return None, None, False
        try:
            with target.open("rb") as handle:
                raw = handle.read(MAX_UNTRACKED_BYTES)
        except OSError:
            return None, None, False
        text = _decode_text(raw, allow_incomplete_tail=len(raw) >= MAX_UNTRACKED_BYTES)
        if _has_nul(raw) or text is None:
            return None, None, True
        return len(text.splitlines()), 0, False

    # -- diff ------------------------------------------------------------

    def diff(self, path: str, old_path: str | None = None,
             context: int = 3, full: bool = False) -> dict[str, Any]:
        if not isinstance(context, int) or isinstance(context, bool) or \
                context < 0 or context > MAX_DIFF_CONTEXT:
            raise InvalidPath(
                f"context must be between 0 and {MAX_DIFF_CONTEXT}")
        effective_context = FULL_DIFF_CONTEXT if full else context
        root = self.root
        try:
            target = self._files._resolve(path, want="file")
        except WorkspaceNotFound:
            # A deleted file is still diffable; only the pathspec is needed.
            target = self._files._resolve_loose(path)
        rel = self._files._rel(target, root)
        if is_protected_name(target.name):
            raise ProtectedFile("this file is not readable from the web UI")
        repo_scope = self._scope_for(
            self._files._nearest_existing_dir(target))
        if repo_scope is None:
            raise InvalidPath("the path is not inside a git repository")
        repo = repo_scope.repo

        old_rel: str | None = None
        old_target: Path | None = None
        if old_path:
            old_target = self._files._resolve_loose(old_path)
            if is_protected_name(old_target.name):
                raise ProtectedFile(
                    "this file is not readable from the web UI")
            old_rel = self._files._rel(old_target, root)

        repo_rel = target.relative_to(repo).as_posix()
        tracked = self._is_tracked(repo_rel, repo)
        if not tracked or not self._has_head(repo):
            if not target.is_file():
                raise WorkspaceNotFound(f"path does not exist: {rel}")
            return self._untracked_diff(rel, target, effective_context)

        args = ["diff", "HEAD", "--no-color", "--no-ext-diff", "-M20%",
                f"-U{effective_context}", "--", repo_rel]
        if old_rel and old_target is not None:
            if not old_target.is_relative_to(repo):
                raise InvalidPath("rename source is in another repository")
            args.append(old_target.relative_to(repo).as_posix())
        completed = self._git(args, timeout=GIT_DIFF_TIMEOUT, root=repo)
        if completed.returncode not in (0, 1):
            raise GitError(f"git diff failed: {_tail(completed.stderr)}")
        raw = completed.stdout
        if not raw:
            return _diff_payload(rel, old_rel, "modified", False, False, [],
                                 effective_context)

        truncated = len(raw) > MAX_DIFF_BYTES
        if truncated:
            raw = raw[:MAX_DIFF_BYTES]
        text = raw.decode("utf-8", errors="replace")
        if _patch_is_binary(text):
            return _diff_payload(rel, old_rel, _status_from_patch(text),
                                 True, truncated, [], effective_context)
        hunks, binary, truncated = _parse_diff(
            text, truncated=truncated, max_lines=MAX_DIFF_LINES)
        if binary:
            return _diff_payload(rel, old_rel, _status_from_patch(text),
                                 True, truncated, [], effective_context)
        status = _status_from_patch(text)
        return _diff_payload(rel, old_rel, status, False, truncated, hunks,
                             effective_context)

    def _is_tracked(self, repo_rel: str, repo: Path) -> bool:
        completed = self._git(
            ["ls-files", "--error-unmatch", "--", repo_rel],
            timeout=GIT_TIMEOUT,
            root=repo,
        )
        return completed.returncode == 0

    def _untracked_diff(self, rel: str, target: Path,
                        context: int = 3) -> dict[str, Any]:
        try:
            size = target.stat().st_size
            with target.open("rb") as handle:
                raw = handle.read(MAX_UNTRACKED_BYTES)
        except OSError as exc:
            raise WorkspaceNotFound(f"could not read {rel}: {exc}") from exc
        truncated = size > MAX_UNTRACKED_BYTES
        text = _decode_text(raw, allow_incomplete_tail=truncated)
        if _has_nul(raw) or text is None:
            return _diff_payload(rel, None, "added", True, truncated, [],
                                 context)

        lines = text.split("\n")
        if lines and lines[-1] == "":
            lines.pop()
        if len(lines) > MAX_DIFF_LINES:
            lines = lines[:MAX_DIFF_LINES]
            truncated = True
        rendered = [
            {"kind": "add", "old": None, "new": number, "text": line}
            for number, line in enumerate(lines, start=1)
        ]
        if text and not text.endswith("\n"):
            rendered.append({
                "kind": "note", "old": None, "new": None,
                "text": "\\ No newline at end of file",
            })
        hunk = {
            "header": f"@@ -0,0 +1,{len(lines)} @@",
            "old_start": 0,
            "old_count": 0,
            "new_start": 1,
            "new_count": len(lines),
            "lines": rendered,
        }
        return _diff_payload(rel, None, "added", False, truncated,
                             [hunk] if lines else [], context)


# -- parsing helpers -----------------------------------------------------


def _parse_status(raw: str) -> tuple[
        str | None, str | None, str | None, int, int, list[dict[str, Any]]]:
    """Parse ``git status --porcelain=v2 --branch -z`` output."""
    branch: str | None = None
    head: str | None = None
    upstream: str | None = None
    ahead = behind = 0
    entries: list[dict[str, Any]] = []

    tokens = raw.split("\0")
    index = 0
    while index < len(tokens):
        token = tokens[index]
        index += 1
        if not token:
            continue
        if token.startswith("# "):
            if token.startswith("# branch.head "):
                branch = token[len("# branch.head "):]
            elif token.startswith("# branch.oid "):
                head = token[len("# branch.oid "):]
            elif token.startswith("# branch.upstream "):
                upstream = token[len("# branch.upstream "):]
            elif token.startswith("# branch.ab "):
                match = re.match(r"# branch\.ab \+(\d+) -(\d+)$", token)
                if match:
                    ahead, behind = int(match.group(1)), int(match.group(2))
            continue
        if token.startswith("1 "):
            parts = token.split(" ", 8)
            if len(parts) < 9:
                continue
            xy = parts[1]
            path = parts[8]
            entries.append(_change_entry(path, xy, None))
        elif token.startswith("2 "):
            parts = token.split(" ", 9)
            if len(parts) < 10:
                continue
            xy = parts[1]
            path = parts[9]
            old_path = tokens[index] if index < len(tokens) else None
            index += 1
            entries.append(_change_entry(path, xy, old_path))
        elif token.startswith("u "):
            parts = token.split(" ", 10)
            if len(parts) < 11:
                continue
            entries.append(_change_entry(parts[10], parts[1], None))
        elif token.startswith("? "):
            entries.append({
                "path": token[2:],
                "old_path": None,
                "status": "untracked",
                "staged": False,
                "unstaged": True,
            })
        # "!" (ignored) is only printed with --ignored; ignore it here.

    if branch == "(detached)" or branch is None:
        branch = head[:7] if head and head != "(initial)" else branch
    if head == "(initial)":
        head = None
    elif head:
        head = head[:7]
    return branch, head, upstream, ahead, behind, entries


def _change_entry(path: str, xy: str, old_path: str | None) -> dict[str, Any]:
    index_status, worktree_status = (xy + "..")[:2]
    staged = index_status not in (".", " ")
    unstaged = worktree_status not in (".", " ")

    flags: set[str] = set()
    for char in (index_status, worktree_status):
        if char in ("U", "u"):
            flags.add("conflicted")
        elif char == "R":
            flags.add("renamed")
        elif char == "C":
            flags.add("copied")
        elif char == "A":
            flags.add("added")
        elif char == "D":
            flags.add("deleted")
        elif char == "T":
            flags.add("typechange")
    if not flags:
        flags.add("modified")
    status = min(flags, key=lambda item: _STATUS_PRIORITY.get(item, 99))
    return {
        "path": path,
        "old_path": old_path,
        "status": status,
        "staged": staged,
        "unstaged": unstaged,
    }


def _patch_is_binary(text: str) -> bool:
    """Whether a patch carries git's binary marker.

    Only header lines count: a changed source file may itself contain
    the words "Binary files" or "GIT binary patch".
    """
    for line in text.split("\n"):
        if line == "GIT binary patch":
            return True
        if line.startswith("Binary files ") and line.endswith(" differ"):
            return True
    return False


def _status_from_patch(text: str) -> str:
    """Read status from header lines, never from added file content."""
    for line in text.split("\n"):
        if line.startswith("new file mode "):
            return "added"
        if line.startswith("deleted file mode "):
            return "deleted"
        if line.startswith("rename from ") or line.startswith("rename to "):
            return "renamed"
        if line.startswith("old mode ") or line.startswith("new mode "):
            return "typechange"
    return "modified"


def _parse_diff(text: str, *, truncated: bool = False,
                max_lines: int = MAX_DIFF_LINES
                ) -> tuple[list[dict[str, Any]], bool, bool]:
    """Turn a unified diff into hunk dictionaries.

    Returns ``(hunks, binary, truncated)``.  Lines outside hunks (file
    headers, mode lines, combined-diff markers) are dropped; unknown
    lines inside a hunk become ``note`` lines so a conflict diff still
    renders something useful.
    """
    hunks: list[dict[str, Any]] = []
    current: dict[str, Any] | None = None
    old_no = new_no = 0
    line_count = 0
    binary = False

    raw_lines = text.split("\n")
    if raw_lines and raw_lines[-1] == "":
        raw_lines.pop()
    for line in raw_lines:
        if line.startswith("Binary files ") and line.endswith(" differ"):
            binary = True
            continue
        match = _HUNK_RE.match(line)
        if match:
            current = {
                "header": line,
                "old_start": int(match.group("old_start")),
                "old_count": int(match.group("old_count") or 1),
                "new_start": int(match.group("new_start")),
                "new_count": int(match.group("new_count") or 1),
                "lines": [],
            }
            old_no = current["old_start"]
            new_no = current["new_start"]
            hunks.append(current)
            continue
        if current is None:
            continue
        if line_count >= max_lines:
            truncated = True
            break
        line_count += 1

        if line.startswith("+"):
            current["lines"].append(
                {"kind": "add", "old": None, "new": new_no, "text": line[1:]})
            new_no += 1
        elif line.startswith("-"):
            current["lines"].append(
                {"kind": "del", "old": old_no, "new": None, "text": line[1:]})
            old_no += 1
        elif line.startswith(" "):
            current["lines"].append({
                "kind": "ctx", "old": old_no, "new": new_no, "text": line[1:]})
            old_no += 1
            new_no += 1
        elif line.startswith("\\"):
            current["lines"].append(
                {"kind": "note", "old": None, "new": None, "text": line})
        else:
            current["lines"].append(
                {"kind": "note", "old": None, "new": None, "text": line})

    return hunks, binary, truncated


def _diff_payload(path: str, old_path: str | None, status: str,
                  binary: bool, truncated: bool,
                  hunks: list[dict[str, Any]],
                  context: int = 3) -> dict[str, Any]:
    return {
        "path": path,
        "old_path": old_path,
        "status": status,
        "binary": binary,
        "truncated": truncated,
        "context": context,
        "hunks": hunks,
    }


__all__ = [
    "GitError",
    "GitInspector",
    "_parse_diff",
    "_parse_status",
]
