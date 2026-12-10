"""Packaging smoke test: the wheel must be self-contained.

A wheel install has no repository around it, so everything the runtime needs
at run time has to be inside the package: the built-in harness manifests, the
``agent`` entry point, and a runtime home that is not the venv.  This test
builds the wheel once, inspects it, and runs the extracted copy in a
subprocess with the current interpreter's dependencies — no network, no venv.
"""

import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path


REPO_ROOT = Path(__file__).parents[1]

_BUILD: tempfile.TemporaryDirectory | None = None
_WHEEL: Path | None = None


def setUpModule() -> None:
    global _BUILD, _WHEEL
    if shutil.which("uv") is None:
        raise unittest.SkipTest("uv is required to build a wheel")
    _BUILD = tempfile.TemporaryDirectory()
    subprocess.run(["uv", "build", "--wheel", "--out-dir", _BUILD.name],
                   cwd=REPO_ROOT, check=True, capture_output=True, text=True)
    wheels = sorted(Path(_BUILD.name).glob("*.whl"))
    if not wheels:
        raise AssertionError("uv build produced no wheel")
    _WHEEL = wheels[-1]


def tearDownModule() -> None:
    if _BUILD is not None:
        _BUILD.cleanup()


def _names() -> list[str]:
    assert _WHEEL is not None
    return zipfile.ZipFile(_WHEEL).namelist()


def _read(member_suffix: str) -> str:
    assert _WHEEL is not None
    archive = zipfile.ZipFile(_WHEEL)
    member = next(name for name in archive.namelist()
                  if name.endswith(member_suffix))
    return archive.read(member).decode()


class WheelContentsTests(unittest.TestCase):
    def test_builtin_harnesses_are_packaged(self) -> None:
        names = _names()
        self.assertIn("agent_runtime/harnesses/general-v3.yaml", names)
        self.assertIn("agent_runtime/harnesses/coding-v3.yaml", names)

    def test_the_cli_module_is_packaged(self) -> None:
        self.assertIn("agent_runtime/cli.py", _names())

    def test_the_host_package_is_packaged(self) -> None:
        names = _names()
        self.assertIn("sunagent_host/contract.py", names)
        self.assertIn("sunagent_host/http/app.py", names)

    def test_the_product_webui_is_not_packaged(self) -> None:
        # The generic host ships here; the console, board and front end live
        # in the domain app (``sunagent-browser``).
        self.assertFalse([name for name in _names()
                          if name.startswith("webui/")])

    def test_the_entry_points_target_the_packages(self) -> None:
        entry_points = _read(".dist-info/entry_points.txt")
        self.assertIn("agent = agent_runtime.cli:main", entry_points)
        self.assertIn("sunagent-host = sunagent_host.__main__:main",
                      entry_points)

    def test_no_private_plugin_is_a_dependency(self) -> None:
        # The public package must not name a private plugin, not even as an
        # optional dependency.
        self.assertNotIn("Requires-Dist: sunagent-", _read(".dist-info/METADATA"))


class InstalledLayoutTests(unittest.TestCase):
    """Run the extracted wheel the way an installed package would run."""

    def test_an_installed_copy_is_self_contained(self) -> None:
        assert _WHEEL is not None
        with tempfile.TemporaryDirectory() as root:
            root_path = Path(root)
            site = root_path / "venv" / "lib" / "python3.12" / "site-packages"
            zipfile.ZipFile(_WHEEL).extractall(site)
            fake_home = root_path / "home"

            env = {key: value for key, value in os.environ.items()
                   if key not in {"SUNAGENT_ROOT", "PYTHONPATH"}}
            env["PYTHONPATH"] = str(site)
            env["HOME"] = str(fake_home)

            script = (
                "import json\n"
                "from agent_runtime import storage\n"
                "from agent_runtime.harness import list_harnesses\n"
                "print(json.dumps({\n"
                "    'root': str(storage.sunagent_root()),\n"
                "    'state': str(storage.state_dir()),\n"
                "    'workspace': str(storage.workspace_dir()),\n"
                "    'ids': [spec.id for spec in list_harnesses()],\n"
                "}))\n"
            )
            completed = subprocess.run([sys.executable, "-c", script],
                                       cwd=root_path, env=env, check=True,
                                       capture_output=True, text=True)
            report = json.loads(completed.stdout.strip().splitlines()[-1])

            pinned_env = dict(env)
            pinned_env["SUNAGENT_ROOT"] = str(root_path / "pinned")
            pinned = subprocess.run([sys.executable, "-c", script],
                                    cwd=root_path, env=pinned_env, check=True,
                                    capture_output=True, text=True)
            pinned_report = json.loads(pinned.stdout.strip().splitlines()[-1])

            helped = subprocess.run(
                [sys.executable, "-m", "agent_runtime.cli", "--help"],
                cwd=root_path, env=env, capture_output=True, text=True)

        self.assertEqual(report["root"], str(fake_home / ".sunagent"))
        self.assertNotIn("site-packages", report["root"])
        self.assertEqual(report["state"], str(fake_home / ".sunagent" / "state"))
        self.assertEqual(report["workspace"],
                         str(fake_home / ".sunagent" / "workspace"))
        # ``SUNAGENT_ROOT`` moves the whole tree, in an installed copy too.
        self.assertEqual(pinned_report["root"], str(root_path / "pinned"))
        self.assertEqual(pinned_report["state"],
                         str(root_path / "pinned" / "state"))
        self.assertIn("general-v3", report["ids"])
        self.assertEqual(helped.returncode, 0, helped.stderr)
        self.assertIn("usage:", helped.stdout)
        self.assertIn("--harness", helped.stdout)


if __name__ == "__main__":
    unittest.main()
