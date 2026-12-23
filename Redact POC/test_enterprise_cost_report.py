import json
import unittest

import enterprise_cost_report as r

# Fictional prices and numbers only.
PRICES = {"source": "fictional test table v1", "currency": "XXX",
          "ai_input_price_per_million_tokens": 2.0,
          "ai_output_price_per_million_tokens": 8.0,
          "storage_price_per_10k_transactions": 0.5,
          "queue_price_per_10k_operations": 0.4,
          "hosting_cost_per_worker_hour": 1.0}

ASSUMPTIONS = {
    "files": 1000, "deadline_hours": 72,
    "ai_input_tokens_per_doc": 1000, "ai_output_tokens_per_doc": 100,
    "ai_input_price_per_million_tokens": 2.0, "ai_output_price_per_million_tokens": 8.0,
    "storage_transactions_per_doc": 20, "storage_price_per_10k_transactions": 0.5,
    "hosting_cost_per_worker_hour": 1.0, "docs_per_worker_hour": (100, 200),
    "retry_rate": (0.0, 0.1), "monitoring_cost_total": 5,
}


def records():
    out = []
    for f in ("a", "b"):
        out.append({"file_id": f, "category": "ai", "input_tokens": 1000, "output_tokens": 100, "calls": 1})
        out.append({"file_id": f, "category": "storage", "transactions": 20})
        out.append({"file_id": f, "category": "queue", "operations": 4})
        out.append({"file_id": f, "category": "hosting", "worker_hours": 0.01})
    out.append({"file_id": "b", "category": "ai", "input_tokens": 1000, "output_tokens": 100,
                "calls": 1, "retry": True})
    out.append({"category": "hosting", "worker_hours": 1})  # run-level overhead
    return out


def batches(n, files=400, hours=2.0, workers=2, failed=4, retry=8):
    return [{"files": files + i * 20, "failed": failed, "retry_attempts": retry,
             "elapsed_hours": hours, "workers": workers} for i in range(n)]


class ActualCostTests(unittest.TestCase):
    def test_totals_retries_and_per_file(self):
        a = r.actual_cost(records(), PRICES)
        self.assertAlmostEqual(a["by_category"]["ai"], 3 * 0.0028)
        self.assertAlmostEqual(a["by_category"]["storage"], 2 * 0.001)
        self.assertAlmostEqual(a["by_category"]["queue"], 2 * 0.00016)
        self.assertAlmostEqual(a["ai_retry_cost"], 0.0028)
        self.assertEqual(a["ai_retry_calls"], 1)
        self.assertEqual(a["files_observed"], 2)
        self.assertGreater(a["per_file"]["b"], a["per_file"]["a"])
        self.assertIn("not an invoice", a["label"])

    def test_price_table_required_and_cited(self):
        for bad in (None, {}, {**PRICES, "source": " "}):
            with self.assertRaises(r.ReportError):
                r.actual_cost(records(), bad)
        missing = dict(PRICES)
        del missing["queue_price_per_10k_operations"]
        with self.assertRaises(r.ReportError):
            r.actual_cost(records(), missing)

    def test_rejects_bad_records(self):
        for rec in ({"category": "gpu"}, {"category": "storage", "transactions": -1},
                    {"category": "queue", "operations": float("nan")},
                    {"category": "queue", "operations": True}):
            with self.assertRaises(r.ReportError):
                r.actual_cost([rec], PRICES)


class CompareTests(unittest.TestCase):
    def test_variance_and_labels(self):
        c = r.compare(records(), PRICES, ASSUMPTIONS)
        self.assertEqual(c["files_observed"], 2)
        ai = c["categories"]["ai"]
        # model AI per file 0.0028 (low) to 0.00308 (high); actual 0.0084 over 2 files
        self.assertFalse(ai["within_modelled_range"])
        self.assertGreater(ai["variance_vs_midpoint"], 0)
        self.assertTrue(c["categories"]["storage"]["within_modelled_range"])
        self.assertIsNone(c["categories"]["queue"]["modelled"])
        self.assertEqual(len(c["labels"]), 2)
        self.assertGreater(c["per_file"]["actual_mean"], 0)

    def test_requires_files_and_assumptions(self):
        with self.assertRaises(r.ReportError):
            r.compare([{"category": "hosting", "worker_hours": 1}], PRICES, ASSUMPTIONS)
        with self.assertRaises(Exception):
            r.compare(records(), PRICES, {"files": 10})


class PilotTests(unittest.TestCase):
    def test_refuses_small_samples(self):
        p = r.pilot_plan(batches(2))
        self.assertEqual(p["status"], "insufficient_data")
        self.assertNotIn("workers_for_goal", p)
        p = r.pilot_plan(batches(3, files=50))
        self.assertEqual(p["status"], "insufficient_data")

    def test_fewer_batches_widen_range(self):
        def width(n):
            p = r.pilot_plan(batches(n))
            t = p["throughput_files_per_worker_hour"]
            return (t["high"] - t["low"]) / t["mean"]
        self.assertGreater(width(3), width(12))

    def test_extrapolation_and_flags(self):
        p = r.pilot_plan(batches(6))
        w = p["workers_for_goal"]
        self.assertLessEqual(w["low"], w["high"])
        self.assertGreater(w["high"], 2)
        self.assertTrue(any("scaling is unproven" in f for f in p["flags"]))
        self.assertAlmostEqual(p["average_files_per_second_required"], 1.929, places=2)
        self.assertLess(p["failure_rate"]["low"], p["failure_rate"]["observed"])

    def test_noisy_throughput_refused(self):
        bs = [{"files": 1000, "failed": 0, "retry_attempts": 0, "elapsed_hours": h, "workers": 1}
              for h in (1, 50, 2)]
        self.assertEqual(r.pilot_plan(bs)["status"], "insufficient_data")

    def test_invalid_batches(self):
        with self.assertRaises(r.ReportError):
            r.pilot_plan([{"files": 10, "failed": 11, "retry_attempts": 0,
                           "elapsed_hours": 1, "workers": 1}])


class RenderTests(unittest.TestCase):
    def summary(self, pilot):
        s = {"usage_records": records(), "price_table": PRICES, "assumptions": ASSUMPTIONS}
        if pilot is not None:
            s["pilot_batches"] = pilot
        return s

    def test_text_and_json(self):
        text = r.render_report(self.summary(batches(2)))
        self.assertIn("UNPROVEN", text)
        self.assertIn("INSUFFICIENT DATA", text)
        self.assertIn("fictional test table v1", text)
        data = json.loads(r.render_report(self.summary(batches(6)), "json"))
        self.assertEqual(data["pilot"]["status"], "ok_with_flags")

    def test_rejects_bad_format_and_missing(self):
        with self.assertRaises(r.ReportError):
            r.render_report(self.summary(None), "xml")
        with self.assertRaises(r.ReportError):
            r.render_report({"usage_records": []})


if __name__ == "__main__":
    unittest.main()
