import sys
import tempfile
import unittest
from pathlib import Path


sys.path.insert(0, str(Path(__file__).parents[2] / "src"))

from agent_runtime.agent.runtime_message import is_runtime_user_message
from agent_runtime.agent.turn_factory import run_turn
from agent_runtime.agent.tool_dispatch import (
    ToolCallContractError,
    available_tools_hint,
    classify_tool_calls,
    rejected_observation_message,
    tool_call_payload,
    tool_observation_message,
    tool_trace_metadata,
    validate_tool_call,
)
from agent_runtime.harness import from_dict
from agent_runtime.tools.tools import builtin_tool_specs, create_default_registry
from agent_runtime.execution.local import LocalWorkspace
from agent_runtime.trace import RunTrace


def _schemas() -> list[dict]:
    workspace = LocalWorkspace()
    return [spec.schema for spec in builtin_tool_specs(workspace=workspace)]


def _call(name: str, arguments: str = "{}") -> dict:
    return {"id": "call_1", "type": "function",
            "function": {"name": name, "arguments": arguments}}


class UnknownToolHintTests(unittest.TestCase):
    def test_unknown_tool_lists_available_tools(self) -> None:
        with self.assertRaisesRegex(ValueError, "unknown tool: grep") as caught:
            validate_tool_call(_call("grep"), _schemas())
        message = str(caught.exception)
        for tool in ("run_command", "read_file", "edit_file", "apply_patch",
                     "write_file", "grep_search", "find_files"):
            self.assertIn(tool, message)

    def test_hint_contains_no_guessing(self) -> None:
        hint = available_tools_hint(_schemas())
        self.assertNotIn("did you mean", hint.lower())
        self.assertNotIn("grep_search", available_tools_hint([]))

    def test_hint_follows_registry_not_hardcoded_list(self) -> None:
        schemas = _schemas()
        hint = available_tools_hint(schemas)
        names = [s["function"]["name"] for s in schemas]
        for name in names:
            self.assertIn(name, hint)

    def test_known_tool_still_validates(self) -> None:
        validated = validate_tool_call(
            _call("grep_search", '{"pattern": "x"}'), _schemas())
        self.assertEqual(validated.name, "grep_search")

    def test_classify_marks_unknown_without_raising(self) -> None:
        (outcome,) = classify_tool_calls([_call("bash")], _schemas())
        self.assertIsNone(outcome.validated)
        self.assertIsNotNone(outcome.rejection)
        self.assertIn("Available tools", str(outcome.rejection))


class NestedArgumentValidationTests(unittest.TestCase):
    """Constraints declared inside a schema are enforced before execution."""

    def test_flat_alternating_edits_are_rejected_before_the_handler(self) -> None:
        arguments = ('{"path": "a.py", "edits": '
                     '[{"old_text": "x"}, {"new_text": "y"}]}')
        with self.assertRaisesRegex(ValueError,
                                    r"apply_patch: edits\[1\] must be exactly "
                                    r"one object") as caught:
            validate_tool_call(_call("apply_patch", arguments), _schemas())
        self.assertIn("got {'old_text'}", str(caught.exception))

    def test_valid_edits_still_pass(self) -> None:
        arguments = ('{"path": "a.py", "edits": '
                     '[{"old_text": "x", "new_text": "y"}]}')
        validated = validate_tool_call(_call("apply_patch", arguments),
                                       _schemas())
        self.assertEqual(validated.name, "apply_patch")

    def test_rejection_is_recorded_without_raising(self) -> None:
        arguments = '{"path": "a.py", "edits": [{"old_text": "x"}]}'
        (outcome,) = classify_tool_calls(
            [_call("apply_patch", arguments)], _schemas())
        self.assertIsNone(outcome.validated)
        self.assertIn("must be exactly one object", str(outcome.rejection))


class ObservationProvenanceTests(unittest.TestCase):
    def test_missing_call_id_is_synthesized_by_the_runtime(self) -> None:
        raw = {"type": "function",
               "function": {"name": "grep_search",
                            "arguments": '{"pattern": "x"}'}}

        validated = validate_tool_call(raw, _schemas())

        self.assertTrue(validated.id.startswith("call_"))

    def test_synthesized_ids_are_unique(self) -> None:
        raw = {"type": "function",
               "function": {"name": "grep_search",
                            "arguments": '{"pattern": "x"}'}}

        first = validate_tool_call(raw, _schemas())
        second = validate_tool_call(raw, _schemas())

        self.assertNotEqual(first.id, second.id)

    def test_a_whitespace_id_is_synthesized_too(self) -> None:
        raw = {"id": "   ", "type": "function",
               "function": {"name": "grep_search",
                            "arguments": '{"pattern": "x"}'}}

        validated = validate_tool_call(raw, _schemas())

        self.assertTrue(validated.id.startswith("call_"))

    def test_a_synthesized_id_is_logged(self) -> None:
        raw = {"type": "function",
               "function": {"name": "grep_search",
                            "arguments": '{"pattern": "x"}'}}

        with self.assertLogs("agent_runtime.agent.tool_dispatch",
                             level="WARNING") as logs:
            validated = validate_tool_call(raw, _schemas())

        self.assertIn(validated.id, logs.output[0])

    def test_a_rejected_call_logs_no_synthesized_id(self) -> None:
        # The id would be discarded with the call, so it must not be invented.
        raw = {"type": "function",
               "function": {"name": "grep", "arguments": "{}"}}

        with self.assertNoLogs("agent_runtime.agent.tool_dispatch",
                               level="WARNING"):
            with self.assertRaises(ValueError):
                validate_tool_call(raw, _schemas())

    def test_blank_provider_extras_never_reach_the_history(self) -> None:
        raw = {"id": "call_1", "type": "function",
               "function": {"name": "grep_search",
                            "arguments": '{"pattern": "x"}'},
               "extra_content": {"google": {}}}

        validated = validate_tool_call(raw, _schemas())

        self.assertEqual(validated.extras, {})

    def test_falsy_non_string_arguments_are_a_contract_error(self) -> None:
        for arguments in (0, False, [], {}):
            raw = {"id": "call_1", "type": "function",
                   "function": {"name": "grep_search",
                                "arguments": arguments}}
            with self.assertRaises(ToolCallContractError):
                validate_tool_call(raw, _schemas())

    def test_absent_arguments_default_to_an_empty_object(self) -> None:
        for arguments in (None, ""):
            raw = {"id": "call_1", "type": "function",
                   "function": {"name": "grep_search",
                                "arguments": arguments}}
            # The default "{}" reaches schema validation instead of being
            # rejected as a wire-contract violation.
            with self.assertRaises(ValueError) as caught:
                validate_tool_call(raw, _schemas())

            self.assertNotIsInstance(caught.exception, ToolCallContractError)
            self.assertIn("missing required argument", str(caught.exception))

    def test_client_broken_calls_are_contract_errors(self) -> None:
        for raw in ({}, {"id": "call_1"},
                    {"id": "call_1", "function": {"name": "grep_search",
                                                  "arguments": {"pattern": "x"}}}):
            with self.assertRaises(ToolCallContractError):
                validate_tool_call(raw, _schemas())

    def test_a_whitespace_only_tool_name_is_a_contract_error(self) -> None:
        with self.assertRaises(ToolCallContractError):
            validate_tool_call(_call("   "), _schemas())

    def test_a_padded_tool_name_is_normalized(self) -> None:
        validated = validate_tool_call(
            _call("  grep_search  ", '{"pattern": "x"}'), _schemas())

        self.assertEqual(validated.name, "grep_search")

    def test_observation_carries_the_declared_call_id(self) -> None:
        message = tool_observation_message("call_1", "sunny")

        self.assertEqual(message, {"role": "tool", "tool_call_id": "call_1",
                                   "content": "sunny"})

    def test_rejected_observation_is_marked_runtime(self) -> None:
        message = rejected_observation_message(
            "Tool call to weather was rejected.")

        self.assertEqual(message["role"], "user")
        self.assertTrue(is_runtime_user_message(message))
        self.assertEqual(message["metadata"]["kind"], "tool_rejection")
        self.assertIn("corrected arguments", message["content"])

    def test_contract_rejection_does_not_ask_for_corrected_arguments(self) -> None:
        message = rejected_observation_message(
            "Tool call to weather was rejected and not executed.", contract=True)

        content = message["content"].lower()
        self.assertIn("dropped by the runtime", content)
        self.assertNotIn("retry", content)
        self.assertNotIn("corrected arguments", content)

    def test_payload_reports_the_normalized_tool_name(self) -> None:
        raw = {"id": "call_1",
               "function": {"name": "  grep_search  ",
                            "arguments": '{"pattern": "x"}'}}

        self.assertEqual(tool_call_payload(raw)["tool"], "grep_search")
        self.assertEqual(tool_call_payload(raw, name="canonical")["tool"],
                         "canonical")
        self.assertEqual(tool_trace_metadata(raw)["tool"], "grep_search")


class FakeLLM:
    """Replays one canned assistant turn, then a plain-text finish."""

    def __init__(self, tool_calls: list[dict]) -> None:
        self.tool_calls = tool_calls
        self.turn = 0

    async def chat(self, messages: list[dict],
                   tools: list[dict] | None = None) -> dict:
        self.turn += 1
        if self.turn == 1:
            return {"content": "", "tool_calls": self.tool_calls}
        return {"content": "done", "tool_calls": []}


def _run_one_turn_async(directory: str,
                          tool_calls: list[dict]) -> str:
    """Drive a single agent turn with a real registry rooted at directory."""
    registry = create_default_registry(
        workspace=LocalWorkspace(directory),
        enabled=["write_file", "read_file", "edit_file", "apply_patch"])
    harness = from_dict({"control": {"max_iterations": 3}})
    return run_turn("hi", FakeLLM(tool_calls), registry,
                    harness=harness,
                    trace=RunTrace(run_id="t"))


class WorkspaceContainmentLoopTests(unittest.IsolatedAsyncioTestCase):
    async def test_escape_write_never_touches_disk(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            answer = await _run_one_turn_async(
                directory, [_call("write_file",
                                  '{"path": "../outside.txt", '
                                  '"content": "pwned"}')])

        self.assertNotIn("pwned", answer)
        self.assertFalse((Path(directory, "outside.txt")).exists())
        self.assertFalse((Path(directory).parent / "outside.txt").exists())

    async def test_typo_path_creates_nothing(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            await _run_one_turn_async(
                directory, [_call("write_file",
                                  '{"path": "nope/new.py", '
                                  '"content": "x"}')])

        self.assertFalse((Path(directory) / "nope").exists())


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
