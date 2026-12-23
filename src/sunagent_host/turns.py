"""Turns over a session store: build, run, cancel, and report.

The service here owns what happens after a host request is accepted: it
records the user message, freezes the turn snapshot, runs the loop through the
web UI channel, and writes exactly one metrics record.  It deliberately knows
nothing about boards, executors or any other domain workflow; those attach to
the three hooks below instead of being imported here.
"""

from __future__ import annotations

import asyncio
import inspect
import logging
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal
from uuid import uuid4

from agent_runtime import storage
from agent_runtime.agent import RunTrace, run_turn
from agent_runtime.channels.webui import WebUIChannel
from agent_runtime.events import EventEmitter
from agent_runtime.harness import HarnessError
from agent_runtime.metrics import afinalize_run
from agent_runtime.model_catalog import ModelCatalogError
from agent_runtime.plugins import Plugin
from agent_runtime.runtime_config import resolve_echo_reasoning

from .runner import AgentRunner, OrchestrationError
from .sessions import Session, SessionStore
from .turn_context import TurnSnapshot, resolve_turn


logger = logging.getLogger(__name__)

TurnStatus = Literal["completed", "error", "cancelled", "busy"]


@dataclass(frozen=True)
class TurnOutcome:
    """How one turn ended."""

    status: TurnStatus
    run_id: str = ""
    answer: str = ""
    error: str | None = None


def session_sink(session: Session) -> Callable[[dict[str, Any]], None]:
    """Build the sink that feeds one session's frame bus."""

    def sink(frame: dict[str, Any]) -> None:
        if frame.get("type") == "segment":
            segment = frame.get("segment")
            if isinstance(segment, dict):
                session.append_segment(segment)
        session.bus.publish(frame)

    return sink


def _prepare_turn(session: Session, message: str, snapshot: TurnSnapshot,
                  store: SessionStore, *, run_id: str | None = None,
                  task_id: str | None = None,
                  run_index: int | None = None
                  ) -> tuple[RunTrace, EventEmitter, WebUIChannel, str]:
    """Record the user message and build one turn's I/O objects.

    A board run arrives with its own ``run_id``; a chat turn gets a fresh
    one.  The trace carries the same join keys as ``runs.jsonl`` so the
    two can always be matched, and ``origin`` comes from the session.
    """
    run_id = run_id or f"run-{uuid4().hex[:12]}"
    trace = RunTrace(run_id=run_id,
                     output_path=_trace_path(run_id),
                     harness=snapshot.harness,
                     retain_events="control",
                     origin=session.origin,
                     session_id=session.id,
                     task_id=task_id,
                     run_index=run_index,
                     model=snapshot.model)
    trace.record_config(
        runtime=snapshot.runtime,
        model_params={"model": snapshot.model,
                      "temperature": snapshot.runtime.temperature,
                      "stream": snapshot.stream,
                      "max_iterations": snapshot.harness.control.max_iterations},
        tools=snapshot.tools.schemas,
        # Same resolution the loop applies to TurnHistory, so run.config
        # cannot drift from what the wire actually replays.
        reasoning_echo=resolve_echo_reasoning(snapshot.llm),
    )
    events = EventEmitter(run_id=trace.run_id)
    channel = WebUIChannel(sink=session_sink(session))
    events.subscribe(channel)

    session.busy = True
    session.append_user_message(message)
    store.save(session)
    return trace, events, channel, trace.run_id


async def _execute_turn(session: Session, message: str,
                        snapshot: TurnSnapshot, trace: RunTrace,
                        events: EventEmitter, channel: WebUIChannel,
                        store: SessionStore, *, task_id: str | None = None,
                        run_index: int | None = None,
                        run_turn_fn: Callable[..., Any] = run_turn,
                        record_metrics_fn: Callable[..., Any] | None = None
                        ) -> TurnOutcome:
    """Run one agent turn and report whether it completed cleanly."""
    if record_metrics_fn is None:
        record_metrics_fn = record_run_metrics
    errors: list[tuple[str, str]] = []
    outcome: TurnOutcome | None = None
    failure: dict[str, str] | None = None

    def collect_error(event: Any) -> None:
        if event.event_type == "runtime.error":
            # Keep the stage (``llm``, ``agent``, …): Phase 2 splits
            # failure causes by it, and a blanket ``runtime`` erases that.
            stage = str(event.data.get("stage") or "runtime")
            errors.append((stage, str(event.data.get("error") or "run failed")))

    unsubscribe = events.subscribe(collect_error)
    try:
        answer = await run_turn_fn(
            message, snapshot.llm, snapshot.tools,
            conversation=session.conversation,
            harness=snapshot.harness,
            stream=snapshot.stream,
            trace=trace, events=events,
            runtime=snapshot.runtime,
            summarizer_factory=snapshot.summarizer_factory)
    except asyncio.CancelledError:
        if not session.suppress_cancel_notice:
            session.bus.publish({"type": "run.error", "stage": "cancelled",
                                 "error": "run cancelled"})
        raise
    except Exception as exc:
        logger.exception("host.run.failed session=%s", session.id)
        session.bus.publish({"type": "run.error", "stage": "runtime",
                             "error": str(exc)})
        outcome = TurnOutcome("error", trace.run_id,
                              error=str(exc) or "run failed")
        failure = {"stage": "runtime", "code": str(exc) or "run failed"}
        return outcome
    else:
        if errors:
            stage, message = errors[-1]
            outcome = TurnOutcome("error", trace.run_id, answer=answer,
                                  error=message)
            failure = {"stage": stage, "code": message}
            return outcome
        outcome = TurnOutcome("completed", trace.run_id, answer=answer)
        return outcome
    finally:
        # Every exit path (success, error, cancel) writes exactly one
        # metrics record; the trace event and the JSONL line come from
        # the same call so they cannot disagree.
        #
        # The nested ``try`` matters: recording awaits, so a second
        # ``cancel()`` (double-click on Cancel, cancel-then-delete,
        # shutdown) would otherwise skip the synchronous cleanup below
        # and leave the session stuck ``busy`` forever.
        try:
            await record_metrics_fn(trace, outcome, session,
                                    task_id=task_id, run_index=run_index,
                                    failure=failure)
        finally:
            unsubscribe()
            channel.close()
            events.close()
            session.busy = False
            session.updated_at = time.time()
            session.task = None
            store.save(session)


async def record_run_metrics(trace: RunTrace, outcome: TurnOutcome | None,
                             session: Session, *, task_id: str | None = None,
                             run_index: int | None = None,
                             failure: dict[str, str] | None = None) -> None:
    """Close the run's metrics record, never masking the run's error."""
    try:
        await afinalize_run(
            trace,
            status=_metrics_status(outcome),
            answer=outcome.answer if outcome is not None else "",
            error=failure,
            origin=session.origin,
            session_id=session.id,
            task_id=task_id,
            run_index=run_index,
            # The trace is the run's real model; the session's is only a
            # default and can differ after a per-request override.
            model=trace.model or session.model or "",
        )
    except Exception:
        logger.exception("host.run.metrics_failed session=%s run=%s",
                         session.id, trace.run_id)


def _metrics_status(outcome: TurnOutcome | None) -> str:
    if outcome is None:
        return "cancelled"
    if outcome.status == "completed":
        return "completed"
    if outcome.status == "cancelled":
        return "cancelled"
    # ``busy`` never starts a run; anything else is a failed run.
    return "error"


async def _cancel_session_turn(session: Session) -> None:
    """Cancel and join a running turn before deleting its session."""
    task = session.task
    if task is None or task.done():
        return
    task.cancel()
    try:
        await task
    except asyncio.CancelledError:
        pass
    except Exception:  # pragma: no cover - the turn already logs failures
        logger.exception("host.session.cancel_failed session=%s", session.id)


def _resolve_snapshot(session: Session, runner: AgentRunner) -> TurnSnapshot:
    try:
        return resolve_turn(catalog=runner.catalog, model_id=session.model,
                            harness_id=session.harness,
                            base_runtime=runner.runtime,
                            plugins=runner.plugins)
    except (ModelCatalogError, HarnessError) as exc:
        raise OrchestrationError(str(exc), status=400) from exc
    except Exception as exc:
        logger.exception("host.snapshot.failed session=%s model=%s",
                         session.id, session.model)
        reason = str(exc) or type(exc).__name__
        raise OrchestrationError(
            f"could not create the model client: {reason}",
            status=503,
        ) from None


def _trace_path(run_id: str) -> Path:
    """Where the trace of one turn is written."""
    return storage.trace_path(run_id)


Callback = Callable[..., Any]


class TurnService:
    """Sessions + turns + events + metrics; it does not know about a board."""

    def __init__(self, sessions: SessionStore, *,
                 runner: AgentRunner | None = None,
                 plugins: "tuple[Plugin, ...] | None" = None,
                 run_turn_fn: Callable[..., Any] | None = None,
                 record_metrics_fn: Callable[..., Any] | None = None
                 ) -> None:
        self.sessions = sessions
        self.runner = (runner if runner is not None
                       else AgentRunner(plugins=plugins))
        self._run_turn = run_turn_fn or run_turn
        self._record_metrics = record_metrics_fn or record_run_metrics
        self._turn_finished: list[Callback] = []
        self._session_deleting: list[Callback] = []
        self._session_deleted: list[Callback] = []
        self._shutdown: list[Callback] = []
        self._closed = False

    # -- hooks ------------------------------------------------------------

    def on_turn_finished(self, callback: Callback) -> None:
        """Register ``callback()`` to run after every turn (chat or not)."""
        self._turn_finished.append(callback)

    def on_session_deleting(self, callback: Callback) -> None:
        """Register ``callback(session_id)`` before a session is deleted."""
        self._session_deleting.append(callback)

    def on_session_deleted(self, callback: Callback) -> None:
        """Register ``callback(session_id)`` after a session was deleted."""
        self._session_deleted.append(callback)

    def on_shutdown(self, callback: Callback) -> None:
        """Register ``callback()`` to run when the process stops."""
        self._shutdown.append(callback)

    async def notify_session_deleting(self, session_id: str) -> None:
        await self._notify(self._session_deleting, session_id)

    async def notify_session_deleted(self, session_id: str) -> None:
        await self._notify(self._session_deleted, session_id)

    @staticmethod
    async def _notify(callbacks: list[Callback], *args: Any) -> None:
        for callback in list(callbacks):
            try:
                result = callback(*args)
                if inspect.isawaitable(result):
                    await result
            except Exception:
                logger.exception("host.callback.failed callback=%r",
                                 getattr(callback, "__qualname__", callback))

    def _fire_turn_finished(self) -> None:
        for callback in list(self._turn_finished):
            try:
                result = callback()
                if inspect.isawaitable(result):
                    asyncio.create_task(result)
            except Exception:
                logger.exception("host.callback.failed callback=%r",
                                 getattr(callback, "__qualname__", callback))

    # -- turns ------------------------------------------------------------

    async def run_turn(self, session: Session, message: str, *,
                       run_id: str | None = None,
                       task_id: str | None = None,
                       run_index: int | None = None) -> TurnOutcome:
        """Run one turn to completion in the caller's task."""
        if session.busy:
            return TurnOutcome("busy", error="Session is busy")
        session.model = session.model or self.runner.catalog.default
        session.harness = session.harness or self.runner.harness.id
        try:
            snapshot = _resolve_snapshot(session, self.runner)
            trace, events, channel, _ = _prepare_turn(
                session, message, snapshot, self.sessions,
                run_id=run_id, task_id=task_id, run_index=run_index)
        except OrchestrationError as exc:
            return TurnOutcome("error", error=exc.message)
        except Exception as exc:
            logger.exception("host.turn.prepare_failed session=%s", session.id)
            return TurnOutcome("error",
                               error=str(exc) or "could not start the run")
        return await _execute_turn(
            session, message, snapshot, trace, events, channel, self.sessions,
            task_id=task_id, run_index=run_index,
            run_turn_fn=self._run_turn,
            record_metrics_fn=self._record_metrics)

    def start_chat_turn(self, session: Session, message: str) -> str:
        """Record a chat message and start its turn in the background."""
        session.model = session.model or self.runner.catalog.default
        session.harness = session.harness or self.runner.harness.id
        snapshot = _resolve_snapshot(session, self.runner)
        trace, events, channel, run_id = _prepare_turn(
            session, message, snapshot, self.sessions)
        task = asyncio.create_task(_execute_turn(
            session, message, snapshot, trace, events, channel, self.sessions,
            run_turn_fn=self._run_turn,
            record_metrics_fn=self._record_metrics))
        session.task = task
        task.add_done_callback(lambda _: self._fire_turn_finished())
        return run_id

    async def cancel_session_turn(self, session: Session, *,
                                  quiet: bool = False) -> None:
        if not quiet:
            await _cancel_session_turn(session)
            return
        session.suppress_cancel_notice = True
        try:
            await _cancel_session_turn(session)
        finally:
            session.suppress_cancel_notice = False

    # -- lifecycle --------------------------------------------------------

    def shutdown(self) -> None:
        """Close every event stream and stop every running turn.

        Idempotent: the signal handler and the lifespan backstop both call it.
        Domain callbacks run first so a running worker can release its task
        before the session store cancels turns underneath it.
        """
        if self._closed:
            return
        self._closed = True
        for callback in reversed(self._shutdown):
            try:
                callback()
            except Exception:
                logger.exception("host.shutdown_callback.failed callback=%r",
                                 getattr(callback, "__qualname__", callback))
        self._shutdown.clear()
        self.sessions.shutdown()


__all__ = [
    "TurnOutcome",
    "TurnService",
    "TurnStatus",
    "record_run_metrics",
    "session_sink",
]
