"""Read-only workspace inspection for the host.

``workspace`` is the facade; ``file_browser`` lists and previews files and
``git_inspector`` discovers repositories, status and diffs.  All of it is
optional: a native shell that has its own file UI need not mount the router.
"""

from .workspace import (
    WorkspaceBrowser,
    WorkspaceError,
    WorkspaceNotFound,
)

__all__ = ["WorkspaceBrowser", "WorkspaceError", "WorkspaceNotFound"]
