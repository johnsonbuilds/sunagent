import sys
import unittest
from pathlib import Path
from typing import Any


sys.path.insert(0, str(Path(__file__).parents[2] / "src"))

from agent_runtime.agent.turn_factory import run_turn
from agent_runtime.agent.tool_error_budget import (
    SameToolErrorBudget,
    error_signature,
)
from agent_runtime.agent.turn_history import Conversation
from agent_runtime.events import EventEmitter
from agent_runtime.harness import (
    HarnessError,
    HarnessSpec,
    RecoveryGenome,
    from_dict,
)
from agent_runtime.tools.tools import ToolRegistry, ToolSpec
from agent_runtime.trace import RunTrace


WEATHER_SCHEMA = {
    "type": "object",
    "properties": {"location": {"type": "string"}},
    "required": ["location"],
}


class FakeLLM:
    def __init__(self, responses: list[dict[str, Any]]) -> None:
        self.responses = list(responses)
        self.messages: list[list[dict[str, Any]]] = []

    async def chat(self, messages: list[dict[str, Any]],
                   tools: list[dict[str, Any]] | None = None) -> dict[str, Any]:
        self.messages.append(messages.copy())
        return self.responses.pop(0)


def tool_call_response(call_id: str = "1") -> dict[str, Any]:
    return {"content": "", "tool_calls": [{"id": call_id, "function": {
        "name": "weather", "arguments": '{"location":"Paris"}'}}]}


def make_registry(handler: Any) -> ToolRegistry:
    return ToolRegistry([ToolSpec("weather", "", WEATHER_SCHEMA, handler)])


def make_harness(max_retries: int) -> HarnessSpec:
    return HarnessSpec(
        recovery=RecoveryGenome(tool_error_max_retries=max_retries))


class ErrorSignatureTests(unittest.TestCase):
    def test_line_numbers_are_ignored(self) -> None:
        self.assertEqual(
            error_signature("apply_patch: line 6: unterminated block (x)"),
            error_signature("apply_patch: line 99: unterminated block (x)"))

    def test_different_reasons_stay_different(self) -> None:
        self.assertNotEqual(
            error_signature("apply_patch: line 6: unterminated block"),
            error_signature("unexpected argument 'foo'"))

    def test_case_and_whitespace_are_ignored(self) -> None:
        self.assertEqual(error_signature("  Service UNAVAILABLE\ntail"),
                         "service unavailable")


class SameToolErrorBudgetTests(unittest.TestCase):
    def test_trips_on_third_consecutive_identical_failure(self) -> None:
        budget = SameToolErrorBudget(3)
        self.assertEqual(budget.note_failure("t", ValueError("boom")),
                         (1, False))
        self.assertEqual(budget.note_failure("t", ValueError("boom")),
                         (2, False))
        self.assertEqual(budget.note_failure("t", ValueError("boom")),
                         (3, True))

    def test_success_resets_the_count(self) -> None:
        budget = SameToolErrorBudget(2)
        budget.note_failure("t", ValueError("boom"))
        budget.note_success()
        self.assertEqual(budget.note_failure("t", ValueError("boom")),
                         (1, False))

    def test_different_error_resets_the_count(self) -> None:
        budget = SameToolErrorBudget(2)
        budget.note_failure("t", ValueError("boom-a"))
        self.assertEqual(budget.note_failure("t", ValueError("boom-b")),
                         (1, False))

    def test_different_tool_resets_the_count(self) -> None:
        budget = SameToolErrorBudget(2)
        budget.note_failure("tool-a", ValueError("boom"))
        self.assertEqual(budget.note_failure("tool-b", ValueError("boom")),
                         (1, False))

    def test_zero_disables_the_guard(self) -> None:
        budget = SameToolErrorBudget(0)
        for _ in range(5):
            self.assertEqual(budget.note_failure("t", ValueError("boom"))[1],
                             False)


class LoopGuardTests(unittest.IsolatedAsyncioTestCase):
    async def test_same_execution_error_three_times_stops_early(self) -> None:
        async def failing_tool(location: str) -> str:
            raise RuntimeError("service unavailable")

        llm = FakeLLM([tool_call_response("1"), tool_call_response("2"),
                       tool_call_response("3"), tool_call_response("4")])
        trace = RunTrace(run_id="guard")

        answer = await run_turn("weather", llm, make_registry(failing_tool),
                                harness=make_harness(3), trace=trace)

        self.assertTrue(answer.startswith("STOPPED_SAME_TOOL_ERROR:"))
        self.assertIn("weather", answer)
        self.assertIn("3 times in a row", answer)
        # Stopped before the 4th LLM request instead of burning iterations.
        self.assertEqual(len(llm.messages), 3)
        guards = [e for e in trace.events if e.event_type == "loop.guard"]
        self.assertEqual(len(guards), 1)
        self.assertEqual(guards[0].data["consecutive"], 3)

    async def test_same_validation_rejection_three_times_stops_early(self) -> None:
        async def ok_tool(location: str) -> str:
            return location

        bad = {"content": "", "tool_calls": [{"id": "1", "function": {
            "name": "weather", "arguments": "{}"}}]}
        llm = FakeLLM([bad, bad, bad])

        answer = await run_turn("weather", llm, make_registry(ok_tool),
                                harness=make_harness(3))

        self.assertTrue(answer.startswith("STOPPED_SAME_TOOL_ERROR:"))
        self.assertEqual(len(llm.messages), 3)

    async def test_repeated_contract_violation_fails_the_run(self) -> None:
        """A call shape the model cannot repair must not read as a model error.

        ``arguments`` arriving as an object is a wire-contract violation, so
        the fuse reports a runtime-side failure (``runtime.error`` → failed
        run) instead of asking the user to handle it manually.
        """
        async def ok_tool(location: str) -> str:
            return location

        broken = {"content": "", "tool_calls": [{"id": "1", "function": {
            "name": "weather", "arguments": {"location": "Paris"}}}]}
        llm = FakeLLM([broken, broken, broken])
        events = EventEmitter()
        conversation = Conversation()

        answer = await run_turn("weather", llm, make_registry(ok_tool),
                                harness=make_harness(3), events=events,
                                conversation=conversation)

        self.assertTrue(answer.startswith("TOOL_CONTRACT_ERROR:"))
        self.assertEqual(len(llm.messages), 3)
        kinds = [event.event_type for event in events.events]
        self.assertIn("runtime.error", kinds)
        self.assertNotIn("agent.completed", kinds)
        # A runtime-defect notice must not become context for the next turn.
        self.assertFalse([message for message in conversation.messages
                          if "TOOL_CONTRACT_ERROR" in str(message.get("content"))])

    async def test_a_guard_stop_stays_out_of_the_conversation(self) -> None:
        """The stop notice is addressed to the user; the model never said it."""
        async def failing_tool(location: str) -> str:
            raise RuntimeError("service unavailable")

        llm = FakeLLM([tool_call_response("1"), tool_call_response("2"),
                       tool_call_response("3")])
        conversation = Conversation()

        answer = await run_turn("weather", llm, make_registry(failing_tool),
                                harness=make_harness(3),
                                conversation=conversation)

        self.assertTrue(answer.startswith("STOPPED_SAME_TOOL_ERROR:"))
        self.assertFalse([message for message in conversation.messages
                          if message.get("role") == "assistant"
                          and "STOPPED_SAME_TOOL_ERROR" in str(message.get("content"))])

    async def test_success_in_between_prevents_the_stop(self) -> None:
        calls = {"n": 0}

        async def flaky_tool(location: str) -> str:
            calls["n"] += 1
            if calls["n"] in (1, 2, 4, 5):
                raise RuntimeError("service unavailable")
            return "sunny"

        llm = FakeLLM([tool_call_response("1"), tool_call_response("2"),
                       tool_call_response("3"), tool_call_response("4"),
                       tool_call_response("5"),
                       {"content": "done", "tool_calls": []}])

        answer = await run_turn("weather", llm, make_registry(flaky_tool),
                                harness=make_harness(3))

        self.assertEqual(answer, "done")

    async def test_zero_disables_the_guard(self) -> None:
        async def failing_tool(location: str) -> str:
            raise RuntimeError("service unavailable")

        llm = FakeLLM([tool_call_response("1"), tool_call_response("2"),
                       {"content": "gave up", "tool_calls": []}])
        trace = RunTrace(run_id="guard-off")

        answer = await run_turn("weather", llm, make_registry(failing_tool),
                                harness=make_harness(0), trace=trace)

        self.assertEqual(answer, "gave up")
        self.assertEqual(
            [e for e in trace.events if e.event_type == "loop.guard"], [])


class RecoveryGeneParsingTests(unittest.TestCase):
    def test_default_is_zero_and_disables_the_guard(self) -> None:
        self.assertEqual(from_dict({}).recovery.tool_error_max_retries, 0)

    def test_manifest_value_is_accepted(self) -> None:
        spec = from_dict({"recovery": {"tool_error_max_retries": 3}})
        self.assertEqual(spec.recovery.tool_error_max_retries, 3)

    def test_negative_and_non_integer_are_rejected(self) -> None:
        with self.assertRaisesRegex(HarnessError, "tool_error_max_retries"):
            from_dict({"recovery": {"tool_error_max_retries": -1}})
        with self.assertRaisesRegex(HarnessError, "tool_error_max_retries"):
            from_dict({"recovery": {"tool_error_max_retries": "many"}})

    def test_code_v2_derives_from_code_v1_with_only_the_new_gene(self) -> None:
        parent = from_dict({})
        child = from_dict({"recovery": {"tool_error_max_retries": 3}})
        self.assertEqual(child.recovery.tool_error_max_retries, 3)
        self.assertEqual(parent.recovery.tool_error_max_retries, 0)
        self.assertNotEqual(child.genes_hash, parent.genes_hash)

    def test_code_v2_manifest_loads_standalone(self) -> None:
        spec = from_dict({"recovery": {"tool_error_max_retries": 3}})
        self.assertEqual(spec.recovery.tool_error_max_retries, 3)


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
