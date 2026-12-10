"""Defaults shared by every turn of a host process.

``AgentRunner`` resolves the model catalog, the default harness and the
plugin set once; the HTTP layer and every turn read the same objects, so a
harness offered by the picker is exactly one a turn can run.

The board, the executor and any other domain workflow live outside this
module: they use :class:`sunagent_host.turns.TurnService`, never the runner's
internals.
"""

from __future__ import annotations

import logging
from typing import Any

from agent_runtime.harness import (
    HarnessError,
    HarnessSpec,
    list_harnesses,
    resolve_harness,
)
from agent_runtime.model_catalog import ModelCatalog, load_model_catalog
from agent_runtime.plugins import Plugin, resolve_runtime_config
from agent_runtime.runtime_config import RuntimeConfig


logger = logging.getLogger(__name__)


class OrchestrationError(Exception):
    """A turn could not be started; ``status`` is the intended HTTP code."""

    def __init__(self, message: str, *, status: int = 400) -> None:
        super().__init__(message)
        self.message = message
        self.status = status


class AgentRunner:
    """Defaults shared by every session of one host process."""

    def __init__(self, runtime: RuntimeConfig | None = None, *,
                 plugins: "tuple[Plugin, ...] | None" = None) -> None:
        # Discovered once: the picker, the harness resolver and every turn's
        # tool registry must agree on the same plugin set.  ``plugins`` lets a
        # caller (a test, or a launcher that already discovered them) inject
        # the set instead of scanning the environment again.
        if plugins is None:
            from agent_runtime.plugins import discover_plugins

            plugins = discover_plugins()
        self.plugins = tuple(plugins)
        self.runtime = (runtime if runtime is not None
                        else resolve_runtime_config(plugins=self.plugins))
        self.catalog: ModelCatalog = load_model_catalog()
        self.harness: HarnessSpec = self._resolve_harness()
        listed = list_harnesses(extra_dirs=self.runtime.harness_dirs)
        if not any(spec.id == self.harness.id for spec in listed):
            listed = [self.harness, *listed]
        self.harnesses: list[HarnessSpec] = listed
        self.stream = self.runtime.streaming

    def _resolve_harness(self) -> HarnessSpec:
        try:
            return resolve_harness(self.runtime.harness,
                                   extra_dirs=self.runtime.harness_dirs)
        except HarnessError as exc:
            logger.warning("host.harness.invalid error=%s", exc)
            return resolve_harness(None, extra_dirs=self.runtime.harness_dirs)

    def require_harness(self, harness_id: str) -> HarnessSpec:
        """Resolve a harness id the picker offered, or fail with 400."""
        try:
            return resolve_harness(harness_id,
                                   extra_dirs=self.runtime.harness_dirs)
        except HarnessError as exc:
            raise OrchestrationError(str(exc), status=400) from exc

    def status(self) -> dict[str, Any]:
        """Browser-safe startup view: ids and labels, never secrets."""
        default_entry = self.catalog.default_entry
        return {
            "model": default_entry.model_id,
            "harness": self.harness.id,
            "models": self.catalog.public(),
            "default_model": self.catalog.default,
            # ``mutation`` is what the picker's info icon shows: the one
            # gene change that produced this harness from its parent.
            "harnesses": [{"id": spec.id, "mutation": spec.mutation,
                           "reason": spec.reason}
                          for spec in self.harnesses],
            "default_harness": self.harness.id,
            "stream": self.stream,
            "tools": list(self.harness.tools.enabled),
            "error": None,
        }


__all__ = ["AgentRunner", "OrchestrationError"]
