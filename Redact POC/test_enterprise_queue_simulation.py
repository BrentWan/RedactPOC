import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from enterprise_queue_simulation import SimulationError, SyntheticQueue


class SyntheticQueueTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.path = Path(self.directory.name) / "synthetic.sqlite"
        self.now = 100.0
        self.queue = SyntheticQueue(self.path, clock=lambda: self.now)
        self.rules = [{"rule": "synthetic"}]
        self.references = {"staff": ["fictional"]}
        self.queue.create_run("run-1", rules=self.rules, reference_lists=self.references)

    def test_snapshot_is_fixed_after_restart(self):
        self.rules[0]["rule"] = "changed"
        self.references["staff"].append("different")
        reopened = SyntheticQueue(self.path, clock=lambda: self.now)
        self.assertEqual(reopened.snapshot("run-1"), {
            "rules": [{"rule": "synthetic"}], "reference_lists": {"staff": ["fictional"]},
        })
        with self.assertRaisesRegex(SimulationError, "already exists"):
            reopened.create_run("run-1", rules=[], reference_lists={})

    def test_rediscovery_is_idempotent_but_changed_version_is_held_back(self):
        self.queue.add_job("run-1", "document", "doc-1", "v1")
        self.queue.add_job("run-1", "document", "doc-1", "v1")
        with self.assertRaisesRegex(SimulationError, "version changed"):
            self.queue.add_job("run-1", "document", "doc-1", "v2")
        self.assertEqual(self.queue.counts("run-1"), {"reconciliation": 1})
        self.assertIsNone(self.queue.claim("run-1", lease_seconds=10))

    def test_version_change_invalidates_an_existing_claim(self):
        self.queue.add_job("run-1", "document", "doc-1", "v1")
        claim = self.queue.claim("run-1", lease_seconds=10)
        with self.assertRaisesRegex(SimulationError, "version changed"):
            self.queue.add_job("run-1", "document", "doc-1", "v2")
        with self.assertRaisesRegex(SimulationError, "no longer valid"):
            self.queue.finish(claim, "completed")
        self.assertEqual(self.queue.counts("run-1"), {"reconciliation": 1})

    def test_expired_claim_is_not_automatically_retried_and_stale_worker_is_rejected(self):
        self.queue.add_job("run-1", "email", "email-1", "v1")
        original = self.queue.claim("run-1", lease_seconds=10)
        self.now = 110.0
        with self.assertRaisesRegex(SimulationError, "expired"):
            self.queue.finish(original, "completed")
        reopened = SyntheticQueue(self.path, clock=lambda: self.now)
        self.assertEqual(reopened.recover_expired("run-1"), 1)
        self.assertIsNone(reopened.claim("run-1", lease_seconds=10))
        self.assertEqual(reopened.counts("run-1"), {"reconciliation": 1})
        reopened.requeue_after_reconciliation("run-1", original.job_id)
        replacement = reopened.claim("run-1", lease_seconds=10)
        with self.assertRaisesRegex(SimulationError, "no longer valid"):
            reopened.finish(original, "completed")
        reopened.finish(replacement, "held")
        self.assertEqual(reopened.counts("run-1"), {"held": 1})

    def test_500_synthetic_document_and_email_jobs_are_claimed_once(self):
        for number in range(500):
            kind = "document" if number % 2 == 0 else "email"
            self.queue.add_job("run-1", kind, f"source-{number}", "v1")
        started = threading.Barrier(8)

        def worker(_):
            queue = SyntheticQueue(self.path, clock=lambda: self.now)
            started.wait(timeout=10)
            results = []
            while True:
                claim = queue.claim("run-1", lease_seconds=60)
                if claim is None:
                    return results
                results.append((claim.kind, claim.source_id))
                queue.finish(claim, "held" if claim.kind == "email" else "completed")

        with ThreadPoolExecutor(max_workers=8) as executor:
            claims = [item for result in executor.map(worker, range(8)) for item in result]
        self.assertEqual(len(claims), 500)
        self.assertEqual(len(set(claims)), 500)
        self.assertEqual(self.queue.counts("run-1"), {"completed": 250, "held": 250})

    def test_invalid_claims_and_requeue_requests_fail_closed(self):
        self.queue.add_job("run-1", "document", "doc-1", "v1")
        for seconds in (0, -1, float("nan"), True):
            with self.subTest(seconds=seconds), self.assertRaises(SimulationError):
                self.queue.claim("run-1", lease_seconds=seconds)
        claim = self.queue.claim("run-1", lease_seconds=10)
        with self.assertRaises(SimulationError):
            self.queue.requeue_after_reconciliation("run-1", claim.job_id)
        with self.assertRaises(SimulationError):
            self.queue.finish(claim, "success")
        self.assertEqual(self.queue.counts("run-1"), {"claimed": 1})


if __name__ == "__main__":
    unittest.main()
