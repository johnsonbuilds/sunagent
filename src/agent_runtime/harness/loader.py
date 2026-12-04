"""Load and validate harness manifests.

The loader owns manifest parsing, validation, and resolution.  It has no
dependency on the CLI or on lineage/evaluation, so importing it never pulls the
research tooling into a runtime process.
"""

from __future__ import annotations

import logging
from collections.abc import Mapping, Sequence
from functools import lru_cache
from pathlib import Path
from typing import Any

import yaml

from .schema import (
    BACKOFF_POLICIES,
    BUILTIN_HARNESS,
    BudgetReminder,
    CONTEXT_BUDGET_UNITS,
    CONTEXT_STRATEGIES,
    ControlGenome,
    ContextGenome,
    DEFAULT_CONTEXT_BUDGET,
    DEFAULT_HARNESS_ID,
    DEFAULT_HEAD_CHARS,
    DEFAULT_KEEP_RECENT_ROUNDS,
    DEFAULT_MAX_OBSERVATION_CHARS,
    DEFAULT_SPILL_PREVIEW_CHARS,
    DEFAULT_SUMMARY_MAX_TOKENS,
    DEFAULT_SUMMARY_REASONING_EFFORT,
    DEFAULT_SUMMARY_TAIL_ROUNDS,
    DEFAULT_WINDOW_ROUNDS,
    HarnessError,
    HarnessSpec,
    ITERATION_LIMIT_NOTICE,
    LLM_RETRY_CATEGORIES,
    LLMRetryPolicy,
    PromptGenome,
    RecoveryGenome,
    SUMMARY_REASONING_EFFORTS,
    TOOL_ERROR_STRATEGIES,
    ToolGenome,
    VerificationGenome,
)


# The manifests live beside the package source, not inside it, so they are also
# looked up relative to the repository root: the package can run from a
# directory other than the project root.  A wheel ships them inside the
# package instead (see ``builtin_harnesses_dir``).
REPO_HARNESSES_DIR = Path(__file__).resolve().parents[3] / "harnesses"

logger = logging.getLogger(__name__)


def _packaged_harnesses_dir() -> Path | None:
    """The manifests shipped inside the installed package, if any."""
    try:
        from importlib.resources import files

        root = Path(str(files("agent_runtime") / "harnesses"))
    except (ImportError, ModuleNotFoundError, TypeError, ValueError):
        return None
    return root if root.is_dir() else None


def builtin_harnesses_dir() -> Path:
    """The manifests that ship with the runtime.

    A wheel carries them inside the package; a source checkout keeps them at
    the repository root, where they are meant to be edited and compared.
    """
    packaged = _packaged_harnesses_dir()
    return packaged if packaged is not None else REPO_HARNESSES_DIR


def _positive_int(value: Any, label: str, default: int) -> int:
    if value is None:
        return default
    if not isinstance(value, int) or isinstance(value, bool) or value < 1:
        raise HarnessError(f"{label} must be an integer >= 1")
    return value


@lru_cache(maxsize=1)
def default_harness() -> HarnessSpec:
    """The default harness: ``harnesses/general-v1.yaml``.

    Falls back to the built-in neutral genome (baseline-v0) when the manifest is
    unavailable, e.g. a wheel install without the repo.  Plugin directories are
    deliberately not searched: the default is a runtime concept, and this is
    cached process-wide.
    """
    try:
        return load_named_harness(DEFAULT_HARNESS_ID, extra_dirs=())
    except HarnessError:
        return BUILTIN_HARNESS


def _check_keys(section: Mapping[str, Any], allowed: set[str], where: str) -> None:
    unknown = set(section) - allowed
    if unknown:
        raise HarnessError(f"unknown {where} keys: {sorted(unknown)}")


def _optional_text(data: Mapping[str, Any], key: str, where: str) -> str | None:
    value = data.get(key)
    if value is not None and (not isinstance(value, str) or not value.strip()):
        raise HarnessError(f"{where}.{key} must be non-empty text or null")
    return value


def _summary_reasoning_effort(section: Mapping[str, Any]) -> str | None:
    """Parse ``context.summary_reasoning_effort`` as a normalized token.

    The value is passed verbatim to the provider as ``reasoning_effort``;
    validating the documented union keeps a typo from turning every compaction
    into a failed summarizer call.  An absent key keeps the genome default
    (thinking off); an explicit ``null`` omits the parameter for thinking-only
    endpoints.
    """
    if "summary_reasoning_effort" not in section:
        return DEFAULT_SUMMARY_REASONING_EFFORT
    value = _optional_text(section, "summary_reasoning_effort", "context")
    if value is None:
        return None
    normalized = value.strip().lower()
    if normalized not in SUMMARY_REASONING_EFFORTS:
        raise HarnessError(
            f"context.summary_reasoning_effort must be one of "
            f"{list(SUMMARY_REASONING_EFFORTS)} or null, got {value!r}")
    return normalized


def _required_text(section: Mapping[str, Any], key: str, where: str,
                   default: Any = None) -> Any:
    value = section.get(key, default)
    if not isinstance(value, str) or not value.strip():
        raise HarnessError(f"{where}.{key} must be non-empty text")
    return value


def _name_list(section: Mapping[str, Any], key: str, where: str) -> tuple[str, ...]:
    value = section.get(key, [])
    if not isinstance(value, list):
        raise HarnessError(f"{where}.{key} must be a list")
    for item in value:
        if not isinstance(item, str) or not item.strip():
            raise HarnessError(f"{where}.{key} entries must be non-empty text")
    return tuple(value)


def _prompt_genome(data: Mapping[str, Any]) -> PromptGenome:
    section = data.get("prompt") or {}
    if not isinstance(section, Mapping):
        raise HarnessError("prompt must be a mapping")
    _check_keys(section, {"system", "iteration_limit_notice"}, "prompt")
    system = section.get("system", "")
    if not isinstance(system, str):
        raise HarnessError("prompt.system must be text")
    return PromptGenome(
        system=system,
        iteration_limit_notice=_required_text(
            section, "iteration_limit_notice", "prompt", ITERATION_LIMIT_NOTICE),
    )


def _tools_genome(data: Mapping[str, Any]) -> ToolGenome:
    section = data.get("tools") or {}
    if not isinstance(section, Mapping):
        raise HarnessError("tools must be a mapping")
    _check_keys(section, {"enabled"}, "tools")
    return ToolGenome(enabled=_name_list(section, "enabled", "tools"))


def _control_genome(data: Mapping[str, Any]) -> ControlGenome:
    section = data.get("control") or {}
    if not isinstance(section, Mapping):
        raise HarnessError("control must be a mapping")
    _check_keys(section, {"max_iterations", "max_observation_chars",
                          "spill_preview_chars", "budget_reminder"},
                "control")
    value = section.get("max_iterations", 10)
    if not isinstance(value, int) or isinstance(value, bool) or value < 1:
        raise HarnessError("control.max_iterations must be an integer >= 1")
    return ControlGenome(
        max_iterations=value,
        max_observation_chars=_positive_int(
            section.get("max_observation_chars"), "control.max_observation_chars",
            DEFAULT_MAX_OBSERVATION_CHARS),
        spill_preview_chars=_positive_int(
            section.get("spill_preview_chars"), "control.spill_preview_chars",
            DEFAULT_SPILL_PREVIEW_CHARS),
        budget_reminder=_budget_reminder(section.get("budget_reminder")))


def _budget_reminder(value: Any) -> BudgetReminder:
    if value is None:
        return BudgetReminder()
    if not isinstance(value, Mapping):
        raise HarnessError("control.budget_reminder must be a mapping")
    _check_keys(value, {"enabled", "at_fractions"}, "control.budget_reminder")
    enabled = value.get("enabled", False)
    if not isinstance(enabled, bool):
        raise HarnessError("control.budget_reminder.enabled must be a boolean")
    raw = value.get("at_fractions", (0.6, 0.85))
    if not isinstance(raw, (list, tuple)) or not raw:
        raise HarnessError("control.budget_reminder.at_fractions must be a non-empty list")
    fractions: list[float] = []
    for item in raw:
        if not isinstance(item, (int, float)) or isinstance(item, bool) \
                or not 0 < item < 1:
            raise HarnessError(
                "control.budget_reminder.at_fractions entries must be in (0, 1)")
        fractions.append(float(item))
    return BudgetReminder(enabled=enabled, at_fractions=tuple(sorted(fractions)))


def _deprecated_context_budget(section: Mapping[str, Any]) -> int | None:
    """The retired ``context_budget`` gene: accepted, warned about, overrides."""
    raw = section.get("context_budget")
    if raw is None:
        return None
    budget = _positive_int(raw, "context.context_budget", DEFAULT_CONTEXT_BUDGET)
    logger.warning(
        "context.context_budget is deprecated; declare context_window in "
        "model.json (%d still overrides the derived budget)", budget)
    return budget


def _retired_user_preserve_budget(section: Mapping[str, Any]) -> None:
    """The retired ``user_preserve_budget`` gene: accepted, validated, ignored.

    Shipped manifests still carry it, so dropping it from the key whitelist
    would fail them at load.  Validate exactly as before so a malformed value
    still fails loudly instead of silently passing.
    """
    raw = section.get("user_preserve_budget")
    if raw is None:
        return
    _positive_int(raw, "context.user_preserve_budget", 1)
    logger.warning(
        "context.user_preserve_budget is retired and ignored: user messages "
        "are no longer kept verbatim beside the summary")


def _context_genome(data: Mapping[str, Any]) -> ContextGenome:
    # ``memory`` is the legacy gene name: old manifests still carry it, new ones
    # use ``context``.  Both present is ambiguous -> reject.
    if "context" in data and "memory" in data:
        if data.get("context") is not None and data.get("memory") is not None:
            raise HarnessError("use 'context', not both 'context' and legacy 'memory'")
    section = data.get("context")
    if section is None:
        section = data.get("memory") or {}
    if not isinstance(section, Mapping):
        raise HarnessError("context must be a mapping")
    _check_keys(section, {"strategy", "budget_unit", "head_chars",
                          "context_budget", "window_rounds",
                          "keep_recent_rounds", "summary_tail_rounds",
                          "user_preserve_budget", "summary_max_tokens",
                          "summary_reasoning_effort",
                          "retrieval_exempt_tools"},
                "context")
    _retired_user_preserve_budget(section)
    strategy = _required_text(section, "strategy", "context", "full_history")
    if strategy not in CONTEXT_STRATEGIES:
        raise HarnessError(
            f"context.strategy must be one of {list(CONTEXT_STRATEGIES)}, "
            f"got {strategy!r}")
    budget_unit = section.get("budget_unit") or "chars"
    if budget_unit not in CONTEXT_BUDGET_UNITS:
        raise HarnessError(
            f"context.budget_unit must be one of "
            f"{list(CONTEXT_BUDGET_UNITS)}, got {budget_unit!r}")
    return ContextGenome(
        strategy=strategy,
        budget_unit=budget_unit,
        head_chars=_positive_int(section.get("head_chars"),
                                 "context.head_chars", DEFAULT_HEAD_CHARS),
        context_budget=_deprecated_context_budget(section),
        window_rounds=_positive_int(section.get("window_rounds"),
                                    "context.window_rounds",
                                    DEFAULT_WINDOW_ROUNDS),
        keep_recent_rounds=_positive_int(section.get("keep_recent_rounds"),
                                         "context.keep_recent_rounds",
                                         DEFAULT_KEEP_RECENT_ROUNDS),
        summary_tail_rounds=_positive_int(section.get("summary_tail_rounds"),
                                          "context.summary_tail_rounds",
                                          DEFAULT_SUMMARY_TAIL_ROUNDS),
        summary_max_tokens=_positive_int(
            section.get("summary_max_tokens"),
            "context.summary_max_tokens", DEFAULT_SUMMARY_MAX_TOKENS),
        summary_reasoning_effort=_summary_reasoning_effort(section),
        retrieval_exempt_tools=_name_list(
            section, "retrieval_exempt_tools", "context"))


def _memory_genome(data: Mapping[str, Any]) -> ContextGenome:
    """Legacy alias: old code path, now loads via :func:`_context_genome`."""
    return _context_genome(data)


def _recovery_genome(data: Mapping[str, Any]) -> RecoveryGenome:
    section = data.get("recovery") or {}
    if not isinstance(section, Mapping):
        raise HarnessError("recovery must be a mapping")
    _check_keys(section, {"tool_error", "tool_error_max_retries",
                          "llm_errors"}, "recovery")
    tool_error = _required_text(section, "tool_error", "recovery",
                                "feed_error_and_continue")
    if tool_error not in TOOL_ERROR_STRATEGIES:
        raise HarnessError(
            f"recovery.tool_error must be one of "
            f"{sorted(TOOL_ERROR_STRATEGIES)}, got {tool_error!r}")
    max_consecutive = section.get("tool_error_max_retries", 0)
    if (not isinstance(max_consecutive, int) or isinstance(max_consecutive, bool)
            or max_consecutive < 0):
        raise HarnessError(
            "recovery.tool_error_max_retries must be an integer >= 0")
    llm_section = section.get("llm_errors") or {}
    if not isinstance(llm_section, Mapping):
        raise HarnessError("recovery.llm_errors must be a mapping")
    _check_keys(llm_section, set(LLM_RETRY_CATEGORIES), "recovery.llm_errors")
    llm_errors: dict[str, LLMRetryPolicy] = {}
    for category in LLM_RETRY_CATEGORIES:
        entry = llm_section.get(category) or {}
        if not isinstance(entry, Mapping):
            raise HarnessError(
                f"recovery.llm_errors.{category} must be a mapping")
        _check_keys(entry, {"max_retries", "backoff", "base_delay"},
                    f"recovery.llm_errors.{category}")
        max_retries = entry.get("max_retries", 0)
        if (not isinstance(max_retries, int) or isinstance(max_retries, bool)
                or max_retries < 0):
            raise HarnessError(
                f"recovery.llm_errors.{category}.max_retries must be an "
                f"integer >= 0")
        backoff = entry.get("backoff", "exponential")
        if backoff not in BACKOFF_POLICIES:
            raise HarnessError(
                f"recovery.llm_errors.{category}.backoff must be one of "
                f"{sorted(BACKOFF_POLICIES)}, got {backoff!r}")
        base_delay = entry.get("base_delay", 0.5)
        if (not isinstance(base_delay, (int, float))
                or isinstance(base_delay, bool) or base_delay < 0):
            raise HarnessError(
                f"recovery.llm_errors.{category}.base_delay must be a "
                f"non-negative number")
        llm_errors[category] = LLMRetryPolicy(max_retries=max_retries,
                                              backoff=backoff,
                                              base_delay=float(base_delay))
    return RecoveryGenome(tool_error=tool_error,
                            tool_error_max_retries=max_consecutive,
                            llm_errors=llm_errors)


def _verification_genome(data: Mapping[str, Any]) -> VerificationGenome:
    section = data.get("verification") or {}
    if not isinstance(section, Mapping):
        raise HarnessError("verification must be a mapping")
    _check_keys(section, {"enabled"}, "verification")
    enabled = section.get("enabled", False)
    if not isinstance(enabled, bool):
        raise HarnessError("verification.enabled must be a boolean")
    return VerificationGenome(enabled=enabled)


def from_dict(data: Mapping[str, Any]) -> HarnessSpec:
    """Validate manifest data and build a harness spec."""
    if not isinstance(data, Mapping):
        raise HarnessError("harness manifest must be a mapping")
    # "source" and "genes_hash" are outputs of to_dict(); accepted so a spec can
    # round-trip, but ignored and recomputed here.
    _check_keys(data, {"id", "parent", "mutation", "reason",
                       "prompt", "tools",
                       "control", "context", "memory", "recovery",
                       "verification", "skills", "source", "genes_hash"},
                "manifest")
    harness_id = data.get("id", "baseline-v0")
    if not isinstance(harness_id, str) or not harness_id.strip():
        raise HarnessError("manifest.id must be non-empty text")
    return HarnessSpec(
        id=harness_id,
        parent=_optional_text(data, "parent", "manifest"),
        mutation=_optional_text(data, "mutation", "manifest"),
        reason=_optional_text(data, "reason", "manifest"),
        prompt=_prompt_genome(data),
        tools=_tools_genome(data),
        control=_control_genome(data),
        context=_context_genome(data),
        recovery=_recovery_genome(data),
        verification=_verification_genome(data),
        skills=_name_list(data, "skills", "manifest"),
    )


def load_harness(path: str | Path) -> HarnessSpec:
    """Load and validate a harness manifest from a YAML file."""
    manifest_path = Path(path)
    if not manifest_path.is_file():
        raise HarnessError(f"harness manifest not found: {manifest_path}")
    try:
        data = yaml.safe_load(manifest_path.read_text(encoding="utf-8"))
    except yaml.YAMLError as exc:
        raise HarnessError(f"invalid harness YAML in {manifest_path}: {exc}") from exc
    spec = from_dict(data or {})
    object.__setattr__(spec, "source", str(manifest_path))
    return spec


def _extra_harness_dirs(extra_dirs: Sequence[str | Path] | None) -> list[Path]:
    """Plugin-contributed harness directories.

    ``None`` means "ask the installed plugins"; ``()`` means "none" (test
    isolation, or a composition root that already froze the answer).
    """
    if extra_dirs is None:
        from agent_runtime.plugins import collect_plugin_dirs, discover_plugins

        extra_dirs = collect_plugin_dirs(discover_plugins(), "harness_dirs")
    return [Path(item).expanduser() for item in extra_dirs]


def _harness_dirs(extra_dirs: Sequence[str | Path] | None) -> list[Path]:
    """Every directory a harness lookup scans, in precedence order.

    Local first, then plugin directories, then the built-in manifests, so a
    local file always overrides a plugin's and a plugin's overrides the
    runtime's own.  ``harnesses_dir()`` is deliberately not reused here: it
    falls back to the built-in directory, which would put the built-ins ahead
    of the plugins whenever there is no local ``harnesses/``.

    Deduplicated on the resolved path: in a source checkout the local
    ``harnesses/`` *is* the built-in directory, and scanning it twice would
    parse every manifest twice and print the same path twice in an error.
    """
    candidates = [harnesses_dir(), *_extra_harness_dirs(extra_dirs),
                  builtin_harnesses_dir()]
    dirs: list[Path] = []
    seen: set[Path] = set()
    for candidate in candidates:
        resolved = candidate.resolve()
        if resolved in seen:
            continue
        seen.add(resolved)
        dirs.append(candidate)
    return dirs


def manifest_candidates(harness_id: str, *,
                        extra_dirs: Sequence[str | Path] | None = None,
                        ) -> list[Path]:
    """Where a harness id may live, in precedence order."""
    return [directory / f"{harness_id}.yaml"
            for directory in _harness_dirs(extra_dirs)]


def harnesses_dir() -> Path:
    """The local ``harnesses/`` directory, whether or not it exists.

    It is the first directory a lookup scans; the built-in manifests are
    appended by :func:`_harness_dirs`, never substituted for it.
    """
    return Path("harnesses")


def list_harnesses(*, extra_dirs: Sequence[str | Path] | None = None,
                   ) -> list[HarnessSpec]:
    """Every selectable harness, sorted by id.

    Only ``harnesses/*.yaml`` is scanned — never subdirectories — so the archived
    manifests under ``harnesses/archived/`` stay out of the picker.  A manifest
    that fails to load is logged and skipped instead of hiding the rest.

    Directories are scanned in precedence order and deduplicated by ``spec.id``
    (first one wins), so a local override of a plugin harness does not show up
    twice in the picker.
    """
    specs: list[HarnessSpec] = []
    seen: set[str] = set()
    for directory in _harness_dirs(extra_dirs):
        if not directory.is_dir():
            continue
        for path in sorted(directory.glob("*.yaml")):
            try:
                spec = load_harness(path)
            except HarnessError as exc:
                logger.warning("harness.list.skipped path=%s error=%s", path, exc)
                continue
            if spec.id in seen:
                continue
            seen.add(spec.id)
            specs.append(spec)
    return sorted(specs, key=lambda spec: spec.id)


def load_named_harness(harness_id: str, *,
                       extra_dirs: Sequence[str | Path] | None = None,
                       ) -> HarnessSpec:
    """Load a harness by id from the ``harnesses/`` directories."""
    candidates = manifest_candidates(harness_id, extra_dirs=extra_dirs)
    for path in candidates:
        if path.is_file():
            return load_harness(path)
    raise HarnessError(
        f"harness {harness_id!r} not found in "
        + " or ".join(str(path) for path in candidates))


def resolve_harness(value: str | None, *,
                    extra_dirs: Sequence[str | Path] | None = None,
                    ) -> HarnessSpec:
    """Resolve a CLI/env harness reference to a spec.

    Accepts a file path or a bare id resolved against the ``harnesses/``
    directories; falls back to the default harness when nothing is given.
    """
    if not value:
        return default_harness()
    direct = Path(value)
    if direct.is_file():
        return load_harness(direct)
    # Search the same places as load_named_harness, but let a manifest that
    # exists yet fails validation report its own error: wrapping every
    # HarnessError as "not found" sends people looking for a missing file when
    # the real problem is the contents.
    candidates = manifest_candidates(value, extra_dirs=extra_dirs)
    for path in candidates:
        if path.is_file():
            return load_harness(path)
    raise HarnessError(
        f"harness {value!r} not found as a file or as "
        + " or as ".join(str(path) for path in candidates))

