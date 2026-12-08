import asyncio
import json
import sys
import threading
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch


sys.path.insert(0, str(Path(__file__).parents[2]))
sys.path.insert(0, str(Path(__file__).parents[2] / "src"))

from agent_runtime.channels.webui import WebUIChannel
from agent_runtime.events import AgentEvent

from webui.sessions import STREAM_STOP, Session, SessionStore


class FrameBusTests(unittest.IsolatedAsyncioTestCase):
    async def test_frames_reach_every_subscriber(self) -> None:
        store = SessionStore(Path("/tmp/does-not-matter"))
        session = store.create()
        first = session.bus.subscribe()
        second = session.bus.subscribe()

        session.bus.publish({"type": "run.started"})

        self.assertEqual(first.get_nowait()["type"], "run.started")
        self.assertEqual(second.get_nowait()["type"], "run.started")

    async def test_replay_returns_frames_after_a_cursor(self) -> None:
        store = SessionStore(Path("/tmp/does-not-matter"))
        session = store.create()
        session.bus.publish({"type": "one"})
        session.bus.publish({"type": "two"})

        replayed = session.bus.replay(1)
        self.assertEqual([frame["type"] for frame in replayed], ["two"])

    async def test_unsubscribe_stops_delivery(self) -> None:
        store = SessionStore(Path("/tmp/does-not-matter"))
        session = store.create()
        queue = session.bus.subscribe()
        session.bus.unsubscribe(queue)
        session.bus.publish({"type": "run.started"})
        self.assertTrue(queue.empty())

    async def test_stop_closes_open_streams(self) -> None:
        store = SessionStore(Path("/tmp/does-not-matter"))
        session = store.create()
        queue = session.bus.subscribe()

        session.bus.stop()

        # The sentinel tells the stream to finish; it is never rendered.
        self.assertIs(queue.get_nowait(), STREAM_STOP)

    async def test_shutdown_stops_streams_and_running_turns(self) -> None:
        store = SessionStore(Path("/tmp/does-not-matter"))
        session = store.create()
        queue = session.bus.subscribe()

        async def forever() -> None:
            await asyncio.sleep(60)

        session.task = asyncio.ensure_future(forever())

        store.shutdown()

        self.assertIs(queue.get_nowait(), STREAM_STOP)
        await asyncio.sleep(0)
        self.assertTrue(session.task.cancelled() or session.task.done())


class SessionStoreTests(unittest.TestCase):
    def test_ids_do_not_collide_within_one_second(self) -> None:
        store = SessionStore(Path("/tmp/does-not-matter"))

        ids = {store.create().id for _ in range(50)}

        self.assertEqual(len(ids), 50)


    def test_a_legacy_record_is_an_ordinary_web_ui_session(self) -> None:
        with TemporaryDirectory() as root:
            path = Path(root) / "sess-legacy.json"
            path.write_text(json.dumps({
                "id": "sess-legacy", "title": "old",
                "created_at": 1.0, "updated_at": 1.0,
                "segments": [{"id": "s1", "type": "user",
                              "content": "hi"}],
                "messages": [],
            }), encoding="utf-8")

            store = SessionStore(Path(root))
            store.load()
            restored = store.get("sess-legacy")

            self.assertEqual(restored.origin, "webui")

    def test_sessions_round_trip_through_disk(self) -> None:
        with TemporaryDirectory() as root:
            store = SessionStore(Path(root))
            session = store.create()
            session.append_user_message("Hello there")
            session.append_segment({"id": "s1", "type": "assistant",
                                    "content": "Hi"})
            store.save(session)

            reloaded = SessionStore(Path(root))
            reloaded.load()
            restored = reloaded.get(session.id)
            self.assertIsNotNone(restored)
            self.assertEqual(restored.title, "Hello there")
            self.assertEqual(len(restored.segments), 2)
            self.assertEqual(restored.segments[0]["type"], "user")
            self.assertEqual(restored.segments[1]["content"], "Hi")

    def test_conversation_messages_are_restored(self) -> None:
        with TemporaryDirectory() as root:
            store = SessionStore(Path(root))
            session = store.create()
            session.conversation.messages.append({"role": "user",
                                                  "content": "hi"})
            store.save(session)

            reloaded = SessionStore(Path(root))
            reloaded.load()
            restored = reloaded.get(session.id)
            self.assertEqual(restored.conversation.messages,
                             [{"role": "user", "content": "hi"}])

    def test_deleting_a_session_removes_its_file(self) -> None:
        with TemporaryDirectory() as root:
            store = SessionStore(Path(root))
            session = store.create()
            session.append_user_message("Hello there")
            store.save(session)
            path = store.root / f"{session.id}.json"
            self.assertTrue(path.exists())

            self.assertTrue(store.delete(session.id))
            self.assertFalse(path.exists())
            self.assertIsNone(store.get(session.id))

    def test_an_empty_session_is_never_persisted(self) -> None:
        with TemporaryDirectory() as root:
            store = SessionStore(Path(root))
            session = store.create()

            store.save(session)

            self.assertFalse((store.root / f"{session.id}.json").exists())

    def test_renaming_an_empty_session_does_not_create_a_file(self) -> None:
        with TemporaryDirectory() as root:
            store = SessionStore(Path(root))
            session = store.create()

            store.rename(session.id, "Not started yet")

            self.assertFalse((store.root / f"{session.id}.json").exists())

    def test_an_empty_session_is_not_listed(self) -> None:
        with TemporaryDirectory() as root:
            store = SessionStore(Path(root))
            store.create()

            self.assertEqual(store.list(), [])

    def test_a_session_is_listed_once_it_holds_a_message(self) -> None:
        with TemporaryDirectory() as root:
            store = SessionStore(Path(root))
            session = store.create()
            session.append_user_message("Hello there")
            store.save(session)

            listed = store.list()

            self.assertEqual([item.id for item in listed], [session.id])

    def test_loading_skips_records_that_hold_no_conversation(self) -> None:
        with TemporaryDirectory() as root:
            store = SessionStore(Path(root))
            empty = store.create()
            (store.root / f"{empty.id}.json").write_text(
                json.dumps({"id": empty.id, "title": "New conversation",
                            "created_at": 0.0, "updated_at": 0.0,
                            "segments": [], "messages": []}),
                encoding="utf-8")

            reloaded = SessionStore(Path(root))
            reloaded.load()

            self.assertIsNone(reloaded.get(empty.id))
            self.assertEqual(reloaded.list(), [])

    def test_a_new_conversation_takes_its_title_from_the_first_message(self) -> None:
        with TemporaryDirectory() as root:
            store = SessionStore(Path(root))
            session = store.create()
            session.append_user_message("Explain the agent loop to me")
            self.assertEqual(session.title, "Explain the agent loop to me")

    def test_model_and_harness_round_trip_through_disk(self) -> None:
        with TemporaryDirectory() as root:
            store = SessionStore(Path(root))
            session = store.create(model="fast", harness="coding-v3")
            session.append_user_message("Hello there")
            store.save(session)

            reloaded = SessionStore(Path(root))
            reloaded.load()
            restored = reloaded.get(session.id)
            self.assertIsNotNone(restored)
            self.assertEqual(restored.model, "fast")
            self.assertEqual(restored.harness, "coding-v3")
            self.assertTrue(restored.harness_locked)

    def test_a_legacy_record_without_a_selection_loads_as_unset(self) -> None:
        with TemporaryDirectory() as root:
            path = Path(root) / "sess-legacy.json"
            path.write_text(json.dumps({
                "id": "sess-legacy", "title": "Old",
                "created_at": 0.0, "updated_at": 0.0,
                "segments": [{"id": "s1", "type": "user", "content": "hi"}],
                "messages": [],
            }), encoding="utf-8")

            store = SessionStore(Path(root))
            store.load()
            restored = store.get("sess-legacy")

            self.assertIsNotNone(restored)
            self.assertIsNone(restored.model)
            self.assertIsNone(restored.harness)
            self.assertTrue(restored.harness_locked)

    def test_an_empty_session_is_not_harness_locked(self) -> None:
        with TemporaryDirectory() as root:
            store = SessionStore(Path(root))
            session = store.create()

            self.assertFalse(session.harness_locked)

    def test_sessions_are_listed_newest_first(self) -> None:
        with TemporaryDirectory() as root:
            store = SessionStore(Path(root))
            first = store.create()
            first.append_user_message("First")
            store.save(first)
            second = store.create()
            second.append_user_message("Second")
            store.save(second)
            second.updated_at = first.updated_at + 10
            listed = store.list()
            self.assertEqual(listed[0].id, second.id)

    def test_pinning_round_trips_through_disk(self) -> None:
        with TemporaryDirectory() as root:
            store = SessionStore(Path(root))
            session = store.create()
            session.append_user_message("Hello there")
            session.pinned = True
            store.save(session)

            reloaded = SessionStore(Path(root))
            reloaded.load()
            restored = reloaded.get(session.id)

            self.assertIsNotNone(restored)
            self.assertTrue(restored.pinned)
            self.assertTrue(restored.summary()["pinned"])

    def test_a_legacy_record_is_not_pinned(self) -> None:
        with TemporaryDirectory() as root:
            path = Path(root) / "sess-legacy.json"
            path.write_text(json.dumps({
                "id": "sess-legacy", "title": "Old",
                "created_at": 0.0, "updated_at": 0.0,
                "segments": [{"id": "s1", "type": "user", "content": "hi"}],
                "messages": [],
            }), encoding="utf-8")

            store = SessionStore(Path(root))
            store.load()

            self.assertFalse(store.get("sess-legacy").pinned)

    def test_pinned_sessions_are_listed_before_newer_ones(self) -> None:
        with TemporaryDirectory() as root:
            store = SessionStore(Path(root))
            older = store.create()
            older.append_user_message("Older")
            store.save(older)
            newer = store.create()
            newer.append_user_message("Newer")
            store.save(newer)
            newer.updated_at = older.updated_at + 10
            older.pinned = True

            listed = store.list()

            self.assertEqual([item.id for item in listed],
                             [older.id, newer.id])

    def test_listing_survives_concurrent_creates_and_deletes(self) -> None:
        store = SessionStore(Path("/tmp/does-not-matter"))
        for index in range(20):
            store.create(f"seed-{index}").append_user_message(f"hi {index}")
        entered = threading.Event()
        release = threading.Event()
        done = threading.Event()
        real_is_empty = Session.is_empty.fget
        state = {"calls": 0}

        def slow_is_empty(self) -> bool:
            state["calls"] += 1
            if state["calls"] == 3:
                # ``list()`` is now iterating the dict with a generator
                # suspended inside this call.
                entered.set()
                release.wait(2.0)
            return real_is_empty(self)

        def writer() -> None:
            entered.wait(2.0)
            store.create("churn")
            done.set()
            release.set()

        with patch.object(Session, "is_empty", property(slow_is_empty)):
            thread = threading.Thread(target=writer)
            thread.start()
            try:
                listed = store.list()
            finally:
                release.set()
                thread.join()
        self.assertTrue(done.is_set())
        self.assertEqual(len(listed), 20)


class SessionRouteTests(unittest.TestCase):
    """The PATCH route is how the sidebar pins and renames a conversation."""

    def setUp(self) -> None:
        try:
            from starlette.testclient import TestClient
            from webui import server
            from webui.board import BoardStore
        except ImportError:  # pragma: no cover - the web extra is optional
            self.skipTest("the web extra (FastAPI) is not installed")
        self._root = TemporaryDirectory()
        self.addCleanup(self._root.cleanup)
        self.sessions = SessionStore(Path(self._root.name) / "sessions")
        self.sessions.load()
        board = BoardStore(Path(self._root.name) / "board")
        board.load()
        with patch.object(server, "credentials_from_env", return_value=None):
            app = server.create_app(self.sessions, board,
                                    enable_executor=False)
        self.client = TestClient(app)

    def _session(self, title: str) -> Session:
        session = self.sessions.create(title)
        session.append_user_message(title)
        self.sessions.save(session)
        return session

    def test_pinning_a_session_is_reported_and_sorted_first(self) -> None:
        older = self._session("Older")
        newer = self._session("Newer")
        newer.updated_at = older.updated_at + 10

        response = self.client.patch(f"/api/sessions/{older.id}",
                                     json={"pinned": True})

        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json()["pinned"])
        listed = self.client.get("/api/sessions").json()
        self.assertEqual([item["id"] for item in listed],
                         [older.id, newer.id])
        self.assertTrue(listed[0]["pinned"])

    def test_unpinning_keeps_the_activity_order(self) -> None:
        older = self._session("Older")
        newer = self._session("Newer")
        newer.updated_at = older.updated_at + 10
        self.client.patch(f"/api/sessions/{older.id}", json={"pinned": True})

        self.client.patch(f"/api/sessions/{older.id}", json={"pinned": False})

        listed = self.client.get("/api/sessions").json()
        self.assertEqual([item["id"] for item in listed],
                         [newer.id, older.id])


class ChannelSinkTests(unittest.TestCase):
    def test_a_segment_frame_is_appended_to_the_transcript(self) -> None:
        try:
            from webui.orchestrator import session_sink
        except ImportError:  # pragma: no cover - the web extra is optional
            self.skipTest("the web extra (FastAPI) is not installed")

        with TemporaryDirectory() as root:
            store = SessionStore(Path(root))
            session = store.create()
            channel = WebUIChannel(sink=session_sink(session))

            channel(AgentEvent("run-1", "e1", "agent.started", 0.0, 1, None, {}))
            channel(AgentEvent("run-1", "e2", "assistant.delta", 0.0, 1, None,
                               {"content": "hello"}))
            channel(AgentEvent("run-1", "e3", "assistant.completed", 0.0, 1,
                               None, {}))

            published = [frame for frame in session.bus.replay(0)]
            self.assertEqual([frame["type"] for frame in published],
                             ["run.started", "delta", "segment"])
            self.assertEqual(len(session.segments), 1)
            self.assertEqual(session.segments[0]["type"], "assistant")
            self.assertEqual(session.segments[0]["content"], "hello")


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
