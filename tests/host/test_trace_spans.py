import json
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

sys.path.insert(0, str(Path(__file__).parents[2]))
sys.path.insert(0, str(Path(__file__).parents[2] / "src"))

from sunagent_host.trace_spans import ReadBudget, read_trace


def _event(event_type, data, *, iteration=1, timestamp=100.0, spaced=False):
    event = {"run_id": "run-test", "event_id": "evt-1",
             "event_type": event_type, "timestamp": timestamp,
             "iteration": iteration, "data": data}
    if spaced:
        return json.dumps(event) + "\n"
    return json.dumps(event, separators=(",", ":")) + "\n"


class TraceSpansTests(unittest.TestCase):
    def setUp(self):
        self._dir = TemporaryDirectory()
        self.addCleanup(self._dir.cleanup)
        self.path = Path(self._dir.name) / "run-test.jsonl"

    def _write(self, *lines):
        self.path.write_text("".join(lines), encoding="utf-8")
        return self.path

    def _read(self, budget=None):
        return read_trace(self.path, run_id="run-test",
                          budget=budget or ReadBudget())

    def test_llm_end_becomes_one_span(self):
        self._write(_event("llm.end", {"status": "success", "duration_ms": 1500},
                           timestamp=102.0))
        facts = self._read()
        self.assertEqual(len(facts.spans), 1)
        span = facts.spans[0]
        self.assertEqual((span.kind, span.status), ("llm", "success"))
        self.assertAlmostEqual(span.start, 100.5)
        self.assertAlmostEqual(span.end, 102.0)
        self.assertEqual(facts.llm_requests, 1)

    def test_failed_llm_end_is_not_a_request(self):
        self._write(_event("llm.end", {"status": "error", "duration_ms": 10}),
                    _event("llm.end", {"status": "success", "duration_ms": 10}))
        facts = self._read()
        self.assertEqual(facts.llm_requests, 1)
        self.assertEqual(len(facts.spans), 2)

    def test_tool_end_counts_and_tool_error_is_ignored(self):
        # The same failure emits ``tool.error`` *and* ``tool.end(status=error)``.
        self._write(
            _event("tool.start", {"tool": "apply_patch"}),
            _event("tool.error", {"tool": "apply_patch", "error_kind": "value_error"}),
            _event("tool.end", {"tool": "apply_patch", "status": "error",
                                "duration_ms": 120.0, "exec_ms": 100.0,
                                "error_kind": "value_error"}),
            _event("tool.end", {"tool": "run_command", "status": "success",
                                "duration_ms": 50.0, "exec_ms": 40.0}),
        )
        facts = self._read()
        patch = facts.tools["apply_patch"]
        self.assertEqual((patch.calls, patch.errors), (1, 1))
        self.assertEqual(dict(patch.error_kinds), {"value_error": 1})
        # ``total_ms`` prefers exec_ms over the whole-span duration.
        self.assertAlmostEqual(patch.total_ms, 100.0)
        self.assertAlmostEqual(facts.tools["run_command"].total_ms, 40.0)
        self.assertEqual(len(facts.spans), 2)

    def test_tool_total_falls_back_to_duration_without_exec_ms(self):
        self._write(_event("tool.end", {"tool": "read_file", "status": "success",
                                        "duration_ms": 33.0}))
        facts = self._read()
        self.assertAlmostEqual(facts.tools["read_file"].total_ms, 33.0)

    def test_context_events_split_compaction_from_attempts(self):
        self._write(
            _event("context.llm_summary", {"duration_ms": 900.0,
                                           "original_chars": 1000,
                                           "request_chars": 400, "budget": 60000}),
            _event("context.llm_summary.yield", {"summary": "x" * 100,
                                                 "prompt_tokens": 10,
                                                 "completion_tokens": 5}),
            _event("context.llm_summary.invalid",
                   {"reason": "missing section", "attempt": 1,
                    "finish_reason": "length"}),
            _event("context.llm_summary.error", {"error": "boom"}),
            _event("context.llm_summary.text", {"summary": "payload"}),
            _event("context.turn_fold", {"request_chars": 10, "duration_ms": 5.0}),
        )
        facts = self._read()
        self.assertEqual(dict(facts.strategies), {"llm_summary": 1, "turn_fold": 1})
        # attempts = yield + invalid + error; ``turn_fold`` is not a summarizer call.
        self.assertEqual(facts.attempts, 3)
        self.assertEqual(facts.invalid, 1)
        self.assertEqual(facts.errors, 1)
        self.assertAlmostEqual(facts.strategy_ms, 905.0)
        kinds = [event.kind for event in facts.events]
        self.assertEqual(kinds, ["compaction", "yield", "invalid", "error",
                                 "compaction"])
        spans = [span for span in facts.spans if span.kind == "summary"]
        self.assertEqual([span.label for span in spans],
                         ["llm_summary", "turn_fold"])
        self.assertAlmostEqual(spans[0].start, 99.1)

    def test_memory_summary_events_keep_their_own_strategy_name(self):
        self._write(_event("memory.llm_summary", {"duration_ms": 20.0}),
                    _event("memory.llm_summary.yield", {"summary": "s"}))
        facts = self._read()
        self.assertEqual(dict(facts.strategies), {"memory.llm_summary": 1})
        self.assertEqual(facts.attempts, 1)

    def test_payload_lines_are_not_parsed(self):
        request = {"messages": [{"role": "user", "content": "x" * 50000}]}
        self._write(
            _event("llm.start", request),
            _event("llm.chunk", {"content": "x" * 5000}),
            _event("tool.start", {"tool": "read_file"}),
            _event("llm.end", {"status": "success", "duration_ms": 1.0}),
        )
        budget = ReadBudget()
        facts = self._read(budget)
        self.assertEqual(facts.bytes, self.path.stat().st_size)
        # Only the ``llm.end`` line was parsed.
        self.assertLess(budget.parsed_bytes, 300)
        self.assertFalse(facts.truncated)

    def test_spaced_serialization_is_understood(self):
        self._write(_event("llm.end", {"status": "success", "duration_ms": 5.0},
                           spaced=True))
        facts = self._read()
        self.assertEqual(len(facts.spans), 1)

    def test_parse_byte_cap_truncates(self):
        lines = [_event("llm.end", {"status": "success", "duration_ms": 1.0})
                 for _ in range(10)]
        self._write(*lines)
        budget = ReadBudget(allowed_bytes=300)
        facts = self._read(budget)
        self.assertTrue(facts.truncated)
        self.assertLess(len(facts.spans), 10)

    def test_span_cap_truncates(self):
        lines = [_event("llm.end", {"status": "success", "duration_ms": 1.0})
                 for _ in range(10)]
        self._write(*lines)
        budget = ReadBudget(allowed_spans=3)
        facts = self._read(budget)
        self.assertTrue(facts.truncated)
        self.assertLessEqual(len(facts.spans), 4)

    def test_missing_file_is_empty_not_an_error(self):
        self.path.unlink(missing_ok=True)
        facts = self._read()
        self.assertEqual(facts.spans, [])
        self.assertEqual(dict(facts.tools), {})
        self.assertFalse(facts.truncated)

    def test_garbage_lines_are_skipped(self):
        self._write("not json\n",
                    '{"event_type": "llm.end", "data": }\n',
                    _event("llm.end", {"status": "success", "duration_ms": 1.0}))
        facts = self._read()
        self.assertEqual(len(facts.spans), 1)

    def test_offsets_are_relative_to_the_run_start(self):
        self._write(_event("tool.end", {"tool": "read_file", "status": "success",
                                        "duration_ms": 200.0}, timestamp=1000.0))
        facts = self._read()
        payload = facts.spans[0].to_dict(origin=995.0)
        self.assertEqual(payload["start_ms"], 4800.0)
        self.assertEqual(payload["end_ms"], 5000.0)


if __name__ == "__main__":
    unittest.main()
