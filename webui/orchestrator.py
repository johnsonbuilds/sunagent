"""Turn orchestration for the web UI.

The HTTP layer in :mod:`webui.server` owns routes, DTOs and auth; this
module owns what happens after a request is accepted: building a turn,
running it, recording its metrics, and driving the board executor.

Failures that the browser must see as a specific status are raised as
:class:`OrchestrationError`; the server maps them to HTTP responses.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any
from uuid import uuid4

from agent_runtime import storage
from agent_runtime.agent import RunTrace, run_turn
from agent_runtime.channels.webui import WebUIChannel
from agent_runtime.events import EventEmitter
from agent_runtime.harness import (
    HarnessError,
    HarnessSpec,
    list_harnesses,
    resolve_harness,
)
from agent_runtime.metrics import afinalize_run
from agent_runtime.model_catalog import (
    ModelCatalog,
    ModelCatalogError,
    load_model_catalog,
)
from agent_runtime.plugins import Plugin, resolve_runtime_config
from agent_runtime.runtime_config import RuntimeConfig, resolve_echo_reasoning

from .board import BoardStorageError, BoardStore
from .executor import BoardExecutor, RunRequest, TurnOutcome
from .sessions import Session, SessionStore
from .turn_context import TurnSnapshot, resolve_turn


logger = logging.getLogger(__name__)


class OrchestrationError(Exception):
    """A turn could not be started; ``status`` is the intended HTTP code."""

    def __init__(self, message: str, *, status: int = 400) -> None:
        super().__init__(message)
        self.message = message
        self.status = status


class AgentRunner:
    """Defaults shared by every web UI session."""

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
            logger.warning("webui.harness.invalid error=%s", exc)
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
                        store: SessionStore,
                        run: RunRequest | None = None, *,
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
        session.bus.publish({"type": "run.error", "stage": "cancelled",
                             "error": "run cancelled"})
        raise
    except Exception as exc:
        logger.exception("webui.run.failed session=%s", session.id)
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
            await record_metrics_fn(trace, outcome, session, run, failure)
        finally:
            unsubscribe()
            channel.close()
            events.close()
            session.busy = False
            session.updated_at = time.time()
            session.task = None
            store.save(session)


async def record_run_metrics(trace: RunTrace, outcome: TurnOutcome | None,
                              session: Session, run: RunRequest | None,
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
            task_id=run.task_id if run is not None else None,
            run_index=run.run_index if run is not None else None,
            # The trace is the run's real model; the session's is only a
            # default and can differ after a per-request override.
            model=trace.model or session.model or "",
        )
    except Exception:
        logger.exception("webui.run.metrics_failed session=%s run=%s",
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
        logger.exception("webui.session.cancel_failed session=%s", session.id)


def _resolve_snapshot(session: Session, runner: AgentRunner) -> TurnSnapshot:
    try:
        return resolve_turn(catalog=runner.catalog, model_id=session.model,
                            harness_id=session.harness,
                            base_runtime=runner.runtime,
                            plugins=runner.plugins)
    except (ModelCatalogError, HarnessError) as exc:
        raise OrchestrationError(str(exc), status=400) from exc
    except Exception as exc:
        logger.exception("webui.snapshot.failed session=%s model=%s",
                         session.id, session.model)
        reason = str(exc) or type(exc).__name__
        raise OrchestrationError(
            f"could not create the model client: {reason}",
            status=503,
        ) from None


def _trace_path(run_id: str) -> Path:
    """Where the trace of one turn is written."""
    return storage.trace_path(run_id)


class WebUIService:
    """Everything the routes need that is not HTTP: turns, board, executor."""

    def __init__(self, sessions: SessionStore, board: BoardStore, *,
                 runner: AgentRunner | None = None,
                 plugins: "tuple[Plugin, ...] | None" = None,
                 enable_executor: bool = True,
                 run_turn_fn: Callable[..., Any] | None = None,
                 record_metrics_fn: Callable[..., Any] | None = None
                 ) -> None:
        self.sessions = sessions
        self.board = board
        self.runner = (runner if runner is not None
                       else AgentRunner(plugins=plugins))
        self._run_turn = run_turn_fn or run_turn
        self._record_metrics = record_metrics_fn or record_run_metrics
        self._enable_executor = enable_executor
        self.executor = BoardExecutor(
            board, sessions,
            ensure_session=lambda task_id: self.ensure_board_session(task_id)[0],
            run_turn=self.run_board_task,
        )
        self._recover()

    def _recover(self) -> None:
        try:
            self.board.reconcile(self.sessions)
        except BoardStorageError:
            # A read-only board must not stop the chat UI from starting.
            logger.warning("webui.board.reconcile_failed")
        try:
            self.board.recover_interrupted()
        except BoardStorageError:
            logger.warning("webui.board.recover_failed")

    def ensure_board_session(self, task_id: str) -> tuple[str, bool]:
        """Return the task's conversation id and whether it was created."""
        return self.board.ensure_session(
            task_id, self.sessions,
            model=self.runner.catalog.default,
            harness=self.runner.harness.id,
        )

    def board_snapshot(self) -> dict[str, Any]:
        return {**self.board.snapshot(self.sessions),
                "executor": self.executor.status()}

    async def run_board_task(self, session: Session, message: str,
                             run: RunRequest) -> TurnOutcome:
        if session.busy:
            return TurnOutcome("busy", error="Session is busy")
        session.model = session.model or self.runner.catalog.default
        session.harness = session.harness or self.runner.harness.id
        try:
            snapshot = _resolve_snapshot(session, self.runner)
            trace, events, channel, _ = _prepare_turn(
                session, message, snapshot, self.sessions,
                run_id=run.run_id, task_id=run.task_id,
                run_index=run.run_index)
        except OrchestrationError as exc:
            return TurnOutcome("error", error=exc.message)
        except Exception as exc:
            logger.exception("webui.board.turn_prepare_failed session=%s",
                             session.id)
            return TurnOutcome("error",
                               error=str(exc) or "could not start the run")
        return await _execute_turn(
            session, message, snapshot, trace, events, channel, self.sessions,
            run=run, run_turn_fn=self._run_turn,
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
        task.add_done_callback(lambda _: self.executor.wake())
        return run_id

    def start_executor(self) -> None:
        if self._enable_executor:
            self.executor.start()

    async def cancel_session_turn(self, session: Session) -> None:
        await _cancel_session_turn(session)

    async def stop_executor(self) -> None:
        # Stop the worker before the session stores close: this cancels
        # the current turn and puts an interrupted task back in Todo.
        await self.executor.stop()


__all__ = [
    "AgentRunner",
    "OrchestrationError",
    "WebUIService",
]
