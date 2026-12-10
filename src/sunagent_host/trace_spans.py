"""Bounded reading of one run's trace, for the session detail view.

The session page answers two questions from the trace file: *what did the run
call and how long did it take* (the timeline) and *what did the context layer
do* (compactions and summarizer attempts).  Both are derived from the same
single pass, and the pass is deliberately narrow:

* only ``llm.end`` / ``tool.end`` / ``context.*`` / ``memory.llm_summary*``
  lines are parsed.  ``llm.start`` carries the full request ``messages``
  (97% of a trace's bytes) and ``llm.chunk`` carries per-delta text; neither
  is needed, and the event type is read from the line prefix before any
  ``json.loads`` runs, so a 300 KB request line costs one regex match.
* every span is taken from a single event: ``end = timestamp`` and
  ``start = timestamp - duration_ms``.  No start/end pairing, so a trace with
  missing or duplicated ``*.start`` events still yields a clean timeline.
* ``tool.error`` is ignored on purpose: the same failure also emits
  ``tool.end`` with ``status="error"`` (``agent/tool_runner.py:163`` and
  ``:143``), and counting both would double the failure rate.

Caps are explicit (``allowed_bytes`` / ``allowed_spans`` in :class:`ReadBudget`)
so a pathological run cannot make one page request read a gigabyte.
"""

from __future__ import annotations

import json
import math
import re
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterator, Mapping

# Parsed bytes per session detail request.  Bytes that are skipped (llm.start,
# llm.chunk) do not count: a 61 MB session still parses only ~1.3 MB.
MAX_PARSE_BYTES = 50 * 1024 * 1024
MAX_SPANS = 2000
MAX_EVENTS = 500

# The event envelope comes first in both serializations the runtime has
# written (compact ``{"run_id":"…","event_type":"llm.end"`` and spaced
# ``"event_type": "llm.end"``), so a prefix match is enough to tell whether
# the line is worth parsing.
_EVENT_TYPE = re.compile(rb'"event_type":\s*"([a-z_.]+)"')

_KEPT_TYPES = frozenset({"llm.end", "tool.end"})
_CONTEXT_PREFIXES = ("context.", "memory.llm_summary")

# How a ``context.<strategy>`` event is classified.  A bare strategy name is a
# compaction that happened; the dotted suffixes are the summarizer's own
# attempts (one billed call each, ``agent/context/summary.py:481/450/427``).
_ATTEMPT_KINDS = {
    "llm_summary.yield": "yield",
    "llm_summary.invalid": "invalid",
    "llm_summary.error": "error",
}


@dataclass(frozen=True)
class Span:
    """One timed block on a run's timeline (absolute timestamps, seconds)."""

    kind: str           # "llm" | "tool" | "summary"
    label: str
    start: float
    end: float
    status: str | None
    iteration: int

    def to_dict(self, origin: float) -> dict[str, Any]:
        """Offsets relative to ``origin`` (the run's start), in milliseconds."""
        return {
            "kind": self.kind,
            "label": self.label,
            "start_ms": round(max(0.0, (self.start - origin) * 1000.0), 3),
            "end_ms": round(max(0.0, (self.end - origin) * 1000.0), 3),
            "status": self.status,
            "iteration": self.iteration,
        }


@dataclass
class ToolRow:
    """One tool's totals over a set of runs."""

    tool: str
    calls: int = 0
    errors: int = 0
    total_ms: float = 0.0
    error_kinds: Counter[str] = field(default_factory=Counter)

    def to_dict(self) -> dict[str, Any]:
        return {
            "tool": self.tool,
            "calls": self.calls,
            "errors": self.errors,
            "error_rate": (round(self.errors / self.calls, 4)
                           if self.calls else None),
            "total_ms": round(self.total_ms, 3),
            "error_kinds": [{"kind": kind, "count": count}
                            for kind, count
                            in self.error_kinds.most_common(5)],
        }


@dataclass(frozen=True)
class SummaryEvent:
    """One compaction or summarizer attempt, as the trace recorded it."""

    run_id: str
    iteration: int
    kind: str                 # "compaction" | "yield" | "invalid" | "error"
    at: float                 # absolute timestamp
    strategy: str | None = None
    duration_ms: float | None = None
    original_chars: int | None = None
    request_chars: int | None = None
    budget: int | None = None
    reason: str | None = None
    attempt: int | None = None
    finish_reason: str | None = None
    prompt_tokens: int | None = None
    completion_tokens: int | None = None

    def to_dict(self, origin: float) -> dict[str, Any]:
        return {
            "run_id": self.run_id,
            "iteration": self.iteration,
            "kind": self.kind,
            "at_ms": round(max(0.0, (self.at - origin) * 1000.0), 3),
            "strategy": self.strategy,
            "duration_ms": self.duration_ms,
            "original_chars": self.original_chars,
            "request_chars": self.request_chars,
            "budget": self.budget,
            "reason": self.reason,
            "attempt": self.attempt,
            "finish_reason": self.finish_reason,
            "prompt_tokens": self.prompt_tokens,
            "completion_tokens": self.completion_tokens,
        }


@dataclass
class ReadBudget:
    """Shared across the runs of one session detail request."""

    allowed_bytes: int = MAX_PARSE_BYTES
    allowed_spans: int = MAX_SPANS
    parsed_bytes: int = 0
    spans: int = 0
    truncated: bool = False

    def exhausted(self) -> bool:
        return self.truncated


@dataclass
class TraceFacts:
    """What one trace file contributed."""

    run_id: str
    spans: list[Span] = field(default_factory=list)
    tools: dict[str, ToolRow] = field(default_factory=dict)
    events: list[SummaryEvent] = field(default_factory=list)
    strategies: Counter[str] = field(default_factory=Counter)
    attempts: int = 0
    invalid: int = 0
    errors: int = 0
    strategy_ms: float = 0.0
    llm_requests: int = 0
    bytes: int = 0
    truncated: bool = False

    def merge_tools(self, totals: "dict[str, ToolRow]") -> None:
        for name, row in self.tools.items():
            target = totals.get(name)
            if target is None:
                totals[name] = row
                continue
            target.calls += row.calls
            target.errors += row.errors
            target.total_ms += row.total_ms
            target.error_kinds.update(row.error_kinds)


def _number(value: Any) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _integer(value: Any) -> int | None:
    number = _number(value)
    return None if number is None else int(number)


def _text(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    text = value.strip()
    return text or None


def _iter_lines(path: Path) -> Iterator[bytes]:
    """Yield raw lines; a missing or unreadable file yields nothing."""
    try:
        with path.open("rb") as stream:
            for line in stream:
                yield line
    except OSError:
        return


def _event_type(line: bytes) -> str | None:
    """The event type from the envelope, without parsing the whole line."""
    match = _EVENT_TYPE.search(line[:200])
    return match.group(1).decode("ascii") if match else None


def _wanted(event_type: str) -> bool:
    return (event_type in _KEPT_TYPES
            or event_type.startswith(_CONTEXT_PREFIXES))


def read_trace(path: Path, *, run_id: str,
               budget: ReadBudget) -> TraceFacts:
    """Read one trace into spans, tool totals and context events."""
    facts = TraceFacts(run_id=run_id)
    if budget.exhausted():
        facts.truncated = True
        return facts
    for line in _iter_lines(path):
        facts.bytes += len(line)
        event_type = _event_type(line)
        if event_type is None or not _wanted(event_type):
            continue
        if budget.parsed_bytes + len(line) > budget.allowed_bytes:
            budget.truncated = True
            facts.truncated = True
            break
        budget.parsed_bytes += len(line)
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if not isinstance(event, Mapping):
            continue
        data = event.get("data")
        payload = data if isinstance(data, Mapping) else {}
        iteration = _integer(event.get("iteration")) or 0
        timestamp = _number(event.get("timestamp"))
        if timestamp is None:
            continue
        if event_type == "llm.end":
            _observe_llm(facts, payload, iteration, timestamp)
        elif event_type == "tool.end":
            _observe_tool(facts, payload, iteration, timestamp)
        else:
            _observe_context(facts, event_type, payload, iteration, timestamp)
        if budget.spans + len(facts.spans) > budget.allowed_spans:
            # One span over the cap: the bar it would draw is not worth the
            # rest of the file.
            budget.truncated = True
            facts.truncated = True
            break
    budget.spans += len(facts.spans)
    if facts.spans:
        facts.spans.sort(key=lambda span: span.start)
    return facts


def _observe_llm(facts: TraceFacts, payload: Mapping[str, Any],
                 iteration: int, timestamp: float) -> None:
    duration = _number(payload.get("duration_ms")) or 0.0
    status = _text(payload.get("status"))
    if status == "success":
        facts.llm_requests += 1
    facts.spans.append(Span(kind="llm", label="llm",
                            start=timestamp - duration / 1000.0,
                            end=timestamp, status=status,
                            iteration=iteration))


def _observe_tool(facts: TraceFacts, payload: Mapping[str, Any],
                  iteration: int, timestamp: float) -> None:
    name = _text(payload.get("tool")) or "unknown"
    duration = _number(payload.get("duration_ms"))
    exec_ms = _number(payload.get("exec_ms"))
    span_ms = duration if duration is not None else (exec_ms or 0.0)
    status = _text(payload.get("status"))
    row = facts.tools.get(name)
    if row is None:
        row = facts.tools[name] = ToolRow(tool=name)
    row.calls += 1
    row.total_ms += exec_ms if exec_ms is not None else span_ms
    if status == "error":
        row.errors += 1
        row.error_kinds[_text(payload.get("error_kind")) or "unknown"] += 1
    facts.spans.append(Span(kind="tool", label=name,
                            start=timestamp - span_ms / 1000.0,
                            end=timestamp, status=status,
                            iteration=iteration))


def _observe_context(facts: TraceFacts, event_type: str,
                     payload: Mapping[str, Any], iteration: int,
                     timestamp: float) -> None:
    """Classify one ``context.*`` / ``memory.*`` event.

    ``context.<strategy>``      a compaction happened (its duration is the span)
    ``context.llm_summary.x``   one summarizer call ended as ``yield`` /
                                ``invalid`` / ``error``
    anything else               ``.text`` payloads and ``compaction.stalled``
    """
    prefix = "memory." if event_type.startswith("memory.") else "context."
    strategy, _, suffix = event_type[len(prefix):].partition(".")
    if not strategy:
        return
    if suffix:
        kind = _ATTEMPT_KINDS.get(f"{strategy}.{suffix}")
        if kind is None:
            return
    else:
        kind = "compaction"
    name = f"memory.{strategy}" if prefix == "memory." else strategy
    duration = _number(payload.get("duration_ms"))
    if kind == "compaction":
        facts.strategies[name] += 1
        facts.strategy_ms += duration or 0.0
        if duration is not None:
            facts.spans.append(Span(kind="summary", label=name,
                                    start=timestamp - duration / 1000.0,
                                    end=timestamp, status="success",
                                    iteration=iteration))
    else:
        facts.attempts += 1
        if kind == "invalid":
            facts.invalid += 1
        elif kind == "error":
            facts.errors += 1
    if len(facts.events) >= MAX_EVENTS:
        # Counters stay exact; only the table stops growing.
        return
    facts.events.append(SummaryEvent(
        run_id=facts.run_id,
        iteration=iteration,
        kind=kind,
        at=timestamp,
        strategy=name,
        duration_ms=duration,
        original_chars=_integer(payload.get("original_chars")),
        request_chars=_integer(payload.get("request_chars")),
        budget=_integer(payload.get("budget")),
        reason=_text(payload.get("reason")),
        attempt=_integer(payload.get("attempt")),
        finish_reason=_text(payload.get("finish_reason")),
        prompt_tokens=_integer(payload.get("prompt_tokens")),
        completion_tokens=_integer(payload.get("completion_tokens")),
    ))


__all__ = [
    "MAX_EVENTS", "MAX_PARSE_BYTES", "MAX_SPANS",
    "ReadBudget", "Span", "SummaryEvent", "ToolRow", "TraceFacts",
    "read_trace",
]
