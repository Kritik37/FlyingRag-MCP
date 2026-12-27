"""A file's status says which OCR read its scanned pages (plan item 1)."""
import sqlite3
import tempfile
from contextlib import closing
import unittest
from pathlib import Path
from unittest.mock import patch

from storage import metadata_db as db


class OcrMethodStatusTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.meta = Path(self._tmp.name) / "metadata.db"

    def _commit(self, name, ocr_method=None):
        db.commit_document(self.meta, str(Path(self._tmp.name) / name), file_name=name,
                           format="pdf", sha256="s", created_at="", modified_at="",
                           chunk_count=1, status="indexed", dataset="project",
                           parents={}, cache_items=[], ocr_method=ocr_method)

    def test_an_older_store_gains_the_column(self):
        # closing(): a sqlite3 connection used as a context manager commits
        # but stays open, and Windows then cannot delete the temp folder.
        with closing(sqlite3.connect(self.meta)) as conn, conn:
            conn.execute("CREATE TABLE files (source_path TEXT PRIMARY KEY, file_name TEXT NOT NULL, "
                         "format TEXT NOT NULL, sha256 TEXT NOT NULL, created_at TEXT NOT NULL, "
                         "modified_at TEXT NOT NULL, chunk_count INTEGER DEFAULT 0, "
                         "status TEXT DEFAULT 'indexed', indexed_at TEXT NOT NULL)")
        db.init_db(self.meta)
        with closing(sqlite3.connect(self.meta)) as conn:
            columns = {row[1] for row in conn.execute("PRAGMA table_info(files)")}
        self.assertIn("ocr_method", columns)

    def test_list_indexed_shows_it_only_for_scans(self):
        db.init_db(self.meta)
        self._commit("scan.pdf", "ocr_tesseract; vision_ocr=no_consent")
        self._commit("text.pdf")
        from rag_server import tools

        with patch.object(tools, "_db_paths", return_value=(None, self.meta)):
            files = {f["file_name"]: f for f in tools.list_indexed()["files"]}
        self.assertEqual(files["scan.pdf"]["ocr_method"], "ocr_tesseract; vision_ocr=no_consent")
        self.assertNotIn("ocr_method", files["text.pdf"])


if __name__ == "__main__":
    unittest.main()
