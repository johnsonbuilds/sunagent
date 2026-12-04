"""A plugin's harness, tools and skills must work through the HTTP API.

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

from agent_runtime.skills import resolve_skills
from agent_runtime.tools.spec import ToolSpec
from webui import server
from webui.board import BoardStore
from webui.sessions import SessionStore
from webui.turn_context import resolve_turn


MANIFEST = """\
id: plugin-v1
prompt:
  system: hello
tools:
  enabled: [browser]
skills: [x-playbook]
"""

SKILL = """\
---
name: x-playbook
version: v1
---

read the selectors before acting
"""


async def _browser_handler(**kwargs: object) -> str:
    return "ok"


class FakePlugin:
    name = "fake"
    api_version = 1

    def __init__(self, harness_dir: Path, skills_dir: Path) -> None:
        self._harness_dir = harness_dir
        self._skills_dir = skills_dir

    def tool_specs(self, ctx):
        return [ToolSpec("browser", "browser tool",
                         {"type": "object", "properties": {}},
                         _browser_handler)]

    def harness_dirs(self):
        return [self._harness_dir]

    def skills_dirs(self):
        return [self._skills_dir]


class PluginHarnessApiTests(unittest.TestCase):
    def setUp(self) -> None:
        self._root = TemporaryDirectory()
        self.addCleanup(self._root.cleanup)
        root = Path(self._root.name)
        harnesses = root / "plugin-harnesses"
        harnesses.mkdir()
        (harnesses / "plugin-v1.yaml").write_text(MANIFEST, encoding="utf-8")
        skills = root / "plugin-skills"
        (skills / "x-playbook").mkdir(parents=True)
        (skills / "x-playbook" / "SKILL.md").write_text(SKILL, encoding="utf-8")

        self.sessions = SessionStore(root / "sessions")
        self.board = BoardStore(root)
        with patch.object(server, "discover_plugins",
                          return_value=(FakePlugin(harnesses, skills),)), \
             patch.object(server, "credentials_from_env", return_value=None):
            self.app = server.create_app(self.sessions, self.board,
                                         enable_executor=False)
        self.client = TestClient(self.app)
        self.client.__enter__()
        self.addCleanup(self.client.__exit__, None, None, None)

    def test_the_picker_lists_the_plugin_harness(self) -> None:
        config = self.client.get("/api/config").json()
        self.assertIn("plugin-v1", [item["id"] for item in config["harnesses"]])

    def test_a_plugin_harness_can_be_selected(self) -> None:
        created = self.client.post("/api/sessions", json={"harness": "plugin-v1"})
        self.assertEqual(created.status_code, 201)
        self.assertEqual(created.json()["harness"], "plugin-v1")

    def test_a_plugin_harness_can_be_switched_to(self) -> None:
        session_id = self.client.post("/api/sessions", json={}).json()["id"]
        patched = self.client.patch(f"/api/sessions/{session_id}",
                                    json={"harness": "plugin-v1"})
        self.assertEqual(patched.status_code, 200)
        self.assertEqual(patched.json()["harness"], "plugin-v1")

    def test_a_plugin_harness_can_be_used_by_a_board_task(self) -> None:
        created = self.client.post("/api/board/tasks", json={
            "title": "Run the playbook",
            "description": "Use the plugin harness",
            "harness": "plugin-v1",
        })
        self.assertEqual(created.status_code, 201)
        self.assertEqual(created.json()["tasks"][0]["harness"], "plugin-v1")

    def test_an_unknown_harness_is_still_rejected(self) -> None:
        rejected = self.client.post("/api/sessions", json={"harness": "nope"})
        self.assertEqual(rejected.status_code, 400)

    def test_a_turn_snapshot_carries_the_plugin_tools_and_skills(self) -> None:
        runner = self.app.state.runner
        snapshot = resolve_turn(catalog=runner.catalog,
                                model_id=runner.catalog.default,
                                harness_id="plugin-v1",
                                base_runtime=runner.runtime,
                                plugins=runner.plugins)

        names = [schema["function"]["name"] for schema in snapshot.tools.schemas]
        self.assertIn("browser", names)
        skills = resolve_skills(list(snapshot.harness.skills),
                                skills_dir=snapshot.runtime.skills_dir,
                                extra_dirs=snapshot.runtime.skills_dirs)
        self.assertEqual([skill.name for skill in skills], ["x-playbook"])


if __name__ == "__main__":
    unittest.main()
