import unittest

from enterprise_monitoring import RetentionPolicy, retention_decisions, status_summary

NOW = 100000


class MonitoringTests(unittest.TestCase):
    def test_summary_stuck_and_eta(self):
        items = [
            {"item_id": "a", "state": "succeeded", "updated_at": NOW - 60},
            {"item_id": "b", "state": "failed", "updated_at": NOW - 120},
            {"item_id": "c", "state": "processing", "updated_at": NOW - 5000},
            {"item_id": "d", "state": "queued", "updated_at": NOW - 10},
        ]
        s = status_summary(items, NOW, 1800, total_expected=10)
        self.assertEqual(s["stuck"], ["c"])
        self.assertEqual(s["remaining"], 8)
        self.assertAlmostEqual(s["eta_hours"], 4.0)

    def test_reconciliation_is_stuck_immediately_and_hides_eta(self):
        items = [
            {"item_id": "a", "state": "succeeded", "updated_at": NOW},
            {"item_id": "b", "state": "reconciliation", "updated_at": NOW},
        ]
        s = status_summary(items, NOW, 1800)
        self.assertEqual((s["stuck"], s["blocked"], s["remaining"]), (["b"], ["b"], 1))
        self.assertIsNone(s["eta_hours"])

    def test_eta_unknown_without_throughput(self):
        s = status_summary([{"item_id": "a", "state": "queued", "updated_at": NOW}], NOW, 10)
        self.assertIsNone(s["eta_hours"])

    def test_streaming_input_unknown_age_and_capped_lists(self):
        items = ({"item_id": f"i{n}", "state": "claimed",
                  "updated_at": float("-inf") if n % 2 else NOW} for n in range(10))
        s = status_summary(items, NOW, 60, max_listed=2)
        self.assertEqual((s["stuck_count"], len(s["stuck"]), s["blocked_count"]), (5, 2, 0))

    def test_retention(self):
        arts = [
            {"name": "old", "kind": "manifest", "created_at": NOW - 10 * 86400},
            {"name": "new", "kind": "manifest", "created_at": NOW - 86400},
            {"name": "held", "kind": "manifest", "created_at": NOW - 10 * 86400},
            {"name": "odd", "kind": "unknown", "created_at": 0},
        ]
        pol = RetentionPolicy({"manifest": 5})
        delete, keep = retention_decisions(arts, pol, NOW, True, legal_holds=["held"])
        self.assertEqual(delete, ["old"])
        self.assertEqual(sorted(keep), ["held", "new", "odd"])
        delete, _ = retention_decisions(arts, pol, NOW, False)
        self.assertEqual(delete, [])


if __name__ == "__main__":
    unittest.main()
