"""The day GPU reranker is optional; its absence must not cost the rerank.

With ``retrieval.day_gpu_port`` set, scoring goes to the day server first.
When that server is not there (no session file, a dead PID, a refused
connection, the night window), the regular endpoint from the config scores
instead and the trace says so. A day server that answered with broken scores
is a failed response: that stays ``failed`` and is never masked by a fallback.
"""
from __future__ import annotations

import json
from pathlib import Path
import sys
import tempfile
import types
import unittest
from unittest.mock import patch

import psutil

from rag_server import day_reranker as day

LEMONADE = "http://127.0.0.1:13305/api/v1/reranking"
PORT = 18098
DAY = f"http://127.0.0.1:{PORT}/v1/rerank"


def _chunks(n: int) -> list[dict]:
    return [{"chunk_id": f"c{i}", "text": f"фрагмент {i}", "score": 0.5} for i in range(n)]


def _full(n: int) -> list[dict]:
    # The last candidate wins, so a working rerank visibly moves the head.
    return [{"index": i, "relevance_score": float(i)} for i in range(n)]


def _httpx(replies: dict):
    """httpx stand-in: ``replies`` maps endpoint -> results list or exception."""
    calls: list[tuple[str, dict]] = []

    class ConnectError(Exception):
        pass

    class Response:
        def __init__(self, results):
            self.results = results

        def raise_for_status(self):
            return None

        def json(self):
            return {"results": self.results}

    class Client:
        def __init__(self, *_a, **kwargs):
            self.kwargs = kwargs

        def __enter__(self):
            return self

        def __exit__(self, *_a):
            return False

        replies: dict = {}

        def post(self, url, json=None, **_kw):
            calls.append((url, self.kwargs))
            reply = self.replies[url]
            if isinstance(reply, Exception):
                raise reply
            return Response(reply)

    Client.replies = replies
    module = types.SimpleNamespace(Client=Client, ConnectError=ConnectError,
                                   ConnectTimeout=TimeoutError)
    return module, calls


class DayRerankerFallbackTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.cfg = {
            "indexing": {"night_window": False},
            "retrieval": {"day_gpu_port": PORT, "rerank_endpoint": LEMONADE},
        }
        import rag_server.reranker as reranker

        self.reranker = reranker
        self.addCleanup(patch.stopall)
        patch.object(day, "home", return_value=self.tmp).start()
        patch("config_loader.load_config", return_value=self.cfg).start()

    def _write_session(self, pid=4242, key="k"):
        session = day._session(PORT)
        session.parent.mkdir(parents=True, exist_ok=True)
        session.write_text(json.dumps({"pid": pid, "key": key}), encoding="utf-8")

    def _rerank(self, replies, n=8, top_k=3):
        fake, calls = _httpx(replies)
        trace: dict = {}
        with patch.object(self.reranker, "httpx", fake):
            out = self.reranker.rerank_chunks("вопрос", _chunks(n), top_k=top_k, trace=trace)
        return out, trace, calls, fake

    def test_no_session_file_falls_back_to_the_configured_endpoint(self):
        out, trace, calls, _ = self._rerank({LEMONADE: _full(8)})

        self.assertEqual(trace["status"], "applied")
        self.assertEqual(trace["fallback"], "lemonade")
        self.assertIn("no day reranker session file", trace["fallback_reason"])
        self.assertEqual([url for url, _ in calls], [LEMONADE])
        # The day server's bearer key never travels to the fallback.
        self.assertNotIn("headers", calls[0][1])
        self.assertEqual(out[0]["chunk_id"], "c7")

    def test_a_dead_pid_in_the_session_falls_back(self):
        self._write_session(pid=4242)
        with patch.object(day.psutil, "Process", side_effect=psutil.NoSuchProcess(4242)):
            _out, trace, calls, _ = self._rerank({LEMONADE: _full(8)})

        self.assertEqual(trace["status"], "applied")
        self.assertEqual(trace["fallback"], "lemonade")
        self.assertIn("no longer listening", trace["fallback_reason"])
        self.assertEqual([url for url, _ in calls], [LEMONADE])

    def test_a_refused_connection_falls_back(self):
        self._write_session()
        fake, calls = _httpx({})
        fake_replies = {DAY: fake.ConnectError("refused"), LEMONADE: _full(8)}
        fake.Client.replies = fake_replies
        trace: dict = {}
        with (patch.object(day, "_listening", return_value=True),
              patch.object(self.reranker, "httpx", fake)):
            self.reranker.rerank_chunks("вопрос", _chunks(8), top_k=3, trace=trace)

        self.assertEqual(trace["status"], "applied")
        self.assertEqual(trace["fallback"], "lemonade")
        self.assertIn("refused", trace["fallback_reason"])
        self.assertEqual([url for url, _ in calls], [DAY, LEMONADE])

    def test_the_night_window_falls_back_without_touching_the_day_server(self):
        self._write_session()
        self.cfg["indexing"]["night_window"] = "00:00-23:59"
        with (patch.object(day, "_listening", return_value=True),
              patch.object(day, "in_window", return_value=True)):
            _out, trace, calls, _ = self._rerank({LEMONADE: _full(8)})

        self.assertEqual(trace["fallback"], "lemonade")
        self.assertIn("night window", trace["fallback_reason"])
        self.assertEqual([url for url, _ in calls], [LEMONADE])

    def test_a_live_day_server_is_used_with_its_key_and_no_fallback(self):
        self._write_session(key="secret")
        with patch.object(day, "_listening", return_value=True):
            out, trace, calls, _ = self._rerank({DAY: _full(8)})

        self.assertEqual(trace["status"], "applied")
        self.assertNotIn("fallback", trace)
        self.assertEqual([url for url, _ in calls], [DAY])
        self.assertEqual(calls[0][1]["headers"]["Authorization"], "Bearer secret")
        self.assertEqual(out[0]["chunk_id"], "c7")

    def test_incomplete_day_scores_fail_without_falling_back(self):
        self._write_session()
        with patch.object(day, "_listening", return_value=True):
            out, trace, calls, _ = self._rerank({DAY: _full(8)[:5], LEMONADE: _full(8)})

        self.assertEqual(trace["status"], "failed")
        self.assertIn("incomplete", trace["reason"])
        self.assertNotIn("fallback", trace)
        self.assertEqual([url for url, _ in calls], [DAY])
        self.assertEqual([c["chunk_id"] for c in out], ["c0", "c1", "c2"])

    def test_a_failed_fallback_keeps_the_old_failed_behaviour(self):
        boom = RuntimeError("lemonade is down too")
        out, trace, calls, _ = self._rerank({LEMONADE: boom})

        self.assertEqual(trace["status"], "failed")
        self.assertEqual(trace["fallback"], "lemonade")
        self.assertIn("lemonade is down too", trace["reason"])
        self.assertEqual([c["chunk_id"] for c in out], ["c0", "c1", "c2"])


class StaleSessionTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        patcher = patch.object(day, "home", return_value=self.tmp)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.session = day._session(PORT)
        self.session.parent.mkdir(parents=True)

    def test_a_session_left_by_a_crash_is_removed(self):
        self.session.write_text(json.dumps({"pid": 4242, "key": "k"}), encoding="utf-8")
        with patch.object(day.psutil, "Process", side_effect=psutil.NoSuchProcess(4242)):
            day.clear_stale_session(PORT)
        self.assertFalse(self.session.exists())

    def test_a_pid_that_listens_elsewhere_is_stale(self):
        self.session.write_text(json.dumps({"pid": 4242, "key": "k"}), encoding="utf-8")
        other = types.SimpleNamespace(status=psutil.CONN_LISTEN, laddr=("127.0.0.1", PORT + 1))
        with patch.object(day.psutil, "Process") as process:
            process.return_value.net_connections.return_value = [other]
            day.clear_stale_session(PORT)
        self.assertFalse(self.session.exists())

    def test_an_unreadable_session_is_stale(self):
        self.session.write_text("{not json", encoding="utf-8")
        day.clear_stale_session(PORT)
        self.assertFalse(self.session.exists())

    def test_a_live_session_on_the_port_is_kept_and_reported(self):
        self.session.write_text(json.dumps({"pid": 4242, "key": "k"}), encoding="utf-8")
        with patch.object(day, "_listening", return_value=True):
            with self.assertRaisesRegex(RuntimeError, "taken by another day reranker session"):
                day.clear_stale_session(PORT)
        self.assertTrue(self.session.exists())

    def test_no_session_is_nothing_to_do(self):
        day.clear_stale_session(PORT)
        self.assertFalse(self.session.exists())

    def test_serve_starts_after_a_crash_left_its_session(self):
        model = self.tmp / "bge-reranker-v2-m3-q8_0.gguf"
        model.touch()
        cfg = {"indexing": {"night_window": False},
               "embedder": {"night_gpu": {"server": str(model)}}}
        self.session.write_text(json.dumps({"pid": 4242, "key": "old"}), encoding="utf-8")

        def listening(pid, port):
            return pid == 42  # only our new child listens

        with (patch.object(day.NightGpuEmbedder, "gpu_busy_reason", return_value=""),
              patch.object(day.subprocess, "Popen") as start,
              patch.object(day, "_listening", side_effect=listening),
              patch.object(day.socket, "socket"),
              patch.object(day, "_get_json", return_value={"status": "ok"})):
            child = start.return_value
            child.pid = 42
            child.poll.return_value = None
            with day.serve(cfg, model, PORT):
                data = json.loads(self.session.read_text(encoding="utf-8"))
                self.assertEqual(data["pid"], 42)
                self.assertNotEqual(data["key"], "old")
        self.assertFalse(self.session.exists())

    def test_serve_refuses_a_port_held_by_a_live_session(self):
        model = self.tmp / "bge-reranker-v2-m3-q8_0.gguf"
        model.touch()
        cfg = {"indexing": {"night_window": False},
               "embedder": {"night_gpu": {"server": str(model)}}}
        self.session.write_text(json.dumps({"pid": 4242, "key": "k"}), encoding="utf-8")
        with (patch.object(day.NightGpuEmbedder, "gpu_busy_reason", return_value=""),
              patch.object(day.subprocess, "Popen") as start,
              patch.object(day, "_listening", return_value=True)):
            with self.assertRaisesRegex(RuntimeError, "another day reranker session"):
                with day.serve(cfg, model, PORT):
                    self.fail("must not start")
            start.assert_not_called()
        self.assertTrue(self.session.exists())


if __name__ == "__main__":
    unittest.main()
