"""Turn guard: the policies that can stop or reshape an in-flight turn.

The loop decides *when* to call the model and which tools to run; this module
owns the cross-cutting policy around those decisions: the same-tool /
same-error fuse and its stop answer, the budget reminder injected at
configured iteration fractions, and the observation returned when a tool call
is rejected before execution.  Keeping these here lets the loop stay a
coordinator.

The context-window hard gate (shrink after a provider rejects a request) is
NOT here: it only touches the request view, so it belongs to
``TurnHistory.shrink_view``.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any

from agent_runtime.agent.runtime_message import runtime_user_message
from agent_runtime.agent.tool_dispatch import (
    ToolCallContractError,
    ToolCallOutcome,
    rejected_observation_content,
    rejected_observation_message,
    tool_call_payload,
    tool_trace_metadata,
    trace_tool_rejection,
)
from agent_runtime.agent.tool_error_budget import SameToolErrorBudget
from agent_runtime.agent.turn_history import TurnHistory
from agent_runtime.events import EventEmitter
from agent_runtime.harness import HarnessSpec
from agent_runtime.trace import RunTrace

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class GuardStop:
    """A guard decision to end the turn.

    ``failed`` marks a stop the model could not have avoided (a provider or
    runtime contract violation), so the caller ends the run as failed instead
    of presenting it as a model-side early exit.
    """

    answer: str
    failed: bool = False


class TurnGuard:
    """Per-turn policy state; one instance is created per turn.

    The error budget is turn-local (consecutive identical failures), so a
    guard must never be shared across turns.
    """

    def __init__(self, *, harness: HarnessSpec,
                 trace: RunTrace, events: EventEmitter) -> None:
        self.harness = harness
        self.trace = trace
        self.events = events
        # Iteration budget is a harness control gene; there is no per-turn
        # override, so behavior cannot escape ``genes_hash``.
        self.max_iterations = harness.control.max_iterations
        # The harness recovery gene is the single source of truth for the
        # same-error fuse; there is no runtime/environment override.
        self.error_budget = SameToolErrorBudget(
            harness.recovery.tool_error_max_retries)

    def maybe_remind(self, history: TurnHistory, iteration: int) -> None:
        """Nudge at configured budget fractions (control gene).

        Fires once per threshold: reports the remaining iteration budget,
        explains what an iteration is, and points the model back at the
        required result.  Early reminders ask for an exploration cutoff; later
        ones ask for production and verification.
        """
        reminder = self.harness.control.budget_reminder
        if not reminder.enabled:
            return
        if iteration < 2:
            return
        triggered = any(
            int(f * self.max_iterations) == iteration
            for f in reminder.at_fractions
        )
        if not triggered:
            return
        remaining = self.max_iterations - iteration
        if remaining > self.max_iterations // 2:
            guidance = (
                "You may still be exploring; set a concrete cutoff for "
                "exploration and reserve enough iterations for implementation "
                "and verification."
            )
        else:
            guidance = (
                "You are closer to the limit; stop exploring and spend the "
                "remaining iterations producing and verifying the required "
                "result."
            )
        history.append(runtime_user_message(
            f"Budget {iteration}/{self.max_iterations} "
            f"({remaining} iterations left). One iteration is one model turn; "
            "a turn may contain multiple tool calls. This is informational, "
            f"not a restriction. {guidance} The required result must exist and "
            "be verified before the budget runs out.",
            kind="budget_reminder",
        ))
        self.trace.emit("budget.reminder", iteration, remaining=remaining)

    def check_tool_error(self, iteration: int, tool: Any,
                         error: Exception) -> GuardStop | None:
        """Stop the turn when one tool repeats one failure too often.

        Returns the guard's stop decision when the budget trips, else
        ``None`` to let the loop continue.
        """
        count, tripped = self.error_budget.note_failure(
            tool if isinstance(tool, str) else None, error)
        if not tripped:
            return None
        detail = str(error).strip().split("\n")[0][:500] or "unknown error"
        contract = isinstance(error, ToolCallContractError)
        if contract:
            answer = (
                f"TOOL_CONTRACT_ERROR: tool {tool!r} produced the same "
                f"unusable call {count} times in a row: {detail} "
                f"The runtime could not correlate it; this is a provider or "
                f"runtime defect, not a model mistake."
            )
        else:
            answer = (
                f"STOPPED_SAME_TOOL_ERROR: tool {tool!r} failed {count} "
                f"times in a row with the same error: {detail} "
                f"Stopped early to save iterations; "
                f"please handle it manually and resume."
            )
        logger.error("loop.guard iteration=%d tool=%r consecutive=%d "
                     "contract=%s error=%s", iteration, tool, count,
                     contract, detail)
        self.trace.emit("loop.guard", iteration, tool=tool,
                        error=str(error)[:500], consecutive=count,
                        contract=contract)
        return GuardStop(answer, failed=contract)

    def note_success(self) -> None:
        """An executed tool call produced new information: reset the fuse."""
        self.error_budget.note_success()

    def rejection_observation(self, outcome: ToolCallOutcome,
                              iteration: int) -> dict[str, Any]:
        """Observe a tool call rejected by validation; it never executed.

        Side-effects (logging / trace events) happen exactly once here; the
        caller appends the returned message via :meth:`TurnHistory.append`.
        """
        tool_call = outcome.tool_call
        rejection = outcome.rejection
        assert rejection is not None
        payload = tool_call_payload(tool_call)
        logger.error("tool.error iteration=%d tool=%r error=%s",
                     iteration, payload["tool"], rejection)
        trace_tool_rejection(self.trace, iteration,
                             tool_trace_metadata(tool_call), rejection)
        self.events.emit("tool.failed", iteration, call_id=payload["call_id"],
                         tool=payload["tool"], error=str(rejection))
        observation = rejected_observation_content(
            tool_call,
            self.harness.tool_error_observation(rejection, tool=payload["tool"]))
        return rejected_observation_message(
            observation,
            contract=isinstance(rejection, ToolCallContractError))


__all__ = ["GuardStop", "TurnGuard"]
