import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch


sys.path.insert(0, str(Path(__file__).parents[1] / "src"))

from agent_runtime import storage
from agent_runtime.execution.local import LocalWorkspace
from agent_runtime.memory import memory_root


class RuntimeRootTests(unittest.TestCase):
    """``SUNAGENT_ROOT`` is the one configuration item; everything derives."""

    def test_the_default_root_is_the_user_directory(self) -> None:
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop(storage.ENV_ROOT, None)
            root = storage.sunagent_root()

        self.assertEqual(root, Path.home() / ".sunagent")

    def test_the_default_is_neither_the_repo_nor_the_venv(self) -> None:
        # A source checkout, a wheel and a git tag must all resolve the same
        # path: a rebuild cannot delete run state, a read-only install cannot
        # raise, and the repo layout is not part of the contract.
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop(storage.ENV_ROOT, None)
            root = storage.sunagent_root()
            state = storage.state_dir()
            workspace = storage.workspace_dir()

        self.assertNotIn("site-packages", str(root))
        self.assertNotEqual(workspace, Path.cwd() / "workspace")
        self.assertEqual(state, root / "state")
        self.assertEqual(workspace, root / "workspace")

    def test_the_env_var_moves_the_whole_root(self) -> None:
        with patch.dict(os.environ, {storage.ENV_ROOT: "/tmp/elsewhere"}):
            self.assertEqual(storage.sunagent_root(), Path("/tmp/elsewhere"))
            self.assertEqual(storage.state_dir(), Path("/tmp/elsewhere/state"))
            self.assertEqual(storage.workspace_dir(),
                             Path("/tmp/elsewhere/workspace"))

    def test_the_two_subdirectories_are_siblings(self) -> None:
        # ``state/`` must not live inside the sandbox: the write lock is what
        # keeps the run ledger trustworthy.
        with patch.dict(os.environ, {storage.ENV_ROOT: "/tmp/elsewhere"}):
            state = storage.state_dir()
            workspace = storage.workspace_dir()

        self.assertEqual(state.parent, workspace.parent)
        self.assertNotEqual(state, workspace)
        self.assertFalse(state.is_relative_to(workspace))

    def test_legacy_home_variables_have_no_effect(self) -> None:
        # No transitional aliases: setting the old knobs is ignored, not
        # mapped, so there is only one path rule to reason about.
        legacy = {
            "AGENT_RUNTIME_HOME": "/tmp/legacy-home",
            "AGENT_RUNTIME_WORKSPACE": "/tmp/legacy-workspace",
            "AGENT_RUNTIME_MEMORY_DIR": "/tmp/legacy-memory",
        }
        with patch.dict(os.environ, legacy, clear=False):
            os.environ.pop(storage.ENV_ROOT, None)
            root = storage.sunagent_root()
            state = storage.state_dir()
            workspace = storage.workspace_dir()

        self.assertEqual(root, Path.home() / ".sunagent")
        self.assertEqual(state, root / "state")
        self.assertEqual(workspace, root / "workspace")


class LedgerArtifactTests(unittest.TestCase):
    """Every run-ledger file hangs off ``<root>/state``."""

    def test_every_artifact_lands_under_state(self) -> None:
        with patch.dict(os.environ, {storage.ENV_ROOT: "/tmp/elsewhere"}):
            paths = [storage.sessions_dir(), storage.traces_dir(),
                     storage.trace_path("run-1"), storage.board_path(),
                     storage.board_events_path(), storage.metrics_dir(),
                     storage.metrics_path()]

        for path in paths:
            self.assertTrue(str(path).startswith("/tmp/elsewhere/state"), path)

    def test_the_trace_file_is_named_after_the_run(self) -> None:
        with patch.dict(os.environ, {storage.ENV_ROOT: "/tmp/elsewhere"}):
            path = storage.trace_path("run-abc123")

        self.assertEqual(path.name, "run-abc123.jsonl")
        self.assertEqual(path.parent.name, "traces")

    def test_metrics_index_lives_under_state(self) -> None:
        with patch.dict(os.environ, {storage.ENV_ROOT: "/tmp/elsewhere"}):
            path = storage.metrics_path()
            directory = storage.metrics_dir()

        self.assertEqual(path, Path("/tmp/elsewhere/state/metrics/runs.jsonl"))
        self.assertEqual(directory, Path("/tmp/elsewhere/state/metrics"))


class SandboxBoundaryTests(unittest.TestCase):
    """The sandbox is writable, the ledger next to it is not."""

    def test_memory_lives_inside_the_sandbox(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            with patch.dict(os.environ, {storage.ENV_ROOT: tmp}):
                workspace = LocalWorkspace()
                root = memory_root()

            self.assertEqual(root, Path(tmp).resolve() / "workspace" / "memory")
            self.assertTrue(root.is_relative_to(workspace.root))

    def test_memory_note_is_writable(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            with patch.dict(os.environ, {storage.ENV_ROOT: tmp}):
                workspace = LocalWorkspace()

            workspace.check_writable("memory/notes.md")

    def test_the_ledger_is_not_writable(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            with patch.dict(os.environ, {storage.ENV_ROOT: tmp}):
                workspace = LocalWorkspace()
                trace = storage.trace_path("run-x")

            with self.assertRaisesRegex(ValueError, "path escapes the workspace"):
                workspace.check_writable(str(trace))


class IsolationTests(unittest.TestCase):
    def test_the_suite_never_writes_into_the_checkout(self) -> None:
        # ``tests/conftest.py`` points the root at a temporary directory:
        # a test run must not append to the developer's real ledger.
        checkout_workspace = Path(__file__).parents[1] / "workspace"

        self.assertNotEqual(storage.sunagent_root(), Path.home() / ".sunagent")
        self.assertNotEqual(storage.workspace_dir(), checkout_workspace)
        self.assertFalse(str(storage.metrics_path()).startswith(
            str(checkout_workspace)))


class PluginDirTests(unittest.TestCase):
    def test_plugin_data_lives_under_state(self) -> None:
        with patch.dict(os.environ, {storage.ENV_ROOT: "/tmp/elsewhere"}):
            self.assertEqual(storage.plugin_dir("browser"),
                             Path("/tmp/elsewhere/state/plugins/browser"))

    def test_plugin_data_is_outside_the_sandbox(self) -> None:
        with patch.dict(os.environ, {storage.ENV_ROOT: "/tmp/elsewhere"}):
            self.assertFalse(storage.plugin_dir("browser").is_relative_to(
                storage.workspace_dir()))

    def test_invalid_names_are_rejected(self) -> None:
        for name in ("", ".", "..", "a/b", "a\\b"):
            with self.assertRaisesRegex(ValueError, "invalid plugin name"):
                storage.plugin_dir(name)


if __name__ == "__main__":
    import sys as _sys
    from pathlib import Path as _Path

    # A direct run skips ``conftest.py``: isolate the runtime root here too.
    _sys.path.insert(0, str(next(parent for parent in
                                 _Path(__file__).resolve().parents
                                 if (parent / "conftest.py").is_file())))
    from _direct_run import isolate_runtime_root

    isolate_runtime_root()
    unittest.main()
