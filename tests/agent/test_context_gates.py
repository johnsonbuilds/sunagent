"""Context-management gate tests: token metering, incremental
summarization, and the context-window hard gate."""

from __future__ import annotations

import unittest
from typing import Any

from agent_runtime.agent.llm_request import chat_with_recovery
from agent_runtime.agent.context import (
    DEFAULT_SUMMARY_MAX_TOKENS,
    SUMMARY_PREFIX,
    ViewBudget,
    anchor_chars_per_token,
    view_size,
    apply_context_strategy,
    coverage_boundary,
    extract_summary,
    summarize_history,
)
from agent_runtime.agent.runtime_message import runtime_user_message
from agent_runtime.agent.turn_history import Conversation, TurnHistory
from agent_runtime.harness import HarnessSpec, ContextGenome, from_dict
from agent_runtime.providers.llm import ContextWindowExceededError
from agent_runtime.runtime_config import EndpointFacts, RuntimeConfig

_RUNTIME = RuntimeConfig(model="m", base_url=None)


def build_rounds(rounds: int, tool_chars: int = 100,
                 mid_users: list[str] | None = None) -> list[dict[str, Any]]:
    """system + task, then N (assistant tool_call, tool result) rounds,
    with optional verbatim user messages interleaved before each round."""
    messages: list[dict[str, Any]] = [
        {"role": "system", "content": "sys"},
        {"role": "user", "content": "do the task"},
    ]
    users = list(mid_users or [])
    for index in range(rounds):
        # Mid-users start at round 1: round 0 is leading territory (the
        # original task plus any early user text is preserved whole).
        if index >= 1 and index - 1 < len(users):
            messages.append({"role": "user", "content": users[index - 1]})
        messages.append({
            "role": "assistant", "content": "",
            "tool_calls": [{
                "id": f"call-{index}", "type": "function",
                "function": {"name": "run_command", "arguments": "{}"},
            }],
        })
        messages.append({
            "role": "tool", "tool_call_id": f"call-{index}",
            "content": "x" * tool_chars,
        })
    return messages


def valid_summary(marker: str = "SNAP") -> str:
    return (
        "# Agent Context Snapshot\n\n"
        "## 1. Work State\n"
        "### Completed\n"
        f"- {marker}\n\n"
        "## 2. Next Move\n"
        "- continue\n\n"
        "## 3. Working Context & Anchors\n"
        "- **Relevant Files**: none\n\n"
        "## 4. Open Questions\n"
        "- (none)"
    )


def make_history(messages: list[dict[str, Any]], *,
                 summarizer: Any = None,
                 echo_reasoning: bool = True) -> TurnHistory:
    """A TurnHistory over a fresh conversation seeded with ``messages``."""
    conversation = Conversation()
    conversation.messages.extend(messages)
    return TurnHistory(conversation, summarizer=summarizer,
                       endpoint=EndpointFacts(echo_reasoning=echo_reasoning))


class FakeSummaryLLM:
    def __init__(self, summary: str | None = None,
                 *, error: Exception | None = None) -> None:
        self.error = error
        self.call_count = 0
        self.last_messages: list[dict[str, Any]] = []
        self.last_request_kwargs: dict[str, Any] = {}
        self.summary = summary if summary is not None else valid_summary()

    async def chat(self, messages: list[dict[str, Any]],
                   tools: list[dict[str, Any]] | None = None,
                   **request_kwargs: Any) -> dict[str, Any]:
        self.call_count += 1
        self.last_messages = list(messages)
        self.last_request_kwargs = dict(request_kwargs)
        if self.error is not None:
            raise self.error
        return {"content": self.summary, "tool_calls": []}


class ViewSizeTests(unittest.TestCase):
    def test_chars_unit_counts_characters(self) -> None:
        messages = build_rounds(2, tool_chars=50)
        from agent_runtime.agent.context import total_chars
        self.assertEqual(view_size(messages, False, "chars", None),
                         total_chars(messages, False))

    def test_no_anchor_estimates_by_ratio(self) -> None:
        messages = build_rounds(2, tool_chars=50)
        view_chars = view_size(messages, False, "chars", None)
        estimated = view_size(messages, False, "tokens", None)
        self.assertAlmostEqual(estimated, view_chars / 4, delta=1)

    def test_anchor_measures_below_and_estimates_above(self) -> None:
        messages = build_rounds(4, tool_chars=1_000)
        view_chars = view_size(messages, False, "chars", None)
        anchor = (5_000, len(messages), view_chars)  # fully measured
        self.assertEqual(view_size(messages, False, "tokens", anchor), 5_000)
        # grow the view: only the tail is estimated, at the anchor ratio
        grown = messages + build_rounds(1, tool_chars=400)[2:]
        tail_chars = view_size(grown[len(messages):], False, "chars", None)
        expected = 5_000 + int(tail_chars * 5_000 / view_chars)
        self.assertEqual(view_size(grown, False, "tokens", anchor), expected)

    def test_anchor_ratio_helper(self) -> None:
        self.assertEqual(anchor_chars_per_token(None), 4.0)
        self.assertAlmostEqual(anchor_chars_per_token((100, 5, 500)), 5.0)
        self.assertEqual(anchor_chars_per_token((0, 5, 0)), 4.0)


class ViewBudgetTests(unittest.TestCase):
    """The one valuation object every budget decision reads."""

    def test_for_context_reads_the_genome_knobs(self) -> None:
        budget = ViewBudget.for_context(
            ContextGenome(budget_unit="tokens", context_budget=60_000),
            anchor=(100, 2, 400), echo_reasoning=False)

        self.assertEqual((budget.limit, budget.unit), (60_000, "tokens"))
        self.assertEqual(budget.anchor, (100, 2, 400))
        self.assertFalse(budget.echo_reasoning)

    def test_limit_derives_from_the_declared_window(self) -> None:
        budget = ViewBudget.for_context(
            ContextGenome(budget_unit="tokens"),
            context_window=1_000_000, max_output=128_000,
            window_declared=True)

        # (1M - 128k) * 0.7: the output reserve keeps the formula valid.
        self.assertEqual(budget.limit, 610_400)
        self.assertEqual((budget.context_window, budget.max_output),
                         (1_000_000, 128_000))
        self.assertEqual((budget.source, budget.window_declared),
                         ("window", True))

    def test_small_window_derives_a_smaller_limit(self) -> None:
        budget = ViewBudget.for_context(
            ContextGenome(budget_unit="tokens"),
            context_window=128_000, max_output=16_000)

        self.assertEqual(budget.limit, 78_400)
        self.assertFalse(budget.window_declared)

    def test_undeclared_window_falls_back_to_the_default(self) -> None:
        budget = ViewBudget.for_context(ContextGenome(budget_unit="tokens"))

        self.assertEqual(budget.limit, 610_400)
        self.assertEqual(budget.source, "window")
        self.assertFalse(budget.window_declared)

    def test_explicit_gene_overrides_the_derived_limit(self) -> None:
        budget = ViewBudget.for_context(
            ContextGenome(budget_unit="tokens", context_budget=60_000),
            context_window=1_000_000, max_output=128_000)

        self.assertEqual((budget.limit, budget.source), (60_000, "explicit"))

    def test_echo_policy_decides_whether_reasoning_is_sized(self) -> None:
        messages = [{"role": "assistant", "content": "x" * 10,
                     "reasoning_content": "r" * 90}]
        on = ViewBudget(limit=1, echo_reasoning=True)
        off = ViewBudget(limit=1, echo_reasoning=False)

        self.assertEqual((on.chars(messages), off.chars(messages)), (100, 10))
        self.assertEqual((on.size(messages), off.size(messages)), (100, 10))

    def test_char_limit_converts_a_token_budget_through_the_anchor(self) -> None:
        budget = ViewBudget(limit=1_000, unit="tokens",
                            anchor=(100, 5, 500))  # 5 chars per token

        self.assertAlmostEqual(budget.chars_per_token, 5.0)
        self.assertEqual(budget.char_limit, 5_000)
        self.assertEqual(ViewBudget(limit=1_000).char_limit, 1_000)

    def test_adjustments_return_new_values(self) -> None:
        budget = ViewBudget(limit=100, anchor=(1, 1, 4), echo_reasoning=True)

        self.assertEqual(budget.with_limit(10).limit, 10)
        self.assertEqual(budget.with_anchor(None).anchor, None)
        self.assertEqual(budget.limit, 100)


class IncrementalSummaryTests(unittest.IsolatedAsyncioTestCase):
    async def test_boundary_limits_summarizer_input(self) -> None:
        messages = build_rounds(6, tool_chars=1_000)
        llm = FakeSummaryLLM()
        boundary = len(messages) - 8  # two rounds summarized, two kept as tail
        await summarize_history(messages, budget=1, tail_rounds=2,
                                boundary=boundary,
                                previous_summary=valid_summary("OLD"),
                                llm=llm)
        # the summarizer sees the previous snapshot plus only the new
        # segment (the tail rounds are excluded from its input)
        fed = llm.last_messages
        self.assertTrue(any(str(m.get("content", "")).startswith(SUMMARY_PREFIX)
                            for m in fed))
        self.assertLess(len(fed), len(messages))

    async def test_previous_summary_is_integrated_not_replaced(self) -> None:
        messages = build_rounds(4, tool_chars=1_000)
        llm = FakeSummaryLLM()
        result = await summarize_history(messages, budget=1, tail_rounds=1,
                                         boundary=len(messages) - 4,
                                         previous_summary=valid_summary("OLD"),
                                         llm=llm)
        contents = [str(m.get("content", "")) for m in result]
        summary = next(c for c in contents if c.startswith(SUMMARY_PREFIX))
        self.assertIn("SNAP", summary)

    async def test_max_tokens_requested(self) -> None:
        messages = build_rounds(6, tool_chars=1_000)
        llm = FakeSummaryLLM()
        await summarize_history(messages, budget=1, tail_rounds=2,
                                summary_max_tokens=512, llm=llm)
        self.assertEqual(llm.last_request_kwargs.get("max_tokens"), 512)

    async def test_oversized_summary_falls_back(self) -> None:
        messages = build_rounds(6, tool_chars=1_000)
        llm = FakeSummaryLLM(summary="z" * (DEFAULT_SUMMARY_MAX_TOKENS * 6 + 1))
        result = await summarize_history(messages, budget=1, tail_rounds=2,
                                         llm=llm)
        # invalid (oversized) summary -> deterministic compaction fallback:
        # no summary message in the view, old tool outputs truncated
        self.assertFalse(any(
            str(m.get("content", "")).startswith(SUMMARY_PREFIX)
            for m in result))


class HardGateRecoveryTests(unittest.IsolatedAsyncioTestCase):
    def _spec(self, strategy: str = "compact_observations") -> HarnessSpec:
        return from_dict({
            "context": {"strategy": strategy, "context_budget": 10 ** 9},
            "recovery": {"llm_errors": {
                "context_window": {"max_retries": 2, "backoff": "none"},
            }},
        })

    async def test_context_window_error_shrinks_and_resends(self) -> None:
        spec = self._spec()
        sizes: list[int] = []

        class FlakyLLM:
            async def chat(self, messages, tools=None, **kwargs):
                sizes.append(sum(len(str(m.get("content", "")))
                                 for m in messages))
                if len(sizes) == 1:
                    raise ContextWindowExceededError("maximum context length")
                return {"content": "ok", "tool_calls": []}

        history = make_history(build_rounds(10, tool_chars=5_000))

        response = await chat_with_recovery(
            FlakyLLM(), history, None, 1, spec, runtime=_RUNTIME)
        self.assertEqual(response["content"], "ok")
        self.assertEqual(len(sizes), 2)
        self.assertLess(sizes[1], sizes[0])  # resent a compacted view

    async def test_a_second_overflow_resends_the_second_compaction(self) -> None:
        """Retry N must see retry N-1's compaction, not the original view.

        The old hook copied the rebuilt view into the *first* attempt's
        list. ``refresh_view`` rebinds, so the second compaction landed in
        a list nobody sent, and the third request replayed the request the
        provider had already rejected — with ``max_retries: 2`` that is a
        silent no-op retry.
        """
        spec = self._spec()
        sizes: list[int] = []

        class OverflowTwiceLLM:
            async def chat(self, messages, tools=None, **kwargs):
                sizes.append(sum(len(str(m.get("content", "")))
                                 for m in messages))
                if len(sizes) <= 2:
                    raise ContextWindowExceededError("context window")
                return {"content": "ok", "tool_calls": []}

        history = make_history(build_rounds(10, tool_chars=5_000))

        response = await chat_with_recovery(
            OverflowTwiceLLM(), history, None, 1, spec, runtime=_RUNTIME)
        self.assertEqual(response["content"], "ok")
        self.assertEqual(len(sizes), 3)
        self.assertLess(sizes[1], sizes[0])
        self.assertLess(sizes[2], sizes[1])  # strictly: a fresh compaction

    async def test_unshrinkable_view_propagates_without_burning_retries(
            self) -> None:
        spec = self._spec(strategy="full_history")
        attempts: list[int] = []

        class OverflowLLM:
            async def chat(self, messages, tools=None, **kwargs):
                attempts.append(len(messages))
                raise ContextWindowExceededError("context window")

        history = make_history(build_rounds(4, tool_chars=5_000))

        with self.assertRaises(ContextWindowExceededError):
            await chat_with_recovery(OverflowLLM(), history, None, 1, spec,
                                     runtime=_RUNTIME)
        # No shrink, no resend: one attempt, not one per allowed retry.
        self.assertEqual(len(attempts), 1)


class CompactionStallTests(unittest.IsolatedAsyncioTestCase):
    """A compaction that cannot get under the limit must not be retried."""

    async def test_stalled_compaction_is_skipped_and_reported(self) -> None:
        # A snapshot larger than the budget: compaction runs, the view stays
        # over the limit, and retrying would rewrite the same oversized block.
        oversized = valid_summary() + "\n" + "y" * 2_000
        llm = FakeSummaryLLM(summary=oversized)
        history = make_history(build_rounds(4, tool_chars=1_000),
                               summarizer=llm)
        genome = ContextGenome(strategy="llm_summary", context_budget=1_000,
                               summary_tail_rounds=1)
        trace = _RecordingTrace()

        await history.refresh_view(genome, trace=trace)
        self.assertEqual(llm.call_count, 1)
        self.assertIsNotNone(history._compacted_at_size)

        # Grow the view back to at least the size the stalled pass started
        # from: nothing has changed, so the next refresh must not re-summarize.
        for message in build_rounds(4, tool_chars=1_000)[2:]:
            history.append(message)
        await history.refresh_view(genome, trace=trace)

        self.assertEqual(llm.call_count, 1)
        self.assertIn("context.compaction.stalled",
                      [name for name, _ in trace.events])

    async def test_view_exactly_at_the_limit_is_not_stalled(self) -> None:
        # ``view.py`` compacts only when size > limit, so a view sitting
        # exactly on the limit must not be reported as a stalled compaction.
        messages = build_rounds(4, tool_chars=1_000)
        limit = view_size(messages, True, "chars", None)
        history = make_history(messages, summarizer=FakeSummaryLLM())
        genome = ContextGenome(strategy="llm_summary", context_budget=limit,
                               summary_tail_rounds=1)
        trace = _RecordingTrace()

        await history.refresh_view(genome, trace=trace)
        await history.refresh_view(genome, trace=trace)

        self.assertNotIn("context.compaction.stalled",
                         [name for name, _ in trace.events])

    async def test_forced_budget_bypasses_the_stall_guard(self) -> None:
        # The hard gate knows the provider rejected the view: it must be able
        # to shrink even when the last compaction stalled.
        oversized = valid_summary() + "\n" + "y" * 2_000
        llm = FakeSummaryLLM(summary=oversized)
        history = make_history(build_rounds(4, tool_chars=1_000),
                               summarizer=llm)
        genome = ContextGenome(strategy="llm_summary", context_budget=1_000,
                               summary_tail_rounds=1)

        await history.refresh_view(genome)
        for message in build_rounds(4, tool_chars=1_000)[2:]:
            history.append(message)
        await history.refresh_view(genome, force_budget=500)

        self.assertEqual(llm.call_count, 2)


class _RecordingTrace:
    def __init__(self) -> None:
        self.events: list[tuple[str, dict]] = []

    def emit(self, event_type: str, iteration: int = 0, **data) -> None:
        self.events.append((event_type, data))


class TurnHistoryAnchorTests(unittest.IsolatedAsyncioTestCase):
    async def test_record_usage_and_boundary(self) -> None:
        conversation = Conversation()
        conversation.messages.extend(build_rounds(3, tool_chars=50))
        llm = FakeSummaryLLM()
        history = TurnHistory(conversation, summarizer=llm,
                              endpoint=EndpointFacts(echo_reasoning=True))
        history.record_usage(5_000)
        anchor = history.usage_anchor
        assert anchor is not None
        tokens, view_len, view_chars = anchor
        self.assertEqual((tokens, view_len), (5_000, len(history.view)))
        self.assertGreater(view_chars, 0)

        # A summary-producing refresh moves the boundary forward
        genome = ContextGenome(strategy="llm_summary", context_budget=1,
                              summary_tail_rounds=1)
        await history.refresh_view(genome)
        self.assertGreater(history._summary_boundary, 0)


class RetrievalExemptionTests(unittest.TestCase):
    def _mixed_rounds(self, rounds: int, tool_chars: int = 1_000) -> list[dict[str, Any]]:
        """system + task, then alternating grep_search / run_command rounds."""
        out = [{"role": "system", "content": "sys"},
               {"role": "user", "content": "do the task"}]
        for i in range(rounds):
            tool = "grep_search" if i % 2 == 0 else "run_command"
            out.append({"role": "assistant", "content": "",
                        "tool_calls": [{"id": f"c{i}", "type": "function",
                                        "function": {"name": tool, "arguments": "{}"}}]})
            out.append({"role": "tool", "tool_call_id": f"c{i}",
                        "content": (f"src/app.py:{40 + i}: def handler" + "x" * tool_chars)})
        return out

    def test_exempt_survives_pass1_nonexempt_folds(self) -> None:
        from agent_runtime.agent.context import compact_observations, DEFAULT_HEAD_CHARS
        messages = self._mixed_rounds(12, tool_chars=1_000)
        # Budget just above what pass-1 folding of the non-exempt rounds
        # achieves, so passes 2/3 stay out of the picture.
        view = compact_observations(messages, budget=10_000,
                                    window_rounds=4, exempt_tools=("grep_search",))
        tool_contents = {m["tool_call_id"]: str(m.get("content", ""))
                         for m in view if m.get("role") == "tool"}
        # Exempt grep output survives verbatim, un-truncated.
        self.assertIn("src/app.py:40: def handler", tool_contents["c0"])
        self.assertTrue(tool_contents["c0"].endswith("x" * 1000))
        # Non-exempt run_command output folds: the compaction banner
        # (~180 chars) plus the head_chars excerpt.
        self.assertIn("[observation compacted", tool_contents["c1"])
        self.assertLess(len(tool_contents["c1"]), DEFAULT_HEAD_CHARS + 200)

    def test_exempt_folds_under_hard_budget_pressure(self) -> None:
        from agent_runtime.agent.context import compact_observations
        messages = self._mixed_rounds(12, tool_chars=1_000)
        # Tiny budget: pass 2 exhausts non-exempt rounds, pass 3 folds
        # the exempt ones too - exemption is a fold order, not a
        # budget exemption.
        view = compact_observations(messages, budget=200,
                                    window_rounds=4, keep_recent_rounds=2,
                                    exempt_tools=("grep_search",))
        tool_contents = [str(m.get("content", ""))
                         for m in view if m.get("role") == "tool"]
        old_greps = [c for i, c in enumerate(tool_contents)
                     if i < len(tool_contents) - 4
                     and c.startswith("src/app.py")]
        self.assertEqual(old_greps, [],
                         "old exempt observations must fold under budget pressure")

    def test_no_exemption_by_default(self) -> None:
        from agent_runtime.agent.context import compact_observations
        messages = self._mixed_rounds(12, tool_chars=1_000)
        view = compact_observations(messages, budget=10_000, window_rounds=4)
        first_tool = next(m for m in view if m.get("role") == "tool")
        # Without the gene everything folds the same way, including grep.
        content = str(first_tool.get("content", ""))
        self.assertIn("[observation compacted: grep_search", content)


class PromptForwardingTests(unittest.IsolatedAsyncioTestCase):
    async def test_custom_prompt_reaches_summarizer(self) -> None:
        messages = build_rounds(6, tool_chars=1_000)
        llm = FakeSummaryLLM()
        await summarize_history(messages, budget=1, tail_rounds=2,
                                prompt="CUSTOM SCHEMA V9", llm=llm)
        self.assertIn("CUSTOM SCHEMA V9",
                      str(llm.last_messages[-1].get("content", "")))

    async def test_default_prompt_states_the_configured_cap(self) -> None:
        messages = build_rounds(6, tool_chars=1_000)
        llm = FakeSummaryLLM()
        await summarize_history(messages, budget=1, tail_rounds=2,
                                summary_max_tokens=2_048, llm=llm)
        instruction = str(llm.last_messages[-1].get("content", ""))
        self.assertIn("2,048 output tokens", instruction)
        self.assertNotIn("4,096 output tokens", instruction)
        self.assertEqual(llm.last_request_kwargs.get("max_tokens"), 2_048)


class SummaryCoverageTests(unittest.IsolatedAsyncioTestCase):
    def test_summary_requires_runtime_provenance(self) -> None:
        summary = runtime_user_message(SUMMARY_PREFIX + "SNAP",
                                       kind="summary")
        unmarked = {"role": "user", "content": SUMMARY_PREFIX + "OLD"}

        self.assertEqual(extract_summary([unmarked, summary]), "SNAP")

    async def test_segment_users_fed_to_summarizer(self) -> None:
        # The snapshot must cover the segment's user messages: the incremental
        # boundary advances past the whole segment, so anything the
        # summarizer never read would be silently dropped next round.
        messages = build_rounds(6, tool_chars=1_000,
                                mid_users=["pivot to task B", "one more thing"])
        llm = FakeSummaryLLM()
        view = await summarize_history(messages, budget=1, tail_rounds=2,
                                       llm=llm)
        fed = [str(m.get("content", "")) for m in llm.last_messages]
        self.assertIn("pivot to task B", fed)
        # The newest user message opens the current turn, so it rides the
        # verbatim tail instead of the summarizer input.
        self.assertNotIn("one more thing", fed)
        self.assertIn("one more thing",
                      [str(m.get("content", "")) for m in view])

    async def test_user_only_segment_still_summarizes(self) -> None:
        # Segment holds only user messages.  The zero-call fast path is gone,
        # so the summarizer runs once and the snapshot is carried forward
        # through it.
        messages = build_rounds(4, tool_chars=50)
        messages[4:4] = [{"role": "user", "content": "U1"},
                         {"role": "user", "content": "U2"}]
        llm = FakeSummaryLLM()
        view = await summarize_history(messages, budget=1, tail_rounds=2,
                                       boundary=4,
                                       previous_summary=valid_summary("OLD"),
                                       llm=llm)
        self.assertEqual(llm.call_count, 1)
        fed = [str(m.get("content", "")) for m in llm.last_messages]
        self.assertIn("U1", fed)
        contents = [str(m.get("content", "")) for m in view]
        self.assertTrue(any(c.startswith(SUMMARY_PREFIX) for c in contents))


def build_turns(turns: int, rounds_per_turn: int = 2,
                tool_chars: int = 100) -> list[dict[str, Any]]:
    """system + task, then ``turns`` real user turns of tool rounds."""
    messages: list[dict[str, Any]] = [
        {"role": "system", "content": "sys"},
        {"role": "user", "content": "task 0"},
    ]
    for turn in range(turns):
        if turn:
            messages.append({"role": "user", "content": f"task {turn}"})
        for index in range(rounds_per_turn):
            messages.append({
                "role": "assistant", "content": "",
                "tool_calls": [{
                    "id": f"call-{turn}-{index}", "type": "function",
                    "function": {"name": "run_command", "arguments": "{}"},
                }],
            })
            messages.append({
                "role": "tool", "tool_call_id": f"call-{turn}-{index}",
                "content": "x" * tool_chars,
            })
    return messages


class TailStartTests(unittest.IsolatedAsyncioTestCase):
    async def test_tail_starts_at_the_current_turn_user(self) -> None:
        messages = build_turns(3)
        llm = FakeSummaryLLM()
        view = await summarize_history(messages, budget=1, tail_rounds=2,
                                       llm=llm)
        # leading is system + round-0 task, then the snapshot, then the tail.
        self.assertEqual(view[0]["content"], "sys")
        self.assertEqual(view[1]["content"], "task 0")
        self.assertTrue(str(view[2]["content"]).startswith(SUMMARY_PREFIX))
        self.assertEqual(view[3]["role"], "user")
        self.assertEqual(view[3]["content"], "task 2")

    async def test_single_turn_tail_does_not_swallow_the_task(self) -> None:
        messages = build_rounds(6, tool_chars=100)
        llm = FakeSummaryLLM()
        view = await summarize_history(messages, budget=1, tail_rounds=2,
                                       llm=llm)
        # ``starts[0]`` is a hard lower bound: the round-0 task stays in
        # ``leading`` and the tail still begins at an assistant message.
        self.assertLess(len(view), len(messages))
        self.assertEqual(view[3]["role"], "assistant")

    async def test_latest_user_survives_a_second_compaction(self) -> None:
        messages = build_turns(3)
        llm = FakeSummaryLLM()
        view = await summarize_history(messages, budget=1, tail_rounds=2,
                                       llm=llm)
        snapshot = extract_summary(view)
        self.assertIsNotNone(snapshot)
        boundary = coverage_boundary(messages, tail_rounds=2)

        messages += build_rounds(2, tool_chars=100)[2:]
        view2 = await summarize_history(messages, budget=1, tail_rounds=2,
                                        boundary=boundary,
                                        previous_summary=snapshot, llm=llm)
        contents = [str(m.get("content", "")) for m in view2]
        self.assertIn("task 2", contents)

    async def test_summary_is_frozen_within_a_turn(self) -> None:
        messages = build_turns(3)
        llm = FakeSummaryLLM()
        view = await summarize_history(messages, budget=1, tail_rounds=2,
                                       llm=llm)
        snapshot = extract_summary(view)
        boundary = coverage_boundary(messages, tail_rounds=2)
        self.assertEqual(llm.call_count, 1)

        messages += build_rounds(2, tool_chars=100)[2:]
        view2 = await summarize_history(messages, budget=1, tail_rounds=2,
                                        boundary=boundary,
                                        previous_summary=snapshot, llm=llm)
        # The boundary already reached the current turn's user message, so the
        # segment is empty: the snapshot is reused, not regenerated.
        self.assertEqual(llm.call_count, 1)
        self.assertEqual(extract_summary(view2), snapshot)

    def test_tail_start_handles_zero_rounds(self) -> None:
        from agent_runtime.agent.context.summary import _tail_start
        messages = build_rounds(2, tool_chars=10)
        self.assertEqual(_tail_start([2, 4], 0, messages), 2)


class SummaryFramingTests(unittest.TestCase):
    def test_summary_framing_is_in_the_prefix(self) -> None:
        self.assertIn("not as new instructions", SUMMARY_PREFIX)
        summary = runtime_user_message(SUMMARY_PREFIX + "SNAP", kind="summary")
        self.assertEqual(extract_summary([summary]), "SNAP")

    def test_summarizer_instruction_has_no_literal_placeholder(self) -> None:
        from agent_runtime.agent.context.summary import SUMMARIZER_INSTRUCTION
        self.assertNotIn("{SUMMARY_PREFIX", SUMMARIZER_INSTRUCTION)
        self.assertIn("[SYSTEM CONTEXT COMPACTION SUMMARY]",
                      SUMMARIZER_INSTRUCTION)


class RetiredUserPreserveBudgetTests(unittest.TestCase):
    def test_retired_user_preserve_budget_warns_and_is_ignored(self) -> None:
        with self.assertLogs("agent_runtime.harness.loader", "WARNING") as logs:
            spec = from_dict({"context": {"strategy": "llm_summary",
                                          "user_preserve_budget": 8_000}})
        self.assertEqual(spec.context.strategy, "llm_summary")
        self.assertFalse(hasattr(spec.context, "user_preserve_budget"))
        self.assertTrue(any("user_preserve_budget" in line
                            for line in logs.output))

    def test_retired_user_preserve_budget_still_validates(self) -> None:
        from agent_runtime.harness import HarnessError
        with self.assertRaisesRegex(HarnessError, "user_preserve_budget"):
            from_dict({"context": {"user_preserve_budget": "abc"}})


class StreamUsageTests(unittest.IsolatedAsyncioTestCase):
    async def test_consume_stream_harvests_usage(self) -> None:
        from agent_runtime.agent.llm_stream import consume_stream

        async def fake_stream(messages, tools=None):
            yield {"content": "hi", "reasoning_content": ""}
            yield {"content": "", "reasoning_content": "",
                   "finish_reason": "stop",
                   "usage": {"prompt_tokens": 123, "completion_tokens": 4}}

        class FakeStreamLLM:
            def stream(self, messages, tools=None):
                return fake_stream(messages, tools)

        response = await consume_stream(FakeStreamLLM(), [], None, 1,
                                        runtime=_RUNTIME)
        self.assertEqual(response["usage"]["prompt_tokens"], 123)
        self.assertEqual(response["usage"]["completion_tokens"], 4)


class OverflowClassifierTests(unittest.TestCase):
    def test_specific_markers_match(self) -> None:
        from agent_runtime.providers.llm import _looks_like_context_overflow as f
        self.assertTrue(f(RuntimeError("This model's maximum context length "
                                       "is 128000 tokens")))
        self.assertTrue(f(RuntimeError("prompt is too long")))

    def test_generic_marker_needs_companion(self) -> None:
        from agent_runtime.providers.llm import _looks_like_context_overflow as f
        self.assertTrue(f(RuntimeError("Input tokens exceed the context "
                                       "window limit")))
        self.assertFalse(f(RuntimeError("invalid context window parameter")))
        self.assertFalse(f(RuntimeError("quota: too many tokens this month")))

    def test_unrelated_errors_no_match(self) -> None:
        from agent_runtime.providers.llm import _looks_like_context_overflow as f
        self.assertFalse(f(RuntimeError("rate limit exceeded, retry later")))
        self.assertFalse(f(RuntimeError("connection reset by peer")))


class AnchorLifecycleTests(unittest.IsolatedAsyncioTestCase):
    async def test_anchor_cleared_on_compaction(self) -> None:
        # The anchor measures the pre-compaction mix; carrying it onto a
        # summary-heavy view would drift worse than the default ratio, so
        # refresh drops it until the next billed response re-anchors.
        conversation = Conversation()
        conversation.messages.extend(build_rounds(3, tool_chars=5_000))
        history = TurnHistory(conversation, endpoint=EndpointFacts(echo_reasoning=True))
        history.record_usage(5_000)
        self.assertIsNotNone(history.usage_anchor)
        genome = ContextGenome(strategy="compact_observations",
                              context_budget=1)
        await history.refresh_view(genome)
        self.assertNotEqual(history.view, conversation.messages)
        self.assertIsNone(history.usage_anchor)

    async def test_anchor_kept_without_compaction(self) -> None:
        conversation = Conversation()
        conversation.messages.extend(build_rounds(1, tool_chars=10))
        history = TurnHistory(conversation, endpoint=EndpointFacts(echo_reasoning=True))
        history.record_usage(5_000)
        genome = ContextGenome(strategy="compact_observations",
                              context_budget=10 ** 9)
        await history.refresh_view(genome)
        self.assertIsNotNone(history.usage_anchor)

    async def test_anchor_survives_identical_turn_fold_rebuild(self) -> None:
        # turn_fold returns a fresh list on every refresh. If its content is
        # unchanged, the measured request mix is unchanged too, so the
        # anchor must survive instead of being dropped by identity.
        messages = [
            {"role": "system", "content": "sys"},
            {"role": "user", "content": "task1"},
            {"role": "assistant", "content": "final1"},
            {"role": "user", "content": "task2"},
        ]
        history = make_history(messages)
        genome = ContextGenome(strategy="turn_fold")
        await history.refresh_view(genome)
        history.record_usage(100)
        anchor = history.usage_anchor
        self.assertIsNotNone(anchor)

        await history.refresh_view(genome)

        self.assertEqual(history.usage_anchor, anchor)


class ForceBudgetTests(unittest.IsolatedAsyncioTestCase):
    async def test_no_shrink_falls_back_to_compact(self) -> None:
        # Working view already tiny; the summary path can only grow it, so
        # the hard-gate fallback must kick in (deterministic compaction,
        # no summary marker) instead of reporting illusory progress.
        messages = build_rounds(6, tool_chars=1_000)
        llm = FakeSummaryLLM()
        result = await apply_context_strategy(
            messages,
            ContextGenome(strategy="llm_summary",
                         context_budget=10 ** 9),
            compact_messages=messages[:2], force_budget=1,
            budget=ViewBudget(limit=10 ** 9), summarizer=llm)
        self.assertFalse(any(
            str(m.get("content", "")).startswith(SUMMARY_PREFIX)
            for m in result))


class SummarizerObservabilityTests(unittest.IsolatedAsyncioTestCase):
    def _history(self, rounds: int = 6) -> list[dict[str, Any]]:
        return build_rounds(rounds, tool_chars=1_000)

    async def test_llm_error_emits_error_event(self) -> None:
        class BrokenLLM:
            async def chat(self, messages, tools=None, **kwargs):
                raise RuntimeError("429 rate limit exceeded")

        events: list[tuple] = []

        class FakeTrace:
            def emit(self, *args, **kwargs):
                events.append((args, kwargs))

        result = await summarize_history(
            self._history(), budget=1, tail_rounds=2,
            trace=FakeTrace(), iteration=9, llm=BrokenLLM())
        # deterministic fallback keeps the turn viable ...
        self.assertFalse(any(
            str(m.get("content", "")).startswith(SUMMARY_PREFIX)
            for m in result))
        # ... and the cause is on the trace with the input scale.
        kinds = [a[0] for a, _ in events]
        self.assertIn("context.llm_summary.error", kinds)
        args, payload = next((a, k) for a, k in events
                             if a[0] == "context.llm_summary.error")
        self.assertIn("429", payload["error"])
        self.assertEqual(payload["error_type"], "RuntimeError")
        self.assertEqual(args[1], 9)
        self.assertGreater(payload["summarizer_input_count"], 0)
        self.assertGreater(payload["summarizer_input_chars"], 0)

    async def test_invalid_summary_emits_invalid_event(self) -> None:
        llm = FakeSummaryLLM(summary="no sections here")
        events: list[tuple] = []

        class FakeTrace:
            def emit(self, *args, **kwargs):
                events.append((args, kwargs))

        result = await summarize_history(
            self._history(), budget=1, tail_rounds=2,
            trace=FakeTrace(), iteration=9, llm=llm)
        self.assertFalse(any(
            str(m.get("content", "")).startswith(SUMMARY_PREFIX)
            for m in result))
        kinds = [a[0] for a, _ in events]
        self.assertIn("context.llm_summary.invalid", kinds)
        payload = next(k for a, k in events
                       if a[0] == "context.llm_summary.invalid")
        self.assertIn("missing required section", payload["reason"])
        self.assertEqual(payload["summary_chars"], len("no sections here"))

    async def test_invalid_then_valid_recovers_on_retry(self) -> None:
        class FlakyLLM:
            def __init__(self) -> None:
                self.calls = 0

            async def chat(self, messages, tools=None, **kwargs):
                self.calls += 1
                if self.calls == 1:
                    return {"content": "no sections here", "tool_calls": []}
                return {"content": valid_summary("RECOVERED"),
                        "tool_calls": []}

        llm = FlakyLLM()
        events: list[tuple] = []

        class FakeTrace:
            def emit(self, *args, **kwargs):
                events.append((args, kwargs))

        result = await summarize_history(
            self._history(), budget=1, tail_rounds=2,
            trace=FakeTrace(), iteration=9, llm=llm)
        self.assertEqual(llm.calls, 2)
        contents = [str(m.get("content", "")) for m in result]
        self.assertTrue(any(c.startswith(SUMMARY_PREFIX) and "RECOVERED" in c
                            for c in contents))
        kinds = [a[0] for a, _ in events]
        self.assertIn("context.llm_summary.invalid", kinds)
        self.assertIn("context.llm_summary.yield", kinds)
        _, payload = next((a, k) for a, k in events
                          if a[0] == "context.llm_summary.invalid")
        self.assertEqual(payload["attempt"], 1)

    async def test_double_invalid_falls_back(self) -> None:
        llm = FakeSummaryLLM(summary="no sections here")
        events: list[tuple] = []

        class FakeTrace:
            def emit(self, *args, **kwargs):
                events.append((args, kwargs))

        result = await summarize_history(
            self._history(), budget=1, tail_rounds=2,
            trace=FakeTrace(), iteration=9, llm=llm)
        self.assertEqual(llm.call_count, 2)
        self.assertFalse(any(
            str(m.get("content", "")).startswith(SUMMARY_PREFIX)
            for m in result))
        attempts = [k["attempt"] for a, k in events
                    if a[0] == "context.llm_summary.invalid"]
        self.assertEqual(attempts, [1, 2])

    async def test_invalid_event_reports_output_diagnostics(self) -> None:
        class CutLLM:
            def __init__(self) -> None:
                self.calls = 0

            async def chat(self, messages, tools=None, **kwargs):
                self.calls += 1
                if self.calls == 1:
                    return {
                        "content": ("# Agent Context Snapshot\n\n"
                                    "## 1. Work State\n- cut here"),
                        "tool_calls": [],
                        "finish_reason": "length",
                        "reasoning_content": "x" * 40,
                        "usage": {"prompt_tokens": 11,
                                  "completion_tokens": 22},
                    }
                return {"content": valid_summary("RECOVERED"),
                        "tool_calls": []}

        events: list[tuple] = []

        class FakeTrace:
            def emit(self, *args, **kwargs):
                events.append((args, kwargs))

        result = await summarize_history(
            self._history(), budget=1, tail_rounds=2,
            trace=FakeTrace(), iteration=9, llm=CutLLM())
        self.assertTrue(any(
            str(m.get("content", "")).startswith(SUMMARY_PREFIX)
            for m in result))
        payload = next(k for a, k in events
                       if a[0] == "context.llm_summary.invalid")
        self.assertEqual(payload["finish_reason"], "length")
        self.assertEqual(payload["reasoning_chars"], 40)
        self.assertEqual(payload["attempt_prompt_tokens"], 11)
        self.assertEqual(payload["attempt_completion_tokens"], 22)
        self.assertIn("- cut here", payload["summary_tail"])
        yield_payload = next(k for a, k in events
                             if a[0] == "context.llm_summary.yield")
        self.assertIsNone(yield_payload["finish_reason"])
        self.assertEqual(yield_payload["reasoning_chars"], 0)

    async def test_usage_sink_receives_this_attempts_tokens(self) -> None:
        class UsageLLM:
            async def chat(self, messages, tools=None, **kwargs):
                return {"content": valid_summary("OK"),
                        "tool_calls": [],
                        "usage": {"prompt_tokens": 7,
                                  "completion_tokens": 3}}

        seen: list[tuple[int, int]] = []

        await summarize_history(
            self._history(), budget=1, tail_rounds=2, iteration=9,
            llm=UsageLLM(), usage_sink=lambda p, c: seen.append((p, c)))

        self.assertEqual(seen, [(7, 3)])

    async def test_retry_uses_capped_input(self) -> None:
        from agent_runtime.agent.context import (
            DEFAULT_SUMMARIZER_INPUT_CAP_CHARS,
        )

        seen_sizes: list[int] = []

        class FlakyLLM:
            async def chat(self, messages, tools=None, **kwargs):
                seen_sizes.append(sum(len(str(m.get("content", "")))
                                      for m in messages))
                if len(seen_sizes) == 1:
                    return {"content": "no sections here", "tool_calls": []}
                return {"content": valid_summary("CAPPED-OK"),
                        "tool_calls": []}

        # Segment well above the cap: attempt 1 reads it whole, attempt 2
        # must read the folded copy.
        messages = build_rounds(30, tool_chars=10_000)
        view = await summarize_history(messages, budget=1, tail_rounds=2,
                                       llm=FlakyLLM())
        self.assertEqual(len(seen_sizes), 2)
        self.assertGreater(seen_sizes[0],
                           DEFAULT_SUMMARIZER_INPUT_CAP_CHARS)
        self.assertLessEqual(seen_sizes[1],
                             DEFAULT_SUMMARIZER_INPUT_CAP_CHARS)
        contents = [str(m.get("content", "")) for m in view]
        self.assertTrue(any(c.startswith(SUMMARY_PREFIX) and "CAPPED-OK" in c
                            for c in contents))

    async def test_success_still_emits_yield_only(self) -> None:
        events: list[tuple] = []

        class FakeTrace:
            def emit(self, *args, **kwargs):
                events.append((args, kwargs))

        await summarize_history(self._history(), budget=1, tail_rounds=2,
                                trace=FakeTrace(), iteration=9,
                                llm=FakeSummaryLLM())
        kinds = [a[0] for a, _ in events]
        self.assertIn("context.llm_summary.yield", kinds)
        self.assertNotIn("context.llm_summary.error", kinds)
        self.assertNotIn("context.llm_summary.invalid", kinds)


class BoundaryChaseTests(unittest.IsolatedAsyncioTestCase):
    """The incremental boundary must not chase len(messages) on no-op refreshes.

    Production freeze (video-processing/tb-v4): refresh runs every iteration,
    and the old prefix-presence check moved the boundary on each one — even
    when the view was already under budget. By the next real compaction the
    boundary sat inside the verbatim tail, the segment came out empty, and
    every later compaction reused the first snapshot byte-identically.
    """

    def _history(self, rounds: int, chars: int = 3000,
                 summarizer: Any = None) -> TurnHistory:
        conversation = Conversation()
        conversation.messages.extend([
            {"role": "system", "content": "sys"},
            {"role": "user", "content": "do the task"},
        ])
        for i in range(rounds):
            conversation.messages.append({
                "role": "assistant", "content": "",
                "tool_calls": [{
                    "id": f"call-{i}", "type": "function",
                    "function": {"name": "run_command", "arguments": "{}"},
                }],
            })
            conversation.messages.append({
                "role": "tool", "tool_call_id": f"call-{i}",
                "content": "x" * chars,
            })
        return TurnHistory(conversation, summarizer=summarizer,
                           endpoint=EndpointFacts(echo_reasoning=True))

    async def test_noop_refreshes_do_not_freeze_next_summary(self) -> None:
        class CountingLLM:
            def __init__(self) -> None:
                self.calls = 0

            async def chat(self, messages, tools=None, **kwargs):
                self.calls += 1
                n = self.calls
                return {"content": valid_summary(f"SNAP-{n}"),
                        "tool_calls": []}

        llm = CountingLLM()
        genome = ContextGenome(strategy="llm_summary", budget_unit="chars",
                              context_budget=20_000)
        history = self._history(16, summarizer=llm)
        # First compaction, like the agent loop: refresh, then work.
        await history.refresh_view(genome)
        self.assertEqual(llm.calls, 1)
        first_boundary = history.summary_boundary
        self.assertGreater(first_boundary, 0)
        # Eleven more iterations, refreshing every time exactly like the
        # loop does: most refreshes are no-ops (view still under budget).
        for i in range(11):
            history.append({
                "role": "assistant", "content": "",
                "tool_calls": [{
                    "id": f"later-{i}", "type": "function",
                    "function": {"name": "run_command",
                                 "arguments": "{}"},
                }],
            })
            history.append({
                "role": "tool", "tool_call_id": f"later-{i}",
                "content": "y" * 3000,
            })
            await history.refresh_view(genome)
        # The growth must have forced genuine re-summarization — a frozen
        # first-snapshot reuse would leave the call count at 1.
        self.assertGreaterEqual(llm.calls, 2)
        self.assertGreater(history.summary_boundary, first_boundary)
        view_text = " ".join(str(m.get("content", ""))
                             for m in history.view)
        self.assertIn(f"SNAP-{llm.calls}", view_text)
        self.assertNotIn("SNAP-1", view_text)


class CrossTurnSummaryTests(unittest.IsolatedAsyncioTestCase):
    """The snapshot and its coverage boundary survive a new turn.

    Without the seed a fresh ``TurnHistory`` restarts at boundary 0 and
    re-summarizes the whole transcript every turn.  With it, the next turn
    reads only the new segment plus the previous snapshot, and a turn that
    adds nothing new makes no summarizer call at all.
    """

    class _CountingLLM:
        """Distinct snapshot per call, so each one counts as a new snapshot."""

        def __init__(self) -> None:
            self.calls = 0
            self.last_messages: list[dict[str, Any]] = []

        async def chat(self, messages: list[dict[str, Any]],
                       tools: list[dict[str, Any]] | None = None,
                       **kwargs: Any) -> dict[str, Any]:
            self.calls += 1
            self.last_messages = list(messages)
            return {"content": valid_summary(f"SNAP-{self.calls}"),
                    "tool_calls": []}

    def _conversation(self, rounds: int, tag: str, start: int = 0) -> Conversation:
        conversation = Conversation()
        conversation.messages.extend(build_rounds(1, tool_chars=10))
        for index in range(start, start + rounds):
            conversation.messages.append({
                "role": "assistant", "content": "",
                "tool_calls": [{
                    "id": f"{tag}-{index}", "type": "function",
                    "function": {"name": "run_command", "arguments": "{}"},
                }],
            })
            conversation.messages.append({
                "role": "tool", "tool_call_id": f"{tag}-{index}",
                "content": f"MARK-{tag}-{index}-" + "x" * 3_000,
            })
        return conversation

    async def test_second_turn_is_incremental_and_covers_old_tail(self) -> None:
        genome = ContextGenome(strategy="llm_summary", context_budget=1,
                               summary_tail_rounds=2)
        conversation = self._conversation(6, "A")
        llm = self._CountingLLM()
        history = TurnHistory(conversation, summarizer=llm,
                              endpoint=EndpointFacts(echo_reasoning=True))
        await history.refresh_view(genome)
        self.assertEqual(llm.calls, 1)
        self.assertIsNotNone(conversation.summary)
        boundary = conversation.summary_boundary
        self.assertGreater(boundary, 0)
        # The boundary is the tail start, not len(messages): the tail was
        # never read by the summarizer, so it must stay in the next segment.
        self.assertLess(boundary, len(conversation.messages))

        conversation.append({"role": "user", "content": "continue"})
        conversation.messages.extend(self._conversation(4, "B", start=100)
                                     .messages[2:])
        next_turn = TurnHistory(conversation, summarizer=llm,
                                endpoint=EndpointFacts(echo_reasoning=True))
        self.assertEqual(next_turn.summary_boundary, boundary)
        await next_turn.refresh_view(genome)
        self.assertEqual(llm.calls, 2)
        # Incremental: only the new segment, not the whole transcript.
        self.assertLess(len(llm.last_messages),
                        len(conversation.messages))
        fed = " ".join(str(m.get("content", ""))
                       for m in llm.last_messages)
        self.assertIn("MARK-A-4", fed)
        self.assertIn("MARK-A-5", fed)

        # A new user turn folds the previous turn's tail into the snapshot:
        # that tail is now history, and leaving it out of the segment would
        # drop it from the view entirely (it is neither leading nor tail).
        conversation.append({"role": "user", "content": "status?"})
        later = TurnHistory(conversation, summarizer=llm,
                            endpoint=EndpointFacts(echo_reasoning=True))
        await later.refresh_view(genome)
        self.assertEqual(llm.calls, 3)
        self.assertIn("SNAP", " ".join(str(m.get("content", ""))
                                      for m in later.view))

        # A refresh with no new messages reuses the snapshot with no call: the
        # segment is empty, and summarizing nothing would invent state.
        again = TurnHistory(conversation, summarizer=llm,
                            endpoint=EndpointFacts(echo_reasoning=True))
        await again.refresh_view(genome)
        self.assertEqual(llm.calls, 3)

    async def test_truncated_boundary_is_ignored(self) -> None:
        # A fork/revert can leave a persisted boundary past the end; the
        # seed must fall back to a full first compaction instead of freezing.
        conversation = Conversation()
        conversation.messages.extend(build_rounds(4, tool_chars=100))
        conversation.summary = valid_summary("STALE")
        conversation.summary_boundary = 10_000
        llm = FakeSummaryLLM()
        history = TurnHistory(conversation, summarizer=llm,
                              endpoint=EndpointFacts(echo_reasoning=True))
        self.assertEqual(history.summary_boundary, 0)
        await history.refresh_view(ContextGenome(
            strategy="llm_summary", context_budget=1, summary_tail_rounds=2))
        self.assertEqual(llm.call_count, 1)
        self.assertNotIn("STALE", " ".join(str(m.get("content", ""))
                                          for m in llm.last_messages))


class ContextWindowHardGateLoopTests(unittest.IsolatedAsyncioTestCase):
    """End-to-end hard gate: provider 400 → view shrunk → resend.

    The recovery unit tests drive ``chat_with_recovery`` directly; this
    one runs the whole turn so the genome-driven shrink
    (``TurnHistory.shrink_view``, 70% of the rejected size) and the
    retry bookkeeping are exercised together through ``run_turn``.
    """

    async def test_overflow_rejection_compacts_and_resends(self) -> None:
        from agent_runtime.agent.turn_factory import run_turn
        from agent_runtime.tools.tools import ToolRegistry, ToolSpec
        from agent_runtime.trace import RunTrace

        seen_chars: list[int] = []

        class OverflowOnceLLM:
            async def chat(self, messages, tools=None, **kwargs):
                seen_chars.append(sum(len(str(m.get("content", "")))
                                      for m in messages))
                if len(seen_chars) == 1:
                    raise ContextWindowExceededError(
                        "maximum context length exceeded")
                return {"content": "done", "tool_calls": []}

        async def noop(**kwargs: Any) -> str:
            return "ok"

        registry = ToolRegistry([ToolSpec(
            "run_command", "", {"type": "object", "properties": {}}, noop)])
        harness = from_dict({
            "control": {"max_iterations": 5},
            "memory": {"strategy": "compact_observations",
                       "context_budget": 10 ** 9},
            "recovery": {"llm_errors": {
                "context_window": {"max_retries": 2, "backoff": "none"},
            }},
        })
        conversation = Conversation()
        conversation.messages.extend(build_rounds(10, tool_chars=5_000))
        trace = RunTrace(run_id="hard-gate")
        answer = await run_turn("go", OverflowOnceLLM(), registry,
                                harness=harness, conversation=conversation,
                                trace=trace)
        self.assertEqual(answer, "done")
        # One rejected request, one compacted resend — never a replay.
        self.assertEqual(len(seen_chars), 2)
        self.assertLess(seen_chars[1], seen_chars[0])
        cats = [e.data.get("category") for e in trace.events
                if e.event_type == "llm.retry"]
        self.assertIn("context_window", cats)


class TB4HarnessTests(unittest.TestCase):
    def test_tb_v4_loads_new_genes(self) -> None:
        spec = from_dict({
            "context": {
                "budget_unit": "tokens",
                "context_budget": 60_000,
                "summary_max_tokens": 2_048,
            },
            "recovery": {
                "llm_errors": {
                    "context_window": {"max_retries": 2, "backoff": "none"},
                },
            },
        })
        self.assertEqual(spec.context.budget_unit, "tokens")
        self.assertEqual(spec.context.context_budget, 60_000)
        self.assertEqual(spec.context.summary_max_tokens, 2_048)
        policy = spec.recovery.llm_errors["context_window"]
        self.assertEqual((policy.max_retries, policy.backoff), (2, "none"))

    def test_tb_v11_disables_summarizer_thinking(self) -> None:
        spec = from_dict({"context": {"summary_reasoning_effort": "none"}})
        self.assertEqual(spec.context.summary_reasoning_effort, "none")

    def test_summary_reasoning_effort_defaults_to_low(self) -> None:
        genome = ContextGenome()
        self.assertEqual(genome.summary_reasoning_effort, "low")

    def test_summary_reasoning_effort_absent_key_keeps_default(self) -> None:
        from agent_runtime.harness import from_dict
        spec = from_dict({"context": {"strategy": "llm_summary"}})
        self.assertEqual(spec.context.summary_reasoning_effort, "low")

    def test_summary_reasoning_effort_null_omits_parameter(self) -> None:
        from agent_runtime.harness import from_dict
        spec = from_dict({"context": {"strategy": "llm_summary",
                                      "summary_reasoning_effort": None}})
        self.assertIsNone(spec.context.summary_reasoning_effort)

    def test_invalid_summary_reasoning_effort_is_rejected(self) -> None:
        from agent_runtime.harness import HarnessError, from_dict
        with self.assertRaisesRegex(HarnessError, "summary_reasoning_effort"):
            from_dict({"context": {"strategy": "llm_summary",
                                   "summary_reasoning_effort": "off"}})

    def test_summary_reasoning_effort_is_normalized(self) -> None:
        from agent_runtime.harness import from_dict
        spec = from_dict({"context": {"strategy": "llm_summary",
                                      "summary_reasoning_effort": " NONE "}})
        self.assertEqual(spec.context.summary_reasoning_effort, "none")

    def test_legacy_defaults_unchanged(self) -> None:
        genome = ContextGenome()
        self.assertEqual(genome.budget_unit, "chars")
        self.assertEqual(genome.summary_max_tokens,
                         DEFAULT_SUMMARY_MAX_TOKENS)


class SummarizerOutputBudgetTests(unittest.TestCase):
    def test_default_and_task_authority_harness_have_headroom(self) -> None:
        self.assertEqual(DEFAULT_SUMMARY_MAX_TOKENS, 4_096)
        spec = from_dict({"context": {"summary_max_tokens": 4_096}})
        self.assertEqual(spec.context.summary_max_tokens, 4_096)

    def test_instruction_sets_hard_cap_and_forbids_raw_dumps(self) -> None:
        from agent_runtime.agent.context.summary import SUMMARIZER_INSTRUCTION
        text = " ".join(SUMMARIZER_INSTRUCTION.format(
            summary_max_tokens=4_096).split())
        self.assertIn("4,096 output tokens", text)
        self.assertIn("raw arrays", text)
        self.assertNotIn("2,000 output tokens", text)

    def test_instruction_states_the_cap_the_request_carries(self) -> None:
        # The stated budget must follow the gene: telling the summarizer 4,096
        # while the request caps at 2,048 makes it write toward the larger
        # number and get truncated.
        from agent_runtime.agent.context.summary import SUMMARIZER_INSTRUCTION
        for cap, rendered in ((2_048, "2,048 output tokens"),
                              (4_096, "4,096 output tokens"),
                              (8_192, "8,192 output tokens")):
            text = " ".join(SUMMARIZER_INSTRUCTION.format(
                summary_max_tokens=cap).split())
            self.assertIn(rendered, text)

    def test_instruction_requires_open_questions_section(self) -> None:
        from agent_runtime.agent.context.summary import (
            _REQUIRED_SECTIONS,
            SUMMARIZER_INSTRUCTION,
        )
        self.assertIn("## 4. Open Questions", _REQUIRED_SECTIONS)
        self.assertIn("## 4. Open Questions", SUMMARIZER_INSTRUCTION)
        text = " ".join(SUMMARIZER_INSTRUCTION.format(
            summary_max_tokens=4_096).split())
        # Verbatim, one bullet per question: no merging, no rewording.
        self.assertIn("Do not merge, reword, or summarise them", text)

    def test_validate_summary_rejects_missing_open_questions(self) -> None:
        from agent_runtime.agent.context.summary import _validate_summary

        without = valid_summary().replace("## 4. Open Questions\n- (none)", "")
        with self.assertRaises(ValueError) as ctx:
            _validate_summary(without)
        self.assertIn("## 4. Open Questions", str(ctx.exception))
        _validate_summary(valid_summary())

    def test_validate_summary_accepts_a_long_complete_snapshot(self) -> None:
        # Length is bounded by ``max_tokens`` on the wire.  A summary the
        # provider returned successfully must not be rejected for size: that
        # would trade a usable snapshot for the deterministic fallback.
        from agent_runtime.agent.context.summary import _validate_summary

        long = valid_summary() + "\n" + ("- detail line\n" * 5_000)
        self.assertGreater(len(long), 4_096 * 6)
        _validate_summary(long, finish_reason="stop")

    def test_validate_summary_rejects_a_truncated_snapshot(self) -> None:
        from agent_runtime.agent.context.summary import _validate_summary

        with self.assertRaisesRegex(ValueError, "truncated"):
            _validate_summary(valid_summary(), finish_reason="length")


if __name__ == "__main__":
    import sys as _sys
    from pathlib import Path as _Path

    # A direct run skips ``conftest.py``: isolate the runtime home here too.
    _sys.path.insert(0, str(next(parent for parent in
                                 _Path(__file__).resolve().parents
                                 if (parent / "conftest.py").is_file())))
    from _direct_run import isolate_runtime_root

    isolate_runtime_root()
    unittest.main()
