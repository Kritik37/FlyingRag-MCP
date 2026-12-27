"""Plan item 20: a result can be cited without a second call."""
import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from rag_server import citation

CLAUSE = ("7.2 Системы противодымной вентиляции следует предусматривать для удаления "
          "продуктов горения при пожаре из коридоров и холлов жилых зданий высотой "
          "более 28 м.")


def make_pdf(path: Path, pages: list[str]) -> None:
    import fitz
    doc = fitz.open()
    for text in pages:
        page = doc.new_page()
        page.insert_textbox(fitz.Rect(50, 50, 550, 800), text, fontname="helv",
                            fontfile=None, fontsize=10)
    doc.save(str(path))
    doc.close()


class CitationTests(unittest.TestCase):
    def setUp(self):
        try:
            import fitz  # noqa: F401
        except Exception as exc:
            self.skipTest(f"PyMuPDF unavailable: {exc}")
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.meta = root / "metadata.db"
        self.pdf = root / "SP 7.13130.2013 Ventilation.pdf"
        # Latin text: the base-14 font in the test PDF has no Cyrillic glyphs.
        self.passage = ("7.2 Smoke ventilation systems shall be provided to remove combustion "
                        "products from corridors and halls of residential buildings above 28 m.")
        make_pdf(self.pdf, ["Introduction and scope of this code.", self.passage])
        self.item = {"chunk_id": "c1", "file_name": "СП 7.13130.2013 Вентиляция.pdf",
                     "source_path": str(self.pdf), "section": "", "text": self.passage,
                     "child_text": self.passage, "score": 0.9}

    def tearDown(self):
        self.tmp.cleanup()

    def test_norm_clause_page_and_verbatim(self):
        out = citation.add_citations([self.item], self.meta)[0]
        self.assertEqual(out["norm"], "СП 7.13130.2013")
        self.assertEqual(out["clause"], "7.2")
        self.assertEqual(out["page"], 2)
        self.assertTrue(out["verbatim"])

    def test_a_repeat_comes_from_the_page_cache(self):
        citation.add_citations([self.item], self.meta)
        with patch.object(citation, "_lookup_page", side_effect=AssertionError("looked up again")):
            trace = {}
            out = citation.add_citations([self.item], self.meta, trace=trace)[0]
        self.assertEqual(out["page"], 2)
        self.assertEqual(trace["citation_pages"]["cached"], 1)

    def test_a_changed_file_is_looked_up_again(self):
        citation.add_citations([self.item], self.meta)
        later = time.time() + 5
        os.utime(self.pdf, (later, later))
        with patch.object(citation, "_lookup_page", return_value=1) as lookup:
            out = citation.add_citations([self.item], self.meta)[0]
        lookup.assert_called_once()
        self.assertEqual(out["page"], 1)

    def test_a_lookup_that_fails_is_tried_again_next_time(self):
        with patch.object(citation, "_lookup_page", side_effect=OSError("file is locked")):
            out = citation.add_citations([self.item], self.meta)[0]
        self.assertNotIn("page", out)
        self.assertNotIn("verbatim", out)
        out = citation.add_citations([self.item], self.meta)[0]
        self.assertEqual(out["page"], 2)
        self.assertTrue(out["verbatim"])

    def test_an_unreadable_pdf_does_not_cache_a_false_miss(self):
        with patch("rag_server.locator.locate_quote", return_value={"status": "unreadable: OSError"}):
            out = citation.add_citations([self.item], self.meta)[0]
            self.assertNotIn("verbatim", out)
        self.assertEqual(citation.add_citations([self.item], self.meta)[0]["page"], 2)

    def test_a_passage_not_in_the_file_is_not_verbatim(self):
        item = dict(self.item, child_text="Completely different words that this document never contains anywhere at all")
        out = citation.add_citations([item], self.meta)[0]
        self.assertNotIn("page", out)
        self.assertFalse(out["verbatim"])

    def test_past_the_budget_there_is_no_page_and_no_claim(self):
        trace = {}
        cfg = {"citation": {"page_budget_ms": 0}}
        out = citation.add_citations([self.item], self.meta, cfg, trace=trace)[0]
        self.assertNotIn("page", out)
        self.assertNotIn("verbatim", out)
        self.assertEqual(trace["citation_pages"]["over_budget"], 1)
        self.assertEqual(out["norm"], "СП 7.13130.2013")

    def test_page_lookup_can_be_switched_off(self):
        out = citation.add_citations([self.item], self.meta, {"citation": {"pages": False}})[0]
        self.assertNotIn("page", out)

    def test_no_metadata_path_still_finds_the_page(self):
        self.assertEqual(citation.add_citations([self.item], None)[0]["page"], 2)


class ClauseTests(unittest.TestCase):
    def test_a_named_clause_section(self):
        item = {"section": "Пункт 5.3.1", "file_name": "СП 60.13330.2020.pdf", "child_text": "x"}
        self.assertEqual(citation.clause_of(item, "СП 60.13330.2020"), "5.3.1")

    def test_a_project_document_gets_no_clause_from_a_numbered_row(self):
        item = {"section": "", "file_name": "ОВ3 Спецификация.pdf", "child_text": "1.2 Воздуховод 200x200"}
        self.assertEqual(citation.norm_of(item), "")
        self.assertEqual(citation.clause_of(item, ""), "")

    def test_a_single_level_number_is_not_a_clause(self):
        item = {"section": "", "child_text": "7 Требования к системам"}
        self.assertEqual(citation.clause_of(item, "СП 7.13130.2013"), "")

    def test_a_passage_inside_a_clause_takes_the_clause_from_its_context(self):
        context = ("7.1 Общие требования к системам.\n"
                   "7.2 Удаление продуктов горения при пожаре системами вытяжной противодымной\n"
                   "вентиляции следует предусматривать из коридоров.\n"
                   "7.3 Не требуется удаление дыма из коридоров длиной не более 15 м.")
        item = {"section": "", "text": context,
                "child_text": "иляции следует предусматривать из коридоров.\n7.3 Не требуется"}
        self.assertEqual(citation.clause_of(item, "СП 7.13130.2013"), "7.2")

    def test_the_clause_the_passage_opens_with_wins_over_the_context(self):
        context = "7.2 Первый пункт.\n7.3 Не требуется удаление дыма."
        item = {"section": "", "text": context, "child_text": "7.3 Не требуется удаление дыма."}
        self.assertEqual(citation.clause_of(item, "СП 7.13130.2013"), "7.3")

    def test_no_clause_line_before_the_passage_gives_no_clause(self):
        context = "Введение. Свод правил разработан с учетом требований.\n7.3 Далее."
        item = {"section": "", "text": context, "child_text": "разработан с учетом требований."}
        self.assertEqual(citation.clause_of(item, "СП 7.13130.2013"), "")

    def test_a_lower_case_numbered_line_is_not_taken_for_a_clause(self):
        context = "1.2 воздуховод 200x200\nдлина участка 12 м, расход по расчету."
        item = {"section": "", "text": context, "child_text": "длина участка 12 м, расход по расчету."}
        self.assertEqual(citation.clause_of(item, "СП 7.13130.2013"), "")

    def test_non_results_are_left_alone(self):
        blocked = [{"error": "x", "error_code": "norm_not_found"}]
        self.assertEqual(citation.add_citations(blocked, None), blocked)
        self.assertEqual(citation.add_citations({"a": 1}, None), {"a": 1})


class BriefKeepsCitationTests(unittest.TestCase):
    def test_brief_results_keep_the_citation_fields(self):
        from rag_server.tools import shape_results
        item = {"text": "t", "child_text": CLAUSE, "file_name": "f.pdf", "source_path": "f.pdf",
                "norm": "СП 7.13130.2013", "clause": "7.2", "page": 12, "verbatim": True}
        out = shape_results([item])[0]
        for key in ("norm", "clause", "page", "verbatim"):
            self.assertEqual(out[key], item[key])


if __name__ == "__main__":
    unittest.main()


class ExampleConfigTests(unittest.TestCase):
    def test_the_example_config_section_is_what_the_code_reads(self):
        import yaml
        root = Path(__file__).resolve().parent.parent
        cfg = yaml.safe_load((root / "config.example.yaml").read_text(encoding="utf-8"))
        self.assertEqual(citation._settings(cfg), (True, 1.5))
        self.assertEqual(citation._settings({"citation": {"pages": False}})[0], False)
