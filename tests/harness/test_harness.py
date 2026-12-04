import asyncio
import os
import sys
import json
import tempfile
import unittest
from pathlib import Path
from textwrap import dedent


sys.path.insert(0, str(Path(__file__).parents[2] / "src"))

from agent_runtime.harness import (
    BUILTIN_HARNESS,
    ControlGenome,
    HarnessError,
    HarnessSpec,
    LLM_RETRY_CATEGORIES,
    LLMRetryPolicy,
    RecoveryGenome,
    default_harness,
    from_dict,
    load_harness,
    load_named_harness,
    resolve_harness,
)
from agent_runtime.trace import RunTrace


REPO_ROOT = Path(__file__).parents[2]


class HarnessDefaultTests(unittest.TestCase):
    def test_genes_hash_ignores_lineage_metadata(self) -> None:
        base = HarnessSpec()
        annotated = HarnessSpec(id="baseline-v1", parent="baseline-v0",
                                mutation="raise max_iterations",
                                reason="test the control gene")
        self.assertEqual(base.genes_hash, annotated.genes_hash)

    def test_genes_hash_changes_when_a_gene_changes(self) -> None:
        mutated = HarnessSpec(control=ControlGenome(max_iterations=20))
        self.assertNotEqual(BUILTIN_HARNESS.genes_hash, mutated.genes_hash)

    def test_to_dict_roundtrips_through_from_dict(self) -> None:
        spec = HarnessSpec(id="h1", parent="baseline-v0",
                           mutation="bump iterations",
                           control=ControlGenome(max_iterations=5))
        replica = from_dict(spec.to_dict())
        self.assertEqual(spec.genes_hash, replica.genes_hash)
        self.assertEqual(spec.prompt, replica.prompt)
        self.assertEqual(spec.control, replica.control)


class TranscriptEconomicsGenesTests(unittest.TestCase):
    """The observation/context sizing knobs live on the genome."""

    def test_genome_defaults_match_runtime_invariants(self) -> None:
        self.assertEqual(BUILTIN_HARNESS.context.head_chars, 200)
        # The budget is derived from the model's declared window, so the gene
        # defaults to "unset" and only an explicit override fills it in.
        self.assertIsNone(BUILTIN_HARNESS.context.context_budget)
        self.assertEqual(BUILTIN_HARNESS.context.window_rounds, 12)
        self.assertEqual(BUILTIN_HARNESS.context.keep_recent_rounds, 2)
        self.assertEqual(BUILTIN_HARNESS.context.summary_tail_rounds, 2)
        self.assertEqual(BUILTIN_HARNESS.control.max_observation_chars, 16_000)
        self.assertEqual(BUILTIN_HARNESS.control.spill_preview_chars, 4_000)

    def test_explicit_context_budget_still_overrides_but_warns(self) -> None:
        # The gene is retired in favour of the model's declared window, but an
        # explicit value keeps working so a benchmark can pin the threshold.
        with self.assertLogs("agent_runtime.harness.loader", "WARNING") as logs:
            spec = from_dict({"context": {"context_budget": 30_000}})

        self.assertEqual(spec.context.context_budget, 30_000)
        self.assertIn("deprecated", logs.output[0])

    def test_yaml_parses_new_gene_keys(self) -> None:
        spec = from_dict({
            "control": {"max_iterations": 30,
                        "max_observation_chars": 8_000,
                        "spill_preview_chars": 2_000},
            "context": {"strategy": "compact_observations",
                       "head_chars": 500,
                       "context_budget": 30_000,
                       "window_rounds": 6,
                       "keep_recent_rounds": 3,
                       "summary_tail_rounds": 4},
        })
        self.assertEqual(spec.control.max_observation_chars, 8_000)
        self.assertEqual(spec.control.spill_preview_chars, 2_000)
        self.assertEqual(spec.context.head_chars, 500)
        self.assertEqual(spec.context.context_budget, 30_000)
        self.assertEqual(spec.context.window_rounds, 6)
        self.assertEqual(spec.context.keep_recent_rounds, 3)
        self.assertEqual(spec.context.summary_tail_rounds, 4)

    def test_bad_transcript_economics_values_are_rejected(self) -> None:
        for section, key in (("control", "max_observation_chars"),
                             ("control", "spill_preview_chars"),
                             ("context", "head_chars"),
                             ("context", "context_budget"),
                             ("context", "window_rounds"),
                             ("context", "keep_recent_rounds"),
                             ("context", "summary_tail_rounds")):
            with self.subTest(section=section, key=key):
                with self.assertRaisesRegex(HarnessError, f"{section}.{key}"):
                    from_dict({section: {key: 0}})
                with self.assertRaisesRegex(HarnessError, f"{section}.{key}"):
                    from_dict({section: {key: "big"}})

    def test_legacy_memory_key_loads_as_context(self) -> None:
        legacy = from_dict({"memory": {"strategy": "compact_observations",
                                       "context_budget": 12345}})
        self.assertEqual(legacy.context.strategy, "compact_observations")
        self.assertEqual(legacy.context.context_budget, 12345)
        # Legacy read alias still works.
        self.assertEqual(legacy.memory, legacy.context)

    def test_context_key_is_preferred_and_both_is_rejected(self) -> None:
        spec = from_dict({"context": {"strategy": "llm_summary"}})
        self.assertEqual(spec.context.strategy, "llm_summary")
        with self.assertRaisesRegex(HarnessError, "both 'context' and legacy 'memory'"):
            from_dict({"context": {"strategy": "full_history"},
                       "memory": {"strategy": "compact_observations"}})

    def test_to_dict_writes_context_not_memory(self) -> None:
        spec = from_dict({"memory": {"strategy": "compact_observations"}})
        data = spec.to_dict()
        self.assertIn("context", data)
        self.assertNotIn("memory", data)

    def test_unknown_transcript_economics_keys_are_rejected(self) -> None:
        with self.assertRaisesRegex(HarnessError, "control"):
            from_dict({"control": {"max_observation_x": 1}})
        with self.assertRaisesRegex(HarnessError, "context"):
            from_dict({"context": {"head_x": 1}})


class BudgetReminderGenomeTests(unittest.TestCase):
    def test_defaults_off(self) -> None:
        spec = from_dict({})
        self.assertFalse(spec.control.budget_reminder.enabled)

    def test_enabled_parsed(self) -> None:
        spec = from_dict({"control": {"budget_reminder": {
            "enabled": True, "at_fractions": [0.6, 0.85]}}})
        self.assertTrue(spec.control.budget_reminder.enabled)
        self.assertEqual(tuple(spec.control.budget_reminder.at_fractions),
                         (0.6, 0.85))

    def test_bad_fraction_rejected(self) -> None:
        with self.assertRaises(HarnessError):
            from_dict({"control": {"budget_reminder": {
                "enabled": True, "at_fractions": [1.5]}}})


class HarnessValidationTests(unittest.TestCase):
    def assert_harness_error(self, yaml_text: str, fragment: str) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "h.yaml"
            path.write_text(dedent(yaml_text))
            with self.assertRaises(HarnessError) as caught:
                load_harness(path)
            self.assertIn(fragment, str(caught.exception))

    def test_unknown_manifest_key_is_rejected(self) -> None:
        self.assert_harness_error(
            """
            id: h1
            model:
              stream: env
            """,
            "unknown manifest keys: ['model']",
        )

    def test_unknown_section_key_is_rejected(self) -> None:
        self.assert_harness_error(
            """
            control:
              max_iterations: 3
              timeout: 30
            """,
            "unknown control keys: ['timeout']",
        )

    def test_verification_placeholder_is_parsed(self) -> None:
        spec = from_dict({"verification": {"enabled": False}})
        self.assertFalse(spec.verification.enabled)

    def test_verification_placeholder_rejects_unknown_fields(self) -> None:
        self.assert_harness_error(
            """
            verification:
              mode: 'off'
            """,
            "unknown verification keys: ['mode']",
        )

    def test_verification_enabled_must_be_boolean(self) -> None:
        self.assert_harness_error(
            """
            verification:
              enabled: "false"
            """,
            "verification.enabled must be a boolean",
        )

    def test_removed_finish_violation_limit_is_rejected(self) -> None:
        self.assert_harness_error(
            """
            control:
              finish_violation_limit: 3
            """,
            "unknown control keys: ['finish_violation_limit']",
        )

    def test_bad_max_iterations_is_rejected(self) -> None:
        self.assert_harness_error(
            """
            control:
              max_iterations: 0
            """,
            "max_iterations must be an integer >= 1",
        )

    def test_unknown_recovery_strategy_is_rejected(self) -> None:
        self.assert_harness_error(
            """
            recovery:
              tool_error: panic
            """,
            "recovery.tool_error",
        )

    def test_unknown_context_strategy_is_rejected(self) -> None:
        self.assert_harness_error(
            """
            context:
              strategy: summarized
            """,
            "context.strategy",
        )

    def test_blank_id_is_rejected(self) -> None:
        self.assert_harness_error(
            """
            id: ""
            """,
            "manifest.id must be non-empty text",
        )

    def test_empty_notice_is_rejected(self) -> None:
        self.assert_harness_error(
            """
            prompt:
              system: ""
              iteration_limit_notice: ""
            """,
            "iteration_limit_notice must be non-empty text",
        )

    def test_missing_file_is_rejected(self) -> None:
        with self.assertRaises(HarnessError):
            load_harness("/nonexistent/harness.yaml")

    def test_unresolvable_reference_lists_candidates(self) -> None:
        with self.assertRaisesRegex(HarnessError, "no-such-harness"):
            resolve_harness("no-such-harness")

    def test_invalid_manifest_reports_its_own_error(self) -> None:
        # A manifest that exists but fails validation must not be reported
        # as "not found": the two problems need different fixes.
        with tempfile.TemporaryDirectory() as directory:
            harnesses = Path(directory) / "harnesses"
            harnesses.mkdir()
            (harnesses / "broken.yaml").write_text(dedent("""
                id: broken
                recovery:
                  llm_errors:
                    nope:
                      retries: 1
                """))
            previous = Path.cwd()
            os.chdir(directory)
            try:
                with self.assertRaises(HarnessError) as caught:
                    resolve_harness("broken")
            finally:
                os.chdir(previous)
            self.assertIn("llm_errors", str(caught.exception))
            self.assertNotIn("not found", str(caught.exception))

class TraceHarnessHeaderTests(unittest.TestCase):
    def test_jsonl_leads_with_harness_header_then_events(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "run.jsonl"
            spec = HarnessSpec(id="header-check")
            trace = RunTrace(run_id="r1", output_path=path, harness=spec)
            trace.emit("agent.start")
            trace.emit("agent.end")

            self.assertEqual(len(trace.events), 2)
            asyncio.run(trace.flush())

            records = [json.loads(line) for line in path.read_text().splitlines()]
            self.assertEqual(records[0]["record_type"], "harness")
            self.assertEqual(records[0]["harness_id"], "header-check")
            self.assertEqual(records[0]["genes_hash"], spec.genes_hash)
            self.assertEqual(records[0]["harness"]["id"], "header-check")
            self.assertEqual([r["event_type"] for r in records[1:]],
                             ["agent.start", "agent.end"])

    def test_trace_without_harness_writes_no_header(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "run.jsonl"
            trace = RunTrace(run_id="r1", output_path=path)
            trace.emit("agent.start")

            asyncio.run(trace.flush())

            records = [json.loads(line) for line in path.read_text().splitlines()]
            self.assertEqual(records[0]["event_type"], "agent.start")


class RecoveryLLMErrorsParsingTests(unittest.TestCase):
    def test_default_materializes_all_categories_with_zero_retries(self) -> None:
        spec = from_dict({})
        self.assertEqual(set(spec.recovery.llm_errors),
                         set(LLM_RETRY_CATEGORIES))
        for policy in spec.recovery.llm_errors.values():
            self.assertEqual(policy.max_retries, 0)

    def test_partial_entry_fills_backoff_and_base_delay_defaults(self) -> None:
        spec = from_dict({"recovery": {"llm_errors": {
            "stream_truncated": {"max_retries": 2}}}})
        policy = spec.recovery.llm_errors["stream_truncated"]
        self.assertEqual((policy.max_retries, policy.backoff, policy.base_delay),
                         (2, "exponential", 0.5))
        untouched = [p.max_retries for category, p
                     in spec.recovery.llm_errors.items()
                     if category != "stream_truncated"]
        # One zero-retry entry per LLM_RETRY_CATEGORIES member.
        self.assertEqual(untouched, [0] * (len(LLM_RETRY_CATEGORIES) - 1))

    def test_explicit_entry_roundtrips_all_fields(self) -> None:
        spec = from_dict({"recovery": {"tool_error": "feed_error_and_continue",
                                       "llm_errors": {
                                           "provider_error": {
                                               "max_retries": 3,
                                               "backoff": "fixed",
                                               "base_delay": 1.5}}}})
        policy = spec.recovery.llm_errors["provider_error"]
        self.assertEqual((policy.max_retries, policy.backoff, policy.base_delay),
                         (3, "fixed", 1.5))

    def test_null_category_entry_falls_back_to_zero_retries(self) -> None:
        spec = from_dict({"recovery": {"llm_errors": {"stream_empty": None}}})
        self.assertEqual(spec.recovery.llm_errors["stream_empty"].max_retries, 0)

    def test_unknown_llm_error_category_is_rejected(self) -> None:
        with self.assertRaisesRegex(HarnessError, "unknown recovery.llm_errors"):
            from_dict({"recovery": {"llm_errors": {
                "network_flap": {"max_retries": 1}}}})

    def test_unknown_entry_key_is_rejected(self) -> None:
        with self.assertRaisesRegex(
                HarnessError,
                "unknown recovery.llm_errors.stream_truncated keys"):
            from_dict({"recovery": {"llm_errors": {
                "stream_truncated": {"max_retries": 1, "jitter": True}}}})

    def test_negative_max_retries_is_rejected(self) -> None:
        with self.assertRaisesRegex(HarnessError,
                                    "max_retries must be an integer >= 0"):
            from_dict({"recovery": {"llm_errors": {
                "stream_truncated": {"max_retries": -1}}}})

    def test_unknown_backoff_is_rejected(self) -> None:
        with self.assertRaisesRegex(HarnessError,
                                    "backoff must be one of"):
            from_dict({"recovery": {"llm_errors": {
                "stream_truncated": {"max_retries": 1,
                                     "backoff": "fibonacci"}}}})

    def test_bad_base_delay_is_rejected(self) -> None:
        with self.assertRaisesRegex(HarnessError,
                                    "base_delay must be a non-negative number"):
            from_dict({"recovery": {"llm_errors": {
                "stream_truncated": {"base_delay": "soon"}}}})


class LLMRetryPolicyDelayTests(unittest.TestCase):
    def test_fixed_backoff_keeps_delay_constant(self) -> None:
        policy = LLMRetryPolicy(max_retries=3, backoff="fixed", base_delay=0.25)
        self.assertEqual([policy.delay(attempt) for attempt in (1, 2, 3)],
                         [0.25, 0.25, 0.25])

    def test_exponential_backoff_doubles_each_attempt(self) -> None:
        policy = LLMRetryPolicy(max_retries=3, backoff="exponential",
                                base_delay=0.5)
        self.assertEqual([policy.delay(attempt) for attempt in (1, 2, 3)],
                         [0.5, 1.0, 2.0])

    def test_none_backoff_ignores_base_delay(self) -> None:
        policy = LLMRetryPolicy(max_retries=1, backoff="none", base_delay=9.9)
        self.assertEqual(policy.delay(1), 0.0)

    def test_retry_gene_change_is_visible_in_genes_hash(self) -> None:
        parent = HarnessSpec()
        child = HarnessSpec(recovery=RecoveryGenome(
            tool_error=parent.recovery.tool_error,
            llm_errors={**parent.recovery.llm_errors,
                        "stream_truncated": LLMRetryPolicy(
                            max_retries=2, backoff="fixed", base_delay=0.25)}))
        self.assertNotEqual(parent.genes_hash, child.genes_hash)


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
