"""Opt-in Azurite tests of Enterprise job claim, fence, intent and conditional-write behaviour."""

import json
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor

from azure.core import MatchConditions
from azure.core.exceptions import ResourceModifiedError
from azure.data.tables import UpdateMode

from azurite_enterprise_support import (
    QUEUE_PORT, AzuriteEnterpriseCase, document_source)
from enterprise_storage import (
    EnterpriseStorageError, ReconciliationEvidence, decode_work_message)


class AzuriteStorageTests(AzuriteEnterpriseCase):
    def evidence(self, job_id, **changes):
        row = self.row(job_id)
        values = dict(run_id=self.run_id, job_id=job_id, intent_id=row.get("intent_id", ""),
                      fence=row.get("fence", 0), destination="absent", processing_status=None,
                      verified_by="fictional-verifier")
        values.update(changes)
        return ReconciliationEvidence(**values)

    def test_create_is_idempotent_and_conflicting_metadata_forces_reconciliation(self):
        job_id = self.add_job()
        same = self.store.create_job(self.run_id, "document", "101", document_source(101), self.digest)
        self.assertEqual(same, job_id)
        changed = {**document_source(101), "content_etag": "v9"}
        with self.assertRaisesRegex(EnterpriseStorageError, "Conflicting"):
            self.store.create_job(self.run_id, "document", "101", changed, self.digest)
        self.assertEqual(self.store.observe_job(self.run_id, job_id)["reconciliation"],
                         {"prior_state": "pending", "reason": "metadata_conflict"})
        self.assertIsNone(self.store.claim(self.run_id, job_id))

    def test_concurrent_claims_have_exactly_one_winner(self):
        job_id = self.add_job()
        workers = 8
        barrier = threading.Barrier(workers)

        def attempt():
            store = self.other_store()
            barrier.wait(timeout=10)
            return store.claim(self.run_id, job_id)

        with ThreadPoolExecutor(max_workers=workers) as executor:
            results = [future.result(timeout=30) for future in [executor.submit(attempt) for _ in range(workers)]]
        winners = [claim for claim in results if claim is not None]
        self.assertEqual(len(winners), 1)
        row = self.row(job_id)
        self.assertEqual((row["state"], row["fence"], row["claim_token"]),
                         ("claimed", 1, winners[0].token))
        self.assertEqual(winners[0].fence, 1)

    def test_claims_that_read_the_same_version_conflict_in_azurite(self):
        job_id = self.add_job()
        barrier = threading.Barrier(2)
        stores = [self.other_store(barrier), self.other_store(barrier)]
        with ThreadPoolExecutor(max_workers=2) as executor:
            results = [future.result(timeout=30)
                       for future in [executor.submit(store.claim, self.run_id, job_id) for store in stores]]
        self.assertEqual(sum(claim is not None for claim in results), 1)
        self.assertEqual(self.row(job_id)["fence"], 1)

    def test_stale_etag_replace_is_rejected_with_precondition_failed(self):
        job_id = self.add_job()
        stale = self.row(job_id)
        self.assertIsNotNone(self.store.claim(self.run_id, job_id))
        updated = dict(stale)
        updated["state"] = "completed"
        with self.assertRaises(ResourceModifiedError) as raised:
            self.table.update_entity(entity=updated, mode=UpdateMode.REPLACE,
                                     etag=stale.metadata["etag"],
                                     match_condition=MatchConditions.IfNotModified)
        self.assertEqual(raised.exception.status_code, 412)
        self.assertEqual(self.row(job_id)["state"], "claimed")

    def test_every_transition_changes_the_etag_and_integers_round_trip(self):
        job_id = self.add_job()
        etags = [self.row(job_id).metadata["etag"]]
        claim = self.store.claim(self.run_id, job_id)
        etags.append(self.row(job_id).metadata["etag"])
        self.store.begin_write_intent(claim)
        etags.append(self.row(job_id).metadata["etag"])
        self.store.finish(claim, "completed", processing_status="success")
        etags.append(self.row(job_id).metadata["etag"])
        self.assertEqual(len(set(etags)), 4)
        row = self.row(job_id)
        self.assertIs(type(row["fence"]), int)
        self.assertEqual((row["state"], row["intent"], row["processing_status"]),
                         ("completed", "committed", "success"))
        self.store.verify_finished(self.run_id, job_id, outcome="completed", processing_status="success")
        self.assertEqual(self.store.verify_settled(self.run_id, job_id),
                         {"state": "completed", "processing_status": "success"})

    def test_write_intent_is_single_use_and_blocks_settlement_until_finished(self):
        job_id = self.add_job()
        claim = self.store.claim(self.run_id, job_id)
        intent_id = self.store.begin_write_intent(claim)
        self.assertEqual(self.row(job_id)["intent_id"], intent_id)
        with self.assertRaisesRegex(EnterpriseStorageError, "no longer valid"):
            self.store.begin_write_intent(claim)
        with self.assertRaisesRegex(EnterpriseStorageError, "not settled"):
            self.store.verify_settled(self.run_id, job_id)
        self.assertEqual(self.row(job_id)["intent"], "in_flight")

    def test_quarantine_fences_out_the_old_claim_and_blocks_retry(self):
        job_id = self.add_job()
        claim = self.store.claim(self.run_id, job_id)
        self.store.begin_write_intent(claim)
        self.store.quarantine_uncertain_claim(self.run_id, job_id)
        row = self.row(job_id)
        self.assertEqual((row["state"], row["fence"], row["claim_token"], row["reconciliation_reason"]),
                         ("reconciliation", 2, "", "interrupted_claim"))
        for stale_action in (lambda: self.store.finish(claim, "completed", processing_status="success"),
                             lambda: self.store.begin_write_intent(claim),
                             lambda: self.store.quarantine_failed_claim(claim)):
            with self.assertRaisesRegex(EnterpriseStorageError, "no longer valid"):
                stale_action()
        self.assertIsNone(self.store.claim(self.run_id, job_id))
        with self.assertRaisesRegex(EnterpriseStorageError, "Only a claimed job"):
            self.store.quarantine_uncertain_claim(self.run_id, job_id)
        self.assertEqual(self.row(job_id)["fence"], 2)

    def test_absent_evidence_reopens_job_with_a_new_fence_and_old_holder_stays_rejected(self):
        job_id = self.add_job()
        old = self.store.claim(self.run_id, job_id)
        self.store.begin_write_intent(old)
        self.store.quarantine_uncertain_claim(self.run_id, job_id, reason="uncertain_write")
        self.assertEqual(self.store.resolve_reconciliation(self.evidence(job_id)), "pending")
        new = self.store.claim(self.run_id, job_id)
        self.assertEqual((old.fence, new.fence), (1, 4))
        with self.assertRaisesRegex(EnterpriseStorageError, "no longer valid"):
            self.store.finish(old, "completed", processing_status="success")
        self.store.finish(new, "completed", processing_status="success")
        self.assertEqual(self.store.observe_job(self.run_id, job_id)["processing_status"], "success")

    def test_complete_evidence_settles_and_mismatched_evidence_stays_blocked(self):
        job_id = self.add_job()
        claim = self.store.claim(self.run_id, job_id)
        self.store.begin_write_intent(claim)
        self.store.quarantine_failed_claim(claim, reason="processor_failure")
        for bad in (self.evidence(job_id, fence=1), self.evidence(job_id, intent_id="0" * 32),
                    self.evidence(job_id, verified_by=" "),
                    self.evidence(job_id, destination="unknown"),
                    self.evidence(job_id, destination="absent", processing_status="success"),
                    self.evidence(job_id, destination="complete", processing_status="bogus")):
            with self.assertRaises(EnterpriseStorageError):
                self.store.resolve_reconciliation(bad)
            self.assertEqual(self.row(job_id)["state"], "reconciliation")
        self.assertEqual(self.store.resolve_reconciliation(
            self.evidence(job_id, destination="complete", processing_status="uncertain")), "held")
        self.assertEqual(self.store.verify_settled(self.run_id, job_id),
                         {"state": "held", "processing_status": "uncertain"})

    def test_metadata_conflict_cannot_be_resolved_by_destination_evidence(self):
        job_id = self.add_job()
        with self.assertRaises(EnterpriseStorageError):
            self.store.create_job(self.run_id, "document", "101",
                                  {**document_source(101), "name": "other.txt"}, self.digest)
        with self.assertRaisesRegex(EnterpriseStorageError, "cannot be resolved"):
            self.store.resolve_reconciliation(self.evidence(job_id))

    def test_finish_racing_quarantine_has_one_winner_and_a_consistent_record(self):
        job_id = self.add_job()
        claim = self.store.claim(self.run_id, job_id)
        self.store.begin_write_intent(claim)
        barrier = threading.Barrier(2)
        finisher = self.other_store(barrier)
        quarantiner = self.other_store(barrier)

        def finish():
            try:
                finisher.finish(claim, "completed", processing_status="success")
            except EnterpriseStorageError:
                return False
            return True

        def quarantine():
            try:
                quarantiner.quarantine_uncertain_claim(self.run_id, job_id, reason="uncertain_write")
            except EnterpriseStorageError:
                return False
            return True

        with ThreadPoolExecutor(max_workers=2) as executor:
            finished, quarantined = [f.result(timeout=30)
                                     for f in (executor.submit(finish), executor.submit(quarantine))]
        self.assertNotEqual(finished, quarantined)
        row = self.row(job_id)
        if finished:
            self.assertEqual((row["state"], row["intent"], row["fence"]), ("completed", "committed", 1))
        else:
            self.assertEqual((row["state"], row["fence"]), ("reconciliation", 2))

    def test_inventory_and_marker_verification_require_every_job_to_be_committed(self):
        first, second = self.add_job(), self.add_job()
        claim = self.store.claim(self.run_id, first)
        self.store.begin_write_intent(claim)
        self.assertEqual(self.store.observe_run_inventory(self.run_id)["state_counts"],
                         {"pending": 1, "claimed": 1, "completed": 0, "held": 0, "reconciliation": 0})
        with self.assertRaisesRegex(EnterpriseStorageError, "claimed job blocks"):
            self.store.verify_run_reconciled(self.run_id, expected_job_count=2)
        self.store.finish(claim, "completed", processing_status="success")
        with self.assertRaisesRegex(EnterpriseStorageError, "pending job blocks"):
            self.store.verify_run_reconciled(self.run_id, expected_job_count=2)
        other = self.store.claim(self.run_id, second)
        self.store.finish(other, "held", processing_status="uncertain")
        with self.assertRaisesRegex(EnterpriseStorageError, "does not match"):
            self.store.verify_run_reconciled(self.run_id, expected_job_count=3)
        self.assertEqual(self.store.verify_run_reconciled(self.run_id, expected_job_count=2),
                         {"verified_jobs": 2})

    def test_terminal_job_without_a_recorded_result_does_not_verify(self):
        job_id = self.add_job()
        claim = self.store.claim(self.run_id, job_id)
        self.store.finish(claim, "completed")
        self.assertEqual(self.store.observe_run_inventory(self.run_id)["terminal_without_processing_status"], 1)
        with self.assertRaisesRegex(EnterpriseStorageError, "lacks a verified commit"):
            self.store.verify_run_reconciled(self.run_id, expected_job_count=1)

    @unittest.skipUnless(QUEUE_PORT is not None, "Set AZURITE_QUEUE_TEST_PORT for queue checks")
    def test_publish_sends_a_decodable_message_and_does_not_change_the_job(self):
        job_id = self.add_job()
        before = self.row(job_id).metadata["etag"]
        self.store.publish(self.run_id, job_id)
        messages = list(self.queue.receive_messages(max_messages=5))
        self.assertEqual([decode_work_message(message.content) for message in messages],
                         [(self.run_id, job_id)])
        self.assertEqual(json.loads(messages[0].content), {"run_id": self.run_id, "job_id": job_id})
        self.assertEqual(self.row(job_id).metadata["etag"], before)
        claim = self.store.claim(self.run_id, job_id)
        with self.assertRaisesRegex(EnterpriseStorageError, "Only pending"):
            self.store.publish(self.run_id, job_id)
        self.assertEqual(claim.fence, 1)


if __name__ == "__main__":
    unittest.main()
