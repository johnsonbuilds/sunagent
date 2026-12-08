"""Persistent cross-session memory: render, inject, and trace behavior.

Covers the memory block contract end to end:

* env switch off (`AGENT_RUNTIME_MEMORY=0`) leaves zero trace — no block,
  no directory, no trace event;
* on, the block lands in the system prompt once (idempotent across
  turns in one conversation) with the flat tree and its caps;
* the loop emits a ``memory.recall`` trace event carrying the tree
  snapshot metadata.
"""

import sys
import tempfile
import unittest
from os import environ
from pathlib import Path
from types import SimpleNamespace
from unittest import mock


sys.path.insert(0, str(Path(__file__).parents[2] / "src"))

import agent_runtime.memory as memory_module
from agent_runtime.agent.loop import Conversation
from agent_runtime.agent.turn_factory import run_turn
from agent_runtime.execution.local import LocalWorkspace
from agent_runtime.harness import HarnessSpec
from agent_runtime.memory import (
    MAX_MEMORY_CHARS,
    MAX_MEMORY_ENTRIES,
    ENV_MEMORY,
    memory_root,
    render_memory_block,
)
from agent_runtime.runtime_config import RuntimeConfig
from agent_runtime.tools.tools import ToolRegistry
from agent_runtime.trace import RunTrace


class FakeLLM:
    """Minimal chat model: pops canned responses, records requests."""

    def __init__(self, responses: list[dict] | None = None) -> None:
        self.responses = responses or []
        self.messages: list[list[dict]] = []

    async def chat(self, messages: list[dict], tools=None) -> dict:
        self.messages.append(messages.copy())
        return self.responses.pop(0)


def _plain_answer() -> dict:
    return {"content": "done", "tool_calls": [], "finish_reason": "stop"}


ROOT_ENV = "SUNAGENT_ROOT"


def _sandbox(tmp: str) -> Path:
    """The default sandbox under this test's root: ``<root>/workspace``."""
    return Path(tmp) / "workspace"


def _workspace(tmp: str) -> LocalWorkspace:
    return LocalWorkspace(root=_sandbox(tmp))


def _memory_env(tmp: str, **extra: str) -> dict[str, str]:
    """Env that pins this test's runtime root to ``tmp``.

    Memory lives inside the sandbox (``<root>/workspace/memory``), so every
    enabled test has to say where the root is -- otherwise the render would
    create the directory inside the checkout.  ``tmp`` doubles as the root,
    and the sandbox is its ``workspace/`` child, so the listing is spelled
    ``memory/...``.
    """
    env = {ENV_MEMORY: "1", ROOT_ENV: tmp}
    env.update(extra)
    return env


def _convention(location: str = "memory/") -> str:
    """The convention paragraph as rendered for ``location``."""
    return memory_module._convention(location)


class MemorySwitchTests(unittest.TestCase):
    def test_on_by_default(self) -> None:
        with mock.patch.dict(environ, {}, clear=False):
            environ.pop(ENV_MEMORY, None)
            self.assertTrue(RuntimeConfig.from_env().memory_enabled)

    def test_truthy_values(self) -> None:
        for raw in ("1", "true", "on", "TRUE", "On"):
            with mock.patch.dict(environ, {ENV_MEMORY: raw}):
                self.assertTrue(RuntimeConfig.from_env().memory_enabled, raw)

    def test_falsy_values(self) -> None:
        for raw in ("0", "off", "no", "false"):
            with mock.patch.dict(environ, {ENV_MEMORY: raw}):
                self.assertFalse(RuntimeConfig.from_env().memory_enabled, raw)

    def test_off_renders_empty_and_creates_nothing(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "root"
            with mock.patch.dict(environ, {ROOT_ENV: str(root),
                                           ENV_MEMORY: "0"}):
                view = render_memory_block(_workspace(tmp))
            self.assertEqual(view.block, "")
            self.assertFalse((_sandbox(tmp) / "memory").exists())
            # A disabled run must not bootstrap the runtime root either.
            self.assertFalse(root.exists())

    def test_none_workspace_is_a_wiring_error(self) -> None:
        with mock.patch.dict(environ, {ENV_MEMORY: "0"}):
            with self.assertRaisesRegex(ValueError, "requires a workspace"):
                render_memory_block(None)
        with mock.patch.dict(environ, {ENV_MEMORY: "1"}):
            with self.assertRaisesRegex(ValueError, "requires a workspace"):
                render_memory_block(None)

    def test_workspace_without_root_skips_memory_with_warning(self) -> None:
        with mock.patch.dict(environ, {ENV_MEMORY: "1"}):
            with self.assertLogs("agent_runtime.memory", level="WARNING"):
                view = render_memory_block(SimpleNamespace(root=None))
        self.assertEqual(view.block, "")

    def test_workspace_without_root_is_ignored_when_memory_is_off(self) -> None:
        with mock.patch.dict(environ, {ENV_MEMORY: "0"}):
            view = render_memory_block(SimpleNamespace(root=None))
        self.assertEqual(view.block, "")

    def test_empty_string_root_skips_memory_with_warning(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            workspace = _workspace(tmp)
            workspace.root = ""
            with mock.patch.dict(environ, _memory_env(tmp)):
                with self.assertLogs("agent_runtime.memory", level="WARNING"):
                    view = render_memory_block(workspace)
            self.assertEqual(view.block, "")
            self.assertFalse((_sandbox(tmp) / "memory").exists())

    def test_filesystem_failure_degrades_to_empty_view(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            # A regular file where the memory directory should be: mkdir
            # must fail, and render must degrade instead of raising.
            sandbox = _sandbox(tmp)
            sandbox.mkdir(parents=True)
            (sandbox / "memory").write_text("in the way")
            with mock.patch.dict(environ, _memory_env(tmp)):
                view = render_memory_block(_workspace(tmp))
            self.assertEqual(view.block, "")

    def test_memory_outside_sandbox_is_skipped_with_warning(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            sandbox = Path(tmp) / "sandbox"
            sandbox.mkdir()
            root = Path(tmp) / "root"
            with mock.patch.dict(environ, {ENV_MEMORY: "1",
                                           ROOT_ENV: str(root)}):
                with self.assertLogs("agent_runtime.memory", level="WARNING"):
                    view = render_memory_block(_workspace(str(sandbox)))
            # The file tools would reject the paths, so rendering them
            # would only teach the agent paths it cannot open.
            self.assertEqual(view.block, "")
            self.assertFalse(root.exists())


class MemoryRenderTests(unittest.TestCase):
    def _render(self, tmp: str):
        with mock.patch.dict(environ, _memory_env(tmp)):
            return render_memory_block(_workspace(tmp))

    def test_empty_memory_creates_directory_and_notes_it(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            view = self._render(tmp)
            self.assertTrue((_sandbox(tmp) / "memory").is_dir())
            self.assertIn(_convention(), view.block)
            self.assertIn("nothing recorded", view.block)
            self.assertEqual(view.files, 0)
            self.assertEqual(view.tree_hash, "")
            self.assertFalse(view.truncated)

    def test_flat_listing_with_paths_and_sizes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = _sandbox(tmp) / "memory"
            (root / "people").mkdir(parents=True)
            (root / "decisions.md").write_text("x" * 100)
            (root / "people" / "johnson.md").write_text("y" * 40)
            view = self._render(tmp)
            self.assertIn("  memory/decisions.md (100 B)", view.block)
            self.assertIn("  memory/people/johnson.md (40 B)", view.block)
            self.assertEqual(view.files, 2)
            self.assertEqual(view.total_bytes, 140)
            self.assertEqual(len(view.tree_hash), 16)
            self.assertIn("Current contents of memory/:", view.block)

    def test_hidden_entries_are_skipped(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = _sandbox(tmp) / "memory"
            (root / ".hidden").mkdir(parents=True)
            (root / ".DS_Store").write_text("junk")
            (root / ".hidden" / "secret.md").write_text("nope")
            (root / "visible.md").write_text("yes")
            view = self._render(tmp)
            self.assertEqual(view.files, 1)
            self.assertIn("memory/visible.md", view.block)
            self.assertNotIn("hidden", view.block)

    def test_symlinks_are_skipped(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = _sandbox(tmp) / "memory"
            root.mkdir(parents=True)
            (root / "real.md").write_text("yes")
            (root.parent / "outside.md").write_text("outside")
            try:
                (root / "link.md").symlink_to(root.parent / "outside.md")
                (root / "dirlink").symlink_to(root.parent)
            except OSError:
                self.skipTest("symlinks not supported on this platform")
            view = self._render(tmp)
            self.assertEqual(view.files, 1)
            self.assertIn("memory/real.md", view.block)
            self.assertNotIn("link.md", view.block)
            self.assertNotIn("dirlink", view.block)

    def test_listing_is_deterministically_sorted(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = _sandbox(tmp) / "memory"
            root.mkdir(parents=True)
            for name in ("zeta.md", "alpha", "mid.md"):
                target = root / name
                if name == "alpha":
                    target.mkdir()
                    (target / "inner.md").write_text("i")
                else:
                    target.write_text("f")
            first = self._render(tmp)
            second = self._render(tmp)
            self.assertEqual(first.block, second.block)
            self.assertEqual(first.tree_hash, second.tree_hash)

    def test_tree_hash_tracks_content_changes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = _sandbox(tmp) / "memory"
            root.mkdir(parents=True)
            (root / "a.md").write_text("one")
            before = self._render(tmp)
            (root / "b.md").write_text("two")
            after = self._render(tmp)
            self.assertNotEqual(before.tree_hash, after.tree_hash)

    def test_human_sizes(self) -> None:
        from agent_runtime.memory import _human_size
        self.assertEqual(_human_size(0), "0 B")
        self.assertEqual(_human_size(512), "512 B")
        self.assertEqual(_human_size(1023), "1023 B")
        self.assertEqual(_human_size(1024), "1.0 KB")
        self.assertEqual(_human_size(2048), "2.0 KB")
        self.assertEqual(_human_size(5 * 1024 ** 2), "5.0 MB")
        self.assertEqual(_human_size(2 * 1024 ** 3), "2.0 GB")
        self.assertEqual(_human_size(3 * 1024 ** 4), "3.0 TB")

    def test_entry_cap_truncates_with_marker(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = _sandbox(tmp) / "memory"
            root.mkdir(parents=True)
            for index in range(5):
                (root / f"f{index}.md").write_text("x")
            with mock.patch.object(memory_module, "MAX_MEMORY_ENTRIES", 2):
                view = self._render(tmp)
            self.assertTrue(view.truncated)
            self.assertEqual(view.files, 5)
            self.assertIn("3 more entries not shown", view.block)

    def test_char_cap_truncates_with_marker(self) -> None:
        self.assertGreater(MAX_MEMORY_ENTRIES, 0)
        with tempfile.TemporaryDirectory() as tmp:
            root = _sandbox(tmp) / "memory"
            root.mkdir(parents=True)
            # Enough long-named files that rendered lines exceed the
            # char cap long before the entry cap.
            count = MAX_MEMORY_CHARS // 40 + 10
            for index in range(count):
                (root / f"file-with-a-rather-long-name-{index:04d}.md").write_text("x")
            with mock.patch.object(memory_module, "MAX_MEMORY_ENTRIES", 10 ** 6):
                view = self._render(tmp)
            self.assertTrue(view.truncated)
            self.assertEqual(view.files, count)
            self.assertLessEqual(len(view.block),
                                 MAX_MEMORY_CHARS + len(_convention()) + 200)
            self.assertIn("more entries not shown", view.block)

    def test_trace_meta_shape(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = _sandbox(tmp) / "memory"
            root.mkdir(parents=True)
            (root / "a.md").write_text("hello")
            view = self._render(tmp)
        self.assertEqual(view.trace_meta(), {
            "files": 1, "bytes": 5, "truncated": False,
            "tree_hash": view.tree_hash})


class MemoryLocationTests(unittest.IsolatedAsyncioTestCase):
    """Memory lives inside the sandbox; the paths it shows are relative to it."""

    def test_memory_is_inside_the_sandbox_not_beside_it(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            sandbox = _sandbox(tmp)
            (sandbox / "memory").mkdir(parents=True)
            (sandbox / "memory" / "facts.md").write_text("x" * 12)
            with mock.patch.dict(environ, {ENV_MEMORY: "1", ROOT_ENV: tmp}):
                self.assertEqual(memory_root(), sandbox / "memory")
                view = render_memory_block(LocalWorkspace(root=sandbox))
            # Memory is the model's own files, so it sits under the sandbox...
            self.assertTrue((sandbox / "memory" / "facts.md").is_file())
            self.assertFalse((Path(tmp) / "state" / "memory").exists())
            # ...and the listing says so, spelled from the sandbox root.
            self.assertIn("`memory/`", view.block)
            self.assertIn("Current contents of memory/:", view.block)
            self.assertIn("  memory/facts.md (12 B)", view.block)

    async def test_listed_paths_resolve_through_the_file_tools(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            sandbox = _sandbox(tmp)
            (sandbox / "memory").mkdir(parents=True)
            (sandbox / "memory" / "facts.md").write_text("sunagent author: johnson")
            workspace = LocalWorkspace(root=sandbox)
            with mock.patch.dict(environ, {ENV_MEMORY: "1", ROOT_ENV: tmp}):
                view = render_memory_block(workspace)
                listed = [line.split(" (")[0].strip() for line in
                          view.block.splitlines()
                          if line.startswith("  memory/")]
                self.assertEqual(listed, ["memory/facts.md"])
                self.assertIn("johnson",
                              (await workspace.read_file(listed[0]))["content"])
                await workspace.write_file("memory/new.md", "hi")
            self.assertEqual((sandbox / "memory" / "new.md").read_text(), "hi")

    def test_memory_dir_override_wins(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            sandbox = _sandbox(tmp)
            sandbox.mkdir(parents=True)
            notes = sandbox / "notes"
            with mock.patch.dict(environ, {ENV_MEMORY: "1", ROOT_ENV: tmp}):
                self.assertEqual(memory_root(notes), notes)
                view = render_memory_block(LocalWorkspace(root=sandbox),
                                           memory_dir=notes)
            self.assertTrue(notes.is_dir())
            self.assertFalse((sandbox / "memory").exists())
            self.assertIn("`notes/`", view.block)

    def test_default_layout_under_the_user_root(self) -> None:
        # The shipped default: <root>/workspace/memory, independent of the
        # repository and of the venv.
        with mock.patch.dict(environ, {ENV_MEMORY: "1"}, clear=False):
            environ.pop(ROOT_ENV, None)
            self.assertEqual(memory_root(),
                             Path.home() / ".sunagent" / "workspace" / "memory")

    def test_the_config_records_the_same_memory_dir(self) -> None:
        # ``run.config`` keeps the resolved path, so a run stays reproducible.
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.dict(environ, {ROOT_ENV: tmp}):
                config = RuntimeConfig.from_env()
                self.assertEqual(config.memory_dir, str(memory_root()))
                self.assertEqual(config.workspace_root,
                                 str(_sandbox(tmp)))
                self.assertEqual(config.sunagent_root, tmp)


class MemoryLoopIntegrationTests(unittest.IsolatedAsyncioTestCase):
    """End to end: the block rides the system prompt; the trace records it."""

    async def test_on_injects_block_and_traces_recall(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            memory_root = _sandbox(tmp) / "memory"
            memory_root.mkdir(parents=True)
            (memory_root / "facts.md").write_text("sunagent author: johnson")
            llm = FakeLLM([_plain_answer()])
            tools = ToolRegistry([], workspace=_workspace(tmp))
            trace = RunTrace(run_id="memory-on")
            with mock.patch.dict(environ, _memory_env(tmp)):
                await run_turn("hi", llm, tools, harness=HarnessSpec(),
                               trace=trace)
            system = llm.messages[0][0]
            self.assertEqual(system["role"], "system")
            self.assertIn("## Persistent memory", system["content"])
            self.assertIn("memory/facts.md", system["content"])
            recalls = [event for event in trace.events
                       if event.event_type == "memory.recall"]
            self.assertEqual(len(recalls), 1)
            data = recalls[0].data
            self.assertEqual(data["files"], 1)
            self.assertEqual(data["bytes"], len("sunagent author: johnson"))
            self.assertFalse(data["truncated"])
            self.assertEqual(len(data["tree_hash"]), 16)

    async def test_default_on_injects_block(self) -> None:
        # No AGENT_RUNTIME_MEMORY in the environment: the switch is on.
        with tempfile.TemporaryDirectory() as tmp:
            memory_root = _sandbox(tmp) / "memory"
            memory_root.mkdir(parents=True)
            (memory_root / "facts.md").write_text("x")
            llm = FakeLLM([_plain_answer()])
            tools = ToolRegistry([], workspace=_workspace(tmp))
            trace = RunTrace(run_id="memory-default")
            with mock.patch.dict(environ, {ROOT_ENV: tmp}, clear=False):
                environ.pop(ENV_MEMORY, None)
                await run_turn("hi", llm, tools, harness=HarnessSpec(),
                               trace=trace)
            self.assertIn("## Persistent memory",
                          llm.messages[0][0]["content"])

    async def test_off_leaves_system_prompt_untouched(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            llm = FakeLLM([_plain_answer()])
            tools = ToolRegistry([], workspace=_workspace(tmp))
            trace = RunTrace(run_id="memory-off")
            with mock.patch.dict(environ, {ENV_MEMORY: "0"}):
                await run_turn("hi", llm, tools, harness=HarnessSpec(),
                               trace=trace)
            system = llm.messages[0][0]
            self.assertNotIn("Persistent memory", system["content"])
            self.assertFalse([event for event in trace.events
                              if event.event_type == "memory.recall"])
            # A disabled run must not even bootstrap the directory.
            self.assertFalse((_sandbox(tmp) / "memory").exists())

    async def test_second_turn_does_not_reinject(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            llm = FakeLLM([_plain_answer(), _plain_answer()])
            tools = ToolRegistry([], workspace=_workspace(tmp))
            conversation = Conversation()
            trace = RunTrace(run_id="memory-two-turns")
            with mock.patch.dict(environ, _memory_env(tmp)):
                await run_turn("first", llm, tools, harness=HarnessSpec(),
                               conversation=conversation, trace=trace)
                await run_turn("second", llm, tools, harness=HarnessSpec(),
                               conversation=conversation, trace=trace)
            systems = [message for message in conversation.messages
                       if message.get("role") == "system"]
            self.assertEqual(len(systems), 1)
            # And the second request saw that same single system message.
            self.assertEqual(llm.messages[1][0]["role"], "system")
            self.assertIn("Persistent memory", llm.messages[1][0]["content"])
            # The no-op injection on the second turn emits no new event:
            # one recall for the conversation, not one per turn.
            recalls = [event for event in trace.events
                       if event.event_type == "memory.recall"]
            self.assertEqual(len(recalls), 1)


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
