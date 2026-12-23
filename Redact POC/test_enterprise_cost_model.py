import unittest

from enterprise_cost_model import AssumptionError, LABEL, estimate

# Fictional placeholder numbers purely for arithmetic tests; not real prices.
BASE = dict(
    files=1000, deadline_hours=10,
    ai_input_tokens_per_doc=1000, ai_output_tokens_per_doc=100,
    ai_input_price_per_million_tokens=2.0, ai_output_price_per_million_tokens=10.0,
    storage_transactions_per_doc=10, storage_price_per_10k_transactions=1.0,
    hosting_cost_per_worker_hour=1.0, docs_per_worker_hour=50,
    retry_rate=0.0, monitoring_cost_total=5.0,
)


class CostModelTests(unittest.TestCase):
    def test_point_estimate_arithmetic(self):
        r = estimate(BASE)
        g = r["ranges"]
        self.assertEqual(r["label"], LABEL)
        self.assertAlmostEqual(g["ai"]["low"], 3.0)         # 1000*(1000*2+100*10)/1e6
        self.assertAlmostEqual(g["storage"]["low"], 1.0)
        self.assertAlmostEqual(g["hosting"]["low"], 20.0)   # 1000/50 worker-hours
        self.assertEqual(g["workers_needed"]["low"], 2)     # 1000/(50*10)
        self.assertAlmostEqual(g["total"]["low"], 29.0)

    def test_range_with_retries(self):
        r = estimate({**BASE, "retry_rate": (0.0, 0.5)})["ranges"]
        self.assertAlmostEqual(r["ai"]["high"], 4.5)
        self.assertLess(r["total"]["low"], r["total"]["high"])

    def test_missing_assumption_rejected(self):
        bad = dict(BASE)
        del bad["ai_input_price_per_million_tokens"]
        with self.assertRaises(AssumptionError):
            estimate(bad)
        with self.assertRaises(AssumptionError):
            estimate({**BASE, "docs_per_worker_hour": 0})
        with self.assertRaises(AssumptionError):
            estimate({**BASE, "retry_rate": (0.5, 0.1)})


if __name__ == "__main__":
    unittest.main()
