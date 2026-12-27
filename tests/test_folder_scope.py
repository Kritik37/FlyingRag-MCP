"""A folder filter is resolved to the files it names, not compared per row.

Comparing the path of every row as text took about 3 s per channel on two
million rows and 45-90 s per question on a slower machine. The list of files
must select exactly the rows the text comparison selected.
"""
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import lancedb
import pyarrow as pa

from storage import vector_store
from storage.path_filter import lance_where

PATHS = [
    "D:\\Проекты\\7ВА\\ОВ\\спецификация.pdf",
    "D:\\Проекты\\7ВА\\ОВ\\спецификация.pdf",
    "D:/Проекты/7ВА/АР/План.pdf",
    "D:\\Проекты\\7ВАЗА\\АР\\план.pdf",
    "D:\\Проекты\\100%_готово\\отчёт.pdf",
    "D:\\Проекты\\1000-готово\\отчёт.pdf",
    "D:\\Проекты\\О'Нил\\письмо.docx",
    "",
    None,
]
FOLDERS = [
    "7ва", "D:\\Проекты\\7ВА\\", "d:/проекты/7ва/", "100%_готово", "0_г", "о'нил",
    "x' OR '1'='1", "нет такой папки", "D:/Проекты/7ВА/ОВ/СПЕЦИФИКАЦИЯ.pdf",
    "D:/Проекты/7ВА", "план.pdf", "/", "\\",
]
DIM = 4


def _rows(paths, start=0, namespace="project"):
    return pa.table({
        "chunk_id": [f"c{start + i}" for i in range(len(paths))],
        "doc_id": [f"d{start + i}" for i in range(len(paths))],
        "text": [f"клапан П1-QRS-01-01 номер {start + i}" for i in range(len(paths))],
        "vector": pa.array([[1.0, float(start + i), 0.0, 0.0] for i in range(len(paths))],
                           pa.list_(pa.float16(), DIM)),
        "source_path": pa.array(paths, pa.string()),
        "file_name": [Path(p or "x").name for p in paths],
        "section": [""] * len(paths),
        "namespace": [namespace] * len(paths),
        "parent_id": [f"c{start + i}" for i in range(len(paths))],
    })


class FolderScopeTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name)
        self.db = lancedb.connect(self.tmp.name)
        self.table = self.db.create_table(f"documents_{DIM}", _rows(PATHS))
        self.addCleanup(vector_store.close_handles, self.path)

    def _open(self):
        return self.db.open_table(f"documents_{DIM}")

    def _scope(self, folder, dataset=None, table=None):
        return vector_store._search_scope(table or self._open(), self.path, folder, dataset)

    def _ids(self, where):
        return sorted(self._open().search().where(where).limit(1000).to_arrow()["chunk_id"].to_pylist())

    def test_selects_the_same_rows_as_the_text_comparison(self):
        for folder in FOLDERS:
            with self.subTest(folder=folder):
                where = self._scope(folder)
                self.assertNotIn("lower(", where)
                self.assertEqual(self._ids(where), self._ids(lance_where(folder)))

    def test_dataset_is_still_applied(self):
        self.table.add(_rows(["D:\\Нормы\\7ВА\\гост.pdf"], start=50, namespace="normative"))
        for dataset in ("normative", "project", "other"):
            with self.subTest(dataset=dataset):
                self.assertEqual(self._ids(self._scope("7ва", dataset)),
                                 self._ids(vector_store._scope_where("7ва", dataset)))

    def test_an_unknown_folder_selects_nothing(self):
        self.assertEqual(self._scope("нет такой папки"), "false")

    def test_a_new_version_is_read_again_and_an_old_handle_stays_pinned(self):
        old = self._open()
        self.assertEqual(self._scope("новая", table=old), "false")
        self.table.add(_rows(["D:\\Проекты\\Новая\\а.pdf"], start=100))
        self.assertEqual(self._ids(self._scope("новая")), ["c100"])
        self.assertEqual(self._scope("новая", table=old), "false")
        self.table.delete("chunk_id = 'c100'")
        self.assertEqual(self._scope("новая"), "false")

    def test_the_file_list_is_read_once_per_version(self):
        with mock.patch.object(vector_store, "_read_source_paths",
                               wraps=vector_store._read_source_paths) as read:
            for folder in FOLDERS:
                self._scope(folder)
            self.assertEqual(read.call_count, 1)

    def test_falls_back_to_the_text_comparison(self):
        cases = {
            "the list cannot be read": mock.patch.object(
                vector_store, "_read_source_paths", side_effect=RuntimeError("no list")),
            "too many files": mock.patch.object(vector_store, "FOLDER_FILES_LIMIT", 1),
        }
        for name, patch in cases.items():
            with self.subTest(name), patch:
                self.assertEqual(self._scope("7ва"), lance_where("7ва"))
                self.assertEqual(self._scope("7ва", "project"),
                                 lance_where("7ва") + " AND namespace = 'project'")

    def test_a_partial_read_is_refused(self):
        table = mock.Mock()
        table.count_rows.return_value = 3
        table.search.return_value.select.return_value.limit.return_value.to_batches.return_value = [
            pa.record_batch({"source_path": ["a", "b"]})]
        with self.assertRaises(RuntimeError):
            vector_store._read_source_paths(table)

    def test_every_channel_honours_the_folder(self):
        q = [1.0, 0.0, 0.0, 0.0]
        code = "П1-QRS-01-01"
        dense = vector_store.search(self.path, q, top_k=10, folder_filter="7ва/ов", hybrid=False,
                                    meta_path=self.path / "none.db")
        exact = vector_store.search_exact(self.path, q, [code], top_k=10, folder_filter="7ва/ов",
                                          dim=DIM, meta_path=self.path / "none.db")
        found = vector_store.find_occurrences(self.path, code, folder_filter="7ва/ов", dim=DIM)
        for rows in (dense, exact, found):
            self.assertEqual({r["chunk_id"] for r in rows}, {"c0", "c1"})
        trace: dict = {}
        self.assertEqual(vector_store.search(self.path, q, folder_filter="нет такой папки",
                                             hybrid=False, trace=trace), [])
        self.assertEqual((trace["status"], trace["degraded"]), ("empty", False))

    def test_the_text_scan_ignores_case_like_lower_did(self):
        texts = ["П1-QRS-01-01", "п1-qrs-01-01", "П1-Qrs-01-01.", "П1XQRS-01-01", "О'НИЛ 5%_А", "о'нил 5%_а",
                 "ЁЛКА", "ёлка", "Straße", "a\\b", "A\\B", "5 А", ""]
        rows = _rows(["D:\\Тексты\\т.pdf"] * len(texts), start=200)
        self.table.add(rows.set_column(rows.schema.get_field_index("text"), "text", pa.array(texts)))
        for needle in ("П1-QRS-01-01", "о'НИЛ", "5%_а", "ёлка", "ЁЛКА", "straße", "A\\B", "нет"):
            with self.subTest(needle=needle):
                low = needle.casefold().replace("'", "''")
                self.assertEqual(self._ids(f"text ILIKE '%{low}%'"),
                                 self._ids(f"lower(text) LIKE '%{low}%'"))
        self.assertEqual(
            [r["chunk_id"] for r in vector_store.find_occurrences(
                self.path, "п1-QRS-01-01", folder_filter="Тексты", dim=DIM)],
            ["c200", "c201", "c202"])


if __name__ == "__main__":
    unittest.main()
