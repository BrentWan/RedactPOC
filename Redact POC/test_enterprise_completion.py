import unittest

from enterprise_completion import CompletionReport, accumulate_completion, verify_completion


class CompletionTests(unittest.TestCase):
    def test_all_terminal_is_complete(self):
        r = verify_completion(["a", "b"], [("a", "succeeded"), ("b", "failed")])
        self.assertTrue(r.verified_complete)
        self.assertEqual(r.state_counts, {"succeeded": 1, "failed": 1})

    def test_missing_and_stuck(self):
        r = verify_completion(["a", "b", "c"], [("a", "succeeded"), ("b", "processing")])
        self.assertEqual(r.missing, ["c"])
        self.assertEqual(r.stuck, ["b"])
        self.assertFalse(r.verified_complete)

    def test_duplicates_and_conflicts(self):
        r = verify_completion(
            ["a", "b"],
            [("a", "succeeded"), ("a", "succeeded"), ("b", "succeeded"), ("b", "failed")])
        self.assertEqual(r.duplicates, ["a", "b"])
        self.assertEqual(r.conflicting, ["b"])
        self.assertFalse(r.verified_complete)

    def test_reconciliation_is_blocked_even_beside_a_terminal_outcome(self):
        r = verify_completion(["a"], [("a", "succeeded"), ("a", "reconciliation")])
        self.assertEqual(r.blocked, ["a"])
        self.assertFalse(r.verified_complete)
        r = verify_completion(["a"], [("a", "reconciliation")])
        self.assertEqual((r.blocked, r.stuck, r.terminal), (["a"], ["a"], 0))

    def test_slices_accumulate_and_cap_listed_ids_but_not_counts(self):
        report = CompletionReport(max_listed=2)
        accumulate_completion(report, ["a", "b", "c"], [])
        accumulate_completion(report, ["d"], [("d", "reconciliation"), ("z", "failed")])
        self.assertEqual((report.discovered, report.missing, report.counts["missing"]), (4, ["a", "b"], 3))
        self.assertEqual((report.blocked, report.unexpected), (["d"], ["z"]))
        self.assertTrue(report.to_dict()["truncated"])
        self.assertFalse(report.verified_complete)

    def test_unexpected_blocks_and_empty_is_not_complete(self):
        r = verify_completion(["a"], [("a", "skipped"), ("z", "succeeded")])
        self.assertEqual(r.unexpected, ["z"])
        self.assertFalse(r.verified_complete)
        self.assertFalse(verify_completion([], []).verified_complete)


if __name__ == "__main__":
    unittest.main()
