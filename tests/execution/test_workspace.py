import sys
import tempfile
import unittest
from pathlib import Path


sys.path.insert(0, str(Path(__file__).parents[2] / "src"))

from agent_runtime.execution.local import LocalWorkspace



class LocalWorkspaceTests(unittest.IsolatedAsyncioTestCase):
    async def test_write_and_read_roundtrip(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            workspace = LocalWorkspace(directory)

            written = await workspace.write_file("notes/a.txt", "one\ntwo\n")
            read = await workspace.read_file("notes/a.txt")

        self.assertEqual(written, {"path": "notes/a.txt", "bytes_written": 8})
        self.assertEqual(read["content"], "one\ntwo\n")
        self.assertEqual(read["start_line"], 1)
        self.assertEqual(read["end_line"], 2)
        self.assertEqual(read["total_lines"], 2)
        self.assertFalse(read["truncated"])

    async def test_read_pages_by_lines(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            workspace = LocalWorkspace(directory)
            await workspace.write_file("rows.txt", "a\nb\nc\nd\ne\n")

            page = await workspace.read_file("rows.txt", offset=2, limit=2)

        self.assertEqual(page["content"], "b\nc")
        self.assertEqual(page["start_line"], 2)
        self.assertEqual(page["end_line"], 3)
        self.assertEqual(page["total_lines"], 5)
        self.assertTrue(page["truncated"])

    async def test_read_offset_beyond_eof_returns_empty_page(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            workspace = LocalWorkspace(directory)
            await workspace.write_file("rows.txt", "a\nb\n")

            page = await workspace.read_file("rows.txt", offset=9)

        self.assertEqual(page["content"], "")
        self.assertFalse(page["truncated"])

    async def test_read_missing_file_is_structured_error(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            workspace = LocalWorkspace(directory)

            read = await workspace.read_file("missing.txt")

        self.assertEqual(read["error"]["type"], "FileNotFoundError")
        self.assertEqual(read["path"], "missing.txt")

    async def test_read_directory_is_structured_error(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            workspace = LocalWorkspace(directory)
            await workspace.write_file("nested/file.txt", "x")

            read = await workspace.read_file("nested")

        self.assertEqual(read["error"]["type"], "IsADirectoryError")

    async def test_read_binary_file_is_structured_error(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            workspace = LocalWorkspace(directory)
            (Path(directory) / "blob.bin").write_bytes(b"\xff\xfe\x00")

            read = await workspace.read_file("blob.bin")

        self.assertEqual(read["error"]["type"], "UnicodeDecodeError")

    async def test_invalid_pagination_arguments_raise(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            workspace = LocalWorkspace(directory)
            await workspace.write_file("rows.txt", "a\n")

            with self.assertRaisesRegex(ValueError, "offset"):
                await workspace.read_file("rows.txt", offset=0)
            with self.assertRaisesRegex(ValueError, "limit"):
                await workspace.read_file("rows.txt", limit=0)

    async def test_path_escape_is_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            workspace = LocalWorkspace(directory)

            with self.assertRaisesRegex(ValueError, "escapes"):
                await workspace.write_file("../outside.txt", "x")
            with self.assertRaisesRegex(ValueError, "escapes"):
                await workspace.write_file("/etc/passwd", "x")

    async def test_absolute_path_inside_root_is_allowed(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            workspace = LocalWorkspace(directory)

            written = await workspace.write_file(f"{directory}/inside.txt", "x")

        self.assertNotIn("error", written)

    async def test_list_dir_orders_directories_first(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            workspace = LocalWorkspace(directory)
            await workspace.write_file("z.txt", "x")
            await workspace.write_file("sub/a.txt", "x")
            await workspace.write_file("b.txt", "x")

            listing = await workspace.list_dir(".")

        self.assertEqual([entry["name"] for entry in listing["entries"]],
                         ["sub", "b.txt", "z.txt"])
        self.assertEqual(listing["entries"][0]["type"], "dir")
        self.assertEqual(listing["entries"][1]["type"], "file")

    async def test_list_dir_missing_is_structured_error(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            workspace = LocalWorkspace(directory)

            listing = await workspace.list_dir("missing")

        self.assertEqual(listing["error"]["type"], "FileNotFoundError")


class ExternalReadTests(unittest.IsolatedAsyncioTestCase):
    """Reads may leave the root; writes never do.

    Plugin assets (``skills/``, ``references/``) are installed in
    ``site-packages``, which is never inside the sandbox, so a strict root
    would make them unreadable.
    """

    async def test_absolute_reads_outside_the_root_are_allowed(self) -> None:
        with tempfile.TemporaryDirectory() as root, \
                tempfile.TemporaryDirectory() as outside:
            target = Path(outside) / "notes.txt"
            target.write_text("hello", encoding="utf-8")
            workspace = LocalWorkspace(root)

            read = await workspace.read_file(str(target))
            listing = await workspace.list_dir(outside)

        self.assertEqual(read["content"], "hello")
        self.assertEqual([entry["name"] for entry in listing["entries"]],
                         ["notes.txt"])

    async def test_relative_escapes_are_allowed_for_reads(self) -> None:
        with tempfile.TemporaryDirectory() as parent:
            root = Path(parent) / "root"
            root.mkdir()
            (Path(parent) / "sibling.txt").write_text("hi", encoding="utf-8")
            workspace = LocalWorkspace(root)

            read = await workspace.read_file("../sibling.txt")

        self.assertEqual(read["content"], "hi")

    async def test_writes_outside_the_root_are_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as root, \
                tempfile.TemporaryDirectory() as outside:
            workspace = LocalWorkspace(root)
            with self.assertRaisesRegex(ValueError, "escapes the workspace"):
                await workspace.write_file(str(Path(outside) / "x.txt"), "x")

    async def test_check_writable_rejects_external_paths(self) -> None:
        with tempfile.TemporaryDirectory() as root, \
                tempfile.TemporaryDirectory() as outside:
            workspace = LocalWorkspace(root)
            with self.assertRaisesRegex(ValueError, "escapes the workspace"):
                workspace.check_writable(str(Path(outside) / "x.txt"))
            workspace.check_writable("inside.txt")  # no raise

    async def test_disabling_external_reads_restores_strict_isolation(self) -> None:
        with tempfile.TemporaryDirectory() as root, \
                tempfile.TemporaryDirectory() as outside:
            target = Path(outside) / "notes.txt"
            target.write_text("hello", encoding="utf-8")
            workspace = LocalWorkspace(root, allow_external_reads=False)

            with self.assertRaisesRegex(ValueError, "escapes the workspace"):
                await workspace.read_file(str(target))
            with self.assertRaisesRegex(ValueError, "escapes the workspace"):
                await workspace.list_dir(outside)

    async def test_the_switch_comes_from_the_runtime(self) -> None:
        from agent_runtime.runtime_config import RuntimeConfig

        with tempfile.TemporaryDirectory() as root:
            runtime = RuntimeConfig(model="m", base_url=None,
                                    allow_external_reads=False)
            workspace = LocalWorkspace(root, runtime=runtime)

        self.assertFalse(workspace.allow_external_reads)

    async def test_the_default_is_open(self) -> None:
        with tempfile.TemporaryDirectory() as root:
            self.assertTrue(LocalWorkspace(root).allow_external_reads)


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
