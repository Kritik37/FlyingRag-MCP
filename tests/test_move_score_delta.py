from __future__ import annotations

import unittest

from scripts.move_score_delta import compare


class MoveScoreDeltaTests(unittest.TestCase):
    def test_same_path_has_no_delta(self):
        p = "D:/Work/Объект/ОВ/Вентиляция/лист 1.pdf"
        out = compare("схема системы вентиляции лист", p, p, dataset="project")
        self.assertEqual(out["delta_old_minus_new"], 0.0)

    def test_losing_discipline_folder_costs_score(self):
        old = "D:/Work/Объект/ОВ/Вентиляция/лист 1.pdf"
        new = "E:/Archive/batch-07/лист 1.pdf"
        out = compare("схема системы вентиляции лист", old, new, dataset="project")
        self.assertGreater(out["delta_old_minus_new"], 0.0)
        self.assertGreater(out["old"]["path_bonus"], out["new"]["path_bonus"])

    def test_route_is_reported(self):
        out = compare("схема системы вентиляции лист", "a/x.pdf", "b/x.pdf")
        self.assertEqual(out["route"], "project_ov2")
        self.assertIsNone(out["folder_filter"])


if __name__ == "__main__":
    unittest.main()
