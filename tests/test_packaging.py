"""Packaging smoke test: the wheel must be self-contained.

A wheel install has no repository around it, so everything the runtime needs
at run time has to be inside the package: the built-in harness manifests, the
``agent`` entry point, and a runtime home that is not the venv.  This test
builds the wheel, inspects it, and runs the extracted copy in a subprocess
with the current interpreter's dependencies — no network, no venv.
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


def _build_wheel(out_dir: Path) -> Path:
    subprocess.run(["uv", "build", "--wheel", "--out-dir", str(out_dir)],
                   cwd=REPO_ROOT, check=True, capture_output=True, text=True)
    wheels = sorted(out_dir.glob("*.whl"))
    if not wheels:
        raise AssertionError(f"uv build produced no wheel in {out_dir}")
    return wheels[-1]


@unittest.skipIf(shutil.which("uv") is None, "uv is required to build a wheel")
class WheelContentsTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls._tmp = tempfile.TemporaryDirectory()
        cls.wheel = _build_wheel(Path(cls._tmp.name))
        cls.names = zipfile.ZipFile(cls.wheel).namelist()

    @classmethod
    def tearDownClass(cls) -> None:
        cls._tmp.cleanup()

    def test_builtin_harnesses_are_packaged(self) -> None:
        self.assertIn("agent_runtime/harnesses/general-v1.yaml", self.names)
        self.assertIn("agent_runtime/harnesses/coding-v1.yaml", self.names)

    def test_the_cli_module_is_packaged(self) -> None:
        self.assertIn("agent_runtime/cli.py", self.names)

    def test_the_webui_package_is_packaged(self) -> None:
        self.assertIn("webui/server.py", self.names)

    def test_the_agent_entry_point_targets_the_package(self) -> None:
        dist_info = next(name for name in self.names
                         if name.endswith(".dist-info/entry_points.txt"))
        text = zipfile.ZipFile(self.wheel).read(dist_info).decode()
        self.assertIn("agent = agent_runtime.cli:main", text)

    def test_the_private_plugin_is_not_a_dependency(self) -> None:
        metadata = next(name for name in self.names
                        if name.endswith(".dist-info/METADATA"))
        text = zipfile.ZipFile(self.wheel).read(metadata).decode()
        self.assertNotIn("sunagent-browser", text)


@unittest.skipIf(shutil.which("uv") is None, "uv is required to build a wheel")
class InstalledLayoutTests(unittest.TestCase):
    """Run the extracted wheel the way an installed package would run."""

    def test_an_installed_copy_is_self_contained(self) -> None:
        with tempfile.TemporaryDirectory() as root:
            root_path = Path(root)
            wheel = _build_wheel(root_path / "dist")
            site = root_path / "site"
            zipfile.ZipFile(wheel).extractall(site)
            data_home = root_path / "data"

            env = {key: value for key, value in os.environ.items()
                   if key not in {"AGENT_RUNTIME_HOME", "XDG_DATA_HOME",
                                  "PYTHONPATH"}}
            env["PYTHONPATH"] = str(site)
            env["XDG_DATA_HOME"] = str(data_home)
            script = (
                "import json\n"
                "from agent_runtime import storage\n"
                "from agent_runtime.harness import list_harnesses\n"
                "import agent_runtime.cli as cli\n"
                "print(json.dumps({\n"
                "    'home': str(storage.runtime_home()),\n"
                "    'ids': [spec.id for spec in list_harnesses()],\n"
                "    'cli': callable(cli.main),\n"
                "}))\n"
            )
            completed = subprocess.run([sys.executable, "-c", script],
                                       cwd=root_path, env=env, check=True,
                                       capture_output=True, text=True)
            report = json.loads(completed.stdout.strip().splitlines()[-1])

        self.assertEqual(report["home"], str(data_home / "sunagent"))
        self.assertNotIn("site-packages", report["home"])
        self.assertIn("general-v1", report["ids"])
        self.assertTrue(report["cli"])


if __name__ == "__main__":
    unittest.main()
