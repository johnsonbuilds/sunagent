"""The host contract: frames, session records, version, extension points."""

import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

sys.path.insert(0, str(Path(__file__).parents[2]))
sys.path.insert(0, str(Path(__file__).parents[2] / "src"))

from fastapi import APIRouter
from starlette.testclient import TestClient

from agent_runtime.channels import webui as channel
from sunagent_host.contract import (
    CONTRACT_VERSION,
    FRAME_TYPES,
    SESSION_RECORD_FIELDS,
    SESSION_SUMMARY_FIELDS,
)
from sunagent_host.http.app import create_app
from sunagent_host.sessions import SessionStore
from sunagent_host.turns import TurnService


EXPECTED_FRAMES = {
    "run.started", "delta", "tool.started", "tool.completed", "tool.failed",
    "segment", "run.completed", "run.error",
}


class FrameVocabularyTests(unittest.TestCase):
    def test_the_contract_lists_the_channel_frames(self) -> None:
        self.assertEqual(set(FRAME_TYPES), EXPECTED_FRAMES)

    def test_the_channel_exports_the_same_names(self) -> None:
        exported = {
            getattr(channel, name) for name in dir(channel)
            if name.startswith("FRAME_")
        }
        self.assertEqual(exported, EXPECTED_FRAMES)


class SessionRecordTests(unittest.TestCase):
    def test_the_persisted_record_has_the_contracted_fields(self) -> None:
        store = SessionStore(Path("/tmp/does-not-matter"))
        session = store.create("Title")
        self.assertEqual(set(session.to_record()), set(SESSION_RECORD_FIELDS))

    def test_the_summary_has_the_contracted_fields(self) -> None:
        store = SessionStore(Path("/tmp/does-not-matter"))
        session = store.create("Title")
        self.assertEqual(set(session.summary()), set(SESSION_SUMMARY_FIELDS))

    def test_a_store_names_its_domain_origin(self) -> None:
        store = SessionStore(Path("/tmp/does-not-matter"),
                             default_origin="browser")
        self.assertEqual(store.create("Title").origin, "browser")


class VersionAndExtensionTests(unittest.TestCase):
    def setUp(self) -> None:
        self._root = TemporaryDirectory()
        self.addCleanup(self._root.cleanup)
        self.sessions = SessionStore(Path(self._root.name) / "sessions")
        self.sessions.load()
        self.turns = TurnService(self.sessions)

    def test_version_reports_the_contract_and_runtime(self) -> None:
        app = create_app(self.turns)
        payload = TestClient(app).get("/api/version").json()
        self.assertEqual(payload["contract"], CONTRACT_VERSION)
        self.assertIsInstance(payload["runtime"], str)
        self.assertTrue(payload["runtime"])

    def test_health_adds_only_the_domain_contributor(self) -> None:
        app = create_app(self.turns,
                         health_contributor=lambda: {"tasks": 3})
        payload = TestClient(app).get("/api/health").json()
        self.assertEqual(payload["ok"], True)
        self.assertEqual(payload["sessions"], 0)
        self.assertEqual(payload["tasks"], 3)
        # The host does not know what a board or an executor is.
        self.assertNotIn("executor", payload)

    def test_domain_routers_are_mounted_next_to_the_host_ones(self) -> None:
        domain = APIRouter()

        @domain.get("/api/domain/ping")
        async def ping() -> dict[str, bool]:
            return {"ok": True}

        app = create_app(self.turns, routers=[domain])
        client = TestClient(app)
        self.assertEqual(client.get("/api/domain/ping").json(), {"ok": True})
        self.assertEqual(client.get("/api/health").status_code, 200)

    def test_session_deletion_fires_the_domain_hooks(self) -> None:
        events: list[tuple[str, str]] = []
        self.turns.on_session_deleting(
            lambda session_id: events.append(("deleting", session_id)))
        self.turns.on_session_deleted(
            lambda session_id: events.append(("deleted", session_id)))
        session = self.sessions.create("Title")
        session.append_user_message("hello")
        self.sessions.save(session)

        app = create_app(self.turns)
        response = TestClient(app).delete(f"/api/sessions/{session.id}")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(events, [("deleting", session.id),
                                  ("deleted", session.id)])


if __name__ == "__main__":
    unittest.main()
