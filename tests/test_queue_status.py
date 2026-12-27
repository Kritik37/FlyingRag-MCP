"""deploy/queue_status.py на временной базе: очередь по правилам сверки, ошибки, блокировки."""
from __future__ import annotations

import io
import json
import os
import shutil
import sqlite3
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "deploy"))
sys.path.insert(0, str(ROOT))

import queue_status  # noqa: E402
from storage.metadata_db import init_db  # noqa: E402
from storage.write_lock import lock_path_for, try_hold, writer_lock  # noqa: E402


def _iso(ts: float) -> str:
    return datetime.fromtimestamp(ts, tz=timezone.utc).isoformat()


class QueueStatusTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.root = self.tmp / "папка проекта"
        self.root.mkdir()
        self.meta = self.tmp / "data" / "metadata.db"
        self.lance = self.tmp / "data" / "lancedb"
        self.lance.mkdir(parents=True)
        init_db(self.meta)

        records = []

        def on_disk(name: str, status: str, indexed_at: str, size: int = 10) -> Path:
            path = self.root / name
            path.write_bytes(b"x" * size)
            records.append((str(path), name, status, _iso(path.stat().st_mtime), indexed_at))
            return path

        on_disk("готово.txt", "indexed", "2026-12-15T10:00:00+00:00")
        on_disk("сбой.txt", "failed", "2026-12-15T11:00:00+00:00")
        on_disk("скан.pdf", "indexed_ocr_failed", "2026-12-15T12:00:00+00:00")
        on_disk("частично.pdf", "indexed_partial_ocr", "2026-12-16T09:30:00+00:00")
        on_disk("ещё.txt", "indexed", "2026-12-14T08:00:00+00:00")
        # Пропал с диска: сверка удалит его запись.
        gone = self.root / "удалён.txt"
        records.append((str(gone), gone.name, "indexed", "2026-12-01T00:00:00+00:00",
                        "2026-12-01T00:00:00+00:00"))
        # Новые файлы без записи: мелкий текст — днём, pdf — ночью.
        (self.root / "новый.txt").write_text("новый", encoding="utf-8")
        (self.root / "новый.pdf").write_bytes(b"%PDF-1.4")

        con = sqlite3.connect(self.meta)
        con.executemany(
            "INSERT INTO files (source_path, file_name, format, sha256, created_at, modified_at,"
            " chunk_count, status, indexed_at) VALUES (?, ?, 'txt', 'x', 'x', ?, 1, ?, ?)",
            [(p, n, m, s, i) for p, n, s, m, i in records])
        con.execute("INSERT INTO indexing_progress VALUES (?, 5, 2, 'indexing', 'сбой.txt', ?)",
                    (str(self.root), "2026-12-16T09:31:00+00:00"))
        con.execute("INSERT INTO reindex_jobs (job_id, path, status, started_at, updated_at, error)"
                    " VALUES ('watcher-0001', ?, 'failed', ?, ?, 'IndexerTimedOut: тест')",
                    (str(self.root / "сбой.txt"), "2026-12-15T11:00:00+00:00", "2026-12-15T11:05:00+00:00"))
        con.execute("INSERT INTO reindex_jobs (job_id, path, status, started_at, updated_at)"
                    " VALUES ('job-ok', ?, 'completed', ?, ?)",
                    (str(self.root), "2026-12-15T10:00:00+00:00", "2026-12-15T10:05:00+00:00"))
        con.commit()
        con.close()

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _status(self) -> dict:
        return queue_status.status([str(self.root)], self.meta, self.lance,
                                   now=datetime(2026, 12, 16, 10, 0, tzinfo=timezone.utc))

    def test_waiting_follows_the_reconcile_rules(self):
        waiting = self._status()["waiting"]
        # новый.txt, новый.pdf и сбой.txt (failed — незавершённая запись).
        self.assertEqual(waiting["total"], 3)
        self.assertEqual(waiting["night"], 1)
        self.assertEqual(waiting["now"], 2)
        self.assertEqual(waiting["delete"], 1)

    def test_errors_and_last_indexed(self):
        report = self._status()
        self.assertEqual(report["errors"]["total"], 2)
        self.assertEqual(report["errors"]["by_status"], {"failed": 1, "indexed_ocr_failed": 1})
        self.assertEqual(report["partial_ocr"], 1)
        self.assertEqual(report["last_indexed"]["at"], "2026-12-16T09:30:00+00:00")
        self.assertEqual(Path(report["last_indexed"]["path"]).name, "частично.pdf")
        self.assertEqual(report["last_indexed"]["ago_seconds"], 1800)
        self.assertEqual(report["progress"]["status"], "indexing")
        self.assertEqual(report["failed_jobs"]["count"], 1)
        self.assertEqual(report["failed_jobs"]["last"]["job_id"], "watcher-0001")

    def test_free_locks_and_nothing_written(self):
        before = self.meta.stat().st_mtime_ns, self.meta.stat().st_size
        report = self._status()
        self.assertFalse(report["writer_lock"]["busy"])
        self.assertFalse(report["watcher_lock"]["busy"])
        self.assertFalse(report["indexer_writing"])
        self.assertFalse(lock_path_for(self.lance).exists(), "файл блокировки не создаётся")
        self.assertEqual((self.meta.stat().st_mtime_ns, self.meta.stat().st_size), before)

    def test_a_held_writer_lock_is_reported_busy_with_its_holder(self):
        with writer_lock(self.lance, owner="индексатор в тесте", wait=0):
            report = self._status()
        self.assertTrue(report["writer_lock"]["busy"])
        self.assertTrue(report["indexer_writing"])
        self.assertEqual(report["writer_lock"]["holder"]["owner"], "индексатор в тесте")
        # После проверки блокировка свободна: она бралась только на мгновение.
        with writer_lock(self.lance, owner="следующий писатель", wait=0):
            pass

    def test_a_running_watcher_is_reported(self):
        held = try_hold(self.lance, owner="наблюдатель в тесте")
        self.assertIsNotNone(held)
        try:
            report = self._status()
        finally:
            held.release()
        self.assertTrue(report["watcher_lock"]["busy"])

    def test_command_line_prints_json_and_one_line(self):
        out = self.tmp / "очередь.json"
        buf = io.StringIO()
        with redirect_stdout(buf):
            code = queue_status.main(["--meta", str(self.meta), "--lancedb", str(self.lance),
                                      "--root", str(self.root), "--out", str(out)])
        self.assertEqual(code, 0)
        lines = buf.getvalue().rstrip("\n").splitlines()
        self.assertTrue(lines[-1].startswith("QUEUE waiting=3 now=2 night=1 delete=1 errors=2 "),
                        lines[-1])
        self.assertIn("writer=free", lines[-1])
        self.assertEqual(json.loads("\n".join(lines[:-1]))["waiting"]["total"], 3)
        self.assertEqual(json.loads(out.read_text(encoding="utf-8"))["errors"]["total"], 2)

    def test_missing_metadata_is_an_error(self):
        buf = io.StringIO()
        with redirect_stdout(buf):
            code = queue_status.main(["--meta", str(self.tmp / "нет.db"), "--lancedb", str(self.lance),
                                      "--root", str(self.root)])
        self.assertEqual(code, 2)
        self.assertTrue(buf.getvalue().startswith("QUEUE_ERROR"))


if __name__ == "__main__":
    unittest.main()
