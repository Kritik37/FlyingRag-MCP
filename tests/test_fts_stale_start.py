"""A small addition to the index must not stop the stdio server.

The indexer leaves up to indexing.optimize_unindexed_rows new rows outside the
full-text index for up to a day, and main.py used to refuse to start with
FTS_STALE while there was one. The rows are searched by a scan, which is what
the first test pins to the LanceDB version in use.
"""
from __future__ import annotations

import io
import sys
import unittest
from contextlib import redirect_stderr
from pathlib import Path
from unittest.mock import patch

from tests._demo_home import DemoHome

RARE_WORD = "зигоморфный"
NEW_FILE = f"Маяк ночью. {RARE_WORD.capitalize()} светильник стоит в помещении Янтарь."


class SmallAdditionTests(unittest.TestCase):
    """Index, start, add a file, index, start again, find the new file."""

    @classmethod
    def setUpClass(cls):
        cls.home = DemoHome()
        cls.addClassCleanup(cls.home.close)
        cls.home.index()
        cls.first = cls.home.ask([("list_indexed", {})])
        (cls.home.folder / "lamp.txt").write_text(NEW_FILE, encoding="utf-8")
        cls.index_log = cls.home.index()
        cls.second = cls.home.ask([
            ("search_documents", {"query": f"{RARE_WORD} светильник"}),
            ("find_occurrences", {"text": RARE_WORD}),
        ])

    def _table(self):
        import lancedb
        return lancedb.connect(self.home.lance).open_table("documents_1024")

    def test_full_text_search_finds_a_row_outside_the_index(self):
        table = self._table()
        index = next(i for i in table.list_indices() if i.name == "text_idx")
        self.assertGreater(index.num_unindexed_rows, 0, "the new file is already in the index")
        hits = table.search(RARE_WORD, query_type="fts", fts_columns=["text"]).limit(3).to_list()
        self.assertEqual([hit["file_name"] for hit in hits], ["lamp.txt"])

    def test_the_indexer_left_the_addition_outside_the_index(self):
        self.assertIn("optimize not due", self.index_log)

    def test_the_server_starts_and_logs_the_number_of_rows(self):
        table = self._table()
        tail = next(i for i in table.list_indices() if i.name == "text_idx").num_unindexed_rows
        self.assertIn("[startup] FTS_READY unindexed_rows=0", self.first[2])
        self.assertIn(f"[startup] FTS_READY unindexed_rows={tail}", self.second[2])

    def test_the_new_file_is_found(self):
        search, occurrences = (answer.structured_content for answer in self.second[1])
        self.assertEqual(search["results"][0]["file_name"], "lamp.txt")
        self.assertIn("Янтарь", search["results"][0]["quote"])
        self.assertEqual(occurrences["total_matches"], 1)


class HardChecksTests(unittest.TestCase):
    """Everything but the tail still stops the start."""

    def test_other_failures_stop_the_start(self):
        import main
        from storage import fts_index

        config = {"storage": {"lancedb_path": "unused", "metadata_db": "unused"}}
        for code in ("FTS_MISSING", "FTS_CONFLICT", "FTS_INCOMPATIBLE", "FTS_METADATA_ERROR",
                     "FTS_TABLE_MISSING", "FTS_READ_ERROR"):
            with self.subTest(code=code), patch.object(sys, "argv", ["main.py"]), \
                    patch.object(main, "_cfg", return_value=config), \
                    patch("embedder.client._DEFAULT_PROVIDER.get_dimension", return_value=16), \
                    patch.object(fts_index, "_open_table", return_value=object()), \
                    patch.object(fts_index, "_check", side_effect=fts_index.FTSIndexError(code, "x")), \
                    redirect_stderr(io.StringIO()):
                with self.assertRaisesRegex(SystemExit, code):
                    main.main()


if __name__ == "__main__":
    unittest.main()
