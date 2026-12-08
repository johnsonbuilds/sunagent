"""``RuntimeConfig`` is the single env parse for run wiring.

Every knob below used to be an ``os.getenv`` read deep inside the
execution / memory / recovery layers, which meant two components could
disagree about the same variable (and a library import could change
process behavior). The contract now: resolve once at the composition
root, pass the value down; the helpers keep their no-argument shape by
falling back to ``RuntimeConfig.from_env()`` exactly once.
"""

import sys
import unittest
from os import environ
from pathlib import Path
from unittest import mock


sys.path.insert(0, str(Path(__file__).parents[1] / "src"))

from agent_runtime.execution.guard import guard_for_runtime
from agent_runtime.execution.local import LocalShellExecutor, LocalWorkspace
from agent_runtime.memory import memory_root, render_memory_block
from agent_runtime.runtime_config import (
    DEFAULT_CONTEXT_WINDOW,
    DEFAULT_MAX_OUTPUT,
    EndpointFacts,
    RuntimeConfig,
    resolve_context_window,
)

DEFAULT_ROOT = Path.home() / ".sunagent"


class RunWiringFieldTests(unittest.TestCase):
    """The newly collapsed run-wiring knobs are parsed in exactly one place."""

    def test_defaults_are_the_documented_behavior(self) -> None:
        with mock.patch.dict(environ, {}, clear=True):
            config = RuntimeConfig.from_env()

        # The three paths are derived from the root, never read from a
        # variable of their own, and still recorded as concrete paths.
        self.assertEqual(config.sunagent_root, str(DEFAULT_ROOT))
        self.assertEqual(config.workspace_root, str(DEFAULT_ROOT / "workspace"))
        self.assertEqual(config.memory_dir,
                         str(DEFAULT_ROOT / "workspace" / "memory"))
        self.assertEqual(config.command_guard_mode, "blocklist")
        self.assertTrue(config.memory_enabled)
        self.assertEqual(config.skills_dir, "skills")
        self.assertIsNone(config.harness)
        self.assertIsNone(config.harness_dirs)
        self.assertIsNone(config.skills_dirs)
        self.assertTrue(config.allow_external_reads)

    def test_env_values_are_picked_up(self) -> None:
        env = {
            "SUNAGENT_ROOT": "/root-x",
            "AGENT_RUNTIME_COMMAND_GUARD": " AllowList ",
            "AGENT_RUNTIME_MEMORY": "on",
            "AGENT_RUNTIME_SKILLS_DIR": "/skills",
            "AGENT_RUNTIME_HARNESS": "coding-v1",
            "AGENT_RUNTIME_ALLOW_EXTERNAL_READS": "0",
        }
        with mock.patch.dict(environ, env, clear=True):
            config = RuntimeConfig.from_env()

        self.assertEqual(config.sunagent_root, "/root-x")
        self.assertEqual(config.workspace_root, "/root-x/workspace")
        self.assertEqual(config.command_guard_mode, "allowlist")
        self.assertTrue(config.memory_enabled)
        self.assertFalse(config.allow_external_reads)
        self.assertEqual(config.memory_dir, "/root-x/workspace/memory")
        self.assertEqual(config.skills_dir, "/skills")
        self.assertEqual(config.harness, "coding-v1")

    def test_removed_variables_no_longer_move_the_paths(self) -> None:
        # No transitional aliases: the old knobs are ignored outright.
        env = {
            "AGENT_RUNTIME_HOME": "/legacy-home",
            "AGENT_RUNTIME_WORKSPACE": "/legacy-workspace",
            "AGENT_RUNTIME_MEMORY_DIR": "/legacy-memory",
        }
        with mock.patch.dict(environ, env, clear=True):
            config = RuntimeConfig.from_env()

        self.assertEqual(config.sunagent_root, str(DEFAULT_ROOT))
        self.assertEqual(config.workspace_root, str(DEFAULT_ROOT / "workspace"))
        self.assertEqual(config.memory_dir,
                         str(DEFAULT_ROOT / "workspace" / "memory"))

    def test_empty_skills_dir_falls_back_to_cwd_skills(self) -> None:
        with mock.patch.dict(environ,
                             {"AGENT_RUNTIME_SKILLS_DIR": "   "}, clear=True):
            config = RuntimeConfig.from_env()

        self.assertEqual(config.skills_dir, "skills")

    def test_overrides_beat_the_environment(self) -> None:
        with mock.patch.dict(environ, {"AGENT_RUNTIME_MEMORY": "1",
                                      "AGENT_RUNTIME_SKILLS_DIR": "/env"},
                             clear=True):
            config = RuntimeConfig.from_env(memory_enabled=False,
                                            command_guard_mode="off",
                                            skills_dir="/explicit")

        self.assertFalse(config.memory_enabled)
        self.assertEqual(config.command_guard_mode, "off")
        self.assertEqual(config.skills_dir, "/explicit")

    def test_invalid_guard_mode_falls_back_to_blocklist(self) -> None:
        with mock.patch.dict(environ, {"AGENT_RUNTIME_COMMAND_GUARD": "bogus"},
                             clear=True):
            with self.assertLogs("agent_runtime.runtime_config", "WARNING"):
                config = RuntimeConfig.from_env()

        self.assertEqual(config.command_guard_mode, "blocklist")

    def test_falsy_memory_values_stay_off(self) -> None:
        for raw in ("0", "off", "no", "false"):
            with mock.patch.dict(environ, {"AGENT_RUNTIME_MEMORY": raw},
                                 clear=True):
                self.assertFalse(RuntimeConfig.from_env().memory_enabled, raw)

    def test_empty_memory_value_falls_back_to_the_default(self) -> None:
        # An empty value is "unset", not "off": the flag is on by default.
        with mock.patch.dict(environ, {"AGENT_RUNTIME_MEMORY": ""},
                             clear=True):
            self.assertTrue(RuntimeConfig.from_env().memory_enabled)


class ExplicitInjectionTests(unittest.TestCase):
    """Deep layers obey the injected value, not the live environment."""

    def test_guard_built_from_config(self) -> None:
        runtime = RuntimeConfig(model="m", base_url=None,
                                command_guard_mode="allowlist")
        with mock.patch.dict(environ,
                             {"AGENT_RUNTIME_COMMAND_GUARD": "off"}, clear=True):
            self.assertEqual(guard_for_runtime(runtime).policy, "allowlist")
            # No config injected: the executor resolves the env once.
            self.assertEqual(LocalShellExecutor().guard.policy, "off")

    def test_executor_uses_the_injected_runtime(self) -> None:
        runtime = RuntimeConfig(model="m", base_url=None,
                                command_guard_mode="allowlist")
        with mock.patch.dict(environ,
                             {"AGENT_RUNTIME_COMMAND_GUARD": "off"}, clear=True):
            self.assertEqual(LocalShellExecutor(runtime=runtime).guard.policy,
                             "allowlist")

    def test_workspace_root_from_config(self) -> None:
        runtime = RuntimeConfig(model="m", base_url=None,
                                workspace_root="/from-config")
        with mock.patch.dict(environ,
                             {"SUNAGENT_ROOT": "/work"}, clear=True):
            self.assertEqual(LocalWorkspace().root, Path("/work/workspace"))
            self.assertEqual(LocalWorkspace(runtime=runtime).root,
                             Path("/from-config"))
            self.assertEqual(LocalWorkspace(root="/other").root,
                             Path("/other"))

    def test_memory_enabled_flag_overrides_the_environment(self) -> None:
        # ``enabled=False`` wins even with the env switch on, and the
        # disabled path never touches the filesystem.
        with mock.patch.dict(environ, {"AGENT_RUNTIME_MEMORY": "1"},
                             clear=True):
            view = render_memory_block(LocalWorkspace(root="."),
                                       enabled=False)
            self.assertEqual(view.block, "")
            self.assertTrue(RuntimeConfig.from_env().memory_enabled)

    def test_memory_root_prefers_the_explicit_dir(self) -> None:
        with mock.patch.dict(environ, {"SUNAGENT_ROOT": "/from-env"},
                             clear=True):
            self.assertEqual(memory_root(Path("/explicit")),
                             Path("/explicit").resolve())
            self.assertEqual(memory_root(),
                             Path("/from-env") / "workspace" / "memory")


class _Adapter:
    def __init__(self, context_window=None, max_output=None,
                 echo_reasoning=None) -> None:
        self.context_window = context_window
        self.max_output = max_output
        if echo_reasoning is not None:
            self.echo_reasoning = echo_reasoning


class EndpointFactsTests(unittest.TestCase):
    """One value object carries every endpoint fact the budget reads."""

    def test_resolve_bundles_all_four_facts(self) -> None:
        facts = EndpointFacts.resolve(
            _Adapter(1_000_000, 128_000, echo_reasoning=True))

        self.assertEqual(facts, EndpointFacts(echo_reasoning=True,
                                              context_window=1_000_000,
                                              max_output=128_000,
                                              window_declared=True))

    def test_resolve_defaults_what_the_adapter_omits(self) -> None:
        facts = EndpointFacts.resolve(None)

        self.assertEqual(facts, EndpointFacts())
        self.assertFalse(facts.echo_reasoning)
        self.assertFalse(facts.window_declared)
        self.assertEqual((facts.context_window, facts.max_output),
                         (DEFAULT_CONTEXT_WINDOW, DEFAULT_MAX_OUTPUT))

    def test_resolve_keeps_the_echo_policy_independent_of_the_window(self) -> None:
        # A stub that only knows its replay policy still gets a usable window.
        facts = EndpointFacts.resolve(_Adapter(echo_reasoning=True))

        self.assertTrue(facts.echo_reasoning)
        self.assertFalse(facts.window_declared)

    def test_tuple_view_matches_the_value_object(self) -> None:
        llm = _Adapter(131_072, 16_384, echo_reasoning=True)
        facts = EndpointFacts.resolve(llm)

        self.assertEqual(resolve_context_window(llm),
                         (facts.context_window, facts.max_output,
                          facts.window_declared))


class ResolveContextWindowTests(unittest.TestCase):
    """Endpoint facts come from the catalog entry, never from the env."""

    def test_declared_window_is_used_and_flagged(self) -> None:
        self.assertEqual(resolve_context_window(_Adapter(1_000_000, 128_000)),
                         (1_000_000, 128_000, True))

    def test_undeclared_window_falls_back_to_the_optimistic_default(self) -> None:
        for llm in (None, object(), _Adapter(None, 128_000), _Adapter(0)):
            with self.subTest(llm=llm):
                self.assertEqual(resolve_context_window(llm),
                                 (DEFAULT_CONTEXT_WINDOW,
                                  DEFAULT_MAX_OUTPUT, False))

    def test_missing_or_impossible_max_output_is_derived_from_the_window(self) -> None:
        for llm in (_Adapter(131_072), _Adapter(131_072, 0),
                    _Adapter(131_072, 131_072)):
            with self.subTest(llm=vars(llm)):
                self.assertEqual(resolve_context_window(llm),
                                 (131_072, 32_768, True))

    def test_booleans_are_not_window_declarations(self) -> None:
        self.assertEqual(resolve_context_window(_Adapter(True, True)),
                         (DEFAULT_CONTEXT_WINDOW, DEFAULT_MAX_OUTPUT, False))


if __name__ == "__main__":
    unittest.main()
