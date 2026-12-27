import unittest

from rag_server.named_norms import preserve_coverage


def hit(name, score=0.8):
    return {"file_name": name, "source_path": "corpus/" + name, "rerank_score": score}


class NormCoverageTests(unittest.TestCase):
    def setUp(self):
        self.leader = hit("СП 42.12.2021.pdf")
        self.other = hit("Обзор.pdf")
        self.target = hit("СП 37.12.2020.pdf")

    def test_expansion_can_replace_a_duplicate_but_not_an_independent_source(self):
        explanation = ["СП 37.12 требования"]
        result = [self.leader, self.other, dict(self.leader)]
        self.assertEqual(preserve_coverage("требования", explanation, [self.target], result),
                         [self.leader, self.other, self.target])
        two = [self.leader, self.other]
        self.assertEqual(preserve_coverage("требования", explanation, [self.target], two), two)

    def test_no_promotion_for_noise_wrong_edition_or_ambiguous_suggestions(self):
        result = [self.leader, dict(self.leader)]
        for plan, candidate in [
            (["СП 37.12"], hit("СП 37.120.pdf")),
            (["СП 37.12"], hit("СП 37.12.pdf", 0.0001)),
            (["СП 37.12", "СП 80.1"], self.target),
            (["СП 37.12.2018"], self.target),
            (["СП 37.12"], hit("Комментарий к СП 37.12.pdf")),
        ]:
            self.assertEqual(preserve_coverage("требования", plan, [candidate], result), result)

    def test_duplicates_must_be_the_same_edition(self):
        for name, duplicate in (("СП 42.12.2021.docx", True),
                                ("СП 42.12.2018.pdf", False),
                                ("СП 42.12.2021 Изменение 1.pdf", False)):
            rows = [self.leader, hit(name)]
            fixed = preserve_coverage("требования", ["СП 37.12"], [self.target], rows)
            self.assertEqual(fixed[-1], self.target if duplicate else rows[1])

    def test_distinguish_guide_from_standard_and_keep_first(self):
        guide = hit("Методические рекомендации к СП 37.12.2020.pdf")
        query = "методические рекомендации к СП 37.12"
        self.assertEqual(preserve_coverage(query, [], [guide], [self.target, self.other]),
                         [self.target, guide])
        self.assertEqual(preserve_coverage(query, [], [guide], [self.leader]), [self.leader])

    def test_multiple_requested_sources_do_not_displace_one_another(self):
        query = "СП 42.12 и СП 37.12 и СП 20.45"
        ranked = [self.leader, self.target, self.other]
        third = hit("СП 20.45.pdf")
        self.assertEqual(preserve_coverage(query, [], [third], ranked),
                         [self.leader, self.target, third])
