"""Sending a message to a running session: reject or replace its turn."""

import asyncio
import sys
import threading
import time
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory


sys.path.insert(0, str(Path(__file__).parents[2]))
sys.path.insert(0, str(Path(__file__).parents[2] / "src"))

from starlette.testclient import TestClient

from sunagent_host.http.app import create_app
from sunagent_host.sessions import SessionStore
from sunagent_host.turns import TurnService


class ReplaceRunningTurnTests(unittest.TestCase):
    def setUp(self) -> None:
        self._root = TemporaryDirectory()
        self.addCleanup(self._root.cleanup)
        self.sessions = SessionStore(Path(self._root.name) / "sessions")
        self.sessions.load()
        self.first_started = threading.Event()
        app = create_app(TurnService(self.sessions,
                                     run_turn_fn=self._turn()))
        self.client = TestClient(app)
        self.client.__enter__()
        self.addCleanup(self.client.__exit__, None, None, None)

    def _turn(self):
        async def turn(message, *args, **kwargs):
            events = kwargs["events"]
            conversation = kwargs["conversation"]
            conversation.append({"role": "user", "content": message})
            events.emit("agent.started", 0, message=message)
            if message == "first":
                self.first_started.set()
                await asyncio.sleep(60)
            answer = f"answer to {message}"
            events.emit("assistant.started", 1)
            events.emit("assistant.delta", 1, content=answer)
            events.emit("assistant.completed", 1)
            conversation.append({"role": "assistant", "content": answer})
            events.emit("agent.completed", 1, answer=answer, iterations=1)
            return answer

        return turn

    def _wait_for(self, session_id: str, predicate):
        deadline = time.time() + 5.0
        while time.time() < deadline:
            detail = self.client.get(f"/api/sessions/{session_id}").json()
            if predicate(detail):
                return detail
            time.sleep(0.02)
        self.fail("the scripted turn never reached the expected state")

    def test_a_busy_session_still_rejects_a_plain_message(self) -> None:
        created = self.client.post("/api/sessions", json={"title": "Busy"})
        session_id = created.json()["id"]
        first = self.client.post(f"/api/sessions/{session_id}/messages",
                                 json={"message": "first"})
        self.assertEqual(first.status_code, 200, first.text)
        self.assertTrue(self.first_started.wait(5.0))

        response = self.client.post(f"/api/sessions/{session_id}/messages",
                                    json={"message": "second"})

        self.assertEqual(response.status_code, 409)
        self.assertTrue(self.client.get(
            f"/api/sessions/{session_id}").json()["busy"])

    def test_replace_cancels_the_running_turn_and_starts_the_new_one(self) -> None:
        created = self.client.post("/api/sessions", json={"title": "Busy"})
        session_id = created.json()["id"]
        first = self.client.post(f"/api/sessions/{session_id}/messages",
                                 json={"message": "first"})
        self.assertEqual(first.status_code, 200, first.text)
        self.assertTrue(self.first_started.wait(5.0))

        response = self.client.post(f"/api/sessions/{session_id}/messages",
                                    json={"message": "second",
                                          "replace": True})

        self.assertEqual(response.status_code, 200, response.text)
        detail = self._wait_for(
            session_id,
            lambda item: (not item["busy"]
                          and any(segment.get("content") == "answer to second"
                                  for segment in item["segments"])))
        self.assertEqual(
            [segment["content"] for segment in detail["segments"]
             if segment["type"] == "user"],
            ["first", "second"],
        )
        self.assertIn("answer to second",
                      [segment["content"] for segment in detail["segments"]])
        session = self.sessions.get(session_id)
        assert session is not None
        cancelled = [frame for frame in session.bus.replay(0)
                     if frame.get("type") == "run.error"
                     and frame.get("stage") == "cancelled"]
        self.assertEqual(cancelled, [])


if __name__ == "__main__":
    unittest.main()
