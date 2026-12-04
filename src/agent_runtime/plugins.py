"""The plugin seam: how a private package adds tools, harnesses and skills.

The runtime defines the interface and calls it at run time; a plugin package
depends on the runtime and implements it.  Discovery is the standard Python
mechanism — an entry point in the :data:`ENTRY_POINT_GROUP` group — so
installing the package is the whole registration step.

A plugin contributes three things, each optional:

    tools         ``list[ToolSpec]``  appended to the registry, then filtered
                                      by the harness's ``tools.enabled`` gene
    harness dirs  ``list[Path]``      extra ``*.yaml`` manifests for the picker
    skills dirs   ``list[Path]``      extra ``skills/<name>/SKILL.md`` bundles

Failure isolation is the point of this module: a broken plugin must not take
the runtime down, so discovery, the version check, every callback and every
contributed ``ToolSpec`` are validated separately and skipped with a warning.

The public surface a plugin may rely on is listed in
``docs/plugin-architecture.md`` §5.2; everything else is internal and may be
refactored without notice.  :data:`PLUGIN_API_VERSION` is bumped only on a
breaking change to the interface below.
"""

from __future__ import annotations

import inspect
import logging
from collections.abc import Sequence
from dataclasses import dataclass, replace
from functools import lru_cache
from importlib.metadata import entry_points
from pathlib import Path
from typing import Any, Protocol

from agent_runtime.execution.base import ShellExecutor, Workspace
from agent_runtime.runtime_config import RuntimeConfig
from agent_runtime.tools.spec import ToolSpec

logger = logging.getLogger(__name__)

#: Bumped only on a breaking change to the interface below.
PLUGIN_API_VERSION = 1

#: Entry point group a plugin registers itself under.
ENTRY_POINT_GROUP = "sunagent.plugins"


@dataclass(frozen=True)
class PluginContext:
    """Everything a plugin may touch, frozen at composition time.

    A frozen object rather than a bare ``runtime``: adding a capability later
    (an event emitter, the plugin's own data directory) is then a new field
    with a default, not a signature change that forces every plugin to bump
    ``api_version``.
    """

    runtime: RuntimeConfig | None = None
    workspace: Workspace | None = None
    executor: ShellExecutor | None = None


class Plugin(Protocol):
    """What the runtime calls on a discovered plugin.

    ``harness_dirs`` / ``skills_dirs`` take no context: they only declare
    static directories, which do not depend on the run.
    """

    name: str
    api_version: int

    def tool_specs(self, ctx: PluginContext) -> list[ToolSpec]: ...

    def harness_dirs(self) -> list[Path]: ...

    def skills_dirs(self) -> list[Path]: ...


def _plugin_name(plugin: Any) -> str:
    name = getattr(plugin, "name", None)
    return name if isinstance(name, str) and name else "?"


@lru_cache(maxsize=1)
def discover_plugins() -> tuple[Plugin, ...]:
    """Every installed plugin that speaks this API version.

    Sorted by entry point name so a name collision resolves the same way on
    every machine instead of following ``entry_points()``'s return order.
    Cached: discovery is process-wide state, and tests call
    ``discover_plugins.cache_clear()``.
    """
    found: list[Plugin] = []
    for ep in sorted(entry_points(group=ENTRY_POINT_GROUP),
                     key=lambda ep: ep.name):
        try:
            plugin = ep.load()()
        except Exception as exc:  # a bad plugin must not break the runtime
            logger.warning("plugin.load.failed name=%s error=%s", ep.name, exc)
            continue
        version = getattr(plugin, "api_version", None)
        if version != PLUGIN_API_VERSION:
            logger.warning("plugin.api_mismatch name=%s expected=%s got=%s",
                           ep.name, PLUGIN_API_VERSION, version)
            continue
        found.append(plugin)
    return tuple(found)


def _spec_problem(spec: Any) -> str | None:
    """Why ``spec`` cannot be registered, or ``None`` when it can."""
    name = getattr(spec, "name", None)
    if not isinstance(name, str) or not name:
        return "name must be a non-empty string"
    if not inspect.iscoroutinefunction(getattr(spec, "handler", None)):
        return "handler must be an async function"
    if not isinstance(getattr(spec, "schema", None), dict):
        return "schema must be a dict"
    return None


def _contribution(raw: Any, attr: str, plugin: Any) -> list[Any]:
    """The items a plugin returned, or ``[]`` when the shape is unusable.

    A bare ``str`` / ``bytes`` / ``Path`` is rejected explicitly rather than
    iterated: a string would be walked character by character, and
    ``Path("/")`` is a directory, so a plugin that forgot the list would
    silently add the filesystem root to the search path.
    """
    if raw is None:
        return []
    if isinstance(raw, (str, bytes, Path)):
        logger.warning("plugin.%s.not_a_list name=%s got=%s",
                       attr, _plugin_name(plugin), type(raw).__name__)
        return []
    try:
        return list(raw)
    except Exception as exc:
        logger.warning("plugin.%s.unusable name=%s error=%s",
                       attr, _plugin_name(plugin), exc)
        return []


def plugin_tool_specs(plugins: Sequence[Plugin],
                      ctx: PluginContext) -> list[ToolSpec]:
    """Tool specs contributed by ``plugins``, validated one by one.

    A plugin whose ``tool_specs`` raises loses only its own contribution; a
    single malformed spec is dropped without taking the rest of the plugin
    (or the registry) with it.
    """
    specs: list[ToolSpec] = []
    for plugin in plugins:
        try:
            contributed = plugin.tool_specs(ctx)
        except Exception as exc:
            logger.warning("plugin.tool_specs.failed name=%s error=%s",
                           _plugin_name(plugin), exc)
            continue
        for spec in _contribution(contributed, "tool_specs", plugin):
            try:
                problem = _spec_problem(spec)
            except Exception as exc:  # a property that raises is a bad spec
                problem = f"unreadable spec: {exc}"
            if problem is not None:
                logger.warning(
                    "plugin.tool_spec.invalid plugin=%s name=%s error=%s",
                    _plugin_name(plugin), getattr(spec, "name", "?"), problem)
                continue
            specs.append(spec)
    return specs


def collect_plugin_dirs(plugins: Sequence[Plugin], attr: str) -> tuple[str, ...]:
    """Directories one plugin attribute declares, isolated per plugin.

    ``attr`` is ``"harness_dirs"`` or ``"skills_dirs"``.  A plugin that raises
    or names a directory that does not exist is skipped with a warning, so one
    bad plugin cannot hide the others' assets.  Shared by
    :func:`resolve_runtime_config` and the ``extra_dirs=None`` branch of the
    harness / skills loaders, so "auto-discover" and "frozen by the
    composition root" go through the same failure handling.
    """
    dirs: list[str] = []
    for plugin in plugins:
        try:
            raw = getattr(plugin, attr)()
        except Exception as exc:
            logger.warning("plugin.%s.failed name=%s error=%s",
                           attr, _plugin_name(plugin), exc)
            continue
        for item in _contribution(raw, attr, plugin):
            try:
                path = Path(item).expanduser()
                if not path.is_dir():
                    logger.warning("plugin.%s.missing name=%s path=%s",
                                   attr, _plugin_name(plugin), path)
                    continue
            except Exception as exc:  # a path-like that cannot be built
                logger.warning("plugin.%s.invalid name=%s item=%r error=%s",
                               attr, _plugin_name(plugin), item, exc)
                continue
            dirs.append(str(path))
    return tuple(dirs)


def resolve_runtime_config(*, plugins: Sequence[Plugin] | None = None,
                           ) -> RuntimeConfig:
    """``RuntimeConfig.from_env()`` plus the discovered plugins' directories.

    The one composition-root entry point: tools discover plugins on their own,
    so a caller that only forwarded ``RuntimeConfig.from_env()`` would silently
    drop plugin harnesses and skills.
    """
    plugins = discover_plugins() if plugins is None else plugins
    return replace(
        RuntimeConfig.from_env(),
        harness_dirs=collect_plugin_dirs(plugins, "harness_dirs"),
        skills_dirs=collect_plugin_dirs(plugins, "skills_dirs"),
    )


__all__ = [
    "ENTRY_POINT_GROUP", "PLUGIN_API_VERSION", "Plugin", "PluginContext",
    "collect_plugin_dirs", "discover_plugins", "plugin_tool_specs",
    "resolve_runtime_config",
]
