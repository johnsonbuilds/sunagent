"""Unified runtime configuration: one env parse, explicit injection.

Boundary contract:
- ``HarnessSpec`` = agent policy (prompt/tools/control/context/recovery/
  skills). It enters ``genes_hash`` and is the only lineage/A-B axis.
- ``RuntimeConfig`` = run conditions (model, endpoint, transport, paths,
  resource limits, safety brakes). It is recorded in ``run.config`` and
  must never enter ``genes_hash``.
Each knob has exactly one home; env must never silently override a harness
gene.

All ``os.getenv`` reads for endpoint/transport knobs converge here.  The
composition root (``turn_factory`` / ``run_agent`` / web UI / Harbor) calls
:meth:`RuntimeConfig.from_env` once; deep layers (``TurnHistory``,
``context``, ``llm_request``) receive the resolved value instead of reading
the environment themselves.
"""

from __future__ import annotations

import logging
import os
from dataclasses import dataclass
from typing import Any

from agent_runtime import storage

logger = logging.getLogger(__name__)

#: Guard policies accepted by :class:`execution.guard.CommandGuard`.
GUARD_MODES = ("off", "blocklist", "allowlist")

#: Default model when neither env nor the caller supplies one.
DEFAULT_MODEL = "glm-5.3"

#: Endpoint facts assumed when the model catalog declares no window:
#: optimistic 1M / 128k.  A real 128k endpoint hits a 400 first and the
#: ``shrink_view`` hard gate recovers from it.
DEFAULT_CONTEXT_WINDOW = 1_000_000
DEFAULT_MAX_OUTPUT = 128_000

#: Where ``skills/<name>/SKILL.md`` bundles are read from.
ENV_SKILLS_DIR = "AGENT_RUNTIME_SKILLS_DIR"
#: Default skills directory, relative to the process working directory.
DEFAULT_SKILLS_DIR = "skills"


def _env_str(name: str, default: str) -> str:
    return os.getenv(name, default)


def _env_optional_str(name: str) -> str | None:
    value = os.getenv(name)
    if value is None:
        return None
    value = value.strip()
    return value or None


def _env_flag(name: str, default: bool) -> bool:
    """``1``-by-default flags; ``0/false/no/off`` disables."""
    raw = os.getenv(name)
    if raw is None:
        return default
    return raw.strip().lower() not in {"0", "false", "no", "off"}


def _env_truthy(name: str, default: bool = False) -> bool:
    """``off``-by-default flags: only ``1/true/on`` enable."""
    raw = os.getenv(name)
    if raw is None:
        return default
    return raw.strip().lower() in {"1", "true", "on"}


@dataclass(frozen=True)
class RuntimeConfig:
    """Run conditions, resolved once at the composition root.

    See the module docstring for the ``RuntimeConfig`` vs ``HarnessSpec``
    contract: behavior genes stay in ``HarnessSpec`` / ``genes_hash``; this
    object only carries the machine/endpoint/deployment facts needed to
    execute them.
    """

    model: str
    base_url: str | None
    api_key: str | None = None
    temperature: float = 0.0
    reasoning_effort: str | None = None
    stream_usage: bool = True
    streaming: bool = True
    stream_idle_timeout: float | None = 120.0
    max_reasoning_chars: int | None = 50_000
    retry_4xx: bool = False
    summary_model: str | None = None
    # Run wiring that used to be read deep inside the execution/memory
    # layers: resolved here, passed down explicitly.  The three paths are
    # derived from ``SUNAGENT_ROOT`` (never read from a variable of their
    # own) so ``run.config`` still records the actual paths a run used.
    sunagent_root: str = ""
    workspace_root: str | None = None
    command_guard_mode: str = "blocklist"
    memory_enabled: bool = False
    memory_dir: str | None = None
    skills_dir: str = DEFAULT_SKILLS_DIR
    harness: str | None = None
    # Extra harness / skills directories contributed by plugins.  ``None``
    # means "discover them from the installed plugins"; ``()`` means "scan only
    # the local and built-in directories" (test isolation, or a composition
    # root that already froze the answer).  The default must stay ``None``:
    # ``()`` would silently drop plugin assets on every path that forwards the
    # config unchanged.
    harness_dirs: tuple[str, ...] | None = None
    skills_dirs: tuple[str, ...] | None = None
    # Read outside ``workspace_root``.  Plugin assets (skills, references)
    # live in ``site-packages``, so a strict root would make them unreadable;
    # writes stay locked to the root either way.  Set
    # ``AGENT_RUNTIME_ALLOW_EXTERNAL_READS=0`` for a read-only deployment.
    allow_external_reads: bool = True

    @classmethod
    def from_env(cls, **overrides: Any) -> RuntimeConfig:
        """Read the environment once; non-``None`` overrides win.

        Accepts every field name so call sites can forward explicit
        constructor args without re-reading ``os.environ``.
        """

        def pick(name: str, env_value: Any) -> Any:
            value = overrides.get(name, None)
            return env_value if value is None else value

        raw_timeout = overrides.get("stream_idle_timeout", None)
        if raw_timeout is None:
            raw = os.getenv("AGENT_RUNTIME_STREAM_IDLE_TIMEOUT", "120")
            try:
                timeout: float | None = float(raw)
            except ValueError:
                timeout = 120.0
            timeout = timeout if timeout > 0 else None
        else:
            timeout = raw_timeout
            if isinstance(timeout, (int, float)) and timeout <= 0:
                timeout = None

        raw_budget = overrides.get("max_reasoning_chars", None)
        if raw_budget is None:
            raw = os.getenv("AGENT_RUNTIME_MAX_REASONING_CHARS", "50000")
            try:
                budget: int | None = int(raw)
            except ValueError:
                budget = 50_000
            budget = budget if budget > 0 else None
        else:
            budget = raw_budget
            if isinstance(budget, int) and budget <= 0:
                budget = None

        temperature_override = overrides.get("temperature", None)
        if temperature_override is None:
            try:
                temperature = float(os.getenv("LLM_TEMPERATURE", "0.0"))
            except ValueError:
                temperature = 0.0
        else:
            temperature = float(temperature_override)

        effort_override = overrides.get("reasoning_effort", None)
        if effort_override is None:
            effort_raw = os.getenv("AGENT_RUNTIME_REASONING_EFFORT", "").strip()
            effort = effort_raw or None
        else:
            effort = (effort_override.strip() or None
                      if isinstance(effort_override, str) else effort_override)

        stream_usage_override = overrides.get("stream_usage", None)
        stream_usage = (_env_flag("AGENT_RUNTIME_STREAM_USAGE", True)
                        if stream_usage_override is None
                        else bool(stream_usage_override))

        streaming_override = overrides.get("streaming", None)
        streaming = (_env_flag("AGENT_RUNTIME_STREAM", True)
                     if streaming_override is None
                     else bool(streaming_override))

        # Escape hatch: a few gateways report transient failures as 400.
        # Off by default so a rejected request fails on the first attempt.
        retry_4xx_override = overrides.get("retry_4xx", None)
        retry_4xx = (_env_flag("AGENT_RUNTIME_RETRY_4XX", False)
                     if retry_4xx_override is None
                     else bool(retry_4xx_override))

        guard_override = overrides.get("command_guard_mode", None)
        guard_mode = (_env_str("AGENT_RUNTIME_COMMAND_GUARD", "blocklist").strip().lower()
                      if guard_override is None
                      else str(guard_override).strip().lower())
        if guard_mode not in GUARD_MODES:
            # An unparseable policy must not make every executor construction
            # raise; fall back to the safe default once.
            logger.warning("runtime_config.invalid_command_guard_mode value=%r",
                           guard_mode)
            guard_mode = "blocklist"

        memory_override = overrides.get("memory_enabled", None)
        memory_enabled = (_env_truthy("AGENT_RUNTIME_MEMORY", False)
                          if memory_override is None
                          else bool(memory_override))

        external_reads_override = overrides.get("allow_external_reads", None)
        allow_external_reads = (
            _env_flag("AGENT_RUNTIME_ALLOW_EXTERNAL_READS", True)
            if external_reads_override is None
            else bool(external_reads_override))

        return cls(
            model=pick("model", _env_str("MODEL_ID", DEFAULT_MODEL)),
            base_url=pick("base_url", _env_optional_str("LLM_BASE_URL")),
            api_key=pick("api_key", _env_optional_str("LLM_API_KEY")),
            temperature=temperature,
            reasoning_effort=effort,
            stream_usage=stream_usage,
            streaming=streaming,
            stream_idle_timeout=timeout,
            max_reasoning_chars=budget,
            retry_4xx=retry_4xx,
            summary_model=pick("summary_model",
                               _env_optional_str("AGENT_RUNTIME_SUMMARY_MODEL")),
            sunagent_root=pick("sunagent_root",
                               str(storage.sunagent_root())),
            workspace_root=pick("workspace_root",
                                str(storage.workspace_dir())),
            command_guard_mode=guard_mode,
            memory_enabled=memory_enabled,
            memory_dir=pick("memory_dir",
                            str(storage.workspace_dir() / "memory")),
            skills_dir=(pick("skills_dir",
                             _env_optional_str(ENV_SKILLS_DIR))
                        or DEFAULT_SKILLS_DIR),
            harness=pick("harness", _env_optional_str("AGENT_RUNTIME_HARNESS")),
            harness_dirs=pick("harness_dirs", None),
            skills_dirs=pick("skills_dirs", None),
            allow_external_reads=allow_external_reads,
        )


def resolve_echo_reasoning(llm: Any | None) -> bool:
    """The adapter's replay decision, resolved exactly once.

    The provider owns the decision: a catalog entry may pin it
    (``ModelEntry.echo_reasoning``), otherwise the adapter falls back to the
    model-family default in :mod:`agent_runtime.reasoning_echo`.  There is no
    runtime or env-level second opinion to reconcile, so the loop and the
    trace can both read this value and stay consistent with the wire.

    Anything without the property — a test double or a script stub — counts as
    "no replay"; a caller that needs the other behavior sets it explicitly.
    """
    candidate = getattr(llm, "echo_reasoning", None)
    return candidate if isinstance(candidate, bool) else False


def _is_positive_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value > 0


@dataclass(frozen=True)
class EndpointFacts:
    """What the compaction budget needs to know about the endpoint.

    Resolved once at the composition root from the adapter, which is the only
    reader of the catalog entry: ``echo_reasoning`` decides whether reasoning
    chars are counted, the window pair derives the compaction limit, and
    ``window_declared`` says whether the catalog declared it or the optimistic
    default applied (so the trace can show it instead of hiding it).

    A value object, not the provider: the budget layer reads these four
    scalars and never calls the model, so handing it the adapter would add a
    dependency it does not use.
    """

    echo_reasoning: bool = False
    context_window: int = DEFAULT_CONTEXT_WINDOW
    max_output: int = DEFAULT_MAX_OUTPUT
    window_declared: bool = False

    @classmethod
    def resolve(cls, llm: Any | None) -> "EndpointFacts":
        """Read the adapter's endpoint facts, defaulting what it omits.

        Anything without the properties — a test double or a script stub —
        counts as undeclared and gets the optimistic 1M / 128k pair.
        """
        window = getattr(llm, "context_window", None)
        declared = _is_positive_int(window)
        if not declared:
            window = DEFAULT_CONTEXT_WINDOW
        output = getattr(llm, "max_output", None)
        if not _is_positive_int(output) or output >= window:
            # A quarter of the window keeps ``window - max_output`` positive
            # and the derived limit non-degenerate for small endpoints.
            output = min(DEFAULT_MAX_OUTPUT, window // 4)
        return cls(echo_reasoning=resolve_echo_reasoning(llm),
                   context_window=window, max_output=output,
                   window_declared=declared)


def resolve_context_window(llm: Any | None) -> tuple[int, int, bool]:
    """``(context_window, max_output, declared)`` for the compaction budget.

    Thin tuple view of :meth:`EndpointFacts.resolve`, kept for callers that
    only need the window pair.
    """
    facts = EndpointFacts.resolve(llm)
    return facts.context_window, facts.max_output, facts.window_declared


__all__ = ["RuntimeConfig", "EndpointFacts", "resolve_echo_reasoning",
           "resolve_context_window", "DEFAULT_CONTEXT_WINDOW",
           "DEFAULT_MAX_OUTPUT"]
