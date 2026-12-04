import base64
import os
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest import mock


sys.path.insert(0, str(Path(__file__).parents[2] / "src"))

from agent_runtime.execution.harbor import HarborWorkspace
from agent_runtime.execution.local import LocalWorkspace


class FakeExecResult:
    def __init__(self, stdout: str = "", stderr: str = "",
                 return_code: int = 0) -> None:
        self.stdout = stdout
        self.stderr = stderr
        self.return_code = return_code


class ScriptedEnvironment:
    """Replays canned exec results and records every command."""

    def __init__(self, results: list[FakeExecResult] | None = None) -> None:
        self.commands: list[str] = []
        self.results = list(results or [])

    async def exec(self, command: str, cwd: str | None = None,
                   timeout_sec: int | None = None) -> Any:
        self.commands.append(command)
        return self.results.pop(0)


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


class HarborWorkspaceTests(unittest.IsolatedAsyncioTestCase):
    async def test_write_and_read_roundtrip_via_base64(self) -> None:
        content = "hello\nworld\n"
        encoded = base64.b64encode(content.encode()).decode()
        environment = ScriptedEnvironment([
            FakeExecResult(),
            FakeExecResult(stdout=encoded),
        ])
        workspace = HarborWorkspace(environment, root="/work")

        written = await workspace.write_file("a.txt", content)
        read = await workspace.read_file("a.txt")

        self.assertEqual(written, {"path": "a.txt", "bytes_written": 12})
        self.assertEqual(read["content"], content)
        self.assertEqual(read["total_lines"], 2)
        self.assertIn("base64 -d > /work/a.txt", environment.commands[0])
        self.assertIn("base64 < /work/a.txt", environment.commands[1])

    async def test_path_escape_is_rejected_when_root_is_set(self) -> None:
        workspace = HarborWorkspace(ScriptedEnvironment(), root="/work")

        with self.assertRaisesRegex(ValueError, "escapes"):
            await workspace.write_file("../outside.txt", "x")
        with self.assertRaisesRegex(ValueError, "escapes"):
            await workspace.write_file("/etc/passwd", "x")

    async def test_paths_pass_through_when_root_is_unset(self) -> None:
        with mock.patch.dict(os.environ, {"SUNAGENT_ROOT": "/host/root"}):
            environment = ScriptedEnvironment([FakeExecResult()])
            workspace = HarborWorkspace(environment)

            # The host's runtime root must not narrow the container.
            self.assertIsNone(workspace.root)
            await workspace.write_file("/etc/hostname", "x")

        self.assertIn("base64 -d > /etc/hostname", environment.commands[0])

    async def test_the_runtime_root_does_not_root_the_container(self) -> None:
        with mock.patch.dict(os.environ, {"SUNAGENT_ROOT": "/host/root"}):
            workspace = HarborWorkspace(ScriptedEnvironment())

        self.assertIsNone(workspace.root)

    async def test_explicit_root_wins(self) -> None:
        with mock.patch.dict(os.environ, {"SUNAGENT_ROOT": "/host/root"}):
            workspace = HarborWorkspace(ScriptedEnvironment(), root="/other")

        self.assertEqual(workspace.root, "/other")

    async def test_list_dir_parses_find_output(self) -> None:
        environment = ScriptedEnvironment([
            FakeExecResult(stdout="f\t12\tapp.py\nd\t4096\tsub\n"),
        ])
        workspace = HarborWorkspace(environment, root="/work")

        listing = await workspace.list_dir(".")

        self.assertEqual(listing["entries"], [
            {"name": "sub", "type": "dir", "size": 4096},
            {"name": "app.py", "type": "file", "size": 12},
        ])
        self.assertIn("find /work", environment.commands[0])

    async def test_nonzero_exit_is_structured_error(self) -> None:
        environment = ScriptedEnvironment([
            FakeExecResult(stderr="base64: /work/missing.txt: No such file\n",
                           return_code=1),
        ])
        workspace = HarborWorkspace(environment, root="/work")

        read = await workspace.read_file("missing.txt")

        self.assertEqual(read["error"]["type"], "CommandError")
        self.assertIn("No such file", read["error"]["message"])

    async def test_search_contents_single_exec_vimgrep(self) -> None:
        environment = ScriptedEnvironment([
            FakeExecResult(stdout="src/app.py:2:7:return serve()\n"),
        ])
        workspace = HarborWorkspace(environment)

        result = await workspace.search_contents(r"serve\(\)")

        self.assertEqual(len(environment.commands), 1)
        self.assertIn("rg", environment.commands[0])
        self.assertEqual(result["match_count"], 1)
        self.assertEqual(result["matches"][0],
                         {"path": "src/app.py", "line": 2,
                          "preview": "return serve()"})

    async def test_search_contents_no_match_is_empty_not_error(self) -> None:
        environment = ScriptedEnvironment([FakeExecResult(stdout="",
                                                          return_code=1)])
        workspace = HarborWorkspace(environment)

        result = await workspace.search_contents("nothing-matches")

        self.assertEqual(result["match_count"], 0)
        self.assertFalse(result["truncated"])

    async def test_search_contents_falls_back_to_grep(self) -> None:
        environment = ScriptedEnvironment([
            FakeExecResult(stderr="rg: not found\n", return_code=127),
            FakeExecResult(stderr="unrecognized\n", return_code=2),
            FakeExecResult(stdout="src/app.py:2:return serve()\n"),
        ])
        workspace = HarborWorkspace(environment)

        result = await workspace.search_contents(r"serve\(\)")

        self.assertEqual(len(environment.commands), 3)
        self.assertIn("grep", environment.commands[2])
        self.assertEqual(result["match_count"], 1)
        self.assertEqual(result["matches"][0],
                         {"path": "src/app.py", "line": 2,
                          "preview": "return serve()"})

    async def test_find_paths_single_exec(self) -> None:
        environment = ScriptedEnvironment([
            FakeExecResult(stdout="src/models/user.py\nsrc/util.ts\n"),
        ])
        workspace = HarborWorkspace(environment)

        result = await workspace.find_paths("**/*.py")

        self.assertEqual(len(environment.commands), 1)
        self.assertIn("find", environment.commands[0])
        self.assertEqual(result["matches"], ["src/models/user.py"])


class ArgLimitedEnvironment:
    """Fake Harbor env enforcing an argv length limit, like docker exec.

    Reproduces the production `OSError: [Errno 7] Argument list too long`
    failure: any single command past the limit raises instead of running.
    Understands exactly the command shapes HarborWorkspace.write_file
    emits (mkdir -p, printf append/overwrite, base64 -d, rm -f) against an
    in-memory filesystem. Base64 blobs never contain shell metacharacters,
    so splitting on `&&` is safe here.
    """

    def __init__(self, command_limit: int = 100 * 1024) -> None:
        self.command_limit = command_limit
        self.commands: list[str] = []
        self.files: dict[str, bytes] = {}

    async def exec(self, command: str, cwd: str | None = None,
                   timeout_sec: int | None = None) -> Any:
        self.commands.append(command)
        if len(command) > self.command_limit:
            raise OSError(7, "Argument list too long: 'docker'")
        for stage in command.split("&&"):
            self._run_stage(stage.strip())
        return FakeExecResult()

    def _run_stage(self, stage: str) -> None:
        if stage.startswith("mkdir -p "):
            return  # directories are implicit in the in-memory fs
        if stage.startswith("printf %s "):
            rest = stage[len("printf %s "):]
            if "| base64 -d" in rest:
                # Legacy single-command shape: decode inline.
                blob, _, target = rest.partition("| base64 -d")
                target = target.strip()
                if target.startswith(">"):
                    target = target[1:].strip().strip("'")
                self.files[target] = base64.b64decode(blob.strip())
                return
            head, _, target = rest.partition(" >")
            append = target.startswith(">")
            if append:
                target = target[1:]
            blob = head.strip()
            if len(blob) >= 2 and blob.startswith("'") and blob.endswith("'"):
                blob = blob[1:-1]
            data = blob.encode("ascii")
            target = target.strip().strip("'")
            self.files[target] = (self.files.get(target, b"") + data
                                  if append else data)
            return
        if stage.startswith("base64 -d "):
            src, _, dst = stage[len("base64 -d "):].partition(" > ")
            self.files[dst.strip().strip("'")] = base64.b64decode(
                self.files[src.strip().strip("'")])
            return
        if stage.startswith("rm -f "):
            self.files.pop(stage[len("rm -f "):].strip().strip("'"), None)
            return
        raise AssertionError(f"unexpected stage in test fake: {stage!r}")


class HarborChunkedWriteTests(unittest.IsolatedAsyncioTestCase):
    async def test_small_write_uses_single_legacy_command(self) -> None:
        environment = ArgLimitedEnvironment()
        workspace = HarborWorkspace(environment, root="/work")

        result = await workspace.write_file("sub/app.py", "print('hi')\n")

        self.assertEqual(result["bytes_written"], len("print('hi')\n"))
        self.assertEqual(len(environment.commands), 1)
        self.assertIn("| base64 -d >", environment.commands[0])
        self.assertEqual(environment.files["/work/sub/app.py"],
                         "print('hi')\n".encode())

    async def test_large_write_chunks_under_limit_and_roundtrips(self) -> None:
        content = "0123456789abcdef" * 5000  # 80KB; encoded past the threshold
        environment = ArgLimitedEnvironment()
        workspace = HarborWorkspace(environment, root="/work")

        result = await workspace.write_file("sub/big.py", content)

        self.assertEqual(result["bytes_written"], len(content.encode()))
        self.assertGreater(len(environment.commands), 1)
        # The legacy single-command shape would have blown the limit.
        self.assertLess(max(len(c) for c in environment.commands),
                        environment.command_limit)
        self.assertEqual(environment.files["/work/sub/big.py"],
                         content.encode())
        self.assertNotIn("/work/sub/big.py.writetmp", environment.files)

    async def test_chunk_failure_reports_and_cleans_tmp(self) -> None:
        content = "z" * 100_000
        environment = ArgLimitedEnvironment()
        real_exec = environment.exec
        calls = {"n": 0}

        async def fail_once(command: str, cwd: str | None = None,
                            timeout_sec: int | None = None) -> Any:
            calls["n"] += 1
            if calls["n"] == 2:
                return FakeExecResult(stderr="disk full", return_code=1)
            return await real_exec(command, cwd, timeout_sec)

        environment.exec = fail_once  # type: ignore[method-assign]
        workspace = HarborWorkspace(environment, root="/work")

        result = await workspace.write_file("sub/big.py", content)

        self.assertIn("error", result)
        self.assertNotIn("/work/sub/big.py.writetmp", environment.files)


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
