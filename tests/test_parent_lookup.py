from contextlib import closing
from pathlib import Path
import sqlite3
import tempfile
import unittest

from storage.metadata_db import init_db


class ParentLookupTests(unittest.TestCase):
    def test_existing_rows_keep_their_order_and_both_lookups_use_an_index(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "metadata.db"
            with closing(sqlite3.connect(path)) as db:
                db.execute("CREATE TABLE parent_chunks(parent_id TEXT PRIMARY KEY, "
                           "source_path TEXT, parent_text TEXT, created_at TEXT)")
                db.executemany("INSERT INTO parent_chunks VALUES(?, 'a', '5.1 text', '')",
                               [("z",), ("a",)])
                db.commit()
                queries = [
                    "SELECT parent_id FROM parent_chunks WHERE source_path = ? AND instr(parent_text,'5.1')>0",
                    "SELECT parent_id FROM parent_chunks WHERE source_path = ? ORDER BY parent_id ASC LIMIT 2",
                ]
                before = [db.execute(q, ("a",)).fetchall() for q in queries]
            init_db(path)
            init_db(path)
            with closing(sqlite3.connect(path)) as db:
                for query, expected in zip(queries, before):
                    self.assertEqual(db.execute(query, ("a",)).fetchall(), expected)
                    plan = db.execute("EXPLAIN QUERY PLAN " + query, ("a",)).fetchall()
                    self.assertIn("idx_parent_chunks_source", str(plan))
