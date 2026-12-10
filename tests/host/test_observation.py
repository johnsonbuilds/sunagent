import json
import os
import sys
import time
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).parents[2]))
sys.path.insert(0, str(Path(__file__).parents[2] / "src"))

from starlette.testclient import TestClient

from agent_runtime.metrics import append_run_metrics
from agent_runtime.run_records import LatencyBreakdown, RunMetrics, TokenUsage
from sunagent_host.http.app import create_app
from sunagent_host.observation import (
    ObservationNotFound,
    ObservationRequestError,
    ObservationStore,
)
from sunagent_host.sessions import SessionStore
from sunagent_host.turns import TurnService


def _record(run_id, session_id="sess-a", **kwargs):
    now = time.time()
    defaults = dict(run_id=run_id, origin="webui", harness_id="coding-v3",
                    model="model-a", session_id=session_id,
                    started_at=now - 1.0, finished_at=now,
                    duration_ms=1000.0)
    defaults.update(kwargs)
    return RunMetrics(**defaults)


def _event(run_id, event_type, data, *, iteration=1, timestamp=100.0):
    return json.dumps({"run_id": run_id, "event_id": "evt-1",
                       "event_type": event_type, "timestamp": timestamp,
                       "iteration": iteration, "data": data},
                      separators=(",", ":")) + "\n"


class ObservationStoreTests(unittest.TestCase):
    """Session aggregation over ``runs.jsonl`` and one trace per run."""

    def setUp(self):
        self._root = TemporaryDirectory()
        self.addCleanup(self._root.cleanup)
        self.root = Path(self._root.name)
        self.sessions = SessionStore(self.root / "sessions")
        self.runs_path = self.root / "metrics" / "runs.jsonl"

    def _store(self):
        return ObservationStore(self.sessions, root=self.root)

    def _append(self, *records):
        for record in records:
            append_run_metrics(record, self.runs_path)

    def _trace(self, run_id, *lines):
        path = self.root / "traces" / f"{run_id}.jsonl"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("".join(lines), encoding="utf-8")
        return path

    # -- the session list ------------------------------------------------

    def test_runs_of_one_session_are_summed_into_one_row(self):
        self._append(
            _record("run-1", tool_calls=3, tool_errors=1, iterations=4,
                    tokens=TokenUsage(prompt=100, completion=10, cached=60)),
            _record("run-2", tool_calls=2, tool_errors=1, iterations=6,
                    tokens=TokenUsage(prompt=100, completion=10, cached=40),
                    compactions=2, summary_attempts=3, summary_invalid=1),
            _record("run-3", session_id="sess-b"),
        )
        rows = self._store().sessions(range_="all")["rows"]
        by_id = {row["session_id"]: row for row in rows}
        self.assertEqual(set(by_id), {"sess-a", "sess-b"})
        row = by_id["sess-a"]
        self.assertEqual(row["runs"], 2)
        self.assertEqual((row["tool_calls"], row["tool_errors"]), (5, 2))
        self.assertEqual(row["tool_error_rate"], 0.4)
        self.assertEqual(row["iterations"], 10)
        self.assertEqual(row["tokens"]["prompt"], 200)
        self.assertEqual(row["tokens"]["cached"], 100)
        self.assertEqual(row["tokens"]["total"], 220)
        self.assertEqual(row["cache_hit_rate"], 0.5)
        self.assertEqual((row["compactions"], row["summary_attempts"],
                          row["summary_invalid"]), (2, 3, 1))
        self.assertEqual(row["status"], {"completed": 2, "error": 0,
                                        "cancelled": 0})

    def test_status_counts_are_split(self):
        self._append(_record("run-1"), _record("run-2", status="error"),
                     _record("run-3", status="cancelled"))
        row = self._store().sessions(range_="all")["rows"][0]
        self.assertEqual(row["status"], {"completed": 1, "error": 1,
                                        "cancelled": 1})

    def test_empty_denominators_are_null_not_zero(self):
        self._append(_record("run-1", tool_calls=0, tool_errors=0,
                             tokens=TokenUsage()))
        row = self._store().sessions(range_="all")["rows"][0]
        self.assertIsNone(row["tool_error_rate"])
        self.assertIsNone(row["cache_hit_rate"])
        self.assertIsNone(row["ttft_ms"])

    def test_zero_cache_with_tokens_is_zero_not_null(self):
        self._append(_record("run-1",
                             tokens=TokenUsage(prompt=100, completion=5)))
        row = self._store().sessions(range_="all")["rows"][0]
        self.assertEqual(row["cache_hit_rate"], 0.0)

    def test_a_session_without_runs_is_not_listed(self):
        session = self.sessions.create("empty")
        session.append_user_message("hi")  # dated but never executed
        rows = self._store().sessions(range_="all")["rows"]
        self.assertEqual(rows, [])

    def test_title_comes_from_the_session_store(self):
        session = self.sessions.create("The title")
        self._append(_record("run-1", session_id=session.id))
        row = self._store().sessions(range_="all")["rows"][0]
        self.assertEqual(row["title"], "The title")
        self.assertEqual(row["origin"], "webui")

    def test_a_deleted_session_falls_back_to_its_run(self):
        self._append(_record("run-1", session_id="sess-gone",
                             model="model-z", harness_id="general-v3"))
        row = self._store().sessions(range_="all")["rows"][0]
        self.assertIsNone(row["title"])
        self.assertEqual(row["model"], "model-z")
        self.assertEqual(row["harness"], "general-v3")

    def test_model_follows_the_latest_run_and_lists_all_of_them(self):
        now = time.time()
        self._append(
            _record("run-1", model="old", started_at=now - 100,
                    finished_at=now - 90),
            _record("run-2", model="new", started_at=now - 10,
                    finished_at=now),
        )
        row = self._store().sessions(range_="all")["rows"][0]
        self.assertEqual(row["model"], "new")
        self.assertEqual(row["models"], ["old", "new"])

    def test_range_filter_uses_the_finish_time(self):
        now = time.time()
        self._append(
            _record("run-old", finished_at=now - 10 * 86_400,
                    started_at=now - 10 * 86_400 - 1),
            _record("run-new", finished_at=now, started_at=now - 1),
        )
        store = self._store()
        rows = store.sessions(range_="7d", now=now)["rows"]
        self.assertEqual([row["runs"] for row in rows], [1])
        self.assertEqual(store.sessions(range_="all", now=now)["total"], 1)

    def test_a_cancelled_run_counts_by_its_start_when_unfinished(self):
        now = time.time()
        self._append(_record("run-x", status="cancelled", finished_at=0.0,
                             started_at=now - 1))
        self.assertEqual(
            self._store().sessions(range_="24h", now=now)["total"], 1)

    def test_origin_filter_accepts_domain_origins_by_default(self):
        self._append(_record("run-1"))
        store = self._store()
        self.assertEqual(
            store.sessions(range_="all", origins=["webui"])["total"], 1)
        # An origin the host has never heard of is an empty page, not an
        # error: a domain App names its own origin.
        unknown = store.sessions(range_="all", origins=["nonsense"])
        self.assertEqual(unknown["total"], 0)

    def test_origin_filter_can_be_closed_by_the_domain_app(self):
        self._append(_record("run-1"))
        store = ObservationStore(self.sessions, root=self.root,
                                 allowed_origins=["webui", "cli"])
        self.assertEqual(
            store.sessions(range_="all", origins=["webui"])["total"], 1)
        with self.assertRaises(ObservationRequestError):
            store.sessions(range_="all", origins=["nonsense"])

    def test_harness_and_model_filters(self):
        self._append(_record("run-1", harness_id="coding-v3", model="a"),
                     _record("run-2", session_id="sess-b",
                             harness_id="general-v3", model="b"))
        store = self._store()
        self.assertEqual(
            store.sessions(range_="all", harness="general-v3")["rows"][0]
            ["session_id"], "sess-b")
        self.assertEqual(
            store.sessions(range_="all", model="a")["rows"][0]["session_id"],
            "sess-a")

    def test_search_matches_the_id_and_the_title(self):
        session = self.sessions.create("Refactor the parser")
        self._append(_record("run-1", session_id=session.id),
                     _record("run-2", session_id="sess-other"))
        store = self._store()
        self.assertEqual(
            store.sessions(range_="all", query="parser")["total"], 1)
        self.assertEqual(
            store.sessions(range_="all", query="sess-other")["total"], 1)

    def test_sorting_and_pagination(self):
        for index in range(5):
            self._append(_record(f"run-{index}", session_id=f"sess-{index}",
                                 tokens=TokenUsage(prompt=(index + 1) * 10)))
        store = self._store()
        rows = store.sessions(range_="all", sort="tokens")["rows"]
        self.assertEqual([row["session_id"] for row in rows],
                         [f"sess-{i}" for i in (4, 3, 2, 1, 0)])
        page = store.sessions(range_="all", sort="tokens", page=2,
                              page_size=2)
        self.assertEqual(page["total"], 5)
        self.assertEqual([row["session_id"] for row in page["rows"]],
                         ["sess-2", "sess-1"])

    def test_sorting_by_a_null_rate_keeps_them_last(self):
        self._append(_record("run-1", session_id="sess-null", tool_calls=0),
                     _record("run-2", session_id="sess-rate",
                             tool_calls=2, tool_errors=1))
        rows = self._store().sessions(range_="all",
                                      sort="tool_error_rate")["rows"]
        self.assertEqual([row["session_id"] for row in rows],
                         ["sess-rate", "sess-null"])

    def test_bad_query_parameters_are_rejected(self):
        store = self._store()
        with self.assertRaises(ObservationRequestError):
            store.sessions(range_="bogus")
        with self.assertRaises(ObservationRequestError):
            store.sessions(sort="nonsense")
        with self.assertRaises(ObservationRequestError):
            store.sessions(order="sideways")
        with self.assertRaises(ObservationRequestError):
            store.sessions(page=0)
        with self.assertRaises(ObservationRequestError):
            store.sessions(page_size=0)
        with self.assertRaises(ObservationRequestError):
            store.sessions(page_size=10_000)

    def test_a_repeated_run_row_is_counted_once(self):
        self._append(_record("run-1"))
        append_run_metrics(_record("run-1", tool_calls=9), self.runs_path)
        rows = self._store().sessions(range_="all")["rows"]
        self.assertEqual(rows[0]["runs"], 1)
        self.assertEqual(rows[0]["tool_calls"], 9)

    def test_rows_without_a_session_id_are_skipped(self):
        self._append(_record("run-1", session_id=None))
        store = self._store()
        self.assertEqual(store.sessions(range_="all")["rows"], [])
        self.assertEqual(store.run_count, 0)

    def test_refresh_reads_only_the_appended_bytes(self):
        self._append(_record("run-1"))
        store = self._store()
        first = store.refresh()
        self.assertEqual(first["runs"], 1)
        self.assertEqual(store.refresh()["runs_added"], 0)
        self._append(_record("run-2"))
        self.assertEqual(store.refresh()["runs_added"], 1)

    # -- the session detail ----------------------------------------------

    def test_detail_tool_table_comes_from_tool_end(self):
        self._append(_record("run-1", tool_calls=3, tool_errors=1))
        self._trace(
            "run-1",
            _event("run-1", "tool.start", {"tool": "apply_patch"}),
            # ``tool.error`` is the same failure as the ``tool.end`` below.
            _event("run-1", "tool.error",
                   {"tool": "apply_patch", "error_kind": "value_error"}),
            _event("run-1", "tool.end",
                   {"tool": "apply_patch", "status": "error",
                    "duration_ms": 120.0, "exec_ms": 100.0,
                    "error_kind": "value_error"}, timestamp=101.0),
            _event("run-1", "tool.end",
                   {"tool": "run_command", "status": "success",
                    "duration_ms": 50.0, "exec_ms": 40.0}, timestamp=102.0),
        )
        detail = self._store().session_detail("sess-a")
        tools = {row["tool"]: row for row in detail["tools"]}
        self.assertEqual(set(tools), {"apply_patch", "run_command"})
        self.assertEqual((tools["apply_patch"]["calls"],
                          tools["apply_patch"]["errors"]), (1, 1))
        self.assertEqual(tools["apply_patch"]["error_rate"], 1.0)
        self.assertEqual(tools["apply_patch"]["total_ms"], 100.0)
        self.assertEqual(tools["apply_patch"]["error_kinds"],
                         [{"kind": "value_error", "count": 1}])
        self.assertEqual(tools["run_command"]["errors"], 0)

    def test_detail_timeline_offsets_are_relative_to_the_run(self):
        self._append(_record("run-1", started_at=100.0, finished_at=110.0))
        self._trace("run-1",
                    _event("run-1", "llm.end",
                           {"status": "success", "duration_ms": 2000.0},
                           timestamp=105.0))
        detail = self._store().session_detail("sess-a")
        run = detail["timeline"]["runs"][0]
        self.assertEqual(run["run_id"], "run-1")
        self.assertFalse(detail["timeline"]["truncated"])
        span = run["spans"][0]
        self.assertEqual(span["kind"], "llm")
        self.assertEqual(span["status"], "success")
        self.assertEqual(span["start_ms"], 3000.0)
        self.assertEqual(span["end_ms"], 5000.0)

    def test_detail_llm_requests_count_success_only(self):
        self._append(_record("run-1"))
        self._trace("run-1",
                    _event("run-1", "llm.end", {"status": "error",
                                                "duration_ms": 5.0}),
                    _event("run-1", "llm.end", {"status": "success",
                                                "duration_ms": 5.0}))
        detail = self._store().session_detail("sess-a")
        self.assertEqual(detail["runs"][0]["llm_requests"], 1)

    def test_detail_summary_reports_counters_and_trace_events(self):
        self._append(_record("run-1", compactions=2, summary_attempts=3,
                             summary_invalid=2))
        self._trace(
            "run-1",
            _event("run-1", "context.llm_summary",
                   {"duration_ms": 900.0, "original_chars": 1000,
                    "request_chars": 400, "budget": 60000}),
            _event("run-1", "context.llm_summary.yield", {"summary": "s"}),
            _event("run-1", "context.llm_summary.invalid",
                   {"reason": "missing section", "attempt": 1}),
            _event("run-1", "context.turn_fold", {"request_chars": 10,
                                                 "duration_ms": 5.0}),
        )
        summary = self._store().session_detail("sess-a")["summary"]
        # Totals are the run-level counters, which always exist.
        self.assertEqual((summary["compactions"], summary["attempts"],
                          summary["invalid"]), (2, 3, 2))
        # The tables are the trace sample.
        self.assertEqual(summary["strategies"],
                         [{"strategy": "llm_summary", "count": 1},
                          {"strategy": "turn_fold", "count": 1}])
        self.assertEqual(summary["invalid_reasons"],
                         [{"reason": "missing section", "count": 1}])
        self.assertEqual(summary["events_total"], 4)
        self.assertFalse(summary["trace_truncated"])
        self.assertEqual(summary["runs_without_trace"], 0)

    def test_detail_without_a_trace_says_so(self):
        self._append(_record("run-1", tool_calls=5))
        detail = self._store().session_detail("sess-a")
        self.assertEqual(detail["tools"], [])
        self.assertEqual(detail["summary"]["runs_without_trace"], 1)
        self.assertEqual(detail["runs"][0]["trace"], {"bytes": 0, "spans": 0,
                                                     "truncated": False})
        # The run-level numbers stay authoritative without a trace.
        self.assertEqual(detail["session"]["tool_calls"], 5)

    def test_detail_runs_are_ordered_by_start(self):
        now = time.time()
        self._append(_record("run-late", started_at=now - 10),
                     _record("run-early", started_at=now - 100))
        detail = self._store().session_detail("sess-a")
        self.assertEqual([run["run_id"] for run in detail["runs"]],
                         ["run-early", "run-late"])

    def test_detail_of_an_unknown_session_raises(self):
        with self.assertRaises(ObservationNotFound):
            self._store().session_detail("sess-missing")

    def test_detail_of_a_session_without_runs_is_empty_not_missing(self):
        session = self.sessions.create("fresh")
        session.append_user_message("hi")
        detail = self._store().session_detail(session.id)
        self.assertEqual(detail["runs"], [])
        self.assertEqual(detail["tools"], [])
        self.assertEqual(detail["session"]["title"], "fresh")


class ObservationApiTests(unittest.TestCase):
    """The HTTP surface the page talks to."""

    def setUp(self):
        self._root = TemporaryDirectory()
        self.addCleanup(self._root.cleanup)
        self.root = Path(self._root.name)
        self.env = patch.dict("os.environ",
                              {"SUNAGENT_ROOT": str(self.root)})
        self.env.start()
        self.addCleanup(self.env.stop)
        self.state = self.root / "state"
        self.sessions = SessionStore(self.state / "sessions")
        append_run_metrics(_record("run-a", tool_calls=2, tool_errors=1),
                           self.state / "metrics" / "runs.jsonl")
        append_run_metrics(_record("run-b", session_id="sess-b"),
                           self.state / "metrics" / "runs.jsonl")
        app = create_app(TurnService(self.sessions))
        self.client = TestClient(app)
        self.client.__enter__()
        self.addCleanup(self.client.__exit__, None, None, None)

    def test_sessions_endpoint(self):
        payload = self.client.get("/api/observation/sessions?range=all").json()
        self.assertEqual(payload["total"], 2)
        self.assertEqual(payload["page"], 1)
        narrowed = self.client.get(
            "/api/observation/sessions?range=all&sort=tokens&order=asc").json()
        self.assertEqual(narrowed["total"], 2)

    def test_session_detail_endpoint(self):
        payload = self.client.get("/api/observation/sessions/sess-a").json()
        self.assertEqual(payload["session"]["session_id"], "sess-a")
        self.assertIn("timeline", payload)
        missing = self.client.get("/api/observation/sessions/sess-missing")
        self.assertEqual(missing.status_code, 404)

    def test_bad_parameters_are_400(self):
        for query in ("range=bogus", "sort=bogus", "order=bogus",
                      "page_size=9999"):
            response = self.client.get(f"/api/observation/sessions?{query}")
            self.assertEqual(response.status_code, 400, query)

    def test_an_open_origin_filter_accepts_a_domain_origin(self):
        # The host does not keep a closed origin enum: a domain App names its
        # own, and filtering by a name with no rows is an empty page, not 400.
        response = self.client.get("/api/observation/sessions?origin=browser")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["total"], 0)
        self.assertEqual(response.json()["origins"], ["webui"])

    def test_a_store_with_a_closed_origin_set_rejects_unknown_names(self):
        store = ObservationStore(self.sessions, root=self.state,
                                 allowed_origins=("webui", "cli"))
        with self.assertRaises(ObservationRequestError):
            store.sessions(range_="all", origins=("browser",))

    def test_refresh_endpoint_rebuilds_the_index(self):
        append_run_metrics(_record("run-c"),
                           self.state / "metrics" / "runs.jsonl")
        payload = self.client.post("/api/observation/refresh").json()
        self.assertGreaterEqual(payload["runs"], 3)


if __name__ == "__main__":
    import sys as _sys
    from pathlib import Path as _Path

    # A direct run skips ``conftest.py``: isolate the runtime root here too.
    _sys.path.insert(0, str(next(parent for parent in
                                 _Path(__file__).resolve().parents
                                 if (parent / "conftest.py").is_file())))
    from _direct_run import isolate_runtime_root

    isolate_runtime_root()
    unittest.main()
