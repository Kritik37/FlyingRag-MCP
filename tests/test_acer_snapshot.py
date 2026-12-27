"""Test snapshot of a store for trials on Acer (docs/LOCAL_ROLLOUT.md, section 8)."""
from __future__ import annotations

import hashlib
import io
import json
import sqlite3
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))
sys.path.insert(0, str(ROOT))

try:
    import lancedb  # noqa: F401
except ImportError:  # pragma: no cover
    lancedb = None

import acer_snapshot as snap  # noqa: E402
from storage.metadata_db import init_db  # noqa: E402


@unittest.skipIf(lancedb is None, "lancedb is not installed")
class SnapshotTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.docs = self.tmp / "docs"
        self.docs.mkdir()
        self.meta = self.tmp / "src" / "metadata.db"
        self.meta.parent.mkdir()
        self.lance = self.tmp / "src" / "lancedb"
        init_db(self.meta)
        rows = []
        con = sqlite3.connect(self.meta)
        for name, chunks in (("a.txt", 2), ("b.txt", 1)):
            path = self.docs / name
            path.write_text(f"документ {name}", encoding="utf-8")
            sha = hashlib.sha256(path.read_bytes()).hexdigest()[:16]
            con.execute("insert into files (source_path, file_name, format, sha256, created_at, modified_at,"
                        " chunk_count, indexed_at) values (?, ?, 'txt', ?, 'x', 'x', ?, 'x')",
                        (str(path), name, sha, chunks))
            rows += [{"chunk_id": f"{name}-{i}", "source_path": str(path), "vector": [0.1, 0.2]}
                     for i in range(chunks)]
        con.commit()
        con.close()
        lancedb.connect(str(self.lance)).create_table("documents_2", data=rows)

    def _main(self, *argv) -> tuple[int, dict]:
        buf = io.StringIO()
        with redirect_stdout(buf):
            code = snap.main(list(argv))
        return code, json.loads(buf.getvalue())

    def test_compare_does_not_materialize_vector_payload(self):
        table = lancedb.connect(str(self.lance)).open_table("documents_2")
        table.add([{"chunk_id": "a.txt-0", "source_path": str(self.docs / "a.txt"), "vector": [0.1, 0.2]}])
        with mock.patch.object(type(table), "to_arrow", side_effect=AssertionError("full table read")):
            result = snap.compare(self.meta, self.lance)
        self.assertEqual(result["rows_lancedb"], 4)
        self.assertEqual(result["duplicate_chunk_ids"], 1)
        self.assertEqual(result["problems"], 1)

    def test_a_quiet_store_gives_a_checked_snapshot(self):
        out = self.tmp / "snap"
        code, report = self._main("snapshot", "--metadata", str(self.meta), "--lancedb", str(self.lance),
                                  "--out", str(out))
        self.assertEqual(code, 0, report)
        self.assertTrue(report["unchanged_during_copy"])
        self.assertEqual(report["integrity_check"], "ok")
        self.assertEqual(report["compare"]["rows_lancedb"], 3)
        self.assertTrue((out / "snapshot.json").is_file())
        self.assertTrue((out / "metadata.db").is_file())

    def test_a_write_during_the_copy_rejects_the_snapshot(self):
        real_copy = snap._copy_tree

        def copy_while_someone_writes(src, dst, *a, **kw):
            result = real_copy(src, dst, *a, **kw)
            lancedb.connect(str(self.lance)).open_table("documents_2").add(
                [{"chunk_id": "late", "source_path": str(self.docs / "a.txt"), "vector": [0.3, 0.4]}])
            return result

        with mock.patch.object(snap, "_copy_tree", copy_while_someone_writes):
            code, report = self._main("snapshot", "--metadata", str(self.meta), "--lancedb",
                                      str(self.lance), "--out", str(self.tmp / "snap"))
        self.assertEqual(code, 1)
        self.assertFalse(report["unchanged_during_copy"])

    def test_compare_finds_a_document_whose_rows_do_not_match(self):
        lancedb.connect(str(self.lance)).open_table("documents_2").add(
            [{"chunk_id": "a.txt-0", "source_path": str(self.docs / "a.txt"), "vector": [0.3, 0.4]}])
        code, report = self._main("compare", "--metadata", str(self.meta), "--lancedb", str(self.lance))
        self.assertEqual(code, 1)
        self.assertEqual(report["duplicate_chunk_ids"], 1)
        self.assertEqual(report["count_differs"], [[str(self.docs / "a.txt"), 2, 3]])

    def test_a_store_that_already_disagrees_is_copied_and_checked_against_itself(self):
        # Acer 008C: chunk_count counts every chunk, LanceDB keeps only those with a vector.
        con = sqlite3.connect(self.meta)
        con.execute("update files set chunk_count = 3 where file_name = 'b.txt'")
        con.commit()
        con.close()
        out = self.tmp / "snap"
        code, report = self._main("snapshot", "--metadata", str(self.meta), "--lancedb", str(self.lance),
                                  "--out", str(out))
        self.assertEqual(code, 0, report)
        self.assertTrue(report["copy_matches_source"])
        self.assertEqual(report["compare"]["rows_missing_in_lancedb"], 2)

        restored = (["--metadata", str(out / "metadata.db"), "--lancedb", str(out / "lancedb")])
        code, plain = self._main("compare", *restored)
        self.assertEqual(code, 1)  # the store itself is not clean
        csv_path = self.tmp / "differs.csv"
        code, checked = self._main("compare", *restored, "--against", str(out / "snapshot.json"),
                                   "--csv", str(csv_path))
        self.assertEqual(code, 0, checked)
        self.assertIn("count_differs", csv_path.read_text(encoding="utf-8-sig"))

        # A test folder indexed after the snapshot is left out with --ignore.
        extra = self.tmp / "acer-docs" / "c.txt"
        lancedb.connect(str(out / "lancedb")).open_table("documents_2").add(
            [{"chunk_id": "c.txt-0", "source_path": str(extra), "vector": [0.5, 0.6]}])
        code, checked = self._main("compare", *restored, "--against", str(out / "snapshot.json"))
        self.assertEqual(code, 1)
        code, checked = self._main("compare", *restored, "--against", str(out / "snapshot.json"),
                                   "--ignore", str(extra.parent))
        self.assertEqual(code, 0, checked)

        lancedb.connect(str(out / "lancedb")).open_table("documents_2").delete("chunk_id = 'a.txt-1'")
        code, checked = self._main("compare", *restored, "--against", str(out / "snapshot.json"),
                                   "--ignore", str(extra.parent))
        self.assertEqual(code, 1)
        self.assertEqual(checked["differs_from_snapshot"], [[str(self.docs / "a.txt"), [2, 2], [2, 1]]])

    def test_sources_finds_missing_and_changed_originals(self):
        code, report = self._main("sources", "--metadata", str(self.meta))
        self.assertEqual(code, 0, report)
        (self.docs / "a.txt").write_text("другая редакция", encoding="utf-8")
        (self.docs / "b.txt").unlink()
        code, report = self._main("sources", "--metadata", str(self.meta))
        self.assertEqual(code, 1)
        self.assertEqual((report["missing"], report["changed"]), (1, 1))

    def test_access_reports_originals_the_account_can_open(self):
        code, report = self._main("access", "--metadata", str(self.meta))
        self.assertEqual(code, 1)  # this test account can read them
        self.assertEqual(report["readable_originals"], 2)
        for p in self.docs.iterdir():
            p.unlink()
        code, report = self._main("access", "--metadata", str(self.meta), "--also", str(self.docs))
        self.assertEqual(code, 0, report)


if __name__ == "__main__":
    unittest.main()
