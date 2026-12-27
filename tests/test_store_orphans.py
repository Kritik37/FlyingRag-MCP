"""scripts/store_orphans.py на временном хранилище: сироты, дубли, отказы."""
from __future__ import annotations

import hashlib
import io
import json
import shutil
import sqlite3
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))
sys.path.insert(0, str(ROOT))

try:
    import lancedb  # noqa: F401
except ImportError:  # pragma: no cover
    lancedb = None

if lancedb is not None:
    import acer_snapshot  # noqa: E402
    import store_orphans  # noqa: E402
    from storage.fts_index import maintain_fts_index, require_fts_index  # noqa: E402
    from storage.metadata_db import get_corpus_generation, init_db  # noqa: E402
    from storage.vector_store import _get_table, close_handles  # noqa: E402
    from storage.write_lock import writer_lock  # noqa: E402

DIM = 2
TABLE = f"documents_{DIM}"


def _doc_id(path: str) -> str:
    return hashlib.sha256(path.encode()).hexdigest()[:8]


def _row(path: str, chunk_id: str, text: str, doc_id: str | None = None) -> dict:
    return {"chunk_id": chunk_id, "doc_id": doc_id or _doc_id(path), "text": text,
            "vector": [0.1, 0.2], "source_path": path, "file_name": Path(path).name,
            "format": "pdf", "created_at": "", "modified_at": "", "section": "",
            "namespace": "", "parent_id": chunk_id}


@unittest.skipIf(lancedb is None, "lancedb is not installed")
class StoreOrphansTests(unittest.TestCase):
    def setUp(self):
        close_handles()
        self.tmp = Path(tempfile.mkdtemp())
        self.meta = self.tmp / "data" / "metadata.db"
        self.lance = self.tmp / "data" / "lancedb"
        init_db(self.meta)
        docs = self.tmp / "docs"
        self.kept = str(docs / "норма.pdf")
        self.orphan = str(docs / "сирота.pdf")
        self.triple = str(docs / "тройной.pdf")
        self.old_a = str(docs / "старый_а.pdf")
        self.old_b = str(docs / "старый_б.pdf")

        rows = [_row(self.kept, f"{_doc_id(self.kept)}_c_{i}", f"вентиляция норма {i}") for i in range(2)]
        rows += [_row(self.orphan, f"{_doc_id(self.orphan)}_c_{i}", f"вентиляция сирота {i}") for i in range(4)]
        triple = [_row(self.triple, f"{_doc_id(self.triple)}_c_{i}", f"дымоудаление тройной {i}")
                  for i in range(3)]
        rows += triple * 3
        # Старый идентификатор с одинаковым текстом у двух путей: не трогать.
        rows += [_row(self.old_a, "old_c_0001", "общий текст", doc_id="old"),
                 _row(self.old_b, "old_c_0001", "общий текст", doc_id="old")]
        _, table = _get_table(self.lance, DIM)
        table.add(rows)
        maintain_fts_index(self.lance, DIM)
        close_handles()

        con = sqlite3.connect(self.meta)
        for path, n in ((self.kept, 2), (self.triple, 3), (self.old_a, 1), (self.old_b, 1)):
            con.execute("INSERT INTO files (source_path, file_name, format, sha256, created_at,"
                        " modified_at, chunk_count, indexed_at) VALUES (?, ?, 'pdf', 'x', 'x', 'x', ?, 'x')",
                        (path, Path(path).name, n))
        parents = [(f"{_doc_id(self.orphan)}_p_{i}", self.orphan) for i in range(3)]
        parents += [(f"{_doc_id(self.kept)}_p_0", self.kept)]
        con.executemany("INSERT INTO parent_chunks (parent_id, source_path, parent_text, created_at)"
                        " VALUES (?, ?, 'текст', 'x')", parents)
        con.commit()
        con.close()
        self.plan_path = self.tmp / "plan.json"

    def tearDown(self):
        close_handles()
        shutil.rmtree(self.tmp, ignore_errors=True)

    # ── помощники ────────────────────────────────────────────────────────────

    def _run(self, *argv) -> tuple[int, dict]:
        buf = io.StringIO()
        with redirect_stdout(buf):
            code = store_orphans.main(list(argv))
        return code, json.loads(buf.getvalue())

    def _plan(self) -> dict:
        code, out = self._run("plan", "--metadata", str(self.meta), "--lancedb", str(self.lance),
                              "--out", str(self.plan_path))
        self.assertEqual(code, 0, out)
        return json.loads(self.plan_path.read_text(encoding="utf-8"))

    def _apply(self, *extra) -> tuple[int, dict]:
        return self._run("apply", "--plan", str(self.plan_path), *extra)

    def _rows(self) -> dict:
        table = lancedb.connect(str(self.lance)).open_table(TABLE)
        out: dict[str, int] = {}
        for path in table.search().select(["source_path"]).limit(None).to_arrow().column("source_path").to_pylist():
            out[path] = out.get(path, 0) + 1
        return out

    def _parents(self, path: str) -> int:
        con = sqlite3.connect(self.meta)
        try:
            return con.execute("SELECT COUNT(*) FROM parent_chunks WHERE source_path = ?", (path,)).fetchone()[0]
        finally:
            con.close()

    # ── план ─────────────────────────────────────────────────────────────────

    def test_an_orphan_whose_file_is_on_disk_is_marked(self):
        Path(self.orphan).parent.mkdir(parents=True, exist_ok=True)
        Path(self.orphan).write_bytes(b"%PDF-1.4")
        plan = self._plan()
        self.assertTrue(plan["orphans"][0]["on_disk"])
        self.assertEqual(plan["summary"]["orphans_on_disk"], 1)

    def test_plan_reads_only_and_finds_both_kinds(self):
        before = acer_snapshot.fingerprint(self.meta, self.lance)
        plan = self._plan()
        self.assertEqual(acer_snapshot.fingerprint(self.meta, self.lance), before)

        self.assertEqual(plan["table"], TABLE)
        self.assertEqual(plan["state"]["rows"], 2 + 4 + 9 + 2)
        [orphan] = plan["orphans"]
        self.assertEqual((orphan["source_path"], orphan["rows"], orphan["parent_chunks"], orphan["deletable"]),
                         (self.orphan, 4, 3, True))
        self.assertFalse(orphan["on_disk"])
        self.assertEqual(plan["summary"]["orphans_on_disk"], 0)
        [dup] = plan["duplicates"]
        self.assertEqual(dup["source_path"], self.triple)
        self.assertEqual((dup["chunk_count"], dup["unique_chunk_ids"], dup["repeated_chunk_ids"],
                          dup["extra_rows"], dup["rows_to_delete"], dup["conflicts"]), (3, 3, 3, 6, 6, []))
        self.assertEqual(plan["cross_path_chunk_ids"]["chunk_ids"], 1)
        self.assertEqual(plan["cross_path_chunk_ids"]["paths"], 2)

    # ── применение ───────────────────────────────────────────────────────────

    def test_apply_removes_the_orphan_with_its_parent_chunks(self):
        self._plan()
        generation = get_corpus_generation(self.meta)
        code, report = self._apply("--yes")
        self.assertEqual(code, 0, report)
        self.assertNotIn(self.orphan, self._rows())
        self.assertEqual(self._parents(self.orphan), 0)
        self.assertEqual(self._parents(self.kept), 1)
        self.assertEqual(report["done"]["orphan_rows"], 4)
        self.assertEqual(report["done"]["parent_chunks"], 3)
        self.assertGreater(get_corpus_generation(self.meta), generation)

    def test_apply_leaves_one_row_per_chunk_of_a_tripled_document(self):
        self._plan()
        code, report = self._apply("--yes")
        self.assertEqual(code, 0, report)
        self.assertEqual(self._rows()[self.triple], 3)
        self.assertEqual(report["compare"]["paths"][self.triple], [3, 3])
        self.assertEqual(report["compare"]["paths"][self.orphan], "нет ни в SQLite, ни в LanceDB")
        # Индекс FTS согласован без пересборки: по слову находится по строке на фрагмент.
        require_fts_index(self.lance, DIM)
        table = lancedb.connect(str(self.lance)).open_table(TABLE)
        hits = table.search("дымоудаление", query_type="fts").limit(50).to_list()
        self.assertEqual(sorted(h["chunk_id"] for h in hits),
                         sorted(f"{_doc_id(self.triple)}_c_{i}" for i in range(3)))

    def test_apply_does_not_touch_repeats_across_paths(self):
        self._plan()
        code, _ = self._apply("--yes")
        self.assertEqual(code, 0)
        rows = self._rows()
        self.assertEqual((rows[self.old_a], rows[self.old_b], rows[self.kept]), (1, 1, 2))

    def test_a_stale_plan_is_rejected_without_changes(self):
        self._plan()
        table = lancedb.connect(str(self.lance)).open_table(TABLE)
        table.add([_row(self.kept, "late", "поздняя строка")])
        before = self._rows()
        code, report = self._apply("--yes")
        self.assertEqual(code, 1, report)
        self.assertFalse(report["applied"])
        self.assertIn("устарел", report["reason"])
        self.assertEqual(self._rows(), before)
        self.assertEqual(self._parents(self.orphan), 3)

    def test_a_plan_rebuilt_from_a_changed_store_is_also_checked(self):
        plan = self._plan()
        # Тот же размер и версия, но находки другие: подмена плана не проходит.
        plan["duplicates"][0]["rows_to_delete"] = 7
        self.plan_path.write_text(json.dumps(plan, ensure_ascii=False), encoding="utf-8")
        before = self._rows()
        code, report = self._apply("--yes")
        self.assertEqual(code, 1, report)
        self.assertEqual(self._rows(), before)

    def test_without_yes_nothing_changes(self):
        self._plan()
        before = acer_snapshot.fingerprint(self.meta, self.lance)
        code, report = self._apply()
        self.assertEqual(code, 2, report)
        self.assertFalse(report["applied"])
        self.assertEqual(acer_snapshot.fingerprint(self.meta, self.lance), before)

    def test_a_busy_writer_lock_refuses(self):
        self._plan()
        before = self._rows()
        with writer_lock(self.lance, owner="индексатор в тесте", wait=0):
            code, report = self._apply("--yes")
        self.assertEqual(code, 1, report)
        self.assertIn("занято", report["reason"])
        self.assertEqual(self._rows(), before)
        self.assertEqual(self._parents(self.orphan), 3)

    def test_copies_with_different_text_are_left_alone(self):
        table = lancedb.connect(str(self.lance)).open_table(TABLE)
        table.add([_row(self.kept, f"{_doc_id(self.kept)}_c_0", "другой текст")])
        plan = self._plan()
        dup = next(d for d in plan["duplicates"] if d["source_path"] == self.kept)
        self.assertEqual((dup["rows_to_delete"], dup["conflicts"]), (0, [f"{_doc_id(self.kept)}_c_0"]))
        code, _ = self._apply("--yes")
        self.assertEqual(code, 0)
        self.assertEqual(self._rows()[self.kept], 3)

    def test_an_orphan_sharing_a_doc_id_is_not_deleted(self):
        table = lancedb.connect(str(self.lance)).open_table(TABLE)
        stray = str(self.tmp / "docs" / "чужой.pdf")
        table.add([_row(stray, "stray_c_0", "чужой", doc_id=_doc_id(self.kept))])
        plan = self._plan()
        orphan = next(o for o in plan["orphans"] if o["source_path"] == stray)
        self.assertFalse(orphan["deletable"])
        code, _ = self._apply("--yes")
        self.assertEqual(code, 0)
        rows = self._rows()
        self.assertEqual((rows[stray], rows[self.kept]), (1, 2))


    # ── дубли не ниже files.chunk_count ──────────────────────────────────────

    def _add(self, path: str, rows: list[dict], chunk_count: int | None) -> None:
        table = lancedb.connect(str(self.lance)).open_table(TABLE)
        table.add(rows)
        con = sqlite3.connect(self.meta)
        con.execute("INSERT INTO files (source_path, file_name, format, sha256, created_at,"
                    " modified_at, chunk_count, indexed_at) VALUES (?, ?, 'xlsx', 'x', 'x', 'x', ?, 'x')",
                    (path, Path(path).name, chunk_count))
        con.commit()
        con.close()

    def _table_rows(self, path: str) -> list[dict]:
        """Документ, в котором индексатор сам записал одинаковую пару: строки таблицы повторяются."""
        d = _doc_id(path)
        return [_row(path, f"{d}_c_0", "итого по разделу"), _row(path, f"{d}_c_0", "итого по разделу"),
                _row(path, f"{d}_c_1", "отопление таблица")]

    def test_identical_pairs_within_chunk_count_are_left_alone(self):
        sheet = str(self.tmp / "docs" / "таблица.xlsx")
        self._add(sheet, self._table_rows(sheet), chunk_count=3)
        plan = self._plan()
        self.assertNotIn(sheet, [d["source_path"] for d in plan["duplicates"]])
        self.assertEqual(plan["summary"]["repeats_within_chunk_count"], 1)
        code, report = self._apply("--yes")
        self.assertEqual(code, 0, report)
        self.assertEqual(self._rows()[sheet], 3)
        self.assertNotIn(sheet, report["compare"]["paths"])

    def test_a_tripled_path_drops_back_to_exactly_chunk_count(self):
        sheet = str(self.tmp / "docs" / "тройная_таблица.xlsx")
        self._add(sheet, self._table_rows(sheet) * 3, chunk_count=3)
        plan = self._plan()
        dup = next(d for d in plan["duplicates"] if d["source_path"] == sheet)
        self.assertEqual((dup["rows"], dup["chunk_count"], dup["extra_rows"], dup["rows_to_delete"]),
                         (9, 3, 7, 6))
        code, report = self._apply("--yes")
        self.assertEqual(code, 0, report)
        self.assertEqual(self._rows()[sheet], 3)
        self.assertEqual(report["compare"]["paths"][sheet], [3, 3])
        table = lancedb.connect(str(self.lance)).open_table(TABLE)
        left = (table.search().where(f"source_path = '{sheet}'").select(["chunk_id"])
                .limit(None).to_arrow().column("chunk_id").to_pylist())
        self.assertEqual(sorted(set(left)), [f"{_doc_id(sheet)}_c_0", f"{_doc_id(sheet)}_c_1"])

    def test_an_unknown_chunk_count_is_reported_without_deleting(self):
        sheet = str(self.tmp / "docs" / "без_счёта.xlsx")
        self._add(sheet, self._table_rows(sheet) * 2, chunk_count=None)
        plan = self._plan()
        dup = next(d for d in plan["duplicates"] if d["source_path"] == sheet)
        self.assertIsNone(dup["chunk_count"])
        self.assertEqual(dup["rows_to_delete"], 0)
        self.assertIn("chunk_count", dup["reason"])
        self.assertEqual(plan["summary"]["duplicate_paths_unknown_count"], 1)
        code, report = self._apply("--yes")
        self.assertEqual(code, 0, report)
        self.assertEqual(self._rows()[sheet], 6)


if __name__ == "__main__":
    unittest.main()
