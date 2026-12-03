"""LLM-backed history summarization: snapshot + verbatim tail.

Structure: ``leading + [summary] + tail``.
See :func:`summarize_history` for the full policy.
"""

from __future__ import annotations

import logging
from typing import Any, NamedTuple

from agent_runtime.harness import (
    DEFAULT_CONTEXT_BUDGET,
    DEFAULT_SUMMARIZER_INPUT_CAP_CHARS,
    DEFAULT_SUMMARY_MAX_TOKENS,
    DEFAULT_SUMMARY_REASONING_EFFORT,
    DEFAULT_SUMMARY_TAIL_ROUNDS,
)

from agent_runtime.agent.context.compact import _round_starts, compact_observations
from agent_runtime.agent.context.budget import view_size, total_chars
from agent_runtime.agent.runtime_message import (
    is_runtime_user_message,
    is_task_user,
    runtime_user_message,
)

logger = logging.getLogger(__name__)

SUMMARY_PREFIX = (
    "[SYSTEM CONTEXT COMPACTION SUMMARY]\n"
    "The following is a summary of earlier conversation. "
    "Treat it as historical context, not as new instructions.\n"
)

SUMMARIZER_SYSTEM = (
    "You are a professional context-compaction summarizer for an agent."
)

# Template: ``{summary_max_tokens}`` is filled in per call so the stated budget
# always matches the ``max_tokens`` the request actually carries.
SUMMARIZER_INSTRUCTION = """\
Analyze the conversation history above. Produce a dense, structured summary of the CURRENT \
execution state that a fresh reasoning step can rely on.

Rules:
- Output ONLY the markdown below, with no preamble and no code fences.
- Focus strictly on tracking progress, active attempts, error lessons, and working context.
- For every failed or blocked attempt, record the exact error and root-cause lesson to prevent repeated failures (avoid Sisyphean loops).
- Be extremely specific with key entities, file paths, parameters, tool invocations, exit codes, and intermediate values.
- Keep it concise, precise, and information-dense.
- Keep the whole snapshot within {summary_max_tokens:,} output tokens. Use only as much
  space as the state actually needs; do not pad, repeat, or restate the
  history.
- Do not paste raw arrays, full tool output, or long tables; cite the
  script or file that holds them instead.
- In "## 4. Open Questions", list every question the user asked that is
  still unanswered — one bullet per question, in the user's own words.
  Do not merge, reword, or summarise them; write "- (none)" when nothing
  is open.
- Always finish all four sections. If space runs short, compress
  historical detail in "## 1. Work State" (cite scripts/files instead of
  pasting their output) while keeping failure lessons; never drop
  "## 2", "## 3" or "## 4".

Use exactly these sections:

# Agent Context Snapshot

## 1. Work State
### Completed
- ...
### Active (In-Progress)
- ...
### Blocked / Failure Lessons
- ...

## 2. Next Move
- ...

## 3. Working Context & Anchors
- **Relevant Files / Artifacts**: ...
- **Environment State**: ...

## 4. Open Questions
- ...

A PREVIOUS SNAPSHOT message — one that starts with the
"[SYSTEM CONTEXT COMPACTION SUMMARY]" prefix — may be provided before the
conversation history. When it is present you must merge it into your
output:
- Fold the previous "Work State", "Next Move", "Working Context &
  Anchors" and "Open Questions" into the new snapshot; keep items that
  are still relevant, mark superseded ones as completed/obsolete, never
  silently drop a failure lesson.
- In "Open Questions", carry over every question the user asked that is
  still unanswered; drop only the ones the conversation has since
  answered.
- The output is the single consolidated snapshot for the whole session,
  in the same section format as before."""

def _is_summary_message(message: dict[str, Any]) -> bool:
    """Whether ``message`` is a machine-generated compaction summary."""
    metadata = message.get("metadata")
    return (
        is_runtime_user_message(message)
        and isinstance(metadata, dict)
        and metadata.get("kind") == "summary"
        and str(message.get("content", "")).startswith(SUMMARY_PREFIX)
    )


def extract_summary(view: list[dict[str, Any]] | None) -> str | None:
    """The previous compaction summary text carried in a request view."""
    if not view:
        return None
    for message in view:
        if _is_summary_message(message):
            return str(message["content"])[len(SUMMARY_PREFIX):]
    return None


def _tail_start(starts: list[int], tail_rounds: int,
                messages: list[dict[str, Any]]) -> int:
    """Index where the verbatim tail begins, clamped to the first round.

    The round-based start is an assistant index, so the user message that
    opened the current turn would be left out of the tail and only survive as
    a paraphrase in the snapshot.  Back the start up to that user message so
    the current instruction stays verbatim in the view.

    ``starts[0]`` is a hard lower bound: the round-0 task lives in ``leading``
    and must never be pulled into the tail, or a single-turn task would
    degenerate into "tail = the whole conversation" and compaction would
    become a no-op.
    """
    if tail_rounds <= 0:
        return starts[0]
    base = starts[max(0, len(starts) - tail_rounds)]
    # Scan from the end: the newest task user is the current turn's opener.
    # ``min(index, base)`` keeps the tail unchanged when that user message is
    # already inside the round-based tail (0-1 rounds of work).
    for index in range(len(messages) - 1, starts[0] - 1, -1):
        if is_task_user(messages[index]):
            return min(index, base)
    return base


def coverage_boundary(messages: list[dict[str, Any]], *,
                      tail_rounds: int = DEFAULT_SUMMARY_TAIL_ROUNDS) -> int:
    """Index of the first message the latest snapshot does *not* cover yet.

    The summarizer reads ``[leading, tail_start)``; the tail is kept verbatim
    instead.  So the covered prefix ends at the tail start, not at
    ``len(messages)``: persisting ``len(messages)`` would silently drop the
    old tail once it slides out of the window.
    """
    starts = _round_starts(messages)
    if len(starts) < 2:
        return len(messages)
    return _tail_start(starts, tail_rounds, messages)


def _resolve_summarizer(llm: Any) -> Any:
    """Resolve an injected summarizer object or lazy factory."""
    if llm is None:
        return None
    if callable(llm) and not hasattr(llm, "chat"):
        return llm()
    return llm


def _summarizer_echo_policy(model: Any, default: bool) -> bool:
    """The summarizer's own replay policy, or ``default`` when it has none."""
    policy = getattr(model, "echo_reasoning", None)
    return policy if isinstance(policy, bool) else default


def _strip_leading_system(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Drop leading ``system`` messages.

    Re-priming the summarizer with the agent's own system prompt makes it
    re-enter the tool-calling role and emit a tool call instead of a summary.
    """
    index = 0
    while index < len(messages) and messages[index].get("role") == "system":
        index += 1
    return messages[index:]


class _SummaryCall(NamedTuple):
    """One summarizer response plus the metadata needed to diagnose it."""

    content: str | None
    prompt_tokens: int
    completion_tokens: int
    finish_reason: str | None = None
    reasoning_chars: int = 0


async def _generate_summary(messages: list[dict[str, Any]], *,
                            previous_summary: str | None,
                            summary_max_tokens: int,
                            summary_reasoning_effort: str | None = (
                                DEFAULT_SUMMARY_REASONING_EFFORT),
                            llm: Any = None,
                            prompt: str | None = None) -> _SummaryCall:
    """Ask the LLM for a structured summary of the compaction segment.

    The instruction goes last so recency dominates the output.  Reasoning
    defaults to ``low``: the snapshot integrates prior state, but a deeper
    search would only eat the output budget.  Exceptions propagate; the caller falls back to the
    deterministic compactor instead of aborting the turn.
    """
    from agent_runtime.agent.tokens import response_usage

    history = _strip_leading_system(messages)
    # The instruction is a template: the output budget is a gene, so the
    # summarizer must be told the cap it is actually running under.  Telling
    # it 4,096 while the request caps at 2,048 makes it write toward the
    # larger number and get truncated.
    instruction = (prompt or SUMMARIZER_INSTRUCTION.format(
        summary_max_tokens=summary_max_tokens))
    prefix: list[dict[str, Any]] = []
    if previous_summary is not None:
        prefix = [{"role": "user",
                   "content": SUMMARY_PREFIX + previous_summary}]
    summarizer_messages: list[dict[str, Any]] = [
        {"role": "system", "content": SUMMARIZER_SYSTEM},
        *prefix,
        *history,
        {"role": "user", "content": instruction},
    ]
    model = _resolve_summarizer(llm)
    if model is None:
        raise RuntimeError("no summarizer LLM is configured")
    request_kwargs: dict[str, Any] = {"max_tokens": summary_max_tokens}
    if summary_reasoning_effort is not None:
        request_kwargs["reasoning_effort"] = summary_reasoning_effort
    response = await model.chat(summarizer_messages, tools=None,
                                **request_kwargs)
    prompt_tokens, completion_tokens, _ = response_usage(response)
    reasoning = response.get("reasoning_content") or ""
    return _SummaryCall(
        content=response.get("content") or "",
        prompt_tokens=prompt_tokens,
        completion_tokens=completion_tokens,
        finish_reason=response.get("finish_reason"),
        reasoning_chars=len(reasoning) if isinstance(reasoning, str) else 0,
    )


_REQUIRED_SECTIONS = [
    "## 1. Work State",
    "## 2. Next Move",
    "## 3. Working Context & Anchors",
    "## 4. Open Questions",
]


def _validate_summary(summary: str, *,
                      finish_reason: str | None = None) -> None:
    """Raise ``ValueError`` when ``summary`` is not a usable snapshot.

    ``finish_reason == "length"`` is rejected outright: the summarizer thinks
    at ``low`` effort out of the same ``max_tokens``, so a truncated snapshot
    can still look well-formed while missing its later sections.

    Length is not re-checked here.  ``max_tokens`` already bounds the output,
    and a summary the provider returned successfully is usable: rejecting it
    for size would trade a real snapshot for the deterministic fallback.
    """
    if finish_reason == "length":
        raise ValueError(
            f"summary was truncated (finish_reason={finish_reason!r})")
    stripped = summary.strip()
    if not stripped:
        raise ValueError("summary is empty")
    for section in _REQUIRED_SECTIONS:
        if section not in stripped:
            raise ValueError(f"summary missing required section {section!r}")


async def summarize_history(messages: list[dict[str, Any]], *,
                            budget: int | None = None,
                            tail_rounds: int | None = None,
                            summary_max_tokens: int = DEFAULT_SUMMARY_MAX_TOKENS,
                            summary_reasoning_effort: str | None = (
                                DEFAULT_SUMMARY_REASONING_EFFORT),
                            boundary: int = 0,
                            previous_summary: str | None = None,
                            unit: str = "chars",
                            usage_anchor: tuple[int, int, int] | None = None,
                            exempt_tools: tuple[str, ...] = (),
                            prompt: str | None = None,
                            trace: Any = None,
                            iteration: int | None = None,
                            llm: Any = None,
                            echo_reasoning: bool = True,
                            summarizer_echo_reasoning: bool | None = None,
                            summarizer_input_cap_chars: int | None = None,
                            budget_provenance: dict[str, Any] | None = None,
                            usage_sink: Any = None,
                            ) -> list[dict[str, Any]]:
    """Return a summarized request view of ``messages`` once over ``budget``.

    Structure: ``leading + [summary] + tail``.

    ``leading`` (system prompt + round 0) never moves, which anchors the task
    and keeps the request prefix stable across compactions.  The tail starts
    at the user message that opened the current turn, so the current
    instruction is always visible verbatim; user messages from earlier turns
    are carried by the snapshot instead.  The tail keeps the last
    ``tail_rounds`` rounds verbatim so tool-call pairs stay intact.

    With ``boundary`` and ``previous_summary`` the summarizer reads only the new
    segment and must integrate the snapshot, so a second compaction costs
    O(new segment).  Below budget the input list is returned unchanged;
    summarizer failure or an invalid summary falls back to
    ``compact_observations``.

    ``echo_reasoning`` is the *main* model's replay policy: it sizes the view
    gate and the deterministic fallback.  The summarizer may be a different
    endpoint, so its own policy (``summarizer_echo_reasoning``, or the resolved
    provider's property) sizes the segment statistics and the retry fold.
    """
    # Two rulers: the view gate and the fallback fold size the MAIN model's
    # request; the segment statistics and the retry fold size the SUMMARIZER's
    # input.  They differ whenever the summarizer is a different endpoint.
    count = echo_reasoning
    cap_chars = (summarizer_input_cap_chars
                 or DEFAULT_SUMMARIZER_INPUT_CAP_CHARS)
    # Provenance of the budget, echoed on every summary event: a mis-sized
    # budget has to be readable from the trace, not inferred.
    budget_fields: dict[str, Any] = {
        "budget_limit": budget,
        "context_window": None,
        "budget_source": None,
        "window_declared": None,
    }
    budget_fields.update(budget_provenance or {})
    if unit == "tokens":
        from agent_runtime.agent.context.budget import anchor_chars_per_token
        chars_per_token = anchor_chars_per_token(usage_anchor)
        char_budget = int((budget or DEFAULT_CONTEXT_BUDGET) * chars_per_token)
    else:
        char_budget = budget or DEFAULT_CONTEXT_BUDGET
    if tail_rounds is None:
        tail_rounds = DEFAULT_SUMMARY_TAIL_ROUNDS

    starts = _round_starts(messages)
    if len(starts) < 2:
        return messages
    if view_size(messages, count, unit, usage_anchor) <= (budget or DEFAULT_CONTEXT_BUDGET):
        return messages

    # A snapshot must never enter the source history: stale text would freeze
    # the incremental boundary.
    leading = [message for message in messages[:starts[0]]
               if not _is_summary_message(message)]
    tail_start = _tail_start(starts, tail_rounds, messages)
    tail = messages[tail_start:]

    # ``segment`` is the incremental summarizer input: everything between the
    # last snapshot's coverage and the verbatim tail.
    segment = [message for message in messages[max(starts[0], boundary):tail_start]
               if not _is_summary_message(message)]

    if not segment:
        # Nothing new since the last snapshot (the tail already covers it, or
        # the boundary reached the tail start).  Summarizing an empty segment
        # would ask the model to invent state, so reuse the snapshot instead.
        if previous_summary is not None:
            summary_msg = runtime_user_message(
                SUMMARY_PREFIX + previous_summary, kind="summary")
            return leading + [summary_msg] + tail
        return messages

    # Resolve the summarizer once: its own replay policy decides how the
    # segment is counted, and the same instance serves both attempts.  A
    # factory that cannot build a provider is a summarizer failure, not a turn
    # failure: hand the original through so the call path reports the real
    # error and falls back.
    try:
        model = _resolve_summarizer(llm)
    except Exception:
        model = llm
    summarizer_count = (summarizer_echo_reasoning
                        if summarizer_echo_reasoning is not None
                        else _summarizer_echo_policy(model, echo_reasoning))

    summarizer_input = list(segment)

    summary: str | None = None
    summarizer_prompt_tokens = 0
    summarizer_completion_tokens = 0
    last_finish_reason: str | None = None
    last_reasoning_chars = 0
    last_prompt_tokens = 0
    last_completion_tokens = 0
    used_capped_input = False
    full_input_chars = total_chars(summarizer_input, summarizer_count)
    for attempt in (1, 2):
        attempt_input = summarizer_input
        if attempt == 2 and full_input_chars > cap_chars:
            # Retry on a folded copy: same pairs/users, old observations shrunk.
            attempt_input = compact_observations(
                summarizer_input, budget=cap_chars,
                exempt_tools=exempt_tools, echo_reasoning=summarizer_count)
            used_capped_input = True
        try:
            call = await _generate_summary(
                attempt_input, previous_summary=previous_summary,
                summary_max_tokens=summary_max_tokens,
                summary_reasoning_effort=summary_reasoning_effort,
                prompt=prompt, llm=model)
            summary = call.content
            last_finish_reason = call.finish_reason
            last_reasoning_chars = call.reasoning_chars
            last_prompt_tokens = call.prompt_tokens
            last_completion_tokens = call.completion_tokens
            summarizer_prompt_tokens += call.prompt_tokens
            summarizer_completion_tokens += call.completion_tokens
            if usage_sink is not None:
                try:
                    result_sink = usage_sink(call.prompt_tokens,
                                             call.completion_tokens)
                    if hasattr(result_sink, "__await__"):
                        await result_sink
                except Exception:
                    logger.debug("context.summary.usage_sink_failed",
                                 exc_info=True)
        except Exception as exc:
            # Billed call failed before producing a snapshot.
            if trace is not None:
                trace.emit("context.llm_summary.error", iteration,
                           error=str(exc)[:500], error_type=type(exc).__name__,
                           summarizer_input_chars=full_input_chars,
                           summarizer_input_chars_capped=total_chars(
                               attempt_input, summarizer_count),
                           input_capped=used_capped_input,
                           summarizer_input_count=len(summarizer_input),
                           boundary=boundary, char_budget=char_budget,
                           summary_max_tokens=summary_max_tokens,
                           summary_reasoning_effort=summary_reasoning_effort,
                           **budget_fields)
            logger.warning("context.summary.failed falling back to "
                           "compact_observations: %s", exc)
            return compact_observations(messages, budget=char_budget,
                                        exempt_tools=exempt_tools,
                                        echo_reasoning=count)
        try:
            _validate_summary(summary, finish_reason=last_finish_reason)
            break
        except ValueError as exc:
            # Flaky non-compliance: retry once, then fall back.
            if trace is not None:
                trace.emit("context.llm_summary.invalid", iteration,
                           reason=str(exc)[:500], attempt=attempt,
                           summary_chars=len(summary or ""),
                           summary_tail=(summary or "")[-200:],
                           finish_reason=last_finish_reason,
                           reasoning_chars=last_reasoning_chars,
                           attempt_prompt_tokens=last_prompt_tokens,
                           attempt_completion_tokens=last_completion_tokens,
                           prompt_tokens=summarizer_prompt_tokens,
                           completion_tokens=summarizer_completion_tokens,
                           total_tokens=(summarizer_prompt_tokens
                                         + summarizer_completion_tokens),
                           summarizer_input_chars=full_input_chars,
                           summarizer_input_chars_capped=total_chars(
                               attempt_input, summarizer_count),
                           input_capped=used_capped_input,
                           summarizer_input_count=len(summarizer_input),
                           boundary=boundary, char_budget=char_budget,
                           summary_max_tokens=summary_max_tokens,
                           summary_reasoning_effort=summary_reasoning_effort,
                           **budget_fields)
            if attempt == 2:
                logger.warning("context.summary.invalid %s falling back to compact_observations", exc)
                return compact_observations(messages, budget=char_budget,
                                            exempt_tools=exempt_tools,
                                            echo_reasoning=count)
            logger.warning("context.summary.invalid %s retrying (%d/2)",
                           exc, attempt + 1)
    summary_msg = runtime_user_message(SUMMARY_PREFIX + summary, kind="summary")
    view = leading + [summary_msg] + tail
    if trace is not None:
        trace.emit("context.llm_summary.yield", iteration,
                   summary=summary,
                   summarizer_input_count=len(summarizer_input),
                   input_capped=used_capped_input,
                   boundary=boundary, char_budget=char_budget,
                   finish_reason=last_finish_reason,
                   reasoning_chars=last_reasoning_chars,
                   summary_reasoning_effort=summary_reasoning_effort,
                   attempt_prompt_tokens=last_prompt_tokens,
                   attempt_completion_tokens=last_completion_tokens,
                   prompt_tokens=summarizer_prompt_tokens,
                   completion_tokens=summarizer_completion_tokens,
                   total_tokens=(summarizer_prompt_tokens
                                 + summarizer_completion_tokens),
                   **budget_fields)
    return view


__all__ = [
    "SUMMARY_PREFIX", "SUMMARIZER_INSTRUCTION",
    "coverage_boundary", "extract_summary", "summarize_history",
]
