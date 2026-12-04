import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch


sys.path.insert(0, str(Path(__file__).parents[2]))
sys.path.insert(0, str(Path(__file__).parents[2] / "src"))

from agent_runtime.harness import list_harnesses, manifest_candidates

MANIFEST = """\
id: {harness_id}
prompt:
  system: hello
tools:
  enabled: []
"""


class FakePlugin:
    """A plugin that only declares harness directories."""

    name = "fake"
    api_version = 1

    def __init__(self, *dirs: Path) -> None:
        self._dirs = list(dirs)

    def tool_specs(self, ctx):  # pragma: no cover - not used here
        return []

    def harness_dirs(self):
        return self._dirs

    def skills_dirs(self):
        return []


def write_manifest(directory: Path, harness_id: str, system: str = "hello") -> None:
    directory.mkdir(parents=True, exist_ok=True)
    (directory / f"{harness_id}.yaml").write_text(
        MANIFEST.format(harness_id=harness_id).replace("hello", system),
        encoding="utf-8")


class ListHarnessesTests(unittest.TestCase):
    def test_scans_only_flat_yaml_files(self) -> None:
        with TemporaryDirectory() as root:
            directory = Path(root)
            write_manifest(directory, "flat-v1")
            archived = directory / "archived"
            archived.mkdir()
            write_manifest(archived, "old-v0")

            with patch("agent_runtime.harness.loader.harnesses_dir",
                       return_value=directory), \
                 patch("agent_runtime.harness.loader.builtin_harnesses_dir",
                       return_value=directory / "absent"):
                specs = list_harnesses(extra_dirs=())

        self.assertEqual([spec.id for spec in specs], ["flat-v1"])

    def test_invalid_manifest_is_skipped(self) -> None:
        with TemporaryDirectory() as root:
            directory = Path(root)
            (directory / "broken.yaml").write_text(
                "control:\n  max_iterations: 0\n", encoding="utf-8")
            write_manifest(directory, "good")

            with patch("agent_runtime.harness.loader.harnesses_dir",
                       return_value=directory), \
                 patch("agent_runtime.harness.loader.builtin_harnesses_dir",
                       return_value=directory / "absent"):
                specs = list_harnesses(extra_dirs=())

        self.assertEqual([spec.id for spec in specs], ["good"])

    def test_missing_directory_is_empty(self) -> None:
        with TemporaryDirectory() as root:
            absent = Path(root) / "absent"
            with patch("agent_runtime.harness.loader.harnesses_dir",
                       return_value=absent), \
                 patch("agent_runtime.harness.loader.builtin_harnesses_dir",
                       return_value=absent):
                self.assertEqual(list_harnesses(extra_dirs=()), [])


class ExtraDirsTests(unittest.TestCase):
    """Plugin-contributed directories, and the three ``extra_dirs`` values."""

    def test_extra_dirs_are_scanned_after_the_local_directory(self) -> None:
        with TemporaryDirectory() as root:
            local = Path(root) / "local"
            plugin = Path(root) / "plugin"
            write_manifest(local, "local-v1")
            write_manifest(plugin, "plugin-v1")

            with patch("agent_runtime.harness.loader.harnesses_dir",
                       return_value=local), \
                 patch("agent_runtime.harness.loader.builtin_harnesses_dir",
                       return_value=Path(root) / "absent"):
                specs = list_harnesses(extra_dirs=[plugin])

        self.assertEqual([spec.id for spec in specs], ["local-v1", "plugin-v1"])

    def test_same_id_is_deduplicated_with_local_winning(self) -> None:
        with TemporaryDirectory() as root:
            local = Path(root) / "local"
            plugin = Path(root) / "plugin"
            write_manifest(local, "shared-v1", system="from local")
            write_manifest(plugin, "shared-v1", system="from plugin")

            with patch("agent_runtime.harness.loader.harnesses_dir",
                       return_value=local), \
                 patch("agent_runtime.harness.loader.builtin_harnesses_dir",
                       return_value=Path(root) / "absent"):
                specs = list_harnesses(extra_dirs=[plugin])

        self.assertEqual([spec.id for spec in specs], ["shared-v1"])
        self.assertEqual(specs[0].prompt.system, "from local")

    def test_none_merges_the_discovered_plugin_directories(self) -> None:
        with TemporaryDirectory() as root:
            local = Path(root) / "local"
            plugin = Path(root) / "plugin"
            write_manifest(local, "local-v1")
            write_manifest(plugin, "plugin-v1")

            with patch("agent_runtime.harness.loader.harnesses_dir",
                       return_value=local), \
                 patch("agent_runtime.harness.loader.builtin_harnesses_dir",
                       return_value=Path(root) / "absent"), \
                 patch("agent_runtime.plugins.discover_plugins",
                       return_value=(FakePlugin(plugin),)):
                specs = list_harnesses()

        self.assertEqual([spec.id for spec in specs], ["local-v1", "plugin-v1"])

    def test_empty_tuple_disables_plugin_directories(self) -> None:
        with TemporaryDirectory() as root:
            local = Path(root) / "local"
            plugin = Path(root) / "plugin"
            write_manifest(local, "local-v1")
            write_manifest(plugin, "plugin-v1")

            with patch("agent_runtime.harness.loader.harnesses_dir",
                       return_value=local), \
                 patch("agent_runtime.harness.loader.builtin_harnesses_dir",
                       return_value=Path(root) / "absent"), \
                 patch("agent_runtime.plugins.discover_plugins",
                       return_value=(FakePlugin(plugin),)):
                specs = list_harnesses(extra_dirs=())

        self.assertEqual([spec.id for spec in specs], ["local-v1"])

    def test_builtin_manifests_are_the_last_resort(self) -> None:
        with TemporaryDirectory() as root:
            local = Path(root) / "local"
            builtin = Path(root) / "builtin"
            write_manifest(local, "local-v1")
            write_manifest(builtin, "builtin-v1")

            with patch("agent_runtime.harness.loader.harnesses_dir",
                       return_value=local), \
                 patch("agent_runtime.harness.loader.builtin_harnesses_dir",
                       return_value=builtin):
                specs = list_harnesses(extra_dirs=())

        self.assertEqual([spec.id for spec in specs], ["builtin-v1", "local-v1"])

    def test_a_plugin_overrides_a_builtin_harness(self) -> None:
        # No local ./harnesses/ at all: the built-in directory must not be
        # substituted for it, or the built-ins would outrank the plugins.
        with TemporaryDirectory() as root:
            absent = Path(root) / "absent"
            plugin = Path(root) / "plugin"
            builtin = Path(root) / "builtin"
            write_manifest(plugin, "shared-v1", system="from plugin")
            write_manifest(builtin, "shared-v1", system="from builtin")

            with patch("agent_runtime.harness.loader.harnesses_dir",
                       return_value=absent), \
                 patch("agent_runtime.harness.loader.builtin_harnesses_dir",
                       return_value=builtin):
                specs = list_harnesses(extra_dirs=[plugin])

        self.assertEqual([spec.id for spec in specs], ["shared-v1"])
        self.assertEqual(specs[0].prompt.system, "from plugin")

    def test_the_builtin_directory_is_not_scanned_twice(self) -> None:
        # In a source checkout the local harnesses/ *is* the built-in one;
        # a relative/absolute mismatch used to add it twice.
        with TemporaryDirectory() as root:
            directory = Path(root)
            with patch("agent_runtime.harness.loader.harnesses_dir",
                       return_value=directory), \
                 patch("agent_runtime.harness.loader.builtin_harnesses_dir",
                       return_value=directory):
                candidates = manifest_candidates("x", extra_dirs=())

        self.assertEqual(len(candidates), 1)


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
