"""Execution environment abstractions."""

from .base import ShellExecutor, Workspace, paginate_lines
from .guard import CommandGuard, GuardDecision
from .local import LocalShellExecutor, LocalWorkspace

__all__ = [
    "CommandGuard",
    "GuardDecision",
    "LocalShellExecutor",
    "LocalWorkspace",
    "ShellExecutor",
    "Workspace",
    "paginate_lines",
]
