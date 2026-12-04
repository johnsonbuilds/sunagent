import sys
import tempfile
import unittest
from pathlib import Path


sys.path.insert(0, str(Path(__file__).parents[2] / "src"))

from agent_runtime.execution.local import LocalWorkspace
from agent_runtime.tools.tools import create_default_registry


SEARCH_TOOLS = ["write_file", "read_file", "grep_search", "find_files"]


def make_registry(directory: str):
    return create_default_registry(workspace=LocalWorkspace(directory),
                                   enabled=SEARCH_TOOLS)


class GrepSearchTests(unittest.IsolatedAsyncioTestCase):
    async def test_finds_matches_with_line_numbers(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            registry = make_registry(directory)
            Path(directory, "src").mkdir(parents=True, exist_ok=True)
            await registry.execute("write_file", {
                "path": "src/app.py",
                "content": "def main():\n    return serve()\n"})
            await registry.execute("write_file", {
                "path": "notes.txt", "content": "serve is called\nserve twice\n"})

            result = await registry.execute("grep_search", {
                "pattern": r"serve\(\)"})

        self.assertEqual(result["match_count"], 1)
        match = result["matches"][0]
        self.assertEqual(match, {"path": "src/app.py", "line": 2,
                                 "preview": "return serve()"})

    async def test_line_numbers_pair_with_read_file_offset(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            registry = make_registry(directory)
            await registry.execute("write_file", {
                "path": "a.txt", "content": "one\ntwo\nthree\nfour\n"})

            hit = await registry.execute("grep_search", {"pattern": "three"})
            page = await registry.execute("read_file", {
                "path": hit["matches"][0]["path"],
                "offset": hit["matches"][0]["line"], "limit": 1})

        self.assertEqual(page["content"], "three")

    async def test_include_filters_by_file_name(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            registry = make_registry(directory)
            await registry.execute("write_file", {
                "path": "a.py", "content": "needle\n"})
            await registry.execute("write_file", {
                "path": "b.txt", "content": "needle\n"})

            result = await registry.execute("grep_search", {
                "pattern": "needle", "include": "*.py"})

        self.assertEqual([m["path"] for m in result["matches"]], ["a.py"])

    async def test_ignore_case(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            registry = make_registry(directory)
            await registry.execute("write_file", {
                "path": "a.txt", "content": "CaSe\n"})

            result = await registry.execute("grep_search", {
                "pattern": "case", "ignore_case": True})

        self.assertEqual(result["match_count"], 1)

    async def test_skip_dirs_are_excluded(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            registry = make_registry(directory)
            Path(directory, ".git").mkdir(parents=True, exist_ok=True)
            await registry.execute("write_file", {
                "path": ".git/config", "content": "needle\n"})
            await registry.execute("write_file", {
                "path": "real.txt", "content": "clean\n"})

            result = await registry.execute("grep_search", {"pattern": "needle"})

        self.assertEqual(result["match_count"], 0)
        self.assertEqual(result["files_scanned"], 1)  # real.txt only

    async def test_max_results_truncates(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            registry = make_registry(directory)
            await registry.execute("write_file", {
                "path": "a.txt", "content": "hit\n" * 10})

            result = await registry.execute("grep_search", {
                "pattern": "hit", "max_results": 3})

        self.assertEqual(result["match_count"], 3)
        self.assertTrue(result["truncated"])
        self.assertIn("note", result)

    async def test_invalid_regex_raises_value_error(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            registry = make_registry(directory)
            with self.assertRaisesRegex(ValueError, "invalid regex"):
                await registry.execute("grep_search", {"pattern": "[unclosed"})


class BrokenFastPathWorkspace(LocalWorkspace):
    """A workspace whose server-side search fails; tools must fall back."""

    async def search_contents(self, pattern, path=".", include=None,
                              ignore_case=False, max_results=200):
        raise RuntimeError("server-side search unavailable")

    async def find_paths(self, pattern, path=".", max_results=100):
        raise RuntimeError("server-side find unavailable")


class FastPathFallbackTests(unittest.IsolatedAsyncioTestCase):
    async def test_broken_fast_path_falls_back_to_the_walk(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            registry = create_default_registry(
                workspace=BrokenFastPathWorkspace(directory),
                enabled=SEARCH_TOOLS)
            await registry.execute("write_file", {
                "path": "a.py", "content": "needle\n"})

            grep = await registry.execute("grep_search", {"pattern": "needle"})
            found = await registry.execute("find_files", {"pattern": "*.py"})

        self.assertEqual(grep["match_count"], 1)
        self.assertEqual(found["matches"], ["a.py"])


class FindFilesTests(unittest.IsolatedAsyncioTestCase):
    async def test_recursive_pattern_matches_nested_and_root(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            registry = make_registry(directory)
            Path(directory, "src", "models").mkdir(parents=True,
                                                   exist_ok=True)
            for path in ("app.py", "src/models/user.py", "src/util.ts"):
                await registry.execute("write_file", {"path": path,
                                                      "content": "x"})

            result = await registry.execute("find_files", {
                "pattern": "**/*.py"})

        self.assertEqual(result["matches"], ["app.py", "src/models/user.py"])
        self.assertFalse(result["truncated"])

    async def test_star_matches_across_separators(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            registry = make_registry(directory)
            Path(directory, "deep", "nested").mkdir(parents=True,
                                                    exist_ok=True)
            for path in ("a.py", "deep/nested/b.py"):
                await registry.execute("write_file", {"path": path,
                                                      "content": "x"})

            result = await registry.execute("find_files", {"pattern": "*.py"})

        self.assertEqual(result["matches"], ["a.py", "deep/nested/b.py"])

    async def test_bare_name_matches_anywhere(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            registry = make_registry(directory)
            Path(directory, "src", "models").mkdir(parents=True,
                                                   exist_ok=True)
            await registry.execute("write_file", {
                "path": "src/models/user.py", "content": "x"})

            result = await registry.execute("find_files", {
                "pattern": "user.py"})

        self.assertEqual(result["matches"], ["src/models/user.py"])

    async def test_max_results_truncates(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            registry = make_registry(directory)
            for index in range(5):
                await registry.execute("write_file", {
                    "path": f"f{index}.txt", "content": "x"})

            result = await registry.execute("find_files", {
                "pattern": "*.txt", "max_results": 2})

        self.assertEqual(result["match_count"], 2)
        self.assertEqual(result["total_matches"], 5)
        self.assertTrue(result["truncated"])


class ExternalSearchTests(unittest.IsolatedAsyncioTestCase):
    """Search tools follow the same read-open / write-locked boundary."""

    def _registry(self, root: str, *, allow_external_reads: bool = True):
        from agent_runtime.execution.local import LocalWorkspace
        from agent_runtime.tools.tools import create_default_registry

        return create_default_registry(
            workspace=LocalWorkspace(root,
                                     allow_external_reads=allow_external_reads),
            enabled=["grep_search", "find_files"])

    async def test_grep_search_reads_outside_the_root(self) -> None:
        import tempfile

        with tempfile.TemporaryDirectory() as root, \
                tempfile.TemporaryDirectory() as outside:
            (Path(outside) / "a.py").write_text("needle = 1\n",
                                                 encoding="utf-8")
            found = await self._registry(root).execute(
                "grep_search", {"pattern": "needle", "path": outside})

        self.assertEqual(len(found["matches"]), 1)
        self.assertIn("a.py", found["matches"][0]["path"])

    async def test_find_files_reads_outside_the_root(self) -> None:
        import tempfile

        with tempfile.TemporaryDirectory() as root, \
                tempfile.TemporaryDirectory() as outside:
            (Path(outside) / "a.py").write_text("x = 1\n", encoding="utf-8")
            found = await self._registry(root).execute(
                "find_files", {"pattern": "*.py", "path": outside})

        self.assertIn("a.py", str(found))

    async def test_strict_isolation_rejects_an_external_search_root(self) -> None:
        import tempfile

        with tempfile.TemporaryDirectory() as root, \
                tempfile.TemporaryDirectory() as outside:
            registry = self._registry(root, allow_external_reads=False)
            with self.assertRaisesRegex(ValueError, "escapes the workspace"):
                await registry.execute("grep_search",
                                       {"pattern": "x", "path": outside})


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
