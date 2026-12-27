"""deploy/cutover_check.py against a persistent-service stub in a scratch git checkout."""

import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "deploy"))

import cutover_check  # noqa: E402

STUB = ROOT / "tests" / "cutover_stub_server.py"
QUERIES = [
    {"id": "q1", "query": "вымышленный запрос про павильон",
     "expected": ["pavilion.pdf", "garden.pdf"]},
    {"id": "q2", "query": "вымышленный запрос про оранжерею",
     "expected": ["b/greenhouse.pdf"]},
]
ORDERS = {
    QUERIES[0]["query"]: ["docs/a/pavilion.pdf", "docs/a/garden.pdf", "docs/c/other.pdf"],
    QUERIES[1]["query"]: ["docs/b/greenhouse.pdf"],
}
ENV = {"FLYING_RAG_MCP_TOKEN": "reader-stub", "FLYING_RAG_MCP_ADMIN_TOKEN": "admin-stub"}


def _free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _git(cwd, *args):
    subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid",
                    "-c", "commit.gpgsign=false", *args],
                   cwd=cwd, check=True, capture_output=True)


class MatchTests(unittest.TestCase):
    def test_document_order_and_matching(self):
        rows = [{"source_path": "x/a.pdf"}, {"source_path": "x/a.pdf"}, {"source_path": "y/b.pdf"}]
        self.assertEqual(cutover_check.document_order(rows), ["x/a.pdf", "y/b.pdf"])
        self.assertTrue(cutover_check.matches("a.pdf", "x/a.pdf"))
        self.assertTrue(cutover_check.matches("x/a.pdf", "root\\x\\a.pdf"))
        self.assertFalse(cutover_check.matches("z/a.pdf", "x/a.pdf"))
        self.assertFalse(cutover_check.matches("a.pdf", "x/aa.pdf"))


class CutoverStubTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.dir = Path(tempfile.mkdtemp())
        cls.code = cls.dir / "code"
        cls.code.mkdir()
        _git(cls.code, "init", "-q")
        (cls.code / "README").write_text("stub\n", encoding="utf-8")
        _git(cls.code, "add", "README")
        _git(cls.code, "commit", "-q", "-m", "stub")
        cls.head = subprocess.run(["git", "-C", str(cls.code), "rev-parse", "HEAD"],
                                  capture_output=True, text=True, check=True).stdout.strip()
        cls.plan = cls.dir / "plan.json"
        cls.set_plan()
        cls.queries = cls.dir / "queries.json"
        cls.queries.write_text(json.dumps(QUERIES, ensure_ascii=False), encoding="utf-8")
        cls.port = _free_port()
        env = {**os.environ, "STUB_READ_TOKEN": ENV["FLYING_RAG_MCP_TOKEN"],
               "STUB_ADMIN_TOKEN": ENV["FLYING_RAG_MCP_ADMIN_TOKEN"]}
        cls.proc = subprocess.Popen([sys.executable, str(STUB), str(cls.plan), str(cls.port)],
                                    cwd=cls.code, env=env,
                                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        deadline = time.time() + 30
        while time.time() < deadline:
            try:
                socket.create_connection(("127.0.0.1", cls.port), timeout=1).close()
                break
            except OSError:
                time.sleep(0.2)
        else:
            cls.tearDownClass()
            raise RuntimeError("stub did not start")
        import psutil
        cls.exe = psutil.Process(cls.proc.pid).exe()

    @classmethod
    def tearDownClass(cls):
        cls.proc.terminate()
        try:
            cls.proc.wait(10)
        except subprocess.TimeoutExpired:
            cls.proc.kill()
        shutil.rmtree(cls.dir, ignore_errors=True)

    @classmethod
    def set_plan(cls, **override):
        plan = {"reader_tools": 8, "admin_tools": 12, "orders": ORDERS, **override}
        cls.plan.write_text(json.dumps(plan, ensure_ascii=False), encoding="utf-8")

    def setUp(self):
        self.set_plan()
        if cutover_check.listener_pids(self.port) in (None, []):
            self.skipTest("this machine does not show listening sockets to this user")

    def argv(self, *extra, commit=None, python=None):
        return ["--port", str(self.port), "--code-dir", str(self.code),
                "--python", str(python or self.exe), "--commit", commit or self.head,
                "--queries", str(self.queries), *extra]

    def run_check(self, *extra, env=ENV, **kw):
        args = cutover_check.parse_args(self.argv(*extra, **kw))
        return cutover_check.check(args, env=env)

    def test_everything_in_place_is_ok(self):
        out = self.dir / "out"
        with mock.patch.dict(os.environ, ENV):
            code = cutover_check.main(self.argv("--out", str(out)))
        report = json.loads((out / "cutover.json").read_text(encoding="utf-8"))
        self.assertEqual(code, 0, report["reasons"])
        self.assertEqual(report["checks"]["tools"]["reader"]["count"], 8)
        self.assertEqual(report["checks"]["tools"]["admin"]["count"], 12)
        self.assertTrue(all(q["order_ok"] for q in report["checks"]["queries"]))
        self.assertIn("seconds", report["checks"]["queries"][0])
        self.assertTrue(report["checks"]["listener"]["cwd_ok"])

    def test_verdict_line(self):
        with mock.patch.dict(os.environ, ENV), mock.patch("builtins.print") as printed:
            cutover_check.main(self.argv(commit="0" * 40))
        last = printed.call_args_list[-1].args[0]
        self.assertTrue(last.startswith("CUTOVER_FAIL: commit:"), last)

    def test_admin_token_is_optional(self):
        report = self.run_check(env={"FLYING_RAG_MCP_TOKEN": ENV["FLYING_RAG_MCP_TOKEN"]})
        self.assertTrue(report["ok"], report["reasons"])
        self.assertEqual(report["checks"]["tools"]["admin"], {"skipped": "no token"})

    def test_extra_listener_fails(self):
        with mock.patch.object(cutover_check, "listener_pids",
                               lambda port: [self.proc.pid, self.proc.pid + 1]):
            report = self.run_check()
        self.assertFalse(report["ok"])
        self.assertTrue(any("2 processes listen" in r for r in report["reasons"]))

    def test_foreign_interpreter_fails(self):
        other = self.dir / "other" / "python.exe"
        report = self.run_check(python=other)
        self.assertFalse(report["ok"])
        self.assertTrue(any(r.startswith("listener: interpreter") for r in report["reasons"]))

    def test_other_code_dir_fails(self):
        args = cutover_check.parse_args(self.argv())
        args.code_dir = self.dir
        report = cutover_check.check(args, env=ENV)
        self.assertTrue(any(r.startswith("listener: runs in") for r in report["reasons"]))

    def test_other_commit_fails(self):
        report = self.run_check(commit="1234567")
        self.assertEqual([r for r in report["reasons"] if r.startswith("commit")],
                         [f"commit: HEAD {self.head}, expected 1234567"])

    def test_other_order_fails(self):
        swapped = dict(ORDERS)
        swapped[QUERIES[0]["query"]] = ["docs/a/garden.pdf", "docs/a/pavilion.pdf"]
        self.set_plan(orders=swapped)
        report = self.run_check()
        self.assertEqual(report["reasons"], ["queries: order differs for q1"])
        q1 = report["checks"]["queries"][0]
        self.assertEqual(q1["got"], ["docs/a/garden.pdf", "docs/a/pavilion.pdf"])

    def test_missing_tools_fail(self):
        self.set_plan(reader_tools=7, admin_tools=11)
        report = self.run_check()
        self.assertIn("tools: reader sees 7, expected 8", report["reasons"])
        self.assertIn("tools: admin sees 11, expected 12", report["reasons"])

    def test_wrong_token_fails_health(self):
        report = self.run_check(env={"FLYING_RAG_MCP_TOKEN": "wrong"})
        self.assertFalse(report["ok"])
        self.assertTrue(report["reasons"][0].startswith("health: HTTP 401"))

    def test_snapshot_compare_is_included(self):
        fake = subprocess.CompletedProcess([], 1, stdout=json.dumps(
            {"matches_snapshot": False, "differs_from_snapshot": ["x"]}), stderr="")
        with mock.patch.object(cutover_check.subprocess, "run", side_effect=[
                subprocess.CompletedProcess([], 0, stdout=self.head + "\n", stderr=""), fake]) as run:
            report = self.run_check("--snapshot", "s.json", "--metadata", "m.db",
                                    "--lancedb", "l")
        cmd = run.call_args_list[-1].args[0]
        self.assertEqual(cmd[3:5], ["compare", "--metadata"])
        self.assertIn("--against", cmd)
        self.assertEqual(report["checks"]["snapshot"]["exit_code"], 1)
        self.assertIn("snapshot: compare --against does not match", report["reasons"])

    def test_nothing_is_written_without_out(self):
        before = sorted(p.name for p in self.code.iterdir())
        self.run_check()
        self.assertEqual(sorted(p.name for p in self.code.iterdir()), before)


class SnapshotRealRunTests(unittest.TestCase):
    """compare --against through the cutover check on a tiny real store."""

    def test_copy_matches_its_snapshot_until_it_changes(self):
        try:
            import lancedb
        except ImportError:
            self.skipTest("lancedb is not installed")
        import hashlib
        import io
        import sqlite3
        from contextlib import redirect_stdout

        sys.path.insert(0, str(ROOT))
        sys.path.insert(0, str(ROOT / "scripts"))
        import acer_snapshot
        from storage.metadata_db import init_db

        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, tmp, True)
        meta, lance = tmp / "src" / "metadata.db", tmp / "src" / "lancedb"
        meta.parent.mkdir()
        init_db(meta)
        con = sqlite3.connect(meta)
        rows = []
        for name, chunks in (("a.txt", 2), ("b.txt", 1)):
            path = tmp / name
            path.write_text(name, encoding="utf-8")
            sha = hashlib.sha256(path.read_bytes()).hexdigest()[:16]
            con.execute("insert into files (source_path, file_name, format, sha256, created_at,"
                        " modified_at, chunk_count, indexed_at) values (?, ?, 'txt', ?, 'x', 'x', ?, 'x')",
                        (str(path), name, sha, chunks))
            rows += [{"chunk_id": f"{name}-{i}", "source_path": str(path), "vector": [0.1, 0.2]}
                     for i in range(chunks)]
        con.commit()
        con.close()
        lancedb.connect(str(lance)).create_table("documents_2", data=rows)
        snap = tmp / "snap"
        with redirect_stdout(io.StringIO()):
            self.assertEqual(acer_snapshot.main(["snapshot", "--metadata", str(meta),
                                                 "--lancedb", str(lance), "--out", str(snap)]), 0)

        def compare():
            args = cutover_check.parse_args([
                "--code-dir", ".", "--python", sys.executable, "--commit", "0" * 7,
                "--snapshot", str(snap / "snapshot.json"),
                "--metadata", str(snap / "metadata.db"), "--lancedb", str(snap / "lancedb")])
            return cutover_check.compare_snapshot(args)

        first = compare()
        self.assertTrue(first["matches_snapshot"], first)
        self.assertEqual(first["exit_code"], 0)
        lancedb.connect(str(snap / "lancedb")).open_table("documents_2").delete("chunk_id = 'a.txt-1'")
        second = compare()
        self.assertFalse(second["matches_snapshot"])
        self.assertEqual(second["exit_code"], 1)


if __name__ == "__main__":
    unittest.main()
