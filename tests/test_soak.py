"""scripts/soak.py against an MCP stub with planned delays and errors."""

import json
import os
import shlex
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import soak  # noqa: E402

STUB = ROOT / "tests" / "soak_stub_server.py"
QUERIES = [{"id": "a", "query": "первый вымышленный запрос"},
           {"id": "b", "query": "второй вымышленный запрос"},
           {"id": "c", "query": "третий вымышленный запрос"}]


def _command(*argv) -> str:
    if os.name == "nt":
        return subprocess.list2cmdline(argv)
    return shlex.join(argv)


def _sample(duration_s, error=None):
    return {"id": "q", "duration_ms": duration_s * 1000, "results": 5,
            "timings_ms": {}, "status": "ok", "error": error}


def _records(durations, errors=0, restarts=0):
    samples = [_sample(d) for d in durations] + [_sample(1.0, "boom")] * errors
    return [{"series": 1, "started_at": "2026-01-01T00:00:00+00:00", "samples": samples,
             "restart": restarts}]


class StatisticsTests(unittest.TestCase):
    def test_p95_is_the_value_at_ceil_of_095_n(self):
        self.assertEqual(soak.p95(list(range(1, 21))), 19)   # ceil(19.0) = 19
        self.assertEqual(soak.p95(list(range(1, 26))), 24)   # ceil(23.75) = 24
        self.assertEqual(soak.p95(list(range(1, 101))), 95)
        self.assertEqual(soak.p95([7]), 7)
        self.assertEqual(soak.p95([3, 1, 2]), 3)             # ceil(2.85) = 3
        self.assertIsNone(soak.p95([]))

    def test_median(self):
        self.assertEqual(soak.median([5, 1, 3]), 3)
        self.assertEqual(soak.median([4, 1, 3, 2]), 2.5)
        self.assertIsNone(soak.median([]))


class ThresholdTests(unittest.TestCase):
    params = {"profile": "idle", "series": 1}

    def _summary(self, profile, **kw):
        return soak.summarize(_records(**kw), {"profile": profile, "series": 1})

    def test_idle_limits(self):
        self.assertTrue(self._summary("idle", durations=[4.0] * 19 + [15.0])["ok"])
        s = self._summary("idle", durations=[5.5] * 20)
        self.assertFalse(s["ok"])
        self.assertTrue(any("median" in r for r in s["reasons"]))
        s = self._summary("idle", durations=[1.0] * 18 + [16.0] * 2)
        self.assertTrue(any("P95" in r for r in s["reasons"]))

    def test_shared_limits_are_wider(self):
        self.assertTrue(self._summary("shared", durations=[6.5] * 19 + [25.0])["ok"])
        self.assertFalse(self._summary("shared", durations=[7.5] * 20)["ok"])

    def test_maximum_errors_and_restarts_fail_both_profiles(self):
        for profile in ("idle", "shared"):
            with self.subTest(profile=profile):
                s = self._summary(profile, durations=[1.0] * 99 + [40.0])
                self.assertEqual(s["p95_s"], 1.0)
                self.assertTrue(any("maximum" in r for r in s["reasons"]))
                self.assertFalse(self._summary(profile, durations=[1.0], errors=1)["ok"])
                self.assertFalse(self._summary(profile, durations=[1.0], restarts=1)["ok"])

    def test_unfinished_run_does_not_pass(self):
        s = soak.summarize(_records(durations=[1.0]), {"profile": "idle", "series": 3})
        self.assertFalse(s["ok"])


class QueryFileTests(unittest.TestCase):
    def test_formats(self):
        with tempfile.TemporaryDirectory() as d:
            txt = Path(d, "q.txt")
            txt.write_text("# comment\nодин\n\nдва\n", encoding="utf-8")
            self.assertEqual([q["query"] for q in soak.load_queries(txt)], ["один", "два"])
            js = Path(d, "q.json")
            js.write_text(json.dumps(["x", {"id": "k", "query": "y"}]), encoding="utf-8")
            self.assertEqual(soak.load_queries(js), [{"id": "q01", "query": "x"},
                                                     {"id": "k", "query": "y"}])

    def test_example_file_loads(self):
        self.assertGreaterEqual(len(soak.load_queries(ROOT / "scripts" / "soak_queries.example.json")), 3)


class StdioRunTests(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        self.plan = self.dir / "plan.json"
        self.queries = self.dir / "queries.json"
        self.queries.write_text(json.dumps(QUERIES, ensure_ascii=False), encoding="utf-8")
        self.out = self.dir / "out"
        self.set_plan(delay_s=0.01)

    def set_plan(self, **plan):
        self.plan.write_text(json.dumps(plan, ensure_ascii=False), encoding="utf-8")

    def argv(self, series=2, *extra):
        return ["--stdio", _command(sys.executable, str(STUB), str(self.plan)),
                "--queries", str(self.queries), "--series", str(series), "--interval", "0",
                "--timeout", "30", "--out", str(self.out), *extra]

    def connections(self):
        path = Path(str(self.plan) + ".connections")
        return len(path.read_text().splitlines()) if path.exists() else 0

    def test_clean_run_passes_and_asks_as_the_method_says(self):
        self.assertEqual(soak.main(self.argv(2)), 0)
        self.assertEqual(self.connections(), 2)  # a new connection per series
        calls = [json.loads(x) for x in Path(str(self.plan) + ".calls").read_text(
            encoding="utf-8").splitlines()]
        self.assertEqual(len(calls), 6)
        for call in calls:
            self.assertEqual((call["top_k"], call["use_cache"], call["debug"]), (5, False, True))
        self.assertEqual([c["query"] for c in calls[:3]], [q["query"] for q in QUERIES])
        summary = json.loads((self.out / "summary.json").read_text(encoding="utf-8"))
        self.assertTrue(summary["ok"])
        self.assertEqual(summary["queries"], 6)
        self.assertEqual(set(summary["stages_ms"]), {"retrieve", "rerank", "total"})
        records = [json.loads(x) for x in (self.out / "samples.jsonl").read_text(
            encoding="utf-8").splitlines()]
        self.assertEqual([r["series"] for r in records], [1, 2])
        first = records[0]["samples"][0]
        self.assertEqual(first["results"], 3)
        self.assertEqual(first["timings_ms"]["total"], 50.0)
        self.assertIn("ram_free_mb", records[0]["machine"])
        md = (self.out / "SOAK.md").read_text(encoding="utf-8")
        self.assertIn("## Серии", md)
        self.assertIn("## Этапы debug.timings_ms", md)

    def test_errors_and_blocked_answers_fail_the_run(self):
        self.set_plan(delay_s=0.01, errors=[QUERIES[1]["query"]], blocked=[QUERIES[2]["query"]])
        self.assertEqual(soak.main(self.argv(1)), 1)
        summary = json.loads((self.out / "summary.json").read_text(encoding="utf-8"))
        self.assertEqual(summary["errors"], 2)
        self.assertIn("Ошибки", (self.out / "SOAK.md").read_text(encoding="utf-8"))

    def test_slow_query_fails_the_threshold(self):
        self.set_plan(delay_s=0.01, delays={QUERIES[0]["query"]: 0.4})
        with mock.patch.dict(soak.PROFILES, {"idle": {"median_s": 5.0, "p95_s": 0.2}}):
            self.assertEqual(soak.main(self.argv(1)), 1)
        summary = json.loads((self.out / "summary.json").read_text(encoding="utf-8"))
        self.assertTrue(any("P95" in r for r in summary["reasons"]))

    def test_resume_after_interruption(self):
        real = soak.run_series
        calls = {"n": 0}

        async def interrupted(*a, **kw):
            calls["n"] += 1
            if calls["n"] == 2:
                raise KeyboardInterrupt
            return await real(*a, **kw)

        with mock.patch.object(soak, "run_series", interrupted):
            self.assertEqual(soak.main(self.argv(3)), 2)
        samples = self.out / "samples.jsonl"
        self.assertEqual(len(samples.read_text(encoding="utf-8").splitlines()), 1)
        with samples.open("a", encoding="utf-8") as f:  # a line cut by a power loss
            f.write('{"series": 2, "started_at": "2026-')
        self.assertEqual(soak.main(self.argv(3)), 0)
        records = [json.loads(x) for x in samples.read_text(encoding="utf-8").splitlines()]
        self.assertEqual([r["series"] for r in records], [1, 2, 3])
        self.assertEqual(self.connections(), 3)

    def test_other_parameters_in_out_are_refused(self):
        self.assertEqual(soak.main(self.argv(1)), 0)
        self.assertEqual(soak.main(self.argv(1, "--profile", "shared")), 2)

    def test_check_failures_exit_2(self):
        self.assertEqual(soak.main(["--stdio", "x", "--queries", str(self.dir / "none.json"),
                                    "--out", str(self.out)]), 2)
        with mock.patch.dict(os.environ, {"SOAK_TEST_TOKEN": ""}):
            self.assertEqual(soak.main(["--url", "http://127.0.0.1:9/mcp", "--token-env",
                                        "SOAK_TEST_TOKEN", "--queries", str(self.queries),
                                        "--out", str(self.out)]), 2)
        self.assertEqual(soak.main(["--queries", str(self.queries)]), 2)

    def test_dead_server_is_an_error_not_a_crash(self):
        self.assertEqual(soak.main(["--stdio", _command(sys.executable, "-c", "pass"),
                                    "--queries", str(self.queries), "--series", "1",
                                    "--timeout", "10", "--out", str(self.out)]), 1)
        summary = json.loads((self.out / "summary.json").read_text(encoding="utf-8"))
        self.assertEqual(summary["errors"], 3)


def _free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class HttpRunTests(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        self.plan = self.dir / "plan.json"
        self.plan.write_text(json.dumps({"delay_s": 0.01, "pid": 4242}), encoding="utf-8")
        self.queries = self.dir / "queries.json"
        self.queries.write_text(json.dumps(QUERIES, ensure_ascii=False), encoding="utf-8")
        self.port = _free_port()
        env = {**os.environ, "STUB_TOKEN": "stub-token"}
        self.proc = subprocess.Popen([sys.executable, str(STUB), str(self.plan), "--http",
                                      str(self.port)], env=env,
                                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.addCleanup(self._stop)
        deadline = time.time() + 30
        while time.time() < deadline:
            try:
                socket.create_connection(("127.0.0.1", self.port), timeout=1).close()
                return
            except OSError:
                time.sleep(0.2)
        self.fail("stub HTTP server did not start")

    def _stop(self):
        self.proc.terminate()
        try:
            self.proc.wait(10)
        except subprocess.TimeoutExpired:
            self.proc.kill()

    def argv(self, series=2):
        return ["--url", f"http://127.0.0.1:{self.port}/mcp", "--token-env", "SOAK_TEST_TOKEN",
                "--queries", str(self.queries), "--series", str(series), "--interval", "0",
                "--timeout", "30", "--out", str(self.dir / "out")]

    def test_http_run_records_pid_and_listeners(self):
        with mock.patch.dict(os.environ, {"SOAK_TEST_TOKEN": "stub-token"}):
            self.assertEqual(soak.main(self.argv(2)), 0)
        records = [json.loads(x) for x in (self.dir / "out" / "samples.jsonl").read_text(
            encoding="utf-8").splitlines()]
        self.assertEqual([r["pid"] for r in records], [4242, 4242])
        if records[0]["listeners"] is not None:  # macOS hides sockets from non-root
            self.assertEqual(records[0]["listeners"], 1)

    def test_wrong_token_is_counted_as_errors(self):
        with mock.patch.dict(os.environ, {"SOAK_TEST_TOKEN": "wrong"}):
            self.assertEqual(soak.main(self.argv(1)), 1)

    def test_changed_pid_counts_as_a_restart(self):
        answers = iter([{"http_status": 200, "pid": 1, "listener_restarts": 0},
                        {"http_status": 200, "pid": 2, "listener_restarts": 0}])
        with mock.patch.dict(os.environ, {"SOAK_TEST_TOKEN": "stub-token"}), \
                mock.patch.object(soak, "health", lambda *a, **k: next(answers)):
            self.assertEqual(soak.main(self.argv(2)), 1)
        summary = json.loads((self.dir / "out" / "summary.json").read_text(encoding="utf-8"))
        self.assertEqual(summary["restarts"], 1)


if __name__ == "__main__":
    unittest.main()
