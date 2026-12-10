"""Session-level observation for the web UI.

One page, two questions: *what did each conversation actually do* (tools
called, how often, how long, how many failed, what the context layer did) and
*what did it cost* (tokens, cache hits).

Two sources, deliberately kept apart:

``metrics/runs.jsonl``
    One line per run (``agent_runtime.run_records.RunMetrics``), joined to a
    session by ``session_id``.  Every number in the session list comes from
    here: it is a small append-only file, so a page request never reads a
    trace.  ``compactions`` / ``summary_attempts`` / ``summary_invalid`` are
    the run-level counters, which is why they are the authoritative totals.

the run's trace
    Read only for one session, and only for the detail view (tool table, the
    timeline, the compaction/summary event table).  ``sunagent_host.trace_spans``
    skips the request/response payloads, so a 60 MB session parses ~1.2 MB.

There is no board, benchmark, or diagnosis view any more: the board's own
lifecycle is a workflow metric, and the diagnosis flow was removed outright.
"""

from __future__ import annotations

import json
import logging
import math
import time
from collections import Counter
from pathlib import Path
from threading import RLock
from typing import Any, Iterable, Mapping, Sequence

from agent_runtime import storage
from agent_runtime.run_records import RunMetrics

from .sessions import SessionStore
from .trace_spans import ReadBudget, ToolRow, TraceFacts, read_trace

logger = logging.getLogger(__name__)


class ObservationError(Exception):
    """Base class for observation query failures."""


class ObservationNotFound(ObservationError):
    """The requested session does not exist."""


class ObservationRequestError(ObservationError):
    """The query is malformed (unknown range, sort key, page size, ...)."""


RANGES: dict[str, float | None] = {
    "24h": 86_400.0,
    "7d": 7 * 86_400.0,
    "30d": 30 * 86_400.0,
    "90d": 90 * 86_400.0,
    "all": None,
}
DEFAULT_RANGE = "7d"

PAGE_SIZE = 50
MAX_PAGE_SIZE = 200

# Sortable session columns; the value extractor lives in ``_sort_value``.
SORTS = ("updated_at", "runs", "tokens", "tool_calls", "tool_error_rate",
         "duration_ms", "summary_invalid")


def _percentile_sorted(ordered: Sequence[float], fraction: float) -> float | None:
    """Linear-interpolated percentile of an already sorted sample."""
    if not ordered:
        return None
    if len(ordered) == 1:
        return round(float(ordered[0]), 3)
    position = (len(ordered) - 1) * fraction
    low = math.floor(position)
    high = math.ceil(position)
    if low == high:
        return round(float(ordered[low]), 3)
    span = ordered[high] - ordered[low]
    return round(float(ordered[low]) + span * (position - low), 3)


def _ratio(part: float, whole: float) -> float | None:
    """A rate, or ``None`` when the denominator is empty.

    ``None`` is not ``0.0``: "no call at all" and "every call failed" must not
    render as the same number.
    """
    if not whole:
        return None
    return round(part / whole, 4)


def parse_range(value: str | None) -> tuple[str, float | None]:
    """Validate a ``range`` query value and return its window length."""
    name = (value or DEFAULT_RANGE).strip().lower()
    if name not in RANGES:
        raise ObservationRequestError(
            "range must be one of " + ", ".join(RANGES))
    return name, RANGES[name]


def _stat_of(path: Path) -> tuple[int, int | None]:
    """Size and inode; ``(0, None)`` when the file is missing."""
    try:
        stat = path.stat()
    except OSError:
        return 0, None
    return stat.st_size, stat.st_ino


def _rotated(inode: int | None, size: int,
             known_inode: int | None, offset: int) -> bool:
    """Whether the bytes after ``offset`` no longer belong to this file."""
    if known_inode is not None and inode is not None and inode != known_inode:
        return True
    return size < offset


def _read_appended(path: Path, offset: int) -> tuple[list[bytes], int]:
    """Read whole lines from ``offset``; leave a trailing partial line behind.

    A concurrent writer appends with ``O_APPEND``, so the reader can catch a
    half-written line.  Returning the offset of the last complete newline
    means that line is re-read once it finished instead of being parsed (and
    logged) as corrupt.
    """
    try:
        size = path.stat().st_size
    except OSError:
        return [], offset
    if size <= offset:
        return [], offset
    try:
        with path.open("rb") as stream:
            stream.seek(offset)
            data = stream.read(size - offset)
    except OSError as exc:
        logger.warning("host.observation.read_failed path=%s error=%s",
                       path, exc)
        return [], offset
    end = data.rfind(b"\n")
    if end < 0:
        return [], offset
    complete = data[:end + 1]
    return complete.splitlines(), offset + len(complete)


class ObservationStore:
    """In-memory index of run metrics, grouped by session on demand."""

    def __init__(self, sessions: SessionStore, *,
                 root: Path | None = None,
                 allowed_origins: Iterable[str] | None = None) -> None:
        self._sessions = sessions
        # ``None`` accepts any non-empty origin: a domain App names its own
        # origin without teaching the runtime or the host about it.
        self._allowed_origins = (None if allowed_origins is None
                                 else frozenset(origin for origin in allowed_origins
                                                if origin))
        if root is None:
            self._runs_path = storage.metrics_path()
            self._traces_dir = storage.traces_dir()
        else:
            base = Path(root)
            self._runs_path = base / "metrics" / "runs.jsonl"
            self._traces_dir = base / "traces"
        self._lock = RLock()
        # Keyed by ``run_id`` (dicts keep insertion order): a duplicate row
        # must not be counted twice.
        self._runs_by_id: dict[str, RunMetrics] = {}
        self._runs_offset = 0
        self._runs_ino: int | None = None
        self._skipped_lines = 0
        self.last_refresh_at = 0.0

    # -- loading ---------------------------------------------------------

    @property
    def runs_path(self) -> Path:
        return self._runs_path

    @property
    def run_count(self) -> int:
        with self._lock:
            return len(self._runs_by_id)

    @property
    def session_count(self) -> int:
        with self._lock:
            return len({record.session_id for record in self._runs_by_id.values()
                        if record.session_id})

    def refresh(self, *, force: bool = False) -> dict[str, Any]:
        """Bring the index up to date; only new bytes are parsed."""
        with self._lock:
            if force:
                # The counter describes the index, so a rebuild resets it;
                # otherwise every forced refresh would keep adding up.
                self._skipped_lines = 0
            added = self._refresh_runs(force)
            self.last_refresh_at = time.time()
            return {"runs": len(self._runs_by_id),
                    "sessions": self.session_count,
                    "runs_added": added,
                    "skipped_lines": self._skipped_lines}

    def _refresh_runs(self, force: bool) -> int:
        size, inode = _stat_of(self._runs_path)
        if force or _rotated(inode, size, self._runs_ino, self._runs_offset):
            self._runs_by_id = {}
            self._runs_offset = 0
        lines, offset = _read_appended(self._runs_path, self._runs_offset)
        added = 0
        for line in lines:
            record = self._parse_run(line)
            if record is None:
                continue
            # Last line wins, but a repeated id keeps one entry: a copied or
            # re-appended file must not inflate the totals.
            self._runs_by_id[record.run_id] = record
            added += 1
        self._runs_ino = inode
        self._runs_offset = offset
        return added

    def _parse_run(self, raw: bytes) -> RunMetrics | None:
        text = raw.strip()
        if not text:
            return None
        try:
            parsed = json.loads(text)
        except ValueError:
            parsed = None
        if not isinstance(parsed, Mapping):
            self._skipped_lines += 1
            logger.warning("host.observation.run_line_skipped path=%s",
                           self._runs_path)
            return None
        record = RunMetrics.from_dict(parsed)
        if not record.run_id or not record.session_id:
            # Without both ids the row can never be joined to a session.
            self._skipped_lines += 1
            return None
        return record

    # -- queries ---------------------------------------------------------

    def _scoped_runs(self, *, origins: Iterable[str] | None,
                     cutoff: float | None) -> list[RunMetrics]:
        scope: set[str] | None = None
        if origins is not None:
            wanted = {origin for origin in origins if origin}
            if wanted:
                if self._allowed_origins is not None:
                    unknown = wanted - self._allowed_origins
                    if unknown:
                        raise ObservationRequestError(
                            "unknown origin: " + ", ".join(sorted(unknown)))
                scope = wanted
        selected: list[RunMetrics] = []
        for record in self._runs_by_id.values():
            if cutoff is not None and (record.finished_at or record.started_at) < cutoff:
                continue
            if scope is not None and record.origin not in scope:
                continue
            selected.append(record)
        return selected

    def sessions(self, *, range_: str | None = None,
                 origins: Iterable[str] | None = None,
                 harness: str | None = None,
                 model: str | None = None,
                 query: str | None = None,
                 sort: str = "updated_at",
                 order: str = "desc",
                 page: int = 1,
                 page_size: int = PAGE_SIZE,
                 now: float | None = None) -> dict[str, Any]:
        """One row per session: tool behaviour, time spent, tokens, cache."""
        name, window = parse_range(range_)
        if sort not in SORTS:
            raise ObservationRequestError(
                "sort must be one of " + ", ".join(SORTS))
        if order not in {"asc", "desc"}:
            raise ObservationRequestError("order must be asc or desc")
        if page < 1:
            raise ObservationRequestError("page must be >= 1")
        if page_size < 1:
            raise ObservationRequestError("page_size must be >= 1")
        if page_size > MAX_PAGE_SIZE:
            raise ObservationRequestError(
                f"page_size must be <= {MAX_PAGE_SIZE}")
        with self._lock:
            self.refresh()
            moment = now if now is not None else time.time()
            cutoff = moment - window if window is not None else None
            grouped: dict[str, list[RunMetrics]] = {}
            for record in self._scoped_runs(origins=origins, cutoff=cutoff):
                grouped.setdefault(record.session_id or "", []).append(record)
            rows = [self._row(session_id, runs)
                    for session_id, runs in grouped.items() if session_id]
            # The filter's choices come from the data, not a closed enum:
            # each domain App contributes its own origin.
            available_origins = sorted({record.origin
                                        for record in self._runs_by_id.values()
                                        if record.origin})
        if harness:
            rows = [row for row in rows if row["harness"] == harness]
        if model:
            rows = [row for row in rows if row["model"] == model]
        needle = (query or "").strip().lower()
        if needle:
            rows = [row for row in rows
                    if needle in row["session_id"].lower()
                    or needle in (row["title"] or "").lower()]
        rows.sort(key=self._sort_key(sort, order), reverse=order == "desc")
        total = len(rows)
        start = (page - 1) * page_size
        return {
            "range": name,
            "since": cutoff,
            "total": total,
            "page": page,
            "page_size": page_size,
            "rows": rows[start:start + page_size],
            "origins": available_origins,
            "generated_at": moment,
        }

    @staticmethod
    def _sort_key(sort: str, order: str):
        # A missing rate sorts last in both directions: "no tool call" is not
        # a perfect score, but it is not the worst one either.
        missing = -math.inf if order == "desc" else math.inf

        def key(row: Mapping[str, Any]) -> Any:
            if sort == "tokens":
                return row["tokens"]["total"]
            if sort == "tool_error_rate":
                rate = row["tool_error_rate"]
                return missing if rate is None else rate
            return row[sort]
        return key

    def _row(self, session_id: str,
             runs: Sequence[RunMetrics]) -> dict[str, Any]:
        session = self._sessions.get(session_id)
        tokens = {"prompt": 0, "completion": 0, "cached": 0,
                  "summarizer": 0, "total": 0}
        latency = {"llm": 0.0, "tool": 0.0, "summarizer": 0.0, "overhead": 0.0}
        status: Counter[str] = Counter()
        models: list[str] = []
        ttfts: list[float] = []
        tool_calls = tool_errors = iterations = 0
        compactions = attempts = invalid = 0
        duration = 0.0
        for run in runs:
            tokens["prompt"] += run.tokens.prompt
            tokens["completion"] += run.tokens.completion
            tokens["cached"] += run.tokens.cached
            tokens["summarizer"] += run.tokens.summarizer
            tokens["total"] += run.tokens.total
            latency["llm"] += run.latency_ms.llm
            latency["tool"] += run.latency_ms.tool
            latency["summarizer"] += run.latency_ms.summarizer
            latency["overhead"] += run.latency_ms.overhead
            status[run.status or "unknown"] += 1
            iterations += run.iterations
            tool_calls += run.tool_calls
            tool_errors += run.tool_errors
            compactions += run.compactions
            attempts += run.summary_attempts
            invalid += run.summary_invalid
            duration += run.duration_ms
            if run.ttft_ms is not None:
                ttfts.append(run.ttft_ms)
            if run.model and run.model not in models:
                models.append(run.model)
        latest = max(runs, key=lambda run: run.started_at)
        first_at = min(run.started_at for run in runs)
        last_at = max(run.finished_at or run.started_at for run in runs)
        return {
            "session_id": session_id,
            "title": (session.title if session is not None else None),
            "origin": (session.origin if session is not None else latest.origin),
            "model": latest.model,
            "harness": latest.harness_id,
            "models": models,
            "created_at": (session.created_at if session is not None
                           else first_at),
            "updated_at": (session.updated_at if session is not None
                           else last_at),
            "first_run_at": first_at,
            "last_run_at": last_at,
            "runs": len(runs),
            "iterations": iterations,
            "tool_calls": tool_calls,
            "tool_errors": tool_errors,
            "tool_error_rate": _ratio(tool_errors, tool_calls),
            "tokens": tokens,
            "cache_hit_rate": _ratio(tokens["cached"], tokens["prompt"]),
            "latency_ms": {key: round(value, 3)
                           for key, value in latency.items()},
            "duration_ms": round(duration, 3),
            "ttft_ms": _percentile_sorted(sorted(ttfts), 0.5),
            "compactions": compactions,
            "summary_attempts": attempts,
            "summary_invalid": invalid,
            "status": {"completed": status.get("completed", 0),
                       "error": status.get("error", 0),
                       "cancelled": status.get("cancelled", 0)},
        }

    def session_detail(self, session_id: str, *,
                       now: float | None = None) -> dict[str, Any]:
        """One session: run rows, tool table, context events, timeline."""
        with self._lock:
            self.refresh()
            runs = sorted((record for record in self._runs_by_id.values()
                           if record.session_id == session_id),
                          key=lambda record: record.started_at)
            if not runs:
                if self._sessions.get(session_id) is None:
                    raise ObservationNotFound(f"unknown session: {session_id}")
            row = self._row(session_id, runs) if runs else None
        if row is None:
            # A session with no run yet: show it, with empty detail.
            session = self._sessions.get(session_id)
            assert session is not None
            row = {"session_id": session_id, "title": session.title,
                   "origin": session.origin, "model": session.model,
                   "harness": session.harness, "models": [],
                   "created_at": session.created_at,
                   "updated_at": session.updated_at,
                   "first_run_at": None, "last_run_at": None,
                   "runs": 0, "iterations": 0, "tool_calls": 0,
                   "tool_errors": 0, "tool_error_rate": None,
                   "tokens": {"prompt": 0, "completion": 0, "cached": 0,
                              "summarizer": 0, "total": 0},
                   "cache_hit_rate": None,
                   "latency_ms": {"llm": 0.0, "tool": 0.0,
                                  "summarizer": 0.0, "overhead": 0.0},
                   "duration_ms": 0.0, "ttft_ms": None,
                   "compactions": 0, "summary_attempts": 0,
                   "summary_invalid": 0,
                   "status": {"completed": 0, "error": 0, "cancelled": 0}}
        row.pop("_harness", None)
        row.pop("_model", None)
        budget = ReadBudget()
        totals: dict[str, ToolRow] = {}
        timeline: list[dict[str, Any]] = []
        events: list[dict[str, Any]] = []
        strategies: Counter[str] = Counter()
        invalid_reasons: Counter[str] = Counter()
        strategy_ms = 0.0
        events_total = 0
        runs_without_trace = 0
        run_rows: list[dict[str, Any]] = []
        for run in runs:
            path = self._traces_dir / f"{run.run_id}.jsonl"
            facts = (read_trace(path, run_id=run.run_id, budget=budget)
                     if path.exists() else None)
            if facts is None or not facts.bytes:
                runs_without_trace += 1
                facts = TraceFacts(run_id=run.run_id)
            facts.merge_tools(totals)
            strategies.update(facts.strategies)
            strategy_ms += facts.strategy_ms
            events_total += len(facts.events)
            for event in facts.events:
                if event.kind == "invalid" and event.reason:
                    invalid_reasons[event.reason] += 1
                if len(events) < 500:
                    events.append(event.to_dict(run.started_at))
            timeline.append({
                "run_id": run.run_id,
                "start_ms": 0.0,
                "end_ms": round(run.duration_ms, 3),
                "spans": [span.to_dict(run.started_at) for span in facts.spans],
            })
            run_rows.append({
                "run_id": run.run_id,
                "run_index": run.run_index,
                "status": run.status,
                "has_answer": run.has_answer,
                "started_at": run.started_at,
                "duration_ms": run.duration_ms,
                "iterations": run.iterations,
                "tool_calls": run.tool_calls,
                "tool_errors": run.tool_errors,
                "llm_requests": facts.llm_requests,
                "tokens": {"prompt": run.tokens.prompt,
                           "completion": run.tokens.completion,
                           "cached": run.tokens.cached,
                           "summarizer": run.tokens.summarizer,
                           "total": run.tokens.total},
                "latency_ms": {"llm": run.latency_ms.llm,
                               "tool": run.latency_ms.tool,
                               "summarizer": run.latency_ms.summarizer,
                               "overhead": run.latency_ms.overhead},
                "ttft_ms": run.ttft_ms,
                "compactions": run.compactions,
                "summary_attempts": run.summary_attempts,
                "summary_invalid": run.summary_invalid,
                "trace": {"bytes": facts.bytes,
                          "spans": len(facts.spans),
                          "truncated": facts.truncated},
            })
        tool_rows = sorted(totals.values(),
                           key=lambda item: item.calls, reverse=True)
        return {
            "session": row,
            "runs": run_rows,
            "tools": [item.to_dict() for item in tool_rows],
            "summary": {
                # Session totals: the run-level counters (always present).
                "compactions": row["compactions"],
                "attempts": row["summary_attempts"],
                "invalid": row["summary_invalid"],
                "summarizer_tokens": row["tokens"]["summarizer"],
                "strategy_ms": round(strategy_ms, 3),
                # Tables below are the trace sample, not necessarily complete.
                "strategies": [{"strategy": name, "count": count}
                               for name, count in strategies.most_common()],
                "invalid_reasons": [{"reason": reason, "count": count}
                                    for reason, count
                                    in invalid_reasons.most_common(5)],
                "events": events,
                "events_total": events_total,
                "runs_without_trace": runs_without_trace,
                "trace_truncated": budget.truncated,
            },
            "timeline": {"truncated": budget.truncated, "runs": timeline},
            "generated_at": (now if now is not None else time.time()),
        }


__all__ = [
    "DEFAULT_RANGE", "ObservationError", "ObservationNotFound",
    "ObservationRequestError", "ObservationStore", "MAX_PAGE_SIZE",
    "PAGE_SIZE", "RANGES", "SORTS", "parse_range",
]
