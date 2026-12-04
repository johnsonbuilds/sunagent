"""The plugin seam: discovery, failure isolation, and the registry contract.

A plugin is a private package that registers an entry point in the
``sunagent.plugins`` group.  These tests drive the seam with fakes, so the
public runtime never depends on a private package.
"""

import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch


sys.path.insert(0, str(Path(__file__).parents[1] / "src"))

from agent_runtime.plugins import (
    ENTRY_POINT_GROUP,
    PLUGIN_API_VERSION,
    PluginContext,
    collect_plugin_dirs,
    discover_plugins,
    plugin_tool_specs,
    resolve_runtime_config,
)
from agent_runtime.runtime_config import RuntimeConfig
from agent_runtime.tools.spec import ToolSpec
from agent_runtime.tools.tools import builtin_tool_specs, create_default_registry


async def _handler(**kwargs: object) -> str:
    return "ok"


def _spec(name: str, handler=_handler, description: str | None = None) -> ToolSpec:
    return ToolSpec(name, description or f"{name} tool",
                    {"type": "object", "properties": {}}, handler)


class FakeEntryPoint:
    """The slice of ``importlib.metadata.EntryPoint`` discovery uses."""

    def __init__(self, name: str, factory) -> None:
        self.name = name
        self._factory = factory

    def load(self):
        return self._factory


class FakePlugin:
    name = "fake"
    api_version = PLUGIN_API_VERSION

    def __init__(self, *, name: str = "fake", specs=None, harness_dirs=(),
                 skills_dirs=(), api_version: int = PLUGIN_API_VERSION,
                 specs_error: Exception | None = None,
                 dirs_error: Exception | None = None) -> None:
        self.name = name
        self.api_version = api_version
        self._specs = specs
        self._harness_dirs = harness_dirs
        self._skills_dirs = skills_dirs
        self._specs_error = specs_error
        self._dirs_error = dirs_error

    def tool_specs(self, ctx: PluginContext):
        if self._specs_error is not None:
            raise self._specs_error
        return self._specs

    def harness_dirs(self):
        if self._dirs_error is not None:
            raise self._dirs_error
        return self._harness_dirs

    def skills_dirs(self):
        if self._dirs_error is not None:
            raise self._dirs_error
        return self._skills_dirs


def _entry_points(*eps: FakeEntryPoint):
    return lambda **kwargs: tuple(eps)


class DiscoveryTests(unittest.TestCase):
    def setUp(self) -> None:
        discover_plugins.cache_clear()

    def tearDown(self) -> None:
        discover_plugins.cache_clear()

    def test_a_valid_plugin_is_discovered(self) -> None:
        plugin = FakePlugin()
        with patch("agent_runtime.plugins.entry_points",
                   _entry_points(FakeEntryPoint("fake", lambda: plugin))):
            found = discover_plugins()

        self.assertEqual(found, (plugin,))

    def test_a_plugin_that_fails_to_load_is_skipped(self) -> None:
        good = FakePlugin(name="good")

        def boom():
            raise RuntimeError("broken import")

        with patch("agent_runtime.plugins.entry_points",
                   _entry_points(FakeEntryPoint("bad", boom),
                                 FakeEntryPoint("good", lambda: good))):
            found = discover_plugins()

        self.assertEqual(found, (good,))

    def test_an_api_version_mismatch_is_skipped(self) -> None:
        stale = FakePlugin(name="stale", api_version=PLUGIN_API_VERSION + 1)
        with patch("agent_runtime.plugins.entry_points",
                   _entry_points(FakeEntryPoint("stale", lambda: stale))):
            self.assertEqual(discover_plugins(), ())

    def test_results_are_sorted_by_entry_point_name(self) -> None:
        first = FakePlugin(name="a")
        second = FakePlugin(name="b")
        with patch("agent_runtime.plugins.entry_points",
                   _entry_points(FakeEntryPoint("b", lambda: second),
                                 FakeEntryPoint("a", lambda: first))):
            found = discover_plugins()

        self.assertEqual([plugin.name for plugin in found], ["a", "b"])

    def test_the_group_is_the_documented_one(self) -> None:
        self.assertEqual(ENTRY_POINT_GROUP, "sunagent.plugins")


class RegistryTests(unittest.TestCase):
    def test_plugin_tools_are_registered(self) -> None:
        plugin = FakePlugin(specs=[_spec("browser")])
        registry = create_default_registry(plugins=[plugin])

        names = [schema["function"]["name"] for schema in registry.schemas]
        self.assertIn("browser", names)

    def test_builtin_tool_specs_stay_plugin_free(self) -> None:
        names = [spec.name for spec in builtin_tool_specs()]
        self.assertNotIn("browser", names)

    def test_the_enabled_gene_filters_plugin_tools(self) -> None:
        plugin = FakePlugin(specs=[_spec("browser"), _spec("crm")])
        registry = create_default_registry(enabled=["browser"], plugins=[plugin])

        names = [schema["function"]["name"] for schema in registry.schemas]
        self.assertEqual(names, ["browser", "read_output"])

    def test_an_unknown_enabled_name_still_raises(self) -> None:
        with self.assertRaisesRegex(ValueError, "Unknown tools"):
            create_default_registry(enabled=["nope"], plugins=[])

    def test_a_builtin_name_wins_over_a_plugin(self) -> None:
        plugin = FakePlugin(specs=[_spec("read_file", description="from plugin")])
        registry = create_default_registry(plugins=[plugin])

        schemas = [schema["function"] for schema in registry.schemas
                   if schema["function"]["name"] == "read_file"]
        self.assertEqual(len(schemas), 1)
        self.assertNotEqual(schemas[0]["description"], "from plugin")

    def test_the_first_plugin_wins_a_name_collision(self) -> None:
        first = FakePlugin(name="a", specs=[_spec("dup", description="from a")])
        second = FakePlugin(name="b", specs=[_spec("dup", description="from b")])
        registry = create_default_registry(plugins=[first, second])

        schemas = [schema["function"] for schema in registry.schemas
                   if schema["function"]["name"] == "dup"]
        self.assertEqual(len(schemas), 1)
        self.assertEqual(schemas[0]["description"], "from a")

    def test_a_raising_tool_specs_loses_only_that_plugin(self) -> None:
        broken = FakePlugin(name="broken", specs_error=RuntimeError("nope"))
        good = FakePlugin(name="good", specs=[_spec("browser")])
        registry = create_default_registry(plugins=[broken, good])

        names = [schema["function"]["name"] for schema in registry.schemas]
        self.assertIn("browser", names)
        self.assertIn("read_file", names)

    def test_a_non_async_handler_is_skipped(self) -> None:
        def sync_handler(**kwargs: object) -> str:
            return "ok"

        plugin = FakePlugin(specs=[_spec("sync", sync_handler), _spec("async")])
        registry = create_default_registry(plugins=[plugin])

        names = [schema["function"]["name"] for schema in registry.schemas]
        self.assertNotIn("sync", names)
        self.assertIn("async", names)

    def test_the_context_carries_the_frozen_run_wiring(self) -> None:
        seen: list[PluginContext] = []

        class Recorder(FakePlugin):
            def tool_specs(self, ctx: PluginContext):
                seen.append(ctx)
                return []

        runtime = RuntimeConfig(model="m", base_url=None)
        registry = create_default_registry(runtime=runtime,
                                           plugins=[Recorder()])

        self.assertEqual(len(seen), 1)
        self.assertIs(seen[0].runtime, runtime)
        self.assertIs(seen[0].workspace, registry.workspace)
        self.assertIsNotNone(seen[0].executor)


class CollectPluginDirsTests(unittest.TestCase):
    def test_directories_are_collected_in_plugin_order(self) -> None:
        with tempfile.TemporaryDirectory() as root:
            first = Path(root) / "first"
            second = Path(root) / "second"
            first.mkdir()
            second.mkdir()
            plugins = [FakePlugin(name="a", harness_dirs=[first]),
                       FakePlugin(name="b", harness_dirs=[second])]

            dirs = collect_plugin_dirs(plugins, "harness_dirs")

        self.assertEqual(dirs, (str(first), str(second)))

    def test_a_raising_plugin_does_not_hide_the_others(self) -> None:
        with tempfile.TemporaryDirectory() as root:
            good = Path(root) / "good"
            good.mkdir()
            plugins = [FakePlugin(name="bad", dirs_error=RuntimeError("nope")),
                       FakePlugin(name="good", skills_dirs=[good])]

            dirs = collect_plugin_dirs(plugins, "skills_dirs")

        self.assertEqual(dirs, (str(good),))

    def test_a_missing_directory_is_skipped(self) -> None:
        with tempfile.TemporaryDirectory() as root:
            plugins = [FakePlugin(harness_dirs=[Path(root) / "absent"])]
            self.assertEqual(collect_plugin_dirs(plugins, "harness_dirs"), ())

    def test_a_bare_path_is_rejected_instead_of_iterated(self) -> None:
        # A plugin that forgets the list must not have its Path walked.
        with tempfile.TemporaryDirectory() as root:
            plugins = [FakePlugin(harness_dirs=Path(root))]
            self.assertEqual(collect_plugin_dirs(plugins, "harness_dirs"), ())

    def test_a_bare_string_does_not_add_the_filesystem_root(self) -> None:
        # Iterating a str walks its characters, and Path("/") is a directory.
        with tempfile.TemporaryDirectory() as root:
            plugins = [FakePlugin(harness_dirs=str(Path(root)))]
            self.assertEqual(collect_plugin_dirs(plugins, "harness_dirs"), ())

    def test_a_non_iterable_contribution_is_skipped(self) -> None:
        with tempfile.TemporaryDirectory() as root:
            good = Path(root) / "good"
            good.mkdir()
            plugins = [FakePlugin(name="bad", harness_dirs=42),
                       FakePlugin(name="good", harness_dirs=[good])]
            self.assertEqual(collect_plugin_dirs(plugins, "harness_dirs"),
                             (str(good),))


class ResolveRuntimeConfigTests(unittest.TestCase):
    def test_no_plugins_freezes_empty_tuples(self) -> None:
        config = resolve_runtime_config(plugins=[])

        self.assertEqual(config.harness_dirs, ())
        self.assertEqual(config.skills_dirs, ())

    def test_plugin_directories_are_frozen_into_the_config(self) -> None:
        with tempfile.TemporaryDirectory() as root:
            harnesses = Path(root) / "harnesses"
            skills = Path(root) / "skills"
            harnesses.mkdir()
            skills.mkdir()
            plugin = FakePlugin(harness_dirs=[harnesses], skills_dirs=[skills])

            config = resolve_runtime_config(plugins=[plugin])

        self.assertEqual(config.harness_dirs, (str(harnesses),))
        self.assertEqual(config.skills_dirs, (str(skills),))

    def test_from_env_leaves_the_directories_unset(self) -> None:
        # ``None`` means "discover plugins"; ``()`` would silently drop them.
        config = RuntimeConfig.from_env()

        self.assertIsNone(config.harness_dirs)
        self.assertIsNone(config.skills_dirs)


class PluginToolSpecsTests(unittest.TestCase):
    def test_a_malformed_spec_is_dropped_alone(self) -> None:
        class Nameless:
            name = ""
            schema = {"type": "function"}
            handler = _handler

        plugin = FakePlugin(specs=[Nameless(), _spec("good")])
        specs = plugin_tool_specs([plugin], PluginContext())

        self.assertEqual([spec.name for spec in specs], ["good"])

    def test_a_bare_spec_is_rejected_instead_of_iterated(self) -> None:
        plugin = FakePlugin(specs=_spec("solo"))
        self.assertEqual(plugin_tool_specs([plugin], PluginContext()), [])

    def test_a_spec_whose_schema_raises_is_dropped_alone(self) -> None:
        class Exploding:
            name = "boom"
            handler = _handler

            @property
            def schema(self):
                raise RuntimeError("nope")

        plugin = FakePlugin(specs=[Exploding(), _spec("good")])
        specs = plugin_tool_specs([plugin], PluginContext())

        self.assertEqual([spec.name for spec in specs], ["good"])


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
