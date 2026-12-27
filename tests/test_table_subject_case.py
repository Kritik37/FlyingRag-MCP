"""Сумма не теряет ведомость из-за заглавной буквы.

Файлы для разбора отбирались через `LIKE`, а он в SQLite не различает регистр
только у латиницы. Если хотя бы один файл содержал слово запроса со строчной
буквы, файлы с заглавной выпадали молча: итог 5 вместо 12 со статусом VERIFIED.
Найдено при проверке через MCP Inspector, PR #46.
"""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from openpyxl import Workbook

from rag_server import table_parquet, table_query
from storage.metadata_db import init_db, save_parent_chunk, upsert_file


class SubjectCaseTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.db = self.root / "metadata.db"
        init_db(self.db)
        for target, name, value in ((table_query, "_meta_db", lambda: self.db),
                                    (table_parquet, "has_parquet", lambda *a, **k: False),
                                    (table_parquet, "is_enabled", lambda *a, **k: False)):
            p = patch.object(target, name, value)
            p.start()
            self.addCleanup(p.stop)

    def _spec(self, file_name: str, rows: list[tuple[str, int]], dataset: str = "project") -> str:
        path = str(self.root / file_name)
        wb = Workbook()
        ws = wb.active
        ws.append(["Поз.", "Наименование", "Ед. изм.", "Кол-во"])
        for pos, (name, qty) in enumerate(rows, 1):
            ws.append([pos, name, "шт", qty])
        wb.save(path)
        upsert_file(self.db, path, file_name, "xlsx", file_name, "2026-01-01", "2026-01-01", 1,
                    dataset=dataset)
        save_parent_chunk(self.db, file_name, path, "\n".join(name for name, _ in rows))
        return path

    def _two_specs(self):
        self._spec("Альфа.xlsx", [("Клапан Ветерок", 3), ("Клапан Ветерок", 4)])
        self._spec("бета.xlsx", [("клапан Ветерок", 5)])

    def test_capital_and_small_letters_are_summed_together(self):
        self._two_specs()
        for subject in ("клапан Ветерок", "Клапан Ветерок", "КЛАПАН ВЕТЕРОК", "клапан"):
            with self.subTest(subject=subject):
                result = table_query.sum_table_values(subject=subject)
                self.assertEqual(result["total"], 12)
                self.assertEqual(result["status"], "VERIFIED")
                self.assertEqual(sorted(result["sources"]), ["Альфа.xlsx", "бета.xlsx"])

    def test_count_and_dataset_use_the_same_rule(self):
        self._two_specs()
        self._spec("Чужая.xlsx", [("Клапан Ветерок", 100)], dataset="normative")
        result = table_query.sum_table_values(subject="клапан", dataset="project")
        self.assertEqual((result["total"], result["status"]), (12, "VERIFIED"))
        self.assertEqual(table_query.sum_table_values(subject="клапан", dataset="project",
                                                      op="count")["count"], 3)

    def test_letters_of_mixed_case_inside_a_word(self):
        self._spec("а.xlsx", [("Кабель ВВГнг 3х1,5", 7)])
        self._spec("б.xlsx", [("КАБЕЛЬ ВВГНГ 3х1,5", 2)])
        self._spec("в.xlsx", [("кабель ввгнг 3х1,5", 1)])
        result = table_query.sum_table_values(subject="ввгнг")
        self.assertEqual((result["total"], result["status"]), (10, "VERIFIED"))

    def test_a_file_name_is_found_in_any_case(self):
        self._two_specs()
        self._spec("Ведомость 1.xlsx", [("Клапан Ветерок", 20)])
        self._spec("ведомость 2.xlsx", [("Клапан Ветерок", 30)])
        for source_like in ("ведомость", "Ведомость", "ВЕДОМОСТЬ"):
            with self.subTest(source_like=source_like):
                result = table_query.sum_table_values(subject="клапан", source_like=source_like)
                self.assertEqual((result["total"], result["status"]), (50, "VERIFIED"))
        self.assertEqual(table_query.get_table("альфа")["file"], "Альфа.xlsx")

    def test_a_short_mark_does_not_match_inside_words(self):
        self._spec("Раздел-СО.xlsx", [("Клапан Ветерок", 3)])
        self._spec("Согласовано.xlsx", [("Клапан Ветерок", 100)])
        self._spec("ресондаж.xlsx", [("Клапан Ветерок", 100)])
        for source_like in ("СО", "-СО"):
            with self.subTest(source_like=source_like):
                result = table_query.sum_table_values(subject="клапан", source_like=source_like)
                self.assertEqual((result["total"], result["status"]), (3, "VERIFIED"))
        self.assertEqual(table_query.get_table("СО")["file"], "Раздел-СО.xlsx")

    def test_a_short_mark_missing_as_written_is_found_in_any_case(self):
        self._spec("раздел-со.xlsx", [("Клапан Ветерок", 3)])
        result = table_query.sum_table_values(subject="клапан", source_like="СО")
        self.assertEqual((result["total"], result["status"]), (3, "VERIFIED"))


if __name__ == "__main__":
    unittest.main()
