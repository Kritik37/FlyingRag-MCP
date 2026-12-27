import tempfile
import unittest
from pathlib import Path

import lancedb

from storage import vector_store


class ScopeSnapshotTests(unittest.TestCase):
    def test_path_fallback_is_restored_when_a_new_version_has_legacy_rows(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp)
            db = lancedb.connect(tmp)
            table = db.create_table("example", data=[
                {"namespace": "normative", "source_path": "test/standard.pdf"},
                {"namespace": "other", "source_path": "test/other.pdf"},
            ])
            snapshot = db.open_table("example")
            first = vector_store._search_scope(snapshot, path, None, "normative")
            self.assertEqual(first, "namespace = 'normative'")
            self.assertEqual(snapshot.count_rows(first), 1)
            table.add([{"namespace": "other", "source_path": "test/НТД/old.pdf"}])
            latest = db.open_table("example")
            updated = vector_store._search_scope(latest, path, None, "normative")
            self.assertEqual(latest.count_rows(updated), 2)
            self.assertEqual(snapshot.count_rows(first), 1)
            vector_store.close_handles(path)
            del table, latest, snapshot, db
