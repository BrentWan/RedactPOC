import unittest

import enterprise_batch_gate as gate


def good(**over):
    metrics = {
        "files_attempted": 1000, "succeeded": 800, "to_be_checked": 100, "uncertain": 80,
        "stopped": 15, "failed": 5, "unfinished": 0, "retry_attempts": 30,
        "reconciliation_blocked": 0, "audit_mismatches": 0, "dead_lettered": 0,
        "throttled_requests": 2, "total_requests": 5000,
        "cost_per_file_actual": 0.05, "cost_per_file_modelled_high": 0.06,
        "throughput_per_worker_hour": 90.0, "modelled_throughput_per_worker_hour": 100.0,
        "oldest_queue_age_seconds": 120,
        "completion_verified": True, "marker_release_verified": True,
        "audit_reconciled": True, "uncertain_reviewed": True, "rule_snapshot_recorded": True,
    }
    metrics.update(over)
    return metrics


def codes(result):
    return {r.code for r in result.reasons}


class BatchGateTests(unittest.TestCase):
    def test_clean_batch_goes(self):
        result = gate.evaluate_batch(good(), 1)
        self.assertEqual(result.verdict, gate.GO)
        self.assertEqual(result.reasons, ())

    def test_blocked_job_never_goes(self):
        for phase in (1, 2, 3, 4):
            result = gate.evaluate_batch(good(reconciliation_blocked=1), phase)
            self.assertNotEqual(result.verdict, gate.GO)
            self.assertIn("reconciliation_blocked", codes(result))

    def test_missing_or_malformed_fails_closed(self):
        for name in good():
            metrics = good()
            del metrics[name]
            self.assertNotEqual(gate.evaluate_batch(metrics, 1).verdict, gate.GO, name)
        for value in (None, -1, float("nan"), "5", True):
            self.assertNotEqual(gate.evaluate_batch(good(failed=value), 1).verdict, gate.GO)
        self.assertNotEqual(gate.evaluate_batch(None, 1).verdict, gate.GO)
        self.assertNotEqual(gate.evaluate_batch(good(completion_verified="yes"), 1).verdict, gate.GO)

    def test_inconsistent_counts_hold(self):
        result = gate.evaluate_batch(good(succeeded=700), 1)
        self.assertEqual(result.verdict, gate.HOLD)
        self.assertIn("counts_inconsistent", codes(result))

    def test_failure_rate_hold_then_stop(self):
        hold = gate.evaluate_batch(good(failed=25, succeeded=780), 1)
        self.assertEqual(hold.verdict, gate.HOLD)
        stop = gate.evaluate_batch(good(failed=120, succeeded=685), 1)
        self.assertEqual(stop.verdict, gate.STOP)

    def test_small_sample_holds_not_stops(self):
        m = good(files_attempted=10, succeeded=0, to_be_checked=0, uncertain=0, stopped=0,
                 failed=10, retry_attempts=0)
        self.assertEqual(gate.evaluate_batch(m, 1).verdict, gate.HOLD)

    def test_later_phases_are_stricter(self):
        m = good(failed=15, succeeded=790)
        self.assertEqual(gate.evaluate_batch(m, 1).verdict, gate.GO)
        self.assertEqual(gate.evaluate_batch(m, 4).verdict, gate.HOLD)

    def test_uncertain_rise_versus_previous_batch(self):
        m = good(uncertain=140, succeeded=740, previous_uncertain_rate=0.05)
        result = gate.evaluate_batch(m, 1)
        self.assertEqual(result.verdict, gate.HOLD)
        self.assertIn("uncertain_rate_rise", codes(result))

    def test_audit_mismatch_stops(self):
        self.assertEqual(gate.evaluate_batch(good(audit_mismatches=1), 1).verdict, gate.STOP)

    def test_cost_throughput_queue_and_throttle(self):
        self.assertEqual(gate.evaluate_batch(good(cost_per_file_actual=0.07), 1).verdict, gate.HOLD)
        self.assertEqual(gate.evaluate_batch(good(cost_per_file_actual=0.10), 1).verdict, gate.STOP)
        self.assertEqual(gate.evaluate_batch(good(throughput_per_worker_hour=60), 1).verdict, gate.HOLD)
        self.assertEqual(gate.evaluate_batch(good(throughput_per_worker_hour=10), 1).verdict, gate.STOP)
        self.assertEqual(gate.evaluate_batch(good(oldest_queue_age_seconds=7200), 1).verdict, gate.HOLD)
        self.assertEqual(gate.evaluate_batch(good(throttled_requests=400), 1).verdict, gate.STOP)

    def test_unverified_checks_hold(self):
        for name in ("completion_verified", "marker_release_verified", "audit_reconciled",
                     "uncertain_reviewed", "rule_snapshot_recorded"):
            result = gate.evaluate_batch(good(**{name: False}), 1)
            self.assertEqual(result.verdict, gate.HOLD)
            self.assertIn(name, codes(result))

    def test_zero_modelled_values_fail_closed(self):
        self.assertNotEqual(gate.evaluate_batch(good(cost_per_file_modelled_high=0), 1).verdict, gate.GO)
        self.assertNotEqual(
            gate.evaluate_batch(good(modelled_throughput_per_worker_hour=0), 1).verdict, gate.GO)

    def test_threshold_overrides_validated(self):
        relaxed = gate.evaluate_batch(good(failed=25, succeeded=780), 1,
                                      {"failure_rate": (0.05, 0.2)})
        self.assertEqual(relaxed.verdict, gate.GO)
        for bad in ({"nope": (1, 2)}, {"failure_rate": (0.5, 0.1)}, {"failure_rate": (-1, 2)},
                    {"failure_rate": 0.1}, {"throughput_fraction": (0.3, 0.7)}):
            with self.assertRaises(gate.GateConfigError):
                gate.evaluate_batch(good(), 1, bad)
        with self.assertRaises(gate.GateConfigError):
            gate.evaluate_batch(good(), 5)

    def test_result_is_serialisable_without_extra_data(self):
        out = gate.evaluate_batch(good(reconciliation_blocked=2), 1).to_dict()
        self.assertEqual(set(out), {"verdict", "note", "rates", "reasons"})


if __name__ == "__main__":
    unittest.main()
