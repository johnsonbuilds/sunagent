"""A plugin's harness must be selectable through the HTTP API.

The picker and the four endpoints that validate a harness id resolve it
through different code paths; if only one of them learns about plugin
directories, the UI offers a harness that every switch then rejects with 400.
"""

import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch


sys.path.insert(0, str(Path(__file__).parents[2]))
sys.path.insert(0, str(Path(__file__).parents[2] / "src"))

from starlette.testclient import TestClient

from webui import server
from webui.board import BoardStore
from webui.sessions import SessionStore


MANIFEST = """\
id: plugin-v1
prompt:
  system: hello
tools:
  enabled: []
"""


class FakePlugin:
    name = "fake"
    api_version = 1

    def __init__(self, harness_dir: Path) -> None:
        self._harness_dir = harness_dir

    def tool_specs(self, ctx):
        return []

    def harness_dirs(self):
        return [self._harness_dir]

    def skills_dirs(self):
        return []


class PluginHarnessApiTests(unittest.TestCase):
    def setUp(self) -> None:
        self._root = TemporaryDirectory()
        self.addCleanup(self._root.cleanup)
        root = Path(self._root.name)
        harnesses = root / "plugin-harnesses"
        harnesses.mkdir()
        (harnesses / "plugin-v1.yaml").write_text(MANIFEST, encoding="utf-8")

        self.sessions = SessionStore(root / "sessions")
        self.board = BoardStore(root)
        with patch.object(server, "discover_plugins",
                          return_value=(FakePlugin(harnesses),)), \
             patch.object(server, "credentials_from_env", return_value=None):
            app = server.create_app(self.sessions, self.board,
                                    enable_executor=False)
        self.client = TestClient(app)
        self.client.__enter__()
        self.addCleanup(self.client.__exit__, None, None, None)

    def test_the_picker_lists_the_plugin_harness(self) -> None:
        config = self.client.get("/api/config").json()
        self.assertIn("plugin-v1", [item["id"] for item in config["harnesses"]])

    def test_a_plugin_harness_can_be_selected(self) -> None:
        created = self.client.post("/api/sessions", json={"harness": "plugin-v1"})
        self.assertEqual(created.status_code, 201)
        self.assertEqual(created.json()["harness"], "plugin-v1")

    def test_an_unknown_harness_is_still_rejected(self) -> None:
        rejected = self.client.post("/api/sessions", json={"harness": "nope"})
        self.assertEqual(rejected.status_code, 400)


if __name__ == "__main__":
    unittest.main()
