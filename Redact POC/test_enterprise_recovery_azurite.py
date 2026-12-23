"""Opt-in Azurite tests of Enterprise worker recovery and marker-release verification."""

import json
import unittest
from unittest.mock import Mock

from azurite_enterprise_support import AzuriteEnterpriseCase
from enterprise_storage import EnterpriseStorageError, ReconciliationEvidence
from enterprise_worker import (
    EnterpriseWorkerError, process_work_message, quarantine_interrupted_claim, reconcile_job,
    release_enterprise_marker, verify_marker_release)


class AzuriteRecoveryTests(AzuriteEnterpriseCase):
    def setUp(self):
        super().setUp()
        self.coordination = Mock()
        self.job_id = self.add_job()
        self.content = json.dumps({"run_id": self.run_id, "job_id": self.job_id})

    def process(self, document, email=None):
        return process_work_message(self.store, self.content, coordination=self.coordination,
                                    process_document=document, process_email=email or Mock())

    def processor(self, status="success"):
        def run(claim, rules, lists):
            return {"status": status, "run_reference": f"E{claim.run_id}_{claim.job_id}"}
        return run

    def verifier(self, destination, status=None):
        def verify(run_id, job_id, observed):
            row = self.row(job_id)
            return ReconciliationEvidence(run_id, job_id, row.get("intent_id", ""), row.get("fence", 0),
                                          destination, status, "fictional-verifier")
        return verify

    def test_processed_message_records_intent_then_committed_result(self):
        seen = {}

        def document(claim, rules, lists):
            row = self.row(claim.job_id)
            seen.update(intent=row["intent"], state=row["state"])
            return self.processor()(claim, rules, lists)

        result = self.process(document)
        self.assertEqual(result["status"], "completed")
        self.assertEqual(seen, {"intent": "in_flight", "state": "claimed"})
        self.assertEqual(self.row(self.job_id)["intent"], "committed")
        self.assertEqual(self.process(document), {"status": "not_claimed"})

    def test_processor_failure_quarantines_in_azurite_and_blocks_redelivery(self):
        with self.assertRaisesRegex(RuntimeError, "fictional"):
            self.process(Mock(side_effect=RuntimeError("fictional failure")))
        row = self.row(self.job_id)
        self.assertEqual((row["state"], row["reconciliation_reason"], row["fence"], row["intent"]),
                         ("reconciliation", "processor_failure", 2, "in_flight"))
        self.assertEqual(self.process(Mock()), {"status": "not_claimed"})

    def test_interrupted_claim_stays_blocked_until_independent_evidence_arrives(self):
        claim = self.store.claim(self.run_id, self.job_id)
        self.store.begin_write_intent(claim)
        quarantine_interrupted_claim(self.store, run_id=self.run_id, job_id=self.job_id,
                                     coordination=self.coordination)
        self.assertEqual(self.row(self.job_id)["state"], "reconciliation")

        def failing_verifier(run_id, job_id, observed):
            raise RuntimeError("destination unreachable")

        with self.assertRaisesRegex(EnterpriseWorkerError, "stays blocked"):
            reconcile_job(self.store, run_id=self.run_id, job_id=self.job_id,
                          coordination=self.coordination, verifier=failing_verifier)
        with self.assertRaisesRegex(EnterpriseWorkerError, "not conclusive"):
            reconcile_job(self.store, run_id=self.run_id, job_id=self.job_id,
                          coordination=self.coordination, verifier=lambda *args: None)
        self.assertEqual(self.row(self.job_id)["state"], "reconciliation")
        self.assertEqual(reconcile_job(self.store, run_id=self.run_id, job_id=self.job_id,
                                       coordination=self.coordination,
                                       verifier=self.verifier("absent")), {"status": "pending"})
        retried = self.process(self.processor())
        self.assertEqual(retried["status"], "completed")
        self.assertEqual(self.row(self.job_id)["fence"], 4)

    def test_evidence_from_before_a_later_fence_is_rejected(self):
        claim = self.store.claim(self.run_id, self.job_id)
        self.store.begin_write_intent(claim)
        self.store.quarantine_uncertain_claim(self.run_id, self.job_id)
        stale = self.verifier("absent")(self.run_id, self.job_id, None)
        self.store.resolve_reconciliation(stale)
        again = self.store.claim(self.run_id, self.job_id)
        self.store.quarantine_failed_claim(again)
        with self.assertRaisesRegex(EnterpriseStorageError, "does not match"):
            self.store.resolve_reconciliation(stale)
        self.assertEqual(self.row(self.job_id)["state"], "reconciliation")

    def test_marker_is_released_only_after_every_job_is_verified(self):
        clear = Mock()
        with self.assertRaisesRegex(EnterpriseStorageError, "pending job blocks"):
            release_enterprise_marker(self.store, run_id=self.run_id, expected_job_count=1,
                                      coordination=self.coordination, clear_marker=clear)
        claim = self.store.claim(self.run_id, self.job_id)
        self.store.begin_write_intent(claim)
        self.store.quarantine_uncertain_claim(self.run_id, self.job_id)
        with self.assertRaisesRegex(EnterpriseStorageError, "reconciliation job blocks"):
            verify_marker_release(self.store, run_id=self.run_id, expected_job_count=1,
                                  coordination=self.coordination)
        reconcile_job(self.store, run_id=self.run_id, job_id=self.job_id, coordination=self.coordination,
                      verifier=self.verifier("complete", "success"))
        with self.assertRaisesRegex(EnterpriseStorageError, "does not match"):
            verify_marker_release(self.store, run_id=self.run_id, expected_job_count=2,
                                  coordination=self.coordination)
        clear.assert_not_called()
        result = release_enterprise_marker(self.store, run_id=self.run_id, expected_job_count=1,
                                           coordination=self.coordination, clear_marker=clear)
        self.assertEqual(result, {"status": "marker_cleared", "verified_jobs": 1})
        clear.assert_called_once_with(self.run_id)

    def test_marker_stays_set_when_a_job_changes_between_the_two_verifications(self):
        late = self.add_job()
        for job_id in (self.job_id, late):
            claim = self.store.claim(self.run_id, job_id)
            self.store.finish(claim, "completed", processing_status="success")
        # Reopen a job after the first verification by hooking the coordination check.
        calls = []

        def coordination_check(run_id):
            calls.append(run_id)
            if len(calls) == 2:
                row = self.row(late)
                changed = dict(row)
                changed.update(state="reconciliation", prior_state="completed",
                               reconciliation_reason="uncertain_write")
                self.store._replace(row, changed)

        self.coordination.verify_enterprise_worker.side_effect = coordination_check
        clear = Mock()
        with self.assertRaises(EnterpriseStorageError):
            release_enterprise_marker(self.store, run_id=self.run_id, expected_job_count=2,
                                      coordination=self.coordination, clear_marker=clear)
        clear.assert_not_called()


if __name__ == "__main__":
    unittest.main()
