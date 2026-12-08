import asyncio
import sys
import json
import tempfile
import unittest
from os import environ
from pathlib import Path
from typing import Any
from unittest import mock


sys.path.insert(0, str(Path(__file__).parents[2] / "src"))

import agent_runtime.agent.llm_request as request_module
from agent_runtime.agent.loop import Conversation, use_streaming
from agent_runtime.agent.runtime_message import is_runtime_user_message
from agent_runtime.agent.turn_factory import create_agent_turn, run_turn
from agent_runtime.events import EventEmitter
from agent_runtime.harness import (
    BudgetReminder,
    ContextGenome,
    ControlGenome,
    HarnessSpec,
    LLM_RETRY_CATEGORIES,
    LLMRetryPolicy,
    PromptGenome,
    RecoveryGenome,
    default_harness,
)
from agent_runtime.trace import RunTrace
from agent_runtime.runtime_config import RuntimeConfig
from agent_runtime.tools.tools import ToolRegistry, ToolSpec

# The runtime-mechanics tests pin the neutral built-in genome: they
# exercise the loop, not the default manifest, so they must not drift
# when the harness manifests under harnesses/ change.
# Persistent memory is pinned off for these tests: it is on by default, and
# an injected memory block would add content to system prompts and emit
# memory.recall events, which are unrelated to loop mechanics.
import os as _os
_os.environ["AGENT_RUNTIME_MEMORY"] = "0"

NEUTRAL_HARNESS = HarnessSpec()


WEATHER_SCHEMA = {
    "type": "object",
    "properties": {"location": {"type": "string"}},
    "required": ["location"],
}


class FakeLLM:
    def __init__(self, responses: list[dict[str, Any]] | None = None,
                 error: Exception | None = None) -> None:
        self.responses = responses or []
        self.error = error
        self.messages: list[list[dict[str, Any]]] = []

    async def chat(self, messages: list[dict[str, Any]],
                   tools: list[dict[str, Any]] | None = None) -> dict[str, Any]:
        self.messages.append(messages.copy())
        if self.error:
            raise self.error
        return self.responses.pop(0)


class BlockingLLM:
    """Chat model that parks inside the request until the task is cancelled."""

    def __init__(self) -> None:
        self.started = asyncio.Event()

    async def chat(self, messages: list[dict[str, Any]],
                   tools: list[dict[str, Any]] | None = None) -> dict[str, Any]:
        self.started.set()
        await asyncio.sleep(60)
        raise AssertionError("the request should have been cancelled")

    async def stream(self, messages: list[dict[str, Any]],
                     tools: list[dict[str, Any]] | None = None):
        raise AssertionError("the runtime should use chat()")


class StreamingLLM:
    def __init__(self, responses: list[list[dict[str, Any]]]) -> None:
        self.responses = responses
        self.messages: list[list[dict[str, Any]]] = []

    async def chat(self, messages: list[dict[str, Any]],
                   tools: list[dict[str, Any]] | None = None) -> dict[str, Any]:
        raise AssertionError("the runtime should use stream()")

    async def stream(self, messages: list[dict[str, Any]],
                     tools: list[dict[str, Any]] | None = None):
        self.messages.append(messages.copy())
        for chunk in self.responses.pop(0):
            yield chunk


async def default_handler(location: str) -> str:
    return location


def make_registry(handler: Any = default_handler) -> ToolRegistry:
    return ToolRegistry([ToolSpec("weather", "", WEATHER_SCHEMA, handler)])


class AgentLoopErrorHandlingTests(unittest.IsolatedAsyncioTestCase):
    async def test_streaming_response_preserves_tool_loop_semantics(self) -> None:
        llm = StreamingLLM([
            [
                {"content": "", "reasoning_content": "thinking about weather",
                 "tool_calls": []},
                {"content": "Checking ", "tool_calls": []},
                {"content": "weather", "tool_calls": []},
                {"tool_calls": [{"index": 0, "id": "1",
                                  "function": {"name": "weather", "arguments": "{"}}]},
                {"tool_calls": [{"index": 0,
                                  "function": {"arguments": "\"location\":\"Singapore\"}"}}]},
                {"finish_reason": "tool_calls"},
            ],
            [{"content": "It is sunny", "tool_calls": []},
             {"finish_reason": "stop"}],
        ])
        trace = RunTrace(run_id="streaming", trace_chunks=True)

        self.assertEqual(await run_turn("weather", llm, make_registry(), stream=True,
                                        trace=trace, harness=NEUTRAL_HARNESS),
                         "It is sunny")
        self.assertEqual(
            [event.event_type for event in trace.events],
            ["agent.start", "llm.start", "llm.chunk", "llm.chunk", "llm.chunk",
             "llm.chunk", "llm.chunk", "llm.stream.finish", "llm.end",
             "tool.start", "tool.end",
             "llm.start", "llm.chunk", "llm.stream.finish", "llm.end",
             "agent.end"],
        )
        self.assertEqual(llm.messages[1][-1]["content"], "Singapore")
        self.assertEqual(llm.messages[1][1]["tool_calls"][0]["type"], "function")
        self.assertEqual(llm.messages[1][1]["reasoning_content"],
                         "thinking about weather")
        reasoning_chunk = trace.events[2]
        self.assertEqual(reasoning_chunk.data["reasoning_chars"],
                         len("thinking about weather"))
        first_llm_end = next(event for event in trace.events
                             if event.event_type == "llm.end")
        self.assertEqual(first_llm_end.data["tool_count"], 1)

    async def test_run_trace_records_agent_loop_and_tool_events(self) -> None:
        llm = FakeLLM([
            {"content": "", "tool_calls": [{"id": "1", "function": {
                "name": "weather", "arguments": '{"location":"Singapore"}'}}]},
            {"content": "It is sunny", "tool_calls": []},
        ])
        trace = RunTrace(run_id="r1")

        self.assertEqual(await run_turn("weather", llm, make_registry(), trace=trace),
                         "It is sunny")
        self.assertEqual(
            [event.event_type for event in trace.events],
            ["agent.start", "llm.start", "llm.end", "tool.start", "tool.end",
             "llm.start", "llm.end", "agent.end"],
        )
        self.assertEqual({event.run_id for event in trace.events}, {"r1"})
        self.assertEqual(len({event.event_id for event in trace.events}), len(trace.events))
        llm_end = next(event for event in trace.events
                       if event.event_type == "llm.end")
        self.assertEqual(llm_end.data["tool_count"], 1)

    async def test_truncated_stream_without_finish_reason_fails_the_turn(self) -> None:
        llm = StreamingLLM([
            [{"content": "", "reasoning_content": "thinking very long",
              "tool_calls": []}],
        ])
        answer = await run_turn("weather", llm, make_registry(), stream=True,
                                harness=NEUTRAL_HARNESS)
        self.assertIn("finish_reason", answer)
        self.assertIn("LLM error", answer)

    async def test_stream_with_no_payload_at_all_fails_the_turn(self) -> None:
        llm = StreamingLLM([
            [{"finish_reason": "stop"}],
        ])
        answer = await run_turn("weather", llm, make_registry(), stream=True,
                                harness=NEUTRAL_HARNESS)
        self.assertIn("without any content, reasoning, or tool calls", answer)
        self.assertIn("LLM error", answer)

    async def test_reasoning_budget_cut_appends_nudge_and_retries(self) -> None:
        environ["AGENT_RUNTIME_MAX_REASONING_CHARS"] = "500"
        try:
            llm = StreamingLLM([
                # Turn 1: thinking-only spiral past the budget.
                [{"content": "", "reasoning_content": "x" * 600,
                  "tool_calls": []}],
                # Turn 2: after the nudge the model acts.
                [{"content": "", "tool_calls": [
                    {"index": 0, "id": "1", "function": {
                        "name": "weather",
                        "arguments": '{"location":"Singapore"}'}}]},
                 {"finish_reason": "tool_calls"}],
                # Turn 3: final answer.
                [{"content": "It is sunny", "tool_calls": []},
                 {"finish_reason": "stop"}],
            ])
            trace = RunTrace(run_id="budget")

            answer = await run_turn("weather", llm, make_registry(),
                                    stream=True, trace=trace)

            self.assertEqual(answer, "It is sunny")
            # The nudge landed in the conversation before the retry.
            nudges = [m for m in llm.messages[1]
                      if m["role"] == "user" and "Stop extending your reasoning" in m["content"]]
            self.assertEqual(len(nudges), 1)
            self.assertTrue(is_runtime_user_message(nudges[0]))
            self.assertEqual(nudges[0]["metadata"]["kind"],
                             "reasoning_budget")
            self.assertNotIn("or give your final answer", nudges[0]["content"])
            self.assertIn("smallest deliverable", nudges[0]["content"])
            self.assertIn("required result", nudges[0]["content"])
            budget_events = [e for e in trace.events
                             if e.event_type == "llm.reasoning_budget"]
            self.assertEqual(len(budget_events), 1)
            self.assertEqual(budget_events[0].data["reasoning_chars"], 600)
        finally:
            environ.pop("AGENT_RUNTIME_MAX_REASONING_CHARS", None)

    async def test_reasoning_budget_ignores_turns_that_act(self) -> None:
        environ["AGENT_RUNTIME_MAX_REASONING_CHARS"] = "500"
        try:
            llm = StreamingLLM([
                # Long reasoning, but the turn ends with a tool call:
                # the budget must not cut it.
                [{"content": "", "reasoning_content": "x" * 600,
                  "tool_calls": [
                      {"index": 0, "id": "1", "function": {
                          "name": "weather",
                          "arguments": '{"location":"Singapore"}'}}]},
                 {"finish_reason": "tool_calls"}],
                [{"content": "It is sunny", "tool_calls": []},
                 {"finish_reason": "stop"}],
            ])

            answer = await run_turn("weather", llm, make_registry(), stream=True)

            self.assertEqual(answer, "It is sunny")
            nudges = [m for m in llm.messages[1]
                      if m["role"] == "user" and "Stop extending your reasoning" in m["content"]]
            self.assertEqual(len(nudges), 0)
        finally:
            environ.pop("AGENT_RUNTIME_MAX_REASONING_CHARS", None)

    async def test_reasoning_budget_zero_disables_guard(self) -> None:
        environ["AGENT_RUNTIME_MAX_REASONING_CHARS"] = "0"
        try:
            llm = StreamingLLM([
                [{"content": "", "reasoning_content": "x" * 600,
                  "tool_calls": []},
                 {"finish_reason": "stop"}],
            ])

            answer = await run_turn("weather", llm, make_registry(), stream=True)

            # No nudge: the guard was off, and the (empty) turn completed
            # as the final answer after a single request.
            self.assertEqual(len(llm.messages), 1)
            self.assertEqual(answer, "")
        finally:
            environ.pop("AGENT_RUNTIME_MAX_REASONING_CHARS", None)

    async def test_max_tokens_cut_while_thinking_is_not_a_final_answer(self) -> None:
        """A `length` cut with reasoning only must not end the turn silently.

        Replays sess-20261123-091716-76ab3b iteration 66: the provider cut
        a thinking-only response at max_tokens, the loop read "no tool
        calls" as "final answer" and returned "", so the run finished with
        status success and no answer — only a thinking block in the UI.
        """
        llm = StreamingLLM([
            # Turn 1: the cut response — 600 chars of reasoning, no
            # content, no tool calls, finish_reason "length".
            [{"content": "", "reasoning_content": "x" * 600,
              "tool_calls": []},
             {"finish_reason": "length"}],
            # Turn 2: after the nudge the model delivers the answer.
            [{"content": "agent-desktop is a desktop-automation CLI",
              "tool_calls": []},
             {"finish_reason": "stop"}],
        ])
        trace = RunTrace(run_id="truncated-thinking")

        answer = await run_turn("what is agent-desktop", llm,
                                make_registry(), stream=True, trace=trace)

        self.assertEqual(answer, "agent-desktop is a desktop-automation CLI")
        # The nudge landed in the conversation before the retry, and the
        # cut reasoning was dropped from the request instead of replayed.
        nudges = [m for m in llm.messages[1]
                  if m["role"] == "user"
                  and "cut off by the model's output limit" in m["content"]]
        self.assertEqual(len(nudges), 1)
        self.assertTrue(is_runtime_user_message(nudges[0]))
        # The wording has to be true for *this* failure: the model was cut
        # off, it did not choose to stop thinking.
        self.assertIn("truncated, not finished", nudges[0]["content"])
        self.assertNotIn("Stop extending your reasoning",
                         nudges[0]["content"])
        self.assertEqual(nudges[0]["metadata"]["kind"], "response_truncated")
        self.assertNotIn("x" * 600,
                         json.dumps(llm.messages[1], ensure_ascii=False))
        # The placeholder describes the truncation instead of claiming the
        # reasoning was merely omitted.
        placeholders = [m for m in llm.messages[1]
                        if m["role"] == "assistant"
                        and "truncated at the output limit" in m["content"]]
        self.assertEqual(len(placeholders), 1)
        # The cut request still records its reasoning on the trace and is
        # not marked final, so the run is diagnosable after the fact.
        cut = [e for e in trace.events
               if e.event_type == "llm.end"
               and e.data.get("finish_reason") == "length"][0]
        self.assertFalse(cut.data["final"])
        self.assertEqual(cut.data["reasoning_chars"], 600)
        nudged = [e for e in trace.events if e.event_type == "llm.nudge"]
        self.assertEqual(len(nudged), 1)
        self.assertEqual(nudged[0].data["kind"], "response_truncated")

    async def test_usage_is_read_by_the_shared_parser(self) -> None:
        """A billed response is parsed once, by ``tokens.response_usage``.

        Two regressions came from hand-rolling the parse here: a provider
        reporting a non-numeric field (``prompt_tokens: "x"``) aborted the
        whole turn instead of counting 0, and a raw OpenAI-shaped usage
        (``prompt_tokens_details.cached_tokens``) silently lost its cache
        hits. Both now go through the same parser the summarizer uses.
        """
        junk = FakeLLM([
            {"content": "answered", "tool_calls": [],
             "usage": {"prompt_tokens": "x", "completion_tokens": None,
                       "cached_tokens": 7}},
        ])
        trace = RunTrace(run_id="usage-junk")
        answer = await run_turn("go", junk, make_registry(), trace=trace)

        self.assertEqual(answer, "answered")
        end = [e for e in trace.events if e.event_type == "agent.end"][0]
        self.assertEqual(end.data["prompt_tokens"], 0)
        self.assertEqual(end.data["completion_tokens"], 0)
        self.assertEqual(end.data["cached_tokens"], 7)

        for stream in (False, True):
            nested = {"prompt_tokens": 100, "completion_tokens": 20,
                      "prompt_tokens_details": {"cached_tokens": 40}}
            llm = (StreamingLLM([
                [{"content": "answered", "tool_calls": []},
                 {"finish_reason": "stop"}, {"usage": nested}],
            ]) if stream else FakeLLM([
                {"content": "answered", "tool_calls": [], "usage": nested},
            ]))
            trace = RunTrace(run_id=f"usage-nested-{stream}")
            await run_turn("go", llm, make_registry(), stream=stream, trace=trace)
            end = [e for e in trace.events if e.event_type == "agent.end"][0]
            self.assertEqual(end.data["prompt_tokens"], 100, stream)
            self.assertEqual(end.data["cached_tokens"], 40, stream)

    async def test_truncated_turn_tokens_are_still_billed(self) -> None:
        """A cut turn is the most expensive one: its usage must be billed.

        The provider charged for the completion that hit ``max_tokens``.
        Because the recovery layer now owns the turn ledger, the rejected
        attempt cannot slip past ``history.record_usage`` on its way to
        the nudge.
        """
        llm = StreamingLLM([
            [{"content": "", "reasoning_content": "x" * 600,
              "tool_calls": []},
             {"finish_reason": "length"},
             {"usage": {"prompt_tokens": 69_339,
                        "completion_tokens": 12_849}}],
            [{"content": "done", "tool_calls": []},
             {"finish_reason": "stop"},
             {"usage": {"prompt_tokens": 10, "completion_tokens": 2}}],
        ])
        trace = RunTrace(run_id="billed-cut")

        answer = await run_turn("what is agent-desktop", llm,
                                make_registry(), stream=True, trace=trace)

        self.assertEqual(answer, "done")
        end = [e for e in trace.events if e.event_type == "agent.end"][0]
        self.assertEqual(end.data["prompt_tokens"], 69_349)
        self.assertEqual(end.data["completion_tokens"], 12_851)

    async def test_cut_with_hidden_reasoning_is_nudged_both_ways(self) -> None:
        """No ``reasoning_content`` must not become a different failure.

        Endpoints that hide the chain of thought return ``length`` with
        nothing at all.  Streaming used to raise ``StreamEmpty`` (replay
        the identical request, hit the same wall); non-streaming read it
        as a truncated thinking turn.  Both paths now agree: nudge.
        """
        streamed = StreamingLLM([
            [{"finish_reason": "length"}],
            [{"content": "streamed answer", "tool_calls": []},
             {"finish_reason": "stop"}],
        ])
        answer = await run_turn("weather", streamed, make_registry(),
                                stream=True)
        self.assertEqual(answer, "streamed answer")
        # No replay: the second request is the nudged one, and it says the
        # cut happened before anything visible came out.
        self.assertEqual(len(streamed.messages), 2)
        placeholder = [m for m in streamed.messages[1]
                       if m["role"] == "assistant"
                       and "before producing any visible content" in m["content"]]
        self.assertEqual(len(placeholder), 1)
        self.assertNotIn("',)", placeholder[0]["content"])

        non_streamed = FakeLLM([
            {"content": "", "finish_reason": "length", "tool_calls": []},
            {"content": "chatted answer", "tool_calls": []},
        ])
        answer = await run_turn("weather", non_streamed, make_registry())
        self.assertEqual(answer, "chatted answer")
        self.assertEqual(len(non_streamed.messages), 2)
        kinds = [m["metadata"]["kind"] for m in non_streamed.messages[1]
                 if m["role"] == "user" and "metadata" in m]
        self.assertEqual(kinds, ["response_truncated"])

    async def test_summary_turn_cut_at_the_limit_still_answers(self) -> None:
        """The forced summary turn has no next turn: fall back, don't raise.

        ``allow_nudge=False`` makes the recovery layer re-raise, and the
        summary turn's own handler turns that into the delivered-work
        answer instead of failing the task at the finish line.
        """
        llm = FakeLLM([
            {"content": "", "tool_calls": [{
                "id": "1", "type": "function",
                "function": {"name": "weather",
                             "arguments": '{"location":"Singapore"}'}}]},
            {"content": "", "finish_reason": "length", "tool_calls": []},
        ])

        conversation = Conversation()
        answer = await run_turn(
            "weather", llm, make_registry(),
            harness=HarnessSpec(control=ControlGenome(max_iterations=1)),
            conversation=conversation)

        self.assertIn("summarising turn was cut off at the output limit", answer)
        self.assertIn("the work above stands as delivered", answer)
        # The answer is the last thing in the conversation, not an empty
        # assistant turn.
        self.assertEqual(conversation.messages[-1],
                         {"role": "assistant", "content": answer})

    def test_trace_span_records_lifecycle(self) -> None:
        trace = RunTrace(run_id="r1")
        with trace.span("operation", iteration=2, request_id="req-1") as meta:
            meta["result_count"] = 3

        with self.assertRaisesRegex(RuntimeError, "failed"):
            with trace.span("failing_operation"):
                raise RuntimeError("failed")

        self.assertEqual(
            [event.event_type for event in trace.events],
            ["operation.start", "operation.end", "failing_operation.start",
             "failing_operation.error", "failing_operation.end"],
        )
        self.assertEqual(trace.events[1].data["result_count"], 3)
        self.assertIn("duration_ms", trace.events[1].data)
        self.assertEqual(trace.events[3].data["error"], "failed")

    async def test_trace_span_marks_cancelled_when_task_is_cancelled(self) -> None:
        trace = RunTrace(run_id="cancelled-span")
        started = asyncio.Event()

        async def work() -> None:
            with trace.span("operation"):
                started.set()
                await asyncio.sleep(60)

        task = asyncio.create_task(work())
        await asyncio.wait_for(started.wait(), timeout=1)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task

        self.assertEqual(
            [event.event_type for event in trace.events],
            ["operation.start", "operation.end"],
        )
        self.assertEqual(trace.events[1].data["status"], "cancelled")
        self.assertNotIn("error", trace.events[1].data)

    async def test_cancelled_turn_marks_agent_and_llm_end_cancelled(self) -> None:
        llm = BlockingLLM()
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "cancelled.jsonl"
            trace = RunTrace(run_id="cancelled-turn", output_path=path)
            task = asyncio.create_task(run_turn(
                "weather", llm, make_registry(), trace=trace,
                harness=NEUTRAL_HARNESS))
            await asyncio.wait_for(llm.started.wait(), timeout=1)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task

            records = [json.loads(line)
                       for line in path.read_text().splitlines()]

        ends = {record["event_type"]: record for record in records
                if record["event_type"].endswith(".end")}
        self.assertEqual(ends["llm.end"]["data"]["status"], "cancelled")
        self.assertEqual(ends["agent.end"]["data"]["status"], "cancelled")
        event_types = [record["event_type"] for record in records]
        self.assertNotIn("agent.error", event_types)
        self.assertNotIn("agent.completed", event_types)

    async def test_run_trace_writes_jsonl(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "runs" / "run-001.jsonl"
            trace = RunTrace(run_id="r1", output_path=path)
            trace.emit("agent.start")
            await trace.flush()

            records = [json.loads(line) for line in path.read_text().splitlines()]
            self.assertEqual(records[0]["event_type"], "agent.start")
            self.assertEqual(records[0]["run_id"], "r1")

    async def test_malformed_json_becomes_observation_and_loop_continues(self) -> None:
        llm = FakeLLM([
            {"content": "", "tool_calls": [{"id": "1", "function": {
                "name": "weather", "arguments": "{"}}]},
            {"content": "recovered", "tool_calls": []},
        ])

        self.assertEqual(await run_turn("weather", llm, make_registry()), "recovered")
        self.assertIn("malformed JSON", llm.messages[1][-1]["content"])

    async def test_invalid_tool_call_never_enters_conversation_history(self) -> None:
        llm = FakeLLM([
            {"content": "I'll check the weather.", "tool_calls": [{"id": "1", "function": {
                "name": "weather", "arguments": "{}"}}]},
            {"content": "recovered", "tool_calls": []},
        ])

        self.assertEqual(await run_turn("weather", llm, make_registry()), "recovered")
        second_request = llm.messages[1]
        assistant_messages = [message for message in second_request
                              if message["role"] == "assistant"]
        self.assertEqual(len(assistant_messages), 1)
        self.assertNotIn("tool_calls", assistant_messages[0])
        self.assertEqual(assistant_messages[0]["content"], "I'll check the weather.")
        self.assertEqual(second_request[-1]["role"], "user")
        self.assertIn("missing required argument: location",
                      second_request[-1]["content"])
        self.assertIn("weather", second_request[-1]["content"])
        self.assertIn("Please retry with corrected arguments.",
                      second_request[-1]["content"])

    async def test_replayed_tool_calls_are_always_valid_json(self) -> None:
        llm = FakeLLM([
            {"content": "", "tool_calls": [
                {"id": "1", "function": {"name": "weather", "arguments": "{"}},
                {"id": "2", "function": {"name": "weather", "arguments": "{}"}},
                {"function": {"name": "weather", "arguments": '{"location":"Paris"}'}},
            ]},
            {"content": "recovered", "tool_calls": []},
        ])

        self.assertEqual(await run_turn("weather", llm, make_registry()), "recovered")
        for request in llm.messages:
            for message in request:
                for tool_call in message.get("tool_calls") or []:
                    parsed = json.loads(tool_call["function"]["arguments"])
                    self.assertIsInstance(parsed, dict)

    async def test_mixed_response_keeps_valid_call_and_drops_invalid(self) -> None:
        llm = FakeLLM([
            {"content": "Inspecting.", "tool_calls": [
                {"id": "good", "function": {
                    "name": "weather", "arguments": '{"location":"Singapore"}'}},
                {"id": "bad", "function": {
                    "name": "weather", "arguments": "{"}},
            ]},
            {"content": "done", "tool_calls": []},
        ])

        self.assertEqual(await run_turn("weather", llm, make_registry()), "done")
        second_request = llm.messages[1]
        assistant = next(message for message in second_request
                         if message["role"] == "assistant")
        self.assertEqual(assistant["content"], "Inspecting.")
        self.assertEqual(len(assistant["tool_calls"]), 1)
        self.assertEqual(assistant["tool_calls"][0]["id"], "good")
        self.assertEqual(assistant["tool_calls"][0]["type"], "function")
        self.assertEqual(json.loads(assistant["tool_calls"][0]["function"]["arguments"]),
                         {"location": "Singapore"})
        tool_messages = [message for message in second_request
                         if message["role"] == "tool"]
        self.assertEqual([message["tool_call_id"] for message in tool_messages],
                         ["good"])
        self.assertEqual(tool_messages[0]["content"], "Singapore")
        rejected = [message for message in second_request
                    if message["role"] == "user" and "malformed JSON" in message["content"]]
        self.assertEqual(len(rejected), 1)

    async def test_rejection_first_batch_keeps_tool_reply_adjacent(self) -> None:
        # tb-v9 regression: an invalid call followed by a valid one used to
        # interleave the rejection notice between the assistant tool_calls
        # and the valid call's tool reply, which providers reject with 400.
        llm = FakeLLM([
            {"content": "", "tool_calls": [
                {"id": "bad", "function": {
                    "name": "missing", "arguments": "{}"}},
                {"id": "good", "function": {
                    "name": "weather", "arguments": '{"location":"Singapore"}'}},
            ]},
            {"content": "done", "tool_calls": []},
        ])
        conversation = Conversation()

        self.assertEqual(
            await run_turn("weather", llm, make_registry(),
                           conversation=conversation,
                           harness=NEUTRAL_HARNESS),
            "done",
        )

        second_request = llm.messages[1]
        assistant_index = next(
            index for index, message in enumerate(second_request)
            if message.get("tool_calls"))
        self.assertEqual(
            [message["role"]
             for message in second_request[assistant_index:assistant_index + 3]],
            ["assistant", "tool", "user"],
        )
        self.assertEqual(
            second_request[assistant_index + 1]["tool_call_id"], "good")
        self.assertEqual(
            second_request[assistant_index + 2]["metadata"]["kind"],
            "tool_rejection",
        )
        # The persisted conversation has the same legal order, so an old
        # session written by this runtime stays sendable.
        stored_index = next(
            index for index, message in enumerate(conversation.messages)
            if message.get("tool_calls"))
        self.assertEqual(
            [message["role"]
             for message in conversation.messages[stored_index:stored_index + 3]],
            ["assistant", "tool", "user"],
        )

    async def test_rejected_tool_call_records_trace_events(self) -> None:
        llm = FakeLLM([
            {"content": "", "tool_calls": [{"id": "1", "function": {
                "name": "weather", "arguments": "{}"}}]},
            {"content": "recovered", "tool_calls": []},
        ])
        trace = RunTrace(run_id="r1")

        self.assertEqual(await run_turn("weather", llm, make_registry(), trace=trace),
                         "recovered")
        self.assertEqual(
            [event.event_type for event in trace.events],
            ["agent.start", "llm.start", "llm.end", "tool.start",
             "tool.error", "tool.end", "llm.start", "llm.end", "agent.end"],
        )
        tool_error = next(event for event in trace.events
                          if event.event_type == "tool.error")
        self.assertEqual(tool_error.data["error"], "missing required argument: location")
        tool_end = next(event for event in trace.events
                        if event.event_type == "tool.end")
        self.assertEqual(tool_end.data["status"], "error")

    async def test_unknown_tool_and_invalid_arguments_are_observations(self) -> None:
        llm = FakeLLM([
            {"content": "", "tool_calls": [
                {"id": "unknown", "function": {"name": "missing", "arguments": "{}"}},
                {"id": "bad", "function": {"name": "weather", "arguments": "{\"location\": 1}"}},
            ]},
            {"content": "recovered", "tool_calls": []},
        ])

        self.assertEqual(await run_turn("weather", llm, make_registry()), "recovered")
        observations = [message["content"] for message in llm.messages[1][-2:]]
        self.assertIn("unknown tool", observations[0])
        self.assertIn("must be string", observations[1])

    async def test_tool_exception_becomes_observation(self) -> None:
        async def failing_tool(location: str) -> str:
            raise RuntimeError("service unavailable")

        llm = FakeLLM([
            {"content": "", "tool_calls": [{"id": "1", "function": {
                "name": "weather", "arguments": '{"location":"Paris"}'}}]},
            {"content": "fallback", "tool_calls": []},
        ])

        self.assertEqual(await run_turn("weather", llm, make_registry(failing_tool)), "fallback")
        self.assertIn("service unavailable", llm.messages[1][-1]["content"])

    async def test_tool_trace_records_error_and_loop_continues(self) -> None:
        async def failing_tool(location: str) -> str:
            raise RuntimeError("service unavailable")

        llm = FakeLLM([
            {"content": "", "tool_calls": [{"id": "1", "function": {
                "name": "weather", "arguments": '{"location":"Paris"}'}}]},
            {"content": "fallback", "tool_calls": []},
        ])
        trace = RunTrace(run_id="r1")

        self.assertEqual(await run_turn("weather", llm, make_registry(failing_tool),
                                        trace=trace), "fallback")
        self.assertEqual(
            [event.event_type for event in trace.events],
            ["agent.start", "llm.start", "llm.end", "tool.start",
             "tool.error", "tool.end", "llm.start", "llm.end", "agent.end"],
        )
        tool_error = next(event for event in trace.events
                          if event.event_type == "tool.error")
        self.assertEqual(tool_error.data["error"], "service unavailable")
        self.assertEqual(tool_error.data["tool"], "weather")
        self.assertEqual(len(llm.messages), 2)
        self.assertIn("service unavailable", llm.messages[1][-1]["content"])

    async def test_missing_tool_call_id_is_correlated_by_the_runtime(self) -> None:
        llm = FakeLLM([
            {"content": "", "tool_calls": [{"function": {
                "name": "weather", "arguments": '{"location":"Paris"}'}}]},
            {"content": "recovered", "tool_calls": []},
        ])
        events = EventEmitter()

        self.assertEqual(await run_turn("weather", llm, make_registry(),
                                        events=events), "recovered")
        # The call executes: an id the provider never sent is the runtime's to
        # invent, not the model's mistake to correct.
        observation = llm.messages[1][-1]
        self.assertEqual(observation["role"], "tool")
        self.assertIn("Paris", observation["content"])
        declared = llm.messages[1][-2]["tool_calls"][0]["id"]
        self.assertTrue(declared.startswith("call_"))
        self.assertEqual(observation["tool_call_id"], declared)
        # The user-facing event stream names the same call as the history.
        started = next(event for event in events.events
                       if event.event_type == "tool.started")
        self.assertEqual(started.call_id, declared)

    async def test_a_padded_tool_name_is_reported_normalized(self) -> None:
        llm = FakeLLM([
            {"content": "", "tool_calls": [{"id": "1", "function": {
                "name": "  weather  ", "arguments": '{"location":"Paris"}'}}]},
            {"content": "done", "tool_calls": []},
        ])
        events = EventEmitter()
        trace = RunTrace(run_id="padded-name")

        await run_turn("weather", llm, make_registry(), events=events,
                       trace=trace)

        started = next(event for event in events.events
                       if event.event_type == "tool.started")
        self.assertEqual(started.data["tool"], "weather")
        trace_start = next(event for event in trace.events
                           if event.event_type == "tool.start")
        self.assertEqual(trace_start.data["tool"], "weather")

    async def test_llm_exception_is_returned(self) -> None:
        trace = RunTrace(run_id="r1")
        self.assertEqual(
            await run_turn("hello", FakeLLM(error=RuntimeError("network down")),
                           make_registry(), trace=trace,
                           harness=NEUTRAL_HARNESS),
            "LLM error: network down",
        )
        self.assertEqual(
            [event.event_type for event in trace.events],
            ["agent.start", "llm.start", "llm.error", "llm.end",
             "agent.error", "agent.end"],
        )
        llm_error = next(event for event in trace.events
                         if event.event_type == "llm.error")
        self.assertEqual(llm_error.data["error"], "network down")
        agent_error = next(event for event in trace.events
                           if event.event_type == "agent.error")
        self.assertEqual(agent_error.data["error"], "LLM error: network down")
        self.assertEqual(agent_error.data["stage"], "llm")

    async def test_conversation_preserves_context_between_turns(self) -> None:
        llm = FakeLLM([
            {"content": "first answer", "tool_calls": []},
            {"content": "second answer", "tool_calls": []},
        ])
        conversation = Conversation()

        self.assertEqual(await run_turn("user input 1", llm, make_registry(),
                                        conversation=conversation),
                         "first answer")
        self.assertEqual(await run_turn("user input 2", llm, make_registry(),
                                        conversation=conversation),
                         "second answer")
        self.assertEqual([message["content"] for message in conversation.messages
                          if message["role"] == "user"], ["user input 1", "user input 2"])
        self.assertEqual([message["content"] for message in llm.messages[1]
                          if message["role"] == "user"], ["user input 1", "user input 2"])
        self.assertNotIn("tool_calls", conversation.messages[1])


class HarnessIntegrationTests(unittest.IsolatedAsyncioTestCase):
    async def test_default_harness_sends_its_system_prompt(self) -> None:
        llm = FakeLLM([{"content": "hi", "tool_calls": []}])

        await run_turn("hello", llm, make_registry())

        self.assertEqual(llm.messages[0][0]["role"], "system")
        self.assertEqual(llm.messages[0][0]["content"],
                         default_harness().prompt.system)

    async def test_system_prompt_gene_is_injected_before_user_message(self) -> None:
        llm = FakeLLM([{"content": "hi", "tool_calls": []},
                       {"content": "again", "tool_calls": []}])
        harness = HarnessSpec(id="with-system",
                              prompt=PromptGenome(system="You are a shell agent."))
        conversation = Conversation()

        await run_turn("hello", llm, make_registry(), harness=harness,
                       conversation=conversation)
        await run_turn("again", llm, make_registry(), harness=harness,
                       conversation=conversation)

        self.assertEqual(llm.messages[0][0],
                         {"role": "system", "content": "You are a shell agent."})
        self.assertEqual(llm.messages[0][1]["role"], "user")
        self.assertEqual([m["role"] for m in conversation.messages].count("system"), 1)

    async def test_iteration_limit_notice_comes_from_harness(self) -> None:
        notice = "CUSTOM STOP NOTICE."
        harness = HarnessSpec(
            prompt=PromptGenome(iteration_limit_notice=notice),
            control=ControlGenome(max_iterations=2))
        llm = FakeLLM([
            {"content": "", "tool_calls": [{"id": "1", "function": {
                "name": "weather", "arguments": '{"location":"Oslo"}'}}]},
            {"content": "", "tool_calls": [{"id": "2", "function": {
                "name": "weather", "arguments": '{"location":"Rome"}'}}]},
            {"content": "summarized", "tool_calls": []},
        ])

        answer = await run_turn("weather", llm, make_registry(), harness=harness)

        self.assertEqual(answer, "summarized")
        self.assertEqual(llm.messages[2][-1]["role"], "user")
        self.assertEqual(llm.messages[2][-1]["content"], notice)
        self.assertEqual(llm.messages[2][-1]["metadata"]["origin"], "runtime")
        self.assertEqual(llm.messages[2][-1]["metadata"]["kind"],
                         "iteration_limit")

    async def test_budget_reminder_is_marked_runtime(self) -> None:
        harness = HarnessSpec(control=ControlGenome(
            max_iterations=5,
            budget_reminder=BudgetReminder(enabled=True,
                                           at_fractions=(0.4,)),
        ))
        llm = FakeLLM([
            {"content": "", "tool_calls": [{"id": "1", "function": {
                "name": "weather", "arguments": '{"location":"Oslo"}'}}]},
            {"content": "done", "tool_calls": []},
        ])
        conversation = Conversation()

        answer = await run_turn("weather", llm, make_registry(),
                                harness=harness, conversation=conversation)

        self.assertEqual(answer, "done")
        reminder = next(
            message for message in conversation.messages
            if message.get("metadata", {}).get("kind") == "budget_reminder"
        )
        self.assertTrue(is_runtime_user_message(reminder))
        self.assertIn("Budget 2/5", reminder["content"])
        self.assertIn("informational, not a restriction", reminder["content"])
        self.assertIn("set a concrete cutoff", reminder["content"])
        self.assertIn("One iteration is one model turn", reminder["content"])
        self.assertNotIn("Source edit so far", reminder["content"])

    async def test_budget_reminder_turns_urgent_near_the_limit(self) -> None:
        harness = HarnessSpec(control=ControlGenome(
            max_iterations=5,
            budget_reminder=BudgetReminder(enabled=True,
                                           at_fractions=(0.8,)),
        ))
        calls = [
            {"content": "", "tool_calls": [{"id": str(i), "function": {
                "name": "weather", "arguments": '{"location":"Oslo"}'}}]}
            for i in range(1, 5)
        ]
        llm = FakeLLM(calls + [{"content": "done", "tool_calls": []}])
        conversation = Conversation()

        answer = await run_turn("weather", llm, make_registry(),
                                harness=harness, conversation=conversation)

        self.assertEqual(answer, "done")
        reminder = next(
            message for message in conversation.messages
            if message.get("metadata", {}).get("kind") == "budget_reminder"
        )
        self.assertIn("Budget 4/5", reminder["content"])
        self.assertIn("stop exploring", reminder["content"])
        self.assertIn("producing and verifying", reminder["content"])

    async def test_max_iterations_defaults_to_harness_control_gene(self) -> None:
        harness = HarnessSpec(control=ControlGenome(max_iterations=1))
        llm = FakeLLM([
            {"content": "", "tool_calls": [{"id": "1", "function": {
                "name": "weather", "arguments": '{"location":"Oslo"}'}}]},
            {"content": "summarized", "tool_calls": []},
        ])

        answer = await run_turn("weather", llm, make_registry(), harness=harness)

        self.assertEqual(answer, "summarized")
        self.assertEqual(len(llm.messages), 2)

    async def test_recovery_gene_formats_tool_error_observation(self) -> None:
        async def failing_tool(location: str) -> str:
            raise RuntimeError("service unavailable")

        llm = FakeLLM([
            {"content": "", "tool_calls": [{"id": "1", "function": {
                "name": "weather", "arguments": '{"location":"Paris"}'}}]},
            {"content": "fallback", "tool_calls": []},
        ])

        await run_turn("weather", llm, make_registry(failing_tool))

        observation = llm.messages[1][-1]["content"]
        self.assertEqual(observation,
                         "Tool error: service unavailable")


class RetryableStreamLLM:
    """Streaming fake whose attempts either raise or yield scripted chunks."""

    def __init__(self, attempts: list[Any]) -> None:
        self.attempts = list(attempts)
        self.calls = 0

    async def chat(self, messages: list[dict[str, Any]],
                   tools: list[dict[str, Any]] | None = None) -> dict[str, Any]:
        raise AssertionError("the runtime should use stream()")

    async def stream(self, messages: list[dict[str, Any]],
                     tools: list[dict[str, Any]] | None = None):
        self.calls += 1
        outcome = self.attempts.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        for chunk in outcome:
            yield chunk


class FlakyChatLLM(FakeLLM):
    """Non-streaming fake that raises once, then serves its responses."""

    def __init__(self, responses: list[dict[str, Any]] | None = None,
                 error: Exception | None = None) -> None:
        super().__init__(responses, error)
        self.calls = 0

    async def chat(self, messages: list[dict[str, Any]],
                   tools: list[dict[str, Any]] | None = None) -> dict[str, Any]:
        self.calls += 1
        if self.error is not None:
            error, self.error = self.error, None
            raise error
        return await super().chat(messages, tools)


def make_retry_harness(**policies: LLMRetryPolicy) -> HarnessSpec:
    entries = {category: LLMRetryPolicy() for category in LLM_RETRY_CATEGORIES}
    entries.update(policies)
    return HarnessSpec(recovery=RecoveryGenome(llm_errors=entries))


class LLMRecoveryTests(unittest.IsolatedAsyncioTestCase):
    ANSWER = [{"content": "It is sunny", "tool_calls": []},
              {"finish_reason": "stop"}]

    async def test_truncated_stream_is_retried_and_recovers(self) -> None:
        llm = RetryableStreamLLM([[{"content": "partial"}], list(self.ANSWER)])
        harness = make_retry_harness(stream_truncated=LLMRetryPolicy(
            max_retries=1, backoff="none", base_delay=0.5))
        trace = RunTrace(run_id="retry-truncated")

        answer = await run_turn("weather", llm, make_registry(), stream=True,
                                harness=harness, trace=trace)

        self.assertEqual(answer, "It is sunny")
        self.assertEqual(llm.calls, 2)
        retries = [event for event in trace.events
                   if event.event_type == "llm.retry"]
        self.assertEqual(len(retries), 1)
        self.assertEqual(retries[0].data["category"], "stream_truncated")
        self.assertEqual(retries[0].data["attempt"], 1)
        self.assertEqual(retries[0].data["max_retries"], 1)

    async def test_empty_stream_is_retried_once(self) -> None:
        llm = RetryableStreamLLM([[{"finish_reason": "stop"}],
                                  list(self.ANSWER)])
        harness = make_retry_harness(stream_empty=LLMRetryPolicy(
            max_retries=1, backoff="none"))

        answer = await run_turn("weather", llm, make_registry(), stream=True,
                                harness=harness)

        self.assertEqual(answer, "It is sunny")
        self.assertEqual(llm.calls, 2)

    async def test_idle_timeout_is_classified_and_retried(self) -> None:
        llm = RetryableStreamLLM([TimeoutError(), list(self.ANSWER)])
        harness = make_retry_harness(stream_idle_timeout=LLMRetryPolicy(
            max_retries=1, backoff="none"))

        answer = await run_turn("weather", llm, make_registry(), stream=True,
                                harness=harness)

        self.assertEqual(answer, "It is sunny")
        self.assertEqual(llm.calls, 2)

    async def test_exhausted_retries_fail_the_turn(self) -> None:
        partial = [{"content": "partial"}]
        llm = RetryableStreamLLM([partial, partial])
        harness = make_retry_harness(stream_truncated=LLMRetryPolicy(
            max_retries=1, backoff="none"))

        answer = await run_turn("weather", llm, make_registry(), stream=True,
                                harness=harness)

        self.assertTrue(answer.startswith("LLM error:"))
        self.assertIn("finish_reason", answer)
        self.assertEqual(llm.calls, 2)

    async def test_default_harness_never_retries_llm_errors(self) -> None:
        llm = RetryableStreamLLM([[{"content": "partial"}],
                                  list(self.ANSWER)])

        answer = await run_turn("weather", llm, make_registry(), stream=True,
                                harness=HarnessSpec())

        self.assertTrue(answer.startswith("LLM error:"))
        self.assertEqual(llm.calls, 1)

    async def test_policies_apply_only_to_their_own_category(self) -> None:
        llm = RetryableStreamLLM([[{"content": "partial"}],
                                  list(self.ANSWER)])
        harness = make_retry_harness(stream_empty=LLMRetryPolicy(
            max_retries=3, backoff="none"))

        answer = await run_turn("weather", llm, make_registry(), stream=True,
                                harness=harness)

        self.assertTrue(answer.startswith("LLM error:"))
        self.assertEqual(llm.calls, 1)

    async def test_provider_error_is_retried_on_non_streaming_path(self) -> None:
        llm = FlakyChatLLM([{"content": "It is sunny", "tool_calls": []}],
                           error=ValueError("provider hiccup"))
        harness = make_retry_harness(provider_error=LLMRetryPolicy(
            max_retries=1, backoff="none"))

        answer = await run_turn("weather", llm, make_registry(),
                                harness=harness)

        self.assertEqual(answer, "It is sunny")
        self.assertEqual(llm.calls, 2)

    async def test_fixed_backoff_sleeps_with_computed_delay(self) -> None:
        llm = RetryableStreamLLM([[{"content": "partial"}],
                                  list(self.ANSWER)])
        harness = make_retry_harness(stream_truncated=LLMRetryPolicy(
            max_retries=1, backoff="fixed", base_delay=0.25))

        with mock.patch.object(request_module.asyncio, "sleep",
                               new=mock.AsyncMock()) as fake_sleep:
            answer = await run_turn("weather", llm, make_registry(),
                                    stream=True, harness=harness)

        self.assertEqual(answer, "It is sunny")
        fake_sleep.assert_awaited_once_with(0.25)

    async def test_reasoning_budget_bypasses_retry_and_nudges_instead(self) -> None:
        previous = environ.get("AGENT_RUNTIME_MAX_REASONING_CHARS")
        environ["AGENT_RUNTIME_MAX_REASONING_CHARS"] = "10"
        try:
            llm = RetryableStreamLLM([[{"reasoning_content": "y" * 40}],
                                      list(self.ANSWER)])
            # A generous provider_error budget proves the guard never reaches it.
            harness = make_retry_harness(provider_error=LLMRetryPolicy(
                max_retries=5, backoff="none"))

            answer = await run_turn("weather", llm, make_registry(),
                                    stream=True, harness=harness)
        finally:
            if previous is None:
                environ.pop("AGENT_RUNTIME_MAX_REASONING_CHARS", None)
            else:
                environ["AGENT_RUNTIME_MAX_REASONING_CHARS"] = previous

        self.assertEqual(answer, "It is sunny")
        self.assertEqual(llm.calls, 2)


class StreamingConfigTests(unittest.TestCase):
    def test_use_streaming_defaults_to_on(self) -> None:
        previous = environ.pop("AGENT_RUNTIME_STREAM", None)
        try:
            self.assertTrue(use_streaming(RuntimeConfig.from_env()))
        finally:
            if previous is not None:
                environ["AGENT_RUNTIME_STREAM"] = previous

    def test_use_streaming_reads_env(self) -> None:
        previous = environ.get("AGENT_RUNTIME_STREAM")
        try:
            for raw, expected in [("0", False), ("false", False), ("off", False),
                                  ("1", True), ("yes", True)]:
                environ["AGENT_RUNTIME_STREAM"] = raw
                self.assertIs(use_streaming(RuntimeConfig.from_env()), expected)
        finally:
            if previous is None:
                environ.pop("AGENT_RUNTIME_STREAM", None)
            else:
                environ["AGENT_RUNTIME_STREAM"] = previous


class AgentTurnClassTests(unittest.IsolatedAsyncioTestCase):
    async def test_direct_class_run_matches_run_turn_behavior(self) -> None:
        llm = FakeLLM([
            {"content": "", "tool_calls": [{"id": "1", "function": {
                "name": "weather", "arguments": '{"location":"Singapore"}'}}]},
            {"content": "It is sunny", "tool_calls": []},
        ])
        trace = RunTrace(run_id="r-turn")

        answer = await create_agent_turn("weather", llm, make_registry(),
                                         trace=trace).run()

        self.assertEqual(answer, "It is sunny")
        self.assertEqual(
            [event.event_type for event in trace.events],
            ["agent.start", "llm.start", "llm.end", "tool.start", "tool.end",
             "llm.start", "llm.end", "agent.end"],
        )

    async def test_class_attributes_bind_harness_defaults(self) -> None:
        llm = FakeLLM([{"content": "hi", "tool_calls": []}])
        turn = create_agent_turn("hello", llm, make_registry())

        self.assertEqual(turn.max_iterations, turn.harness.control.max_iterations)
        self.assertIs(turn.trace.harness, turn.harness)
        self.assertIs(turn.events.run_id, turn.trace.run_id)
        await turn.run()

    def test_stream_defaults_to_runtime(self) -> None:
        llm = FakeLLM([{"content": "hi", "tool_calls": []}])
        runtime = RuntimeConfig(model="m", base_url=None, streaming=False)

        turn = create_agent_turn("hello", llm, make_registry(), runtime=runtime)

        self.assertFalse(turn.runtime.streaming)

    def test_explicit_stream_overrides_runtime(self) -> None:
        llm = FakeLLM([{"content": "hi", "tool_calls": []}])
        runtime = RuntimeConfig(model="m", base_url=None, streaming=False)

        turn = create_agent_turn("hello", llm, make_registry(),
                                 runtime=runtime, stream=True)

        self.assertTrue(turn.runtime.streaming)

    async def test_class_attributes_honor_overrides(self) -> None:
        llm = FakeLLM([
            {"content": "", "tool_calls": [{"id": "1", "function": {
                "name": "weather", "arguments": '{"location":"Oslo"}'}}]},
            {"content": "summarized", "tool_calls": []},
        ])
        harness = HarnessSpec(control=ControlGenome(max_iterations=1))

        answer = await create_agent_turn("weather", llm, make_registry(),
                                         harness=harness).run()

        self.assertEqual(answer, "summarized")
        self.assertEqual(len(llm.messages), 2)


class PlainAnswerFinishTests(unittest.IsolatedAsyncioTestCase):
    async def test_answer_without_tools_ends_turn_immediately(self) -> None:
        llm = FakeLLM([{"content": "done", "tool_calls": []}])
        events = EventEmitter(run_id="plain-answer")

        answer = await run_turn("fix it", llm, make_registry(), events=events)

        self.assertEqual(answer, "done")
        self.assertEqual(len(llm.messages), 1)
        completed = [e for e in events.events
                     if e.event_type == "agent.completed"]
        self.assertEqual(completed[-1].data["answer"], "done")

    async def test_last_iteration_text_is_accepted(self) -> None:
        llm = FakeLLM([{"content": "done", "tool_calls": []}])
        harness = HarnessSpec(control=ControlGenome(max_iterations=1))

        answer = await run_turn("fix it", llm, make_registry(), harness=harness)

        self.assertEqual(answer, "done")
        self.assertEqual(len(llm.messages), 1)


class ReasoningEchoBudgetTests(unittest.IsolatedAsyncioTestCase):
    """The loop must hand the adapter's echo decision to the budget layer.

    Regression for the cross-tool "amnesia" loop: when wire and budget each
    derived the policy on their own, a gateway run could strip reasoning on
    the wire while still charging for it (or vice versa).  These tests run
    the real turn assembly, so a future divergence fails here.
    """

    @staticmethod
    def _harness() -> HarnessSpec:
        # Tiny char budget so 5k of reasoning decides the compaction gate.
        return HarnessSpec(context=ContextGenome(
            strategy="compact_observations",
            budget_unit="chars",
            context_budget=200,
            window_rounds=0,
            keep_recent_rounds=0))

    async def _run(self, *, echo: bool) -> RunTrace:
        llm = FakeLLM([
            {"content": "", "reasoning_content": "r" * 5_000,
             "tool_calls": [{"id": "1", "function": {
                 "name": "weather", "arguments": '{"location":"Oslo"}'}}]},
            {"content": "done", "tool_calls": []},
        ])
        llm.echo_reasoning = echo
        trace = RunTrace(run_id=f"echo-{echo}")

        answer = await run_turn("weather", llm, make_registry(),
                                harness=self._harness(), trace=trace)

        self.assertEqual(answer, "done")
        return trace

    @staticmethod
    def _compacted(trace: RunTrace) -> bool:
        return any(event.event_type.startswith("context.")
                   for event in trace.events)

    async def test_replayed_reasoning_counts_toward_the_budget(self) -> None:
        trace = await self._run(echo=True)

        self.assertTrue(self._compacted(trace))

    async def test_stripped_reasoning_does_not_count_toward_the_budget(self) -> None:
        trace = await self._run(echo=False)

        self.assertFalse(self._compacted(trace))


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
