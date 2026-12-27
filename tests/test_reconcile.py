"""The reconcile scan finds what the watcher could not see.

On 2026-12-07, 2 101 documents in the watched folders were missing from the
index: files changed while the server was down, and a deferred queue lost at
every stop. The scan compares the folders with `files` at start and nightly.
"""
from __future__ import annotations

import json
import os
import sqlite3
import sys
import tempfile
import time
import unittest
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from watcher import reconcile  # noqa: E402


def _iso(ts: float) -> str:
    return datetime.fromtimestamp(ts, tz=timezone.utc).isoformat()


class ReconcileTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.base = Path(self._tmp.name)
        self.root = self.base / "docs"
        self.root.mkdir()
        self.meta = self.base / "metadata.db"
        with closing(sqlite3.connect(self.meta)) as con:
            con.execute("CREATE TABLE files (source_path TEXT PRIMARY KEY, modified_at TEXT, status TEXT)")
            con.commit()

    def tearDown(self):
        self._tmp.cleanup()

    def _file(self, name: str, text: str = "x") -> Path:
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        return path

    def _record(self, path: Path, modified: float | None = None, status: str = "indexed"):
        if modified is None:
            modified = path.stat().st_mtime if path.exists() else 0.0
        with closing(sqlite3.connect(self.meta)) as con:
            con.execute("INSERT OR REPLACE INTO files VALUES (?, ?, ?)",
                        (str(path), _iso(modified), status))
            con.commit()

    def _plan(self, **kw):
        return reconcile.plan([self.root], self.meta, data_dir=self.base, **kw)

    def test_missing_changed_and_unfinished_documents_are_queued(self):
        missing = self._file("new.pdf")
        current = self._file("same.docx")
        self._record(current)
        changed = self._file("changed.xlsx")
        self._record(changed, modified=changed.stat().st_mtime - 3600)
        unfinished = self._file("half.pdf")
        self._record(unfinished, status="reindexing")
        self._file("~$open.docx")      # Office lock file
        self._file("drawing.dwg")      # not a document the corpus keeps

        plan = self._plan()

        self.assertEqual(sorted(p.name for p in plan.to_index),
                         ["changed.xlsx", "half.pdf", "new.pdf"])
        self.assertEqual(plan.to_delete, [])

    def test_an_interrupted_commit_of_any_format_is_redone(self):
        # Power loss on 2026-12-07 left a .dwg marked `reindexing`; .dwg is
        # not in the scan's document list, so it was never picked up again.
        drawing = self._file("plan.dwg")
        self._record(drawing, status="reindexing")
        done = self._file("other.dwg")
        self._record(done)

        plan = self._plan()

        self.assertEqual([p.name for p in plan.to_index], ["plan.dwg"])

    def test_pdf_twins_and_dedup_drops_are_not_requeued(self):
        self._file("СП 60.docx")
        self._record(self.root / "СП 60.docx")
        self._file("СП 60.pdf")                       # twin of a docx
        dropped = self._file("old/ГОСТ 1.pdf")         # removed by dedup
        (self.base / "dedup_plan_2026-09-01.json").write_text(json.dumps(
            {"plan": [{"document": "ГОСТ 1", "keep": {"source_path": "elsewhere.docx"},
                       "drop": [{"source_path": str(dropped)}]}]}), encoding="utf-8")

        plan = self._plan()

        self.assertEqual(plan.to_index, [])
        self.assertEqual(plan.excluded, 2)

    def test_a_deleted_document_is_queued_for_removal(self):
        for i in range(10):
            self._record(self._file(f"d{i}.pdf"))
        gone = self.root / "d0.pdf"
        gone.unlink()

        plan = self._plan()

        self.assertEqual(plan.to_delete, [gone])

    def test_a_root_that_lost_most_files_holds_its_deletions(self):
        # An unmounted drive or a sync in progress must not wipe the corpus.
        paths = [self._file(f"d{i}.pdf") for i in range(10)]
        for p in paths:
            self._record(p)
        for p in paths[:6]:
            p.unlink()

        plan = self._plan()

        self.assertEqual(plan.to_delete, [])
        self.assertEqual(plan.held_deletes, {str(self.root): 6})

    def test_an_unavailable_root_is_reported_not_emptied(self):
        self._record(self.root / "a.pdf")
        plan = reconcile.plan([self.base / "missing-drive"], self.meta, data_dir=self.base)
        self.assertEqual(plan.skipped_roots, [str(self.base / "missing-drive")])
        self.assertEqual(plan.to_delete, [])

    def test_copies_in_service_folders_of_filed_documents_are_skipped(self):
        # ПД_PDF/_originals keeps the sources of documents filed in РАЗДЕЛ N;
        # indexing both made one document count as two.
        self._file("РАЗДЕЛ 12/99-2030-001-ГТР.pdf")
        self._file("_originals/99-2030-001-ГТР.pdf")
        self._file("_originals/unique-source.pdf")
        plan = self._plan()
        self.assertEqual(sorted(str(p.relative_to(self.root)) for p in plan.to_index),
                         sorted([str(Path("РАЗДЕЛ 12/99-2030-001-ГТР.pdf")),
                                 str(Path("_originals/unique-source.pdf"))]))

    def test_priority_roots_first_then_smaller_files(self):
        self._file("НТД/big.pdf", "x" * 5000)
        self._file("НТД/small.pdf", "x")
        self._file("ПД/doc.pdf", "x" * 3000)
        plan = self._plan(priority=["ПД"])
        self.assertEqual([p.name for p in plan.to_index], ["doc.pdf", "small.pdf", "big.pdf"])

    def test_enqueue_uses_watcher_priorities(self):
        import main
        from watcher.queue import Priority
        small = self._file("note.txt")
        big = self._file("plan.pdf")
        gone = self.root / "old.pdf"
        plan = reconcile.ReconcilePlan(to_index=[small, big], to_delete=[gone])
        q = main.CoalescingIndexQueue()
        reconcile.enqueue(plan, q)
        tasks = {t.path.name: t for t in list(q._tasks)}
        self.assertEqual(tasks["old.pdf"].action, "delete")
        self.assertEqual(tasks["old.pdf"].priority, Priority.IMMEDIATE)
        self.assertEqual(tasks["note.txt"].priority, Priority.IMMEDIATE)
        self.assertEqual(tasks["plan.pdf"].priority, Priority.DEFERRED)


class MovesAndReportOnlyTests(unittest.TestCase):
    """A corpus moved to new folders and a scan that must only report.

    Acer, 2026-12-12: 1 048 of 1 093 indexed originals were found at new paths
    (same name and SHA). Deleting the old records first, as the scan did,
    threw away vectors the indexer could have reused for the new paths.
    """

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.base = Path(self._tmp.name)
        self.root = self.base / "docs"
        self.root.mkdir()
        self.meta = self.base / "metadata.db"
        with closing(sqlite3.connect(self.meta)) as con:
            con.execute("CREATE TABLE files (source_path TEXT PRIMARY KEY, modified_at TEXT,"
                        " status TEXT, sha256 TEXT, chunk_count INTEGER DEFAULT 3,"
                        " dataset TEXT DEFAULT 'normative')")
            con.commit()

    def tearDown(self):
        self._tmp.cleanup()

    def _file(self, rel: str, text: str) -> Path:
        path = self.root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        return path

    def _record(self, path: Path, text: str, status: str = "indexed",
                dataset: str = "normative"):
        modified = path.stat().st_mtime if path.exists() else 0.0
        sha = reconcile.hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]
        with closing(sqlite3.connect(self.meta)) as con:
            con.execute("INSERT OR REPLACE INTO files (source_path, modified_at, status, sha256,"
                        " dataset) VALUES (?, ?, ?, ?, ?)",
                        (str(path), _iso(modified), status, sha, dataset))
            con.commit()

    def _corpus(self, n: int = 10) -> list[Path]:
        paths = []
        for i in range(n):
            path = self._file(f"old/d{i}.pdf", f"text {i}")
            self._record(path, f"text {i}")
            paths.append(path)
        return paths

    def test_a_moved_file_keeps_its_old_record_until_the_new_path_is_indexed(self):
        paths = self._corpus()
        moved = self._file("new/d0.pdf", "text 0")
        paths[0].unlink()

        plan = reconcile.plan([self.root], self.meta)

        self.assertEqual(plan.to_index, [moved])
        self.assertEqual(plan.to_delete, [])
        self.assertEqual(plan.moves_pending, [(paths[0], moved)])
        self.assertIn("moved 1 (waiting for index 1)", plan.summary())

        # The night indexes the new path; the next scan removes the old record.
        self._record(moved, "text 0")
        plan = reconcile.plan([self.root], self.meta)
        self.assertEqual(plan.to_index, [])
        self.assertEqual(plan.to_delete, [paths[0]])
        self.assertEqual(plan.moves_done, [(paths[0], moved)])

    def test_moves_do_not_count_toward_the_share_that_holds_deletions(self):
        # Six of ten files moved to another folder: content, not loss.
        paths = self._corpus()
        for i in range(6):
            self._file(f"new/d{i}.pdf", f"text {i}")
            paths[i].unlink()

        plan = reconcile.plan([self.root], self.meta)

        self.assertEqual(plan.held_deletes, {})
        self.assertEqual(len(plan.moves_pending), 6)
        self.assertEqual(plan.to_delete, [])

    def test_a_move_to_another_watched_root_is_found(self):
        paths = self._corpus()
        other = self.base / "archive"
        (other / "x").mkdir(parents=True)
        moved = other / "x" / "d3.pdf"
        moved.write_text("text 3", encoding="utf-8")
        paths[3].unlink()

        plan = reconcile.plan([self.root, other], self.meta)

        self.assertEqual(plan.moves_pending, [(paths[3], moved)])
        self.assertEqual(plan.to_delete, [])

    def test_same_name_with_other_bytes_is_not_a_move(self):
        paths = self._corpus()
        self._file("new/d0.pdf", "a new revision")
        paths[0].unlink()

        plan = reconcile.plan([self.root], self.meta)

        self.assertEqual(plan.moves_pending, [])
        self.assertEqual(plan.to_delete, [paths[0]])

    def test_report_only_deletes_nothing_and_says_what_it_would_delete(self):
        paths = self._corpus()
        paths[0].unlink()
        moved = self._file("new/d1.pdf", "text 1")
        self._record(moved, "text 1")
        paths[1].unlink()

        plan = reconcile.plan([self.root], self.meta, delete=False)

        self.assertEqual(plan.to_delete, [])
        self.assertEqual(sorted(plan.deletes_off), sorted([paths[0], paths[1]]))
        self.assertIn("deletes off, would delete 2", plan.summary())

    def test_settings_come_from_indexing_and_are_checked(self):
        self.assertEqual(reconcile.reconcile_settings({}),
                         {"delete": True, "max_delete_share": 0.2, "priority": []})
        cfg = {"indexing": {"reconcile_deletes": False, "reconcile_max_delete_share": 0.05,
                            "reconcile_priority": ["ПД"]}}
        self.assertEqual(reconcile.reconcile_settings(cfg),
                         {"delete": False, "max_delete_share": 0.05, "priority": ["ПД"]})
        for bad in ({"reconcile_deletes": "no"}, {"reconcile_max_delete_share": 2},
                    {"reconcile_max_delete_share": "x"}):
            with self.assertRaises(ValueError):
                reconcile.reconcile_settings({"indexing": bad})

    def test_main_passes_the_settings_to_the_scan(self):
        import main
        paths = self._corpus()
        paths[0].unlink()
        cfg = {"watched_folders": [str(self.root)],
               "storage": {"metadata_db": str(self.meta)},
               "indexing": {"reconcile_deletes": False}}
        q = main.CoalescingIndexQueue()
        main._reconcile_once(cfg, q)
        self.assertEqual([t for t in list(q._tasks) if t.action == "delete"], [])

    def test_dry_run_reports_records_outside_the_watched_folders(self):
        # The old Acer paths sit under no watched folder: the scan never
        # touches them, the dry run counts those already searchable elsewhere.
        paths = self._corpus(3)
        stale = self.base / "gone-drive" / "d0.pdf"
        self._record(stale, "text 0")
        lost = self.base / "gone-drive" / "only-here.pdf"
        self._record(lost, "only here")
        out = self.base / "plan.json"

        code = reconcile.main(["--meta", str(self.meta), "--root", str(self.root),
                               "--json", str(out), "--outside"])

        self.assertEqual(code, 0)
        report = json.loads(out.read_text(encoding="utf-8"))
        self.assertEqual(report["to_index"], 0)
        self.assertTrue(report["deletes_enabled"])
        outside = report["outside_roots"]
        self.assertEqual(outside["records"], 2)
        self.assertEqual(outside["missing_on_disk"], 2)
        self.assertEqual(outside["covered"], [{"old": str(stale), "new": str(paths[0])}])

    def test_a_partly_read_copy_does_not_cover_the_old_record(self):
        # Acer, 2026-12-13: 15 of 50 moved PDFs came back with OCR failed or
        # partial while their old records held the whole text.
        self._corpus(3)
        stale = self.base / "gone-drive" / "d0.pdf"
        self._record(stale, "text 0")
        moved = self._file("new/d0.pdf", "text 0")
        self._record(moved, "text 0", status="indexed_ocr_failed")
        # A moved file inside the roots behaves the same way.
        paths = sorted((self.root / "old").glob("d*.pdf"))
        paths[1].unlink()
        partial = self._file("new/d1.pdf", "text 1")
        self._record(partial, "text 1", status="indexed_partial_ocr")

        outside = reconcile.outside_roots([self.root], self.meta)
        plan = reconcile.plan([self.root], self.meta)

        # d0.pdf under old/ is still indexed in full, so the stale record is covered by it.
        self.assertEqual([c["new"] for c in outside["covered"]], [str(paths[0])])
        self.assertEqual(plan.to_delete, [])
        self.assertEqual(plan.moves_done, [])
        self.assertEqual(plan.moves_kept, [(paths[1], partial)])
        self.assertIn("old kept, copy in part or other dataset 1", plan.summary())

    def test_remove_covered_deletes_only_records_still_covered(self):
        from contextlib import contextmanager
        from unittest import mock

        paths = self._corpus(6)
        gone = [self.base / "gone-drive" / path.name for path in paths]
        for i, path in enumerate(gone):
            self._record(path, f"text {i}")
        with closing(sqlite3.connect(self.meta)) as con:
            con.execute("UPDATE files SET chunk_count=NULL WHERE source_path=?", (str(paths[4]),))
            con.execute("UPDATE files SET chunk_count=0 WHERE source_path=?", (str(paths[5]),))
            con.commit()
        covered = reconcile.outside_roots([self.root], self.meta)["covered"]
        self.assertEqual({item["old"] for item in covered}, {str(path) for path in gone[:4]})
        paths[1].unlink()
        paths[2].write_text("changed since the scan", encoding="utf-8")

        @contextmanager
        def lock(_db, *, owner):
            if owner.endswith(paths[3].name):
                self._record(paths[3], "text 3", status="reindexing")
            yield

        deleted = []
        lance = self.base / "lancedb"
        with mock.patch("storage.write_lock.writer_lock", lock), \
                mock.patch("storage.vector_store.delete_source",
                           lambda db, src: deleted.append(("lance", src))), \
                mock.patch("storage.metadata_db.delete_file",
                           lambda db, src: deleted.append(("meta", src))):
            removed = reconcile.remove_covered(covered, self.meta, lance)

        self.assertEqual(removed, [{"old": str(gone[0]), "new": str(paths[0])}])
        self.assertEqual(deleted, [("lance", str(gone[0])), ("meta", str(gone[0]))])

    def test_remove_covered_needs_a_config(self):
        with self.assertRaises(SystemExit):
            reconcile.main(["--meta", str(self.meta), "--root", str(self.root),
                            "--remove-covered"])

    def test_a_copy_in_another_dataset_does_not_cover_the_old_record(self):
        # Acer, 2026-12-13: after removal general search found the new path
        # in 2 of 5 queries. A query routed to `project` never reaches a copy
        # that the new folder put into `normative`.
        self._corpus(2)
        stale = self.base / "gone-drive" / "ПД_PDF" / "plan.pdf"
        self._record(stale, "plan", dataset="project")
        moved = self._file("new/plan.pdf", "plan")
        self._record(moved, "plan", dataset="normative")

        outside = reconcile.outside_roots([self.root], self.meta)

        self.assertEqual(outside["covered"], [])
        self.assertEqual(outside["other_dataset"], [{
            "old": str(stale), "new": str(moved),
            "old_dataset": "project", "new_dataset": "normative"}])
        removed = reconcile.remove_covered(
            [{"old": str(stale), "new": str(moved)}], self.meta, self.base / "lancedb")
        self.assertEqual(removed, [])

    def test_a_move_into_another_dataset_keeps_the_old_record(self):
        paths = self._corpus()
        moved = self._file("new/d0.pdf", "text 0")
        self._record(moved, "text 0", dataset="project")
        paths[0].unlink()

        plan = reconcile.plan([self.root], self.meta)

        self.assertEqual(plan.to_delete, [])
        self.assertEqual(plan.moves_kept, [(paths[0], moved)])


if __name__ == "__main__":
    unittest.main()
