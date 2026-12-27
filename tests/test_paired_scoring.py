import unittest

from scripts.eval_paired_55 import matches_clause, response_fields


class PairedScoringTests(unittest.TestCase):
    def test_notice_is_not_attributed_as_a_document(self):
        notice = {"status": "norm_not_found", "error_code": "norm_absent_from_corpus"}
        for raw in ([notice], {"results": [notice]}, {**notice, "results": []}):
            self.assertEqual(response_fields(raw), ([], notice["status"], notice["error_code"], None))
        source = {"source_path": "example.pdf"}
        self.assertEqual(response_fields([notice, source])[0], [source])

    def test_absence_is_not_a_clause_hit(self):
        self.assertFalse(matches_clause({"text": "Other text"}, "99.99", []))
        self.assertFalse(matches_clause({"section": "7.4", "clause_status": "clause_not_found"}, "7.4", []))
        self.assertFalse(matches_clause({"section": "7.4", "clause_status": "toc_entry"}, "7.4", []))
        self.assertEqual(response_fields({"debug": {"clause_status": "clause_not_found"}})[3], "clause_not_found")

    def test_clause_boundaries(self):
        for other in ("17.4", "7.40", "7.4.1", "1.7.4"):
            self.assertFalse(matches_clause({"section": other, "text": other}, "7.4", ["7.4"]))
        self.assertTrue(matches_clause({"section": "Пункт 7.4."}, "7.4", []))
        self.assertTrue(matches_clause({"text": "7.4 Воздух"}, "7.4", ["7.4", "воздух"]))
