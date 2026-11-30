import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest.mock import patch


sys.path.insert(0, str(Path(__file__).parents[2] / "src"))

from agent_runtime.agent.context import (
    CONTEXT_STRATEGY_DEFINITIONS,
    SUMMARY_PREFIX,
    ViewBudget,
    apply_context_strategy,
    compact_observations,
    register_context_strategy,
    summarize_history,
    total_chars,
)
from agent_runtime.agent.runtime_message import is_runtime_user_message
from agent_runtime.harness import DEFAULT_CONTEXT_BUDGET, ContextGenome


def tool_message(call_id: str, content: str,
                 metadata: dict[str, Any] | None = None) -> dict[str, Any]:
    message: dict[str, Any] = {"role": "tool", "tool_call_id": call_id,
                               "content": content}
    if metadata:
        message["metadata"] = metadata
    return message


def assistant_message(call_id: str, name: str = "run_command",
                      arguments: str = "{}") -> dict[str, Any]:
    return {"role": "assistant", "content": "",
            "tool_calls": [{"id": call_id, "type": "function",
                            "function": {"name": name,
                                         "arguments": arguments}}]}


def build_rounds(rounds: int, obs_chars: int) -> list[dict[str, Any]]:
    messages: list[dict[str, Any]] = [
        {"role": "system", "content": "sys"},
        {"role": "user", "content": "do the task"},
    ]
    for index in range(rounds):
        call_id = f"call-{index}"
        messages.append(assistant_message(call_id))
        messages.append(tool_message(call_id, "x" * obs_chars))
    return messages


def _chars(messages: list[dict[str, Any]]) -> int:
    total = 0
    for message in messages:
        total += len(message.get("content") or "")
        for call in message.get("tool_calls") or []:
            total += len((call.get("function") or {}).get("arguments") or "")
    return total


class CompactObservationsTests(unittest.TestCase):
    def test_below_budget_is_identity(self) -> None:
        messages = build_rounds(3, 100)

        result = compact_observations(messages, budget=DEFAULT_CONTEXT_BUDGET)

        self.assertIs(result, messages)

    def test_recent_window_is_never_compacted(self) -> None:
        messages = build_rounds(20, 5_000)

        result = compact_observations(messages, budget=10_000, window_rounds=6)

        # Rounds older than the window are compacted down to head + summary.
        old_obs = result[3]  # round 0's tool message
        self.assertIn("observation compacted", old_obs["content"])
        self.assertLess(len(old_obs["content"]), 500)
        # Rounds inside the window are untouched.
        recent_obs = result[-1]
        self.assertEqual(recent_obs["content"], "x" * 5_000)
        # Structure is preserved: same roles, same ids, same count.
        self.assertEqual(len(result), len(messages))
        self.assertEqual([m["role"] for m in result],
                         [m["role"] for m in messages])
        self.assertEqual([m.get("tool_call_id") for m in result],
                         [m.get("tool_call_id") for m in messages])

    def test_keeps_recent_rounds_even_when_budget_still_exceeded(self) -> None:
        messages = build_rounds(20, 5_000)

        result = compact_observations(messages, budget=1, window_rounds=2,
                                      keep_recent_rounds=2)

        # The final two rounds stay intact even though the budget is tiny.
        self.assertEqual(result[-1]["content"], "x" * 5_000)
        self.assertEqual(result[-3]["content"], "x" * 5_000)
        self.assertIn("observation compacted", result[3]["content"])

    def test_budget_pressure_shrinks_window_round_by_round(self) -> None:
        # 10 rounds of 5k = ~50k. Comfort window 8 would keep ~40k+ of
        # observations; a 30k budget forces the window to shrink below 8.
        messages = build_rounds(10, 5_000)

        result = compact_observations(messages, budget=30_000,
                                      window_rounds=8, keep_recent_rounds=2)

        # The keep-recent core is intact...
        self.assertEqual(result[-1]["content"], "x" * 5_000)
        self.assertEqual(result[-3]["content"], "x" * 5_000)
        # ...everything else (short of it) is compacted, and the result
        # now fits the budget.
        self.assertLessEqual(_chars(result), 30_000)
        self.assertIn("observation compacted", result[3]["content"])

    def test_keeps_recent_core_even_when_it_alone_exceeds_budget(self) -> None:
        # 3 rounds of 5k; keep_recent=3 protects all of them from a
        # budget that they alone exceed — context wins over budget.
        messages = build_rounds(3, 5_000)

        result = compact_observations(messages, budget=100,
                                      window_rounds=3, keep_recent_rounds=3)

        for index in (3, 5, 7):
            self.assertEqual(result[index]["content"], "x" * 5_000)

    def test_first_round_tool_is_compactable(self) -> None:
        # Regression: round numbering must start at the first assistant
        # message, so the very first tool observation is inside the
        # compaction range (it used to be off by one and untouchable).
        messages = build_rounds(2, 5_000)

        result = compact_observations(messages, budget=100,
                                      window_rounds=1, keep_recent_rounds=1)

        self.assertIn("observation compacted", result[3]["content"])
        self.assertEqual(result[5]["content"], "x" * 5_000)

    def test_short_observations_are_left_alone(self) -> None:
        messages = build_rounds(20, 50)

        result = compact_observations(messages, budget=1, window_rounds=6)

        old_obs = result[3]
        self.assertEqual(old_obs["content"], "x" * 50)

    def test_compacted_summary_names_the_tool(self) -> None:
        messages = [
            {"role": "system", "content": "sys"},
            {"role": "user", "content": "task"},
            assistant_message("c1", name="read_file"),
            tool_message("c1", "y" * 3_000),
        ]

        result = compact_observations(messages, budget=10, window_rounds=0)

        self.assertIn("read_file", result[3]["content"])
        self.assertIn("3000 chars", result[3]["content"])

    def test_spilled_observation_points_to_metadata_spill_path(self) -> None:
        # The spill reference travels as structured message metadata, not
        # as a string scanned out of the content.
        messages = [
            {"role": "system", "content": "sys"},
            {"role": "user", "content": "task"},
            assistant_message("c1", name="run_command"),
            tool_message("c1", "y" * 3_000,
                         metadata={"spill_path": ".outputs/obs-0001.txt"}),
        ]

        result = compact_observations(messages, budget=10, window_rounds=0)

        content = result[3]["content"]
        self.assertIn(".outputs/obs-0001.txt", content)
        self.assertIn("read_output", content)
        self.assertIn("do NOT re-run", content)

    def test_unspilled_observation_admits_re_run_is_the_only_recovery(self) -> None:
        messages = [
            {"role": "system", "content": "sys"},
            {"role": "user", "content": "task"},
            assistant_message("c1", name="run_command"),
            tool_message("c1", "y" * 3_000),
        ]

        result = compact_observations(messages, budget=10, window_rounds=0)

        content = result[3]["content"]
        self.assertNotIn("Full output file", content)
        self.assertIn("only if you truly need it", content)

    def test_system_and_user_messages_are_never_touched(self) -> None:
        messages = build_rounds(20, 5_000)
        messages[1] = {"role": "user", "content": "precious instructions"}

        result = compact_observations(messages, budget=1, window_rounds=2)

        self.assertEqual(result[0]["content"], "sys")
        self.assertEqual(result[1]["content"], "precious instructions")

    def test_assistant_tool_call_arguments_are_never_compacted(self) -> None:
        arguments = '{"command": "' + "z" * 3_000 + '"}'
        messages = [
            {"role": "system", "content": "sys"},
            {"role": "user", "content": "task"},
            assistant_message("c1", arguments=arguments),
            tool_message("c1", "x" * 3_000),
        ]

        result = compact_observations(messages, budget=10, window_rounds=0)

        self.assertEqual(result[2]["tool_calls"][0]["function"]["arguments"],
                         arguments)

    def test_reasoning_counts_toward_the_budget(self) -> None:
        # Observations alone fit the budget; the assistant's chain of
        # thought tips it over — and must when echo is on, since it rides
        # the wire on every replay for echo-family providers.
        messages = [
            {"role": "system", "content": "sys"},
            {"role": "user", "content": "task"},
            {"role": "assistant", "content": "",
             "reasoning_content": "r" * 4_000,
             "tool_calls": [{"id": "c1", "type": "function",
                             "function": {"name": "run_command",
                                          "arguments": "{}"}}]},
            tool_message("c1", "x" * 500),
        ]

        result = compact_observations(messages, budget=2_000, window_rounds=0,
                                      echo_reasoning=True)

        self.assertIn("observation compacted", result[3]["content"])

    def test_reasoning_not_counted_when_echo_strips(self) -> None:
        # The wire projection drops reasoning for non-echo endpoints, so
        # budgeting it would compact observations far too early. Same
        # messages as above: with echo off they fit the budget untouched.
        messages = [
            {"role": "system", "content": "sys"},
            {"role": "user", "content": "task"},
            {"role": "assistant", "content": "",
             "reasoning_content": "r" * 4_000,
             "tool_calls": [{"id": "c1", "type": "function",
                             "function": {"name": "run_command",
                                          "arguments": "{}"}}]},
            tool_message("c1", "x" * 500),
        ]

        result = compact_observations(messages, budget=2_000, window_rounds=0,
                                      echo_reasoning=False)

        self.assertIs(result, messages)


class StaleReasoningPadTests(unittest.TestCase):
    def _rounds_with_reasoning(self, rounds: int, reasoning_chars: int
                               ) -> list[dict[str, Any]]:
        messages: list[dict[str, Any]] = [
            {"role": "system", "content": "sys"},
            {"role": "user", "content": "do the task"},
        ]
        for index in range(rounds):
            call_id = f"call-{index}"
            messages.append({
                "role": "assistant", "content": f"step {index}",
                "reasoning_content": f"think-{index} " + "r" * reasoning_chars,
                "tool_calls": [{"id": call_id, "type": "function",
                                "function": {"name": "run_command",
                                             "arguments": "{}"}}],
            })
            messages.append(tool_message(call_id, "x" * 10))
        return messages

    def test_stale_reasoning_is_padded_to_one_space(self) -> None:
        messages = self._rounds_with_reasoning(6, 3_000)

        result = compact_observations(messages, budget=10, window_rounds=1)

        old = result[2]
        self.assertEqual(old["reasoning_content"], " ")

    def test_recent_round_reasoning_is_left_intact(self) -> None:
        messages = self._rounds_with_reasoning(6, 3_000)

        result = compact_observations(messages, budget=10, window_rounds=1)

        self.assertEqual(result[-2]["reasoning_content"],
                         messages[-2]["reasoning_content"])

    def test_reasoning_key_is_never_removed(self) -> None:
        # Echo-family APIs (DeepSeek et al.) require reasoning_content
        # present on assistant messages: pad to " ", never drop the key.
        messages = self._rounds_with_reasoning(4, 3_000)

        result = compact_observations(messages, budget=10, window_rounds=0)

        for message in result:
            if message["role"] == "assistant":
                self.assertIn("reasoning_content", message)
                self.assertTrue(message["reasoning_content"])

    def test_short_reasoning_is_padded_too(self) -> None:
        # No length threshold: a fragment of any size is either kept whole
        # (recent rounds) or dropped wholesale. Truncation is never used.
        messages = self._rounds_with_reasoning(20, 50)

        result = compact_observations(messages, budget=1, window_rounds=6)

        self.assertEqual(result[2]["reasoning_content"], " ")

    def test_budget_pressure_pads_round_by_round(self) -> None:
        # Comfort window 8 keeps rounds intact under pass 1; a tighter
        # budget forces pass 2 to walk cutoff up and pad more.
        messages = self._rounds_with_reasoning(10, 4_000)

        result = compact_observations(messages, budget=20_000,
                                      window_rounds=8, keep_recent_rounds=2)

        padded = [m for m in result
                  if m["role"] == "assistant"
                  and m.get("reasoning_content") == " "]
        self.assertGreaterEqual(len(padded), 6)
        # The keep-recent core keeps full chain-of-thought.
        self.assertEqual(result[-2]["reasoning_content"],
                         messages[-2]["reasoning_content"])

    def test_padding_is_idempotent(self) -> None:
        # An already-padded message must not flip compacted_any, or
        # pass 2 loops without shrinking anything.
        messages = self._rounds_with_reasoning(4, 3_000)
        for message in messages:
            if message["role"] == "assistant":
                message["reasoning_content"] = " "

        result = compact_observations(messages, budget=10, window_rounds=0)

        for message in result:
            if message["role"] == "assistant":
                self.assertEqual(message["reasoning_content"], " ")


class ApplyContextStrategyTests(unittest.IsolatedAsyncioTestCase):
    async def test_full_history_is_identity(self) -> None:
        messages = build_rounds(3, 100)

        self.assertIs(await apply_context_strategy(
            messages, ContextGenome(strategy="full_history"),
            budget=ViewBudget(limit=10 ** 9)), messages)

    async def test_compact_strategy_is_routed(self) -> None:
        messages = build_rounds(20, 5_000)

        result = await apply_context_strategy(
            messages, ContextGenome(strategy="compact_observations",
                                   context_budget=10_000, window_rounds=6),
            budget=ViewBudget(limit=10_000))

        self.assertIn("observation compacted", result[3]["content"])

    async def test_unknown_strategy_is_rejected(self) -> None:
        with self.assertRaisesRegex(ValueError, "unknown context strategy"):
            await apply_context_strategy([], ContextGenome(strategy="summarize"),
                                         budget=ViewBudget(limit=1))

    async def test_registered_strategy_is_dispatched(self) -> None:
        seen: list[ViewBudget] = []

        async def custom(request):
            seen.append(request.budget)
            return [{"role": "user", "content": "custom view"}]

        with patch.dict(CONTEXT_STRATEGY_DEFINITIONS, {}):
            register_context_strategy("custom", custom, budget_gated=False)
            result = await apply_context_strategy(
                [{"role": "user", "content": "x"}],
                ContextGenome(strategy="custom", context_budget=100),
                budget=ViewBudget(limit=100))

        self.assertEqual(result, [{"role": "user", "content": "custom view"}])
        # The handler receives the whole valuation, not loose knobs.
        self.assertEqual(seen, [ViewBudget(limit=100)])


class FakeSummaryLLM:
    def __init__(self, summary: str | None = None,
                 *, error: Exception | None = None,
                 finish_reason: str | None = None,
                 summary_sequence: list[str] | None = None) -> None:
        self.error = error
        self.finish_reason = finish_reason
        self.summary_sequence = summary_sequence
        self.call_count = 0
        self.calls: list[list[dict[str, Any]]] = []
        if summary is not None:
            self.summary = summary
        else:
            self.summary = (
                "# Agent Context Snapshot\n\n"
                "## 1. Work State\n"
                "### Completed\n"
                "- nothing yet\n\n"
                "## 2. Next Move\n"
                "- keep going\n\n"
                "## 3. Working Context & Anchors\n"
                "- **Relevant Files**: none\n\n"
                "## 4. Open Questions\n"
                "- (none)"
            )

    async def chat(self, messages: list[dict[str, Any]],
                   tools: list[dict[str, Any]] | None = None,
                   **request_kwargs: Any) -> dict[str, Any]:
        self.call_count += 1
        self.calls.append(list(messages))
        if self.error is not None:
            raise self.error
        self.last_request_kwargs = dict(request_kwargs)
        content = self.summary
        if self.summary_sequence is not None:
            index = min(self.call_count, len(self.summary_sequence)) - 1
            content = self.summary_sequence[index]
        return {"content": content, "tool_calls": [],
                "finish_reason": self.finish_reason}


class SummarizeHistoryTests(unittest.IsolatedAsyncioTestCase):
    async def test_below_budget_is_identity(self) -> None:
        messages = build_rounds(3, 100)
        llm = FakeSummaryLLM()
        result = await summarize_history(messages, budget=DEFAULT_CONTEXT_BUDGET,
                                         llm=llm)
        self.assertIs(result, messages)
        self.assertEqual(llm.call_count, 0)

    async def test_collapses_old_rounds_keeps_tail_and_task(self) -> None:
        messages = build_rounds(10, 5_000)
        llm = FakeSummaryLLM(summary=(
            "# Agent Context Snapshot\n\n"
            "## 1. Work State\n"
            "### Completed\n"
            "- WORK STATE: mid-flight\n\n"
            "## 2. Next Move\n"
            "- continue\n\n"
            "## 3. Working Context & Anchors\n"
            "- **Files**: ars.R\n\n"
            "## 4. Open Questions\n"
            "- (none)"))
        result = await summarize_history(messages, budget=1_000, tail_rounds=2,
                                         llm=llm)

        self.assertIsNot(result, messages)
        # system + original task preserved at the front
        self.assertEqual(result[0]["content"], "sys")
        self.assertEqual(result[1]["content"], "do the task")
        # summary injected as a user message with the marker prefix
        summary = result[2]
        self.assertEqual(summary["role"], "user")
        self.assertTrue(summary["content"].startswith(SUMMARY_PREFIX))
        self.assertTrue(is_runtime_user_message(summary))
        self.assertEqual(summary["metadata"]["kind"], "summary")
        self.assertIn("WORK STATE: mid-flight", summary["content"])
        # only the last two rounds survive as tool messages
        self.assertEqual(sum(1 for m in result if m["role"] == "tool"), 2)
        # tail (last 2 rounds) is verbatim
        self.assertEqual(result[-4:], messages[-4:])

    async def test_failure_falls_back_to_compact(self) -> None:
        messages = build_rounds(20, 5_000)
        llm = FakeSummaryLLM(error=RuntimeError("summarizer down"))
        result = await summarize_history(messages, budget=10, tail_rounds=2,
                                         llm=llm)
        # Deterministic compaction keeps the turn viable.
        self.assertIn("observation compacted", result[3]["content"])

    async def test_invalid_summary_falls_back_to_compact(self) -> None:
        messages = build_rounds(10, 5_000)
        # Missing "## 3. Working Context & Anchors" → invalid → fallback
        llm = FakeSummaryLLM(summary=(
            "# Agent Context Snapshot\n\n"
            "## 1. Work State\n"
            "### Completed\n"
            "- done\n\n"
            "## 2. Next Move\n"
            "- continue"))
        result = await summarize_history(messages, budget=1_000, tail_rounds=2,
                                         llm=llm)
        self.assertIn("observation compacted", result[3]["content"])

    async def test_missing_open_questions_section_is_invalid(self) -> None:
        messages = build_rounds(10, 5_000)
        # Sections 1-3 present but "## 4. Open Questions" missing → invalid.
        llm = FakeSummaryLLM(summary=(
            "# Agent Context Snapshot\n\n"
            "## 1. Work State\n"
            "### Completed\n"
            "- done\n\n"
            "## 2. Next Move\n"
            "- continue\n\n"
            "## 3. Working Context & Anchors\n"
            "- **Files**: none"))
        result = await summarize_history(messages, budget=1_000, tail_rounds=2,
                                         llm=llm)
        self.assertEqual(llm.call_count, 2)
        self.assertIn("observation compacted", result[3]["content"])

    async def test_summary_reasoning_effort_is_forwarded(self) -> None:
        messages = build_rounds(10, 5_000)
        llm = FakeSummaryLLM()
        await summarize_history(messages, budget=1_000, tail_rounds=2,
                                summary_reasoning_effort="none", llm=llm)

        self.assertEqual(llm.last_request_kwargs.get("reasoning_effort"),
                         "none")
        self.assertEqual(llm.last_request_kwargs.get("max_tokens"), 4_096)

    async def test_summary_reasoning_effort_defaults_to_low(self) -> None:
        messages = build_rounds(10, 5_000)
        llm = FakeSummaryLLM()
        await summarize_history(messages, budget=1_000, tail_rounds=2, llm=llm)

        # Summarizing gets minimal thinking unless the harness overrides it.
        self.assertEqual(llm.last_request_kwargs.get("reasoning_effort"),
                         "low")

    async def test_summary_reasoning_effort_can_be_omitted(self) -> None:
        messages = build_rounds(10, 5_000)
        llm = FakeSummaryLLM()
        await summarize_history(messages, budget=1_000, tail_rounds=2,
                                summary_reasoning_effort=None, llm=llm)

        # Thinking-only endpoints reject the parameter, so null omits it.
        self.assertNotIn("reasoning_effort", llm.last_request_kwargs)

    async def test_truncated_summary_is_rejected(self) -> None:
        # ``finish_reason="length"`` means the snapshot lost its later
        # sections even when the text still looks well-formed.
        messages = build_rounds(10, 5_000)
        llm = FakeSummaryLLM(finish_reason="length")
        result = await summarize_history(messages, budget=1_000, tail_rounds=2,
                                         llm=llm)

        self.assertEqual(llm.call_count, 2)
        self.assertIn("observation compacted", result[3]["content"])

    async def test_summarizer_input_cap_chars_bounds_the_retry(self) -> None:
        messages = build_rounds(20, 5_000)
        # First attempt invalid, second valid: the retry is the capped one.
        llm = FakeSummaryLLM(summary_sequence=["", FakeSummaryLLM().summary])
        await summarize_history(messages, budget=1_000, tail_rounds=2, llm=llm)
        uncapped = total_chars(llm.calls[1], True)
        # Under the 150k default this segment is small enough to pass whole.
        self.assertEqual(uncapped, total_chars(llm.calls[0], True))

        llm = FakeSummaryLLM(summary_sequence=["", FakeSummaryLLM().summary])
        await summarize_history(messages, budget=1_000, tail_rounds=2, llm=llm,
                                summarizer_input_cap_chars=2_000)

        self.assertLess(total_chars(llm.calls[1], True), uncapped)

    async def test_summarizer_echo_policy_sizes_the_input(self) -> None:
        # The summarizer may be a different endpoint than the main model, so
        # its own replay policy has to size the segment it is charged for.
        messages = build_rounds(10, 5_000)
        for message in messages:
            if message["role"] == "assistant":
                message["reasoning_content"] = "r" * 1_000
        sizes: dict[bool, int] = {}
        for echo in (False, True):
            trace = _RecordingTrace()
            await summarize_history(
                messages, budget=1_000, tail_rounds=2, trace=trace,
                llm=FakeSummaryLLM(summary=""),  # invalid: reports the size
                echo_reasoning=True, summarizer_echo_reasoning=echo)
            name, data = trace.events[0]
            self.assertEqual(name, "context.llm_summary.invalid")
            sizes[echo] = data["summarizer_input_chars"]

        self.assertGreater(sizes[True], sizes[False])
        self.assertEqual((sizes[True] - sizes[False]) % 1_000, 0)

    async def test_view_gate_uses_the_main_model_echo_policy(self) -> None:
        # The summarizer's policy must not decide whether the MAIN view is over
        # budget: with echo=True on the main model this view is over, with the
        # summarizer's echo=False it would look under and skip compaction.
        messages = build_rounds(4, 100)
        for message in messages:
            if message["role"] == "assistant":
                message["reasoning_content"] = "r" * 1_000
        llm = FakeSummaryLLM()

        result = await summarize_history(
            messages, budget=1_000, tail_rounds=2, llm=llm,
            echo_reasoning=True, summarizer_echo_reasoning=False)

        self.assertEqual(llm.call_count, 1)
        self.assertIsNot(result, messages)

    async def test_empty_segment_reuses_the_snapshot_without_a_call(self) -> None:
        # The boundary already reached the tail start: nothing new to
        # summarize, and an empty segment would make the model invent state.
        messages = build_rounds(4, 50)
        llm = FakeSummaryLLM()

        view = await summarize_history(
            messages, budget=1, tail_rounds=2, boundary=len(messages),
            previous_summary=FakeSummaryLLM().summary, llm=llm)

        self.assertEqual(llm.call_count, 0)
        self.assertTrue(any(str(m.get("content", "")).startswith(SUMMARY_PREFIX)
                            for m in view))

    async def test_empty_segment_without_a_snapshot_returns_the_history(self) -> None:
        messages = build_rounds(4, 50)
        llm = FakeSummaryLLM()

        result = await summarize_history(messages, budget=1, tail_rounds=2,
                                         boundary=len(messages), llm=llm)

        self.assertEqual(llm.call_count, 0)
        self.assertIs(result, messages)

    async def test_lazy_summarizer_factory_is_built_once(self) -> None:
        # Production passes a factory, not a provider: it must be resolved once
        # and reused, not rebuilt per attempt.
        built: list[FakeSummaryLLM] = []

        def factory() -> FakeSummaryLLM:
            built.append(FakeSummaryLLM())
            return built[-1]

        await summarize_history(build_rounds(10, 5_000), budget=1_000,
                                tail_rounds=2, llm=factory)

        self.assertEqual(len(built), 1)
        self.assertEqual(built[0].call_count, 1)

    async def test_lazy_summarizer_policy_is_read_from_the_built_provider(self) -> None:
        # A factory has no ``echo_reasoning`` attribute, so the policy has to
        # come from the provider it builds.
        class Echoing(FakeSummaryLLM):
            echo_reasoning = True

        class Silent(FakeSummaryLLM):
            echo_reasoning = False

        messages = build_rounds(10, 5_000)
        for message in messages:
            if message["role"] == "assistant":
                message["reasoning_content"] = "r" * 1_000
        sizes: dict[bool, int] = {}
        for policy in (False, True):
            provider = Echoing if policy else Silent
            trace = _RecordingTrace()
            await summarize_history(
                messages, budget=1_000, tail_rounds=2, trace=trace,
                llm=lambda provider=provider: provider(summary=""),
                echo_reasoning=True)
            name, data = trace.events[0]
            self.assertEqual(name, "context.llm_summary.invalid")
            sizes[policy] = data["summarizer_input_chars"]

        self.assertGreater(sizes[True], sizes[False])

    async def test_budget_provenance_is_echoed_on_the_events(self) -> None:
        trace = _RecordingTrace()
        await summarize_history(
            build_rounds(10, 5_000), budget=1_000, tail_rounds=2,
            llm=FakeSummaryLLM(), trace=trace,
            budget_provenance={"context_window": 1_000_000,
                               "budget_source": "window",
                               "window_declared": True})

        name, data = trace.events[0]
        self.assertEqual(name, "context.llm_summary.yield")
        self.assertEqual(data["budget_limit"], 1_000)
        self.assertEqual(data["context_window"], 1_000_000)
        self.assertEqual(data["budget_source"], "window")
        self.assertTrue(data["window_declared"])


class ApplyContextStrategyLLMRoutingTests(unittest.IsolatedAsyncioTestCase):
    async def test_llm_summary_routes_to_summarizer(self) -> None:
        messages = build_rounds(10, 5_000)
        result = await apply_context_strategy(
            messages, ContextGenome(strategy="llm_summary",
                                   context_budget=1_000, summary_tail_rounds=2),
            summarizer=FakeSummaryLLM(), budget=ViewBudget(limit=1_000))
        self.assertEqual(sum(1 for m in result if m["role"] == "tool"), 2)

    async def test_unknown_strategy_is_rejected(self) -> None:
        with self.assertRaises(ValueError):
            await apply_context_strategy([], ContextGenome(strategy="bogus"),
                                         budget=ViewBudget(limit=1))


class _RecordingTrace:
    def __init__(self) -> None:
        self.events: list[tuple[str, dict]] = []

    def emit(self, event_type: str, iteration: int = 0, **data) -> None:
        self.events.append((event_type, data))


class ContextTimingTests(unittest.IsolatedAsyncioTestCase):
    """``run.metrics`` sums the summarizer time from this event."""

    async def test_a_compaction_reports_its_own_duration(self) -> None:
        trace = _RecordingTrace()

        await apply_context_strategy(
            build_rounds(20, 5_000),
            ContextGenome(strategy="compact_observations",
                          context_budget=10_000, window_rounds=6),
            trace=trace, iteration=1, budget=ViewBudget(limit=10_000))

        name, data = trace.events[0]
        self.assertEqual(name, "context.compact_observations")
        self.assertIsInstance(data["duration_ms"], float)
        self.assertGreaterEqual(data["duration_ms"], 0.0)


if __name__ == "__main__":
    import sys as _sys
    from pathlib import Path as _Path

    # A direct run skips ``conftest.py``: isolate the runtime home here too.
    _sys.path.insert(0, str(next(parent for parent in
                                 _Path(__file__).resolve().parents
                                 if (parent / "conftest.py").is_file())))
    from _direct_run import isolate_runtime_home

    isolate_runtime_home()
    unittest.main()
