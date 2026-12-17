import unittest
from unittest.mock import Mock

from audit_log import AuditError
from run_cost_summary import run_cost_summary


class RunCostSummaryTests(unittest.TestCase):
    def setUp(self):
        self.audit = Mock()
        self.audit.base = "/audit"
        self.audit.columns = {"run_reference": "Reference", "estimated_cost": "Cost",
                              "outcome": "Outcome"}

    def summary(self, rows):
        self.audit.graph.pages.return_value = iter({"fields": row} for row in rows)
        return run_cost_summary(self.audit, "04122026_1301")

    def test_sums_only_items_in_the_run_including_zero(self):
        result = self.summary([{"Reference": "04122026_1301_1", "Cost": 0.0036302, "Outcome": "Stopped"},
                               {"Reference": "04122026_1301_2", "Cost": 0, "Outcome": "Uncertain"},
                               {"Reference": "04122026_1302_1", "Cost": 5, "Outcome": "Success"}])
        self.assertEqual(result["items"], 2)
        self.assertEqual(result["estimated_ai_cost_usd"], 0.0036302)

    def test_unknown_or_pending_cost_prevents_a_complete_total(self):
        result = self.summary([{"Reference": "04122026_1301_1", "Cost": None, "Outcome": "Uncertain"},
                               {"Reference": "04122026_1301_2", "Cost": 0.01}])
        self.assertEqual(result["unknown_cost_items"], 1)
        self.assertEqual(result["pending_items"], 1)
        self.assertEqual(result["known_ai_cost_usd"], 0.01)
        self.assertIsNone(result["estimated_ai_cost_usd"])

    def test_invalid_missing_and_duplicate_values_fail_closed(self):
        for rows in ([], [{"Reference": "04122026_1301_1", "Cost": -1}],
                     [{"Reference": "04122026_1301_x", "Cost": 0}],
                     [{"Reference": "04122026_1301_1"}, {"Reference": "04122026_1301_1"}]):
            with self.subTest(rows=rows), self.assertRaises(AuditError):
                self.summary(rows)
        with self.assertRaises(AuditError):
            run_cost_summary(self.audit, "bad-prefix")

    def test_missing_sequence_does_not_report_complete_total(self):
        result = self.summary([{"Reference": "04122026_1301_1", "Cost": 1, "Outcome": "Success"},
                               {"Reference": "04122026_1301_3", "Cost": 2, "Outcome": "Success"}])
        self.assertEqual(result["missing_sequence_items"], 1)
        self.assertIsNone(result["estimated_ai_cost_usd"])


if __name__ == "__main__":
    unittest.main()
