"""``/api/workspace*``: read-only tree, preview, repos, status and diff."""

from __future__ import annotations

import asyncio
from typing import Any

from fastapi import APIRouter, HTTPException

from ...inspect.workspace import WorkspaceBrowser, WorkspaceError


def _workspace_http_error(exc: WorkspaceError) -> HTTPException:
    """Map a workspace-browser failure to its response."""
    return HTTPException(status_code=exc.status, detail=exc.message)


def create_router(browser: WorkspaceBrowser) -> APIRouter:
    """Build the workspace router for one browser."""
    router = APIRouter()

    @router.get("/api/workspace/tree")
    async def workspace_tree(path: str = "",
                             ignored: bool = False) -> dict[str, Any]:
        try:
            return await asyncio.to_thread(browser.list_dir, path, ignored)
        except WorkspaceError as exc:
            raise _workspace_http_error(exc) from exc

    @router.get("/api/workspace/file")
    async def workspace_file(path: str) -> dict[str, Any]:
        try:
            return await asyncio.to_thread(browser.read_file, path)
        except WorkspaceError as exc:
            raise _workspace_http_error(exc) from exc

    @router.get("/api/workspace/repos")
    async def workspace_repos() -> dict[str, Any]:
        try:
            return await asyncio.to_thread(browser.discover_repos)
        except WorkspaceError as exc:
            raise _workspace_http_error(exc) from exc

    @router.get("/api/workspace/changes")
    async def workspace_changes(repo: str | None = None) -> dict[str, Any]:
        try:
            return await asyncio.to_thread(browser.changes, repo)
        except WorkspaceError as exc:
            raise _workspace_http_error(exc) from exc

    @router.get("/api/workspace/diff")
    async def workspace_diff(path: str,
                             old_path: str | None = None,
                             context: int = 3,
                             full: bool = False) -> dict[str, Any]:
        try:
            return await asyncio.to_thread(
                browser.diff, path, old_path, context, full)
        except WorkspaceError as exc:
            raise _workspace_http_error(exc) from exc

    return router


__all__ = ["create_router"]
