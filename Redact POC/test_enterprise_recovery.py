import json
import unittest
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import Mock

from azure.core.exceptions import AzureError

from enterprise_storage import (RESOLVABLE_STATUSES, EnterpriseStorage, EnterpriseStorageError,
                                ReconciliationEvidence)
from enterprise_sweeper import sweep_stale_claims
from enterprise_verifier import DestinationVerifier, expected_email_name
from enterprise_worker import (HELD_STATUSES, EnterpriseWorkerError, process_work_message,
                               quarantine_interrupted_claim, reconcile_job,
                               release_enterprise_marker, settle_duplicate_delivery,
                               verify_marker_release)
from run_poc import snapshot
from test_enterprise_storage import EMAIL, RUN, SOURCE, FakeContainer, FakeQueue, FakeTable
from test_run_poc import FakeReader

QUIET = 300


class PagedRows:
    """Adds the SDK pager surface to FakeTable's plain iterator."""

    def __init__(self, rows):
        self.rows = list(rows)
        self.continuation_token = None

    def __iter__(self):
        return iter(self.rows)

    def by_page(self, continuation_token=None):
        return _OnePage(self)


class _OnePage:
    def __init__(self, pager):
        self._pager = pager
        self.continuation_token = None

    def __iter__(self):
        return self

    def __next__(self):
        if self._pager is None:
            raise StopIteration
        rows, self._pager = self._pager.rows, None
        return rows


class RecoveryTests(unittest.TestCase):
    def setUp(self):
        self.table = FakeTable()
        plain = self.table.query_entities
        self.table.query_entities = lambda *args, **kwargs: PagedRows(plain(*args, **kwargs))
        self.now = datetime(2026, 1, 1, tzinfo=timezone.utc)
        self.store = EnterpriseStorage(self.table, FakeQueue(), FakeContainer(), clock=lambda: self.now)
        self.digest = self.store.write_snapshot(RUN, snapshot(FakeReader())[3])
        self.coordination = Mock()
        self.document = Mock()
        self.email = Mock()
        self.job_id = self.store.create_job(RUN, "document", "42", SOURCE, self.digest)
        self.content = json.dumps({"run_id": RUN, "job_id": self.job_id})

    def row(self, job_id=None):
        job_id = job_id or self.job_id
        return self.table.rows[(f"{RUN}-{job_id[:2]}", job_id)][0]

    def run_message(self):
        return process_work_message(self.store, self.content, coordination=self.coordination,
                                    process_document=self.document, process_email=self.email)

    def evidence(self, **changes):
        row = self.row()
        values = dict(run_id=RUN, job_id=self.job_id, intent_id=row.get("intent_id", ""),
                      fence=row.get("fence", 0), destination="absent", processing_status=None,
                      verified_by="fictional-verifier")
        values.update(changes)
        return ReconciliationEvidence(**values)

    def interrupted(self):
        """A claim that recorded write intent and then vanished (crash or lost response)."""
        claim = self.store.claim(RUN, self.job_id)
        self.store.begin_write_intent(claim)
        return claim

    def delivery(self):
        return SimpleNamespace(id="queue-id", pop_receipt="receipt", content=self.content)

    def test_status_sets_stay_aligned(self):
        self.assertEqual(RESOLVABLE_STATUSES, HELD_STATUSES | {"success"})

    def test_intent_is_durable_before_processor_runs_and_committed_on_finish(self):
        seen = {}

        def processor(claim, rules, lists):
            row = self.row()
            seen.update(state=row["state"], intent=row["intent"], fence=row["fence"],
                        claim_fence=claim.fence)
            return {"status": "success", "run_reference": f"E{RUN}_{self.job_id}"}

        self.document.side_effect = processor
        self.assertEqual(self.run_message()["status"], "completed")
        self.assertEqual(seen, {"state": "claimed", "intent": "in_flight", "fence": 1, "claim_fence": 1})
        self.assertEqual(self.row()["intent"], "committed")
        self.assertEqual(self.store.verify_settled(RUN, self.job_id),
                         {"state": "completed", "processing_status": "success"})

    def test_intent_write_failure_quarantines_and_never_processes(self):
        original = self.store.begin_write_intent
        self.store.begin_write_intent = Mock(side_effect=AzureError("table unavailable"))
        with self.assertRaises(AzureError):
            self.run_message()
        self.store.begin_write_intent = original
        self.document.assert_not_called()
        self.assertEqual(self.store.observe_job(RUN, self.job_id)["reconciliation"],
                         {"prior_state": "claimed", "reason": "intent_failure"})
        self.assertIsNone(self.store.claim(RUN, self.job_id))

    def test_intent_cannot_be_recorded_twice_or_by_a_stale_claim(self):
        claim = self.interrupted()
        with self.assertRaises(EnterpriseStorageError):
            self.store.begin_write_intent(claim)
        self.store.quarantine_uncertain_claim(RUN, self.job_id)
        with self.assertRaises(EnterpriseStorageError):
            self.store.begin_write_intent(claim)

    def test_fenced_out_holder_cannot_finish_or_quarantine(self):
        claim = self.interrupted()
        self.store.quarantine_uncertain_claim(RUN, self.job_id)
        with self.assertRaises(EnterpriseStorageError):
            self.store.finish(claim, "completed", processing_status="success")
        with self.assertRaises(EnterpriseStorageError):
            self.store.quarantine_failed_claim(claim)
        row = self.row()
        self.assertEqual((row["state"], row["claim_token"], row["intent"]),
                         ("reconciliation", "", "in_flight"))

    def test_fence_rejects_reused_token_with_stale_fence(self):
        claim = self.store.claim(RUN, self.job_id)
        stale = type(claim)(claim.run_id, claim.job_id, claim.token, claim.kind, claim.source,
                            claim.snapshot_digest, claim.fence + 1)
        with self.assertRaises(EnterpriseStorageError):
            self.store.finish(stale, "completed", processing_status="success")
        self.assertEqual(self.row()["state"], "claimed")

    def test_interrupted_claim_is_quarantined_not_released_or_retried(self):
        self.interrupted()
        self.assertEqual(quarantine_interrupted_claim(
            self.store, run_id=RUN, job_id=self.job_id, coordination=self.coordination),
            {"status": "reconciliation"})
        self.assertEqual(self.store.observe_job(RUN, self.job_id)["reconciliation"],
                         {"prior_state": "claimed", "reason": "interrupted_claim"})
        self.assertIsNone(self.store.claim(RUN, self.job_id))
        self.assertEqual(self.run_message(), {"status": "not_claimed"})
        self.document.assert_not_called()
        with self.assertRaises(EnterpriseStorageError):
            self.store.publish(RUN, self.job_id)
        self.assertEqual(self.store.republish_pending(RUN), 0)

    def test_only_claimed_jobs_and_known_reasons_can_be_quarantined(self):
        with self.assertRaises(EnterpriseStorageError):
            self.store.quarantine_uncertain_claim(RUN, self.job_id)
        self.interrupted()
        with self.assertRaises(EnterpriseStorageError):
            self.store.quarantine_uncertain_claim(RUN, self.job_id, reason="because")
        self.store.quarantine_uncertain_claim(RUN, self.job_id, reason="uncertain_write")
        with self.assertRaises(EnterpriseStorageError):
            self.store.quarantine_uncertain_claim(RUN, self.job_id)

    def test_quarantine_requires_current_coordination(self):
        self.interrupted()
        self.coordination.verify_enterprise_worker.side_effect = EnterpriseWorkerError("lost")
        with self.assertRaises(EnterpriseWorkerError):
            quarantine_interrupted_claim(self.store, run_id=RUN, job_id=self.job_id,
                                         coordination=self.coordination)
        self.assertEqual(self.row()["state"], "claimed")

    def test_conflicting_concurrent_update_fails_quarantine_closed(self):
        self.interrupted()
        original = self.store._replace

        def racing(existing, updated):
            fresh = self.table.get_entity(partition_key=existing["PartitionKey"],
                                          row_key=existing["RowKey"])
            self.store._replace = original
            original(fresh, dict(fresh))
            original(existing, updated)

        self.store._replace = racing
        with self.assertRaises(EnterpriseStorageError):
            self.store.quarantine_uncertain_claim(RUN, self.job_id)
        self.assertEqual(self.row()["state"], "claimed")

    def test_absent_destination_evidence_releases_for_a_new_fenced_retry(self):
        self.interrupted()
        self.store.quarantine_uncertain_claim(RUN, self.job_id)
        result = reconcile_job(self.store, run_id=RUN, job_id=self.job_id,
                               coordination=self.coordination,
                               verifier=lambda run, job, observed: self.evidence())
        self.assertEqual(result, {"status": "pending"})
        row = self.row()
        self.assertEqual((row["state"], row["intent"], row["intent_id"], row["fence"]),
                         ("pending", "", "", 3))
        self.assertNotIn("reconciliation_reason", row)
        retry = self.store.claim(RUN, self.job_id)
        self.assertEqual(retry.fence, 4)

    def test_complete_destination_evidence_settles_with_verified_result(self):
        self.interrupted()
        self.store.quarantine_uncertain_claim(RUN, self.job_id)
        for status, state in (("uncertain", "held"),):
            result = reconcile_job(
                self.store, run_id=RUN, job_id=self.job_id, coordination=self.coordination,
                verifier=lambda run, job, observed: self.evidence(
                    destination="complete", processing_status=status))
            self.assertEqual(result, {"status": state})
        self.assertEqual(self.row()["intent"], "committed")
        self.assertEqual(self.store.verify_settled(RUN, self.job_id)["processing_status"], "uncertain")
        self.assertIsNone(self.store.claim(RUN, self.job_id))

    def test_invalid_or_mismatched_evidence_keeps_job_blocked(self):
        self.interrupted()
        self.store.quarantine_uncertain_claim(RUN, self.job_id)
        bad = (
            {"fence": 0}, {"intent_id": "f" * 32}, {"verified_by": " "},
            {"destination": "unknown"}, {"destination": "complete"},
            {"destination": "complete", "processing_status": "bogus"},
            {"destination": "absent", "processing_status": "success"},
        )
        for changes in bad:
            with self.subTest(changes=changes), self.assertRaises(EnterpriseStorageError):
                self.store.resolve_reconciliation(self.evidence(**changes))
        for loose in ({"destination": "absent"}, None, "absent"):
            with self.subTest(loose=loose), self.assertRaises(EnterpriseStorageError):
                self.store.resolve_reconciliation(loose)
        self.assertEqual(self.row()["state"], "reconciliation")

    def test_unverified_verifier_outcomes_keep_job_blocked(self):
        self.interrupted()
        self.store.quarantine_uncertain_claim(RUN, self.job_id)

        def failing(run, job, observed):
            raise AzureError("graph unavailable")

        for verifier in (failing, lambda *args: None, lambda *args: {"destination": "absent"},
                         lambda *args: self.evidence(job_id="b" * 64)):
            with self.subTest(verifier=verifier), self.assertRaises(EnterpriseWorkerError):
                reconcile_job(self.store, run_id=RUN, job_id=self.job_id,
                              coordination=self.coordination, verifier=verifier)
        self.assertEqual(self.row()["state"], "reconciliation")

    def test_reconcile_requires_reconciliation_state_and_coordination(self):
        verifier = Mock()
        with self.assertRaises(EnterpriseWorkerError):
            reconcile_job(self.store, run_id=RUN, job_id=self.job_id,
                          coordination=self.coordination, verifier=verifier)
        verifier.assert_not_called()
        self.interrupted()
        self.store.quarantine_uncertain_claim(RUN, self.job_id)
        self.coordination.verify_enterprise_worker.side_effect = EnterpriseWorkerError("lost")
        with self.assertRaises(EnterpriseWorkerError):
            reconcile_job(self.store, run_id=RUN, job_id=self.job_id,
                          coordination=self.coordination, verifier=verifier)
        verifier.assert_not_called()

    def test_metadata_conflict_cannot_be_resolved_by_destination_evidence(self):
        conflicting = {**SOURCE, "name": "changed.txt"}
        with self.assertRaises(EnterpriseStorageError):
            self.store.create_job(RUN, "document", "42", conflicting, self.digest)
        row = self.row()
        self.assertEqual(row["reconciliation_reason"], "metadata_conflict")
        with self.assertRaises(EnterpriseStorageError):
            self.store.resolve_reconciliation(self.evidence())

    def test_processor_failure_after_intent_stays_blocked_with_intent_visible(self):
        self.document.side_effect = AzureError("write response lost")
        with self.assertRaises(AzureError):
            self.run_message()
        row = self.row()
        self.assertEqual((row["state"], row["intent"], row["reconciliation_reason"]),
                         ("reconciliation", "in_flight", "processor_failure"))
        self.assertIsNone(self.store.claim(RUN, self.job_id))
        self.store.resolve_reconciliation(self.evidence())
        self.assertEqual(self.row()["state"], "pending")

    def test_duplicate_delivery_is_deleted_only_when_settled(self):
        queue = Mock()
        for prepare, expected in (
                (lambda: None, "retained"),
                (lambda: self.interrupted(), "retained"),
                (lambda: self.store.quarantine_uncertain_claim(RUN, self.job_id), "retained")):
            prepare()
            with self.subTest(expected=expected):
                result = settle_duplicate_delivery(self.store, queue, self.delivery(), run_id=RUN,
                                                   coordination=self.coordination)
                self.assertEqual(result, {"status": "retained"})
        queue.delete_message.assert_not_called()
        self.store.resolve_reconciliation(self.evidence(
            destination="complete", processing_status="success"))
        result = settle_duplicate_delivery(self.store, queue, self.delivery(), run_id=RUN,
                                           coordination=self.coordination)
        self.assertEqual(result["status"], "duplicate_acknowledged")
        queue.delete_message.assert_called_once_with("queue-id", "receipt")

    def test_duplicate_delivery_for_other_run_or_lost_coordination_is_not_deleted(self):
        queue = Mock()
        with self.assertRaises(EnterpriseWorkerError):
            settle_duplicate_delivery(self.store, queue, self.delivery(), run_id="b" * 32,
                                      coordination=self.coordination)
        self.coordination.verify_enterprise_worker.side_effect = EnterpriseWorkerError("lost")
        with self.assertRaises(EnterpriseWorkerError):
            settle_duplicate_delivery(self.store, queue, self.delivery(), run_id=RUN,
                                      coordination=self.coordination)
        queue.delete_message.assert_not_called()

    def test_terminal_record_without_status_or_with_open_intent_is_not_settled(self):
        key = (f"{RUN}-{self.job_id[:2]}", self.job_id)
        row, version = self.table.rows[key]
        self.table.rows[key] = ({**row, "state": "held", "claim_token": ""}, version)
        with self.assertRaises(EnterpriseStorageError):
            self.store.verify_settled(RUN, self.job_id)
        self.table.rows[key] = ({**row, "state": "completed", "claim_token": "",
                                 "processing_status": "success", "intent": "in_flight",
                                 "intent_id": "a" * 32}, version)
        with self.assertRaises(EnterpriseStorageError):
            self.store.verify_settled(RUN, self.job_id)

    def test_marker_release_requires_every_expected_job_settled(self):
        email_id = self.store.create_job(RUN, "email", "message", EMAIL, self.digest)
        self.document.return_value = {"status": "success", "run_reference": f"E{RUN}_{self.job_id}"}
        self.run_message()
        for state in ("pending", "claimed", "reconciliation"):
            with self.subTest(state=state):
                if state == "claimed":
                    claim = self.store.claim(RUN, email_id)
                    self.store.begin_write_intent(claim)
                if state == "reconciliation":
                    self.store.quarantine_uncertain_claim(RUN, email_id)
                with self.assertRaises(EnterpriseStorageError):
                    verify_marker_release(self.store, run_id=RUN, expected_job_count=2,
                                          coordination=self.coordination)
        self.store.resolve_reconciliation(ReconciliationEvidence(
            RUN, email_id, self.row(email_id)["intent_id"], self.row(email_id)["fence"],
            "complete", "success", "fictional-verifier"))
        self.assertEqual(verify_marker_release(self.store, run_id=RUN, expected_job_count=2,
                                               coordination=self.coordination), {"verified_jobs": 2})

    def test_marker_release_fails_closed_on_empty_missing_or_miscounted_runs(self):
        other = "c" * 32
        for run_id, count in ((other, 1), (RUN, 0), (RUN, True), (RUN, 1), (RUN, 2)):
            with self.subTest(run_id=run_id, count=count), self.assertRaises(EnterpriseStorageError):
                self.store.verify_run_reconciled(run_id, expected_job_count=count)
        self.document.return_value = {"status": "success", "run_reference": f"E{RUN}_{self.job_id}"}
        self.run_message()
        with self.assertRaises(EnterpriseStorageError):
            self.store.verify_run_reconciled(RUN, expected_job_count=2)
        self.assertEqual(self.store.verify_run_reconciled(RUN, expected_job_count=1),
                         {"verified_jobs": 1})

    def test_marker_release_requires_current_coordination(self):
        self.coordination.verify_enterprise_worker.side_effect = EnterpriseWorkerError("lost")
        with self.assertRaises(EnterpriseWorkerError):
            verify_marker_release(self.store, run_id=RUN, expected_job_count=1,
                                  coordination=self.coordination)

    def reconciling(self, elapse=True):
        self.interrupted()
        self.store.quarantine_uncertain_claim(RUN, self.job_id, quiet_seconds=QUIET)
        if elapse:
            self.now += timedelta(seconds=QUIET + 1)

    def verifier(self, audit=None, outputs=None, effects=None, probe="expired"):
        listing = lambda items: {"complete": True, "items": items or []}
        return DestinationVerifier(
            self.store,
            audit=SimpleNamespace(find_records=Mock(return_value=listing(audit))),
            sharepoint=SimpleNamespace(find_outputs=Mock(return_value=listing(outputs))),
            mailbox=SimpleNamespace(find_effects=Mock(return_value=listing(effects))),
            holder_probe=lambda *args: probe, now=lambda: self.now)

    def reconcile(self, verifier):
        return reconcile_job(self.store, run_id=RUN, job_id=self.job_id,
                             coordination=self.coordination, verifier=verifier)

    def test_verifier_absent_releases_for_retry(self):
        self.reconciling()
        self.assertEqual(self.reconcile(self.verifier()), {"status": "pending"})

    def test_verifier_complete_settles_with_audit_status(self):
        self.reconciling()
        verifier = self.verifier(audit=[{"status": "success", "final": True}],
                                 outputs=[{"id": "f1", "complete": True}])
        self.assertEqual(self.reconcile(verifier), {"status": "completed"})
        self.assertEqual(self.row()["reconciled_by"], "enterprise_destination_verifier")

    def test_verifier_looks_up_the_enterprise_reference_and_source(self):
        self.reconciling()
        verifier = self.verifier()
        self.reconcile(verifier)
        verifier._audit.find_records.assert_called_once_with(f"E{RUN}_{self.job_id}")
        verifier._sharepoint.find_outputs.assert_called_once_with(f"E{RUN}_{self.job_id}", SOURCE)

    def test_verifier_indeterminate_cases_stay_blocked(self):
        self.reconciling()
        final = {"status": "success", "final": True}
        done = {"id": "f1", "complete": True}
        cases = {
            "partial output": self.verifier(outputs=[{"id": "f1", "complete": False}]),
            "output without audit": self.verifier(outputs=[done]),
            "audit not final": self.verifier(audit=[{"status": "success", "final": False}], outputs=[done]),
            "success without output": self.verifier(audit=[final]),
            "two audit records": self.verifier(audit=[final, final], outputs=[done]),
            "unknown status": self.verifier(audit=[{"status": "bogus", "final": True}], outputs=[done]),
        }
        truncated = self.verifier()
        truncated._sharepoint.find_outputs.return_value = {"complete": False, "items": []}
        cases["truncated listing"] = truncated
        failing = self.verifier()
        failing._audit.find_records.side_effect = AzureError("graph unavailable")
        cases["reader error"] = failing
        for name, verifier in cases.items():
            with self.subTest(name), self.assertRaises(EnterpriseWorkerError):
                self.reconcile(verifier)
            self.assertEqual(self.row()["state"], "reconciliation")

    def test_email_success_requires_mailbox_effect(self):
        email_id = self.store.create_job(RUN, "email", "message", EMAIL, self.digest)
        claim = self.store.claim(RUN, email_id)
        self.store.begin_write_intent(claim)
        self.store.quarantine_uncertain_claim(RUN, email_id, quiet_seconds=QUIET)
        self.now += timedelta(seconds=QUIET + 1)
        final = {"status": "success", "final": True}
        done = {"id": "x", "complete": True, "name": expected_email_name(EMAIL, f"E{RUN}_{email_id}")}
        effect = {"id": "x", "complete": True}
        with self.assertRaises(EnterpriseWorkerError):
            reconcile_job(self.store, run_id=RUN, job_id=email_id, coordination=self.coordination,
                          verifier=self.verifier(audit=[final], outputs=[done]))
        with self.assertRaises(EnterpriseWorkerError):  # not the deterministic name
            reconcile_job(self.store, run_id=RUN, job_id=email_id, coordination=self.coordination,
                          verifier=self.verifier(audit=[final], outputs=[{**done, "name": "other.eml"}],
                                                 effects=[effect]))
        result = reconcile_job(self.store, run_id=RUN, job_id=email_id, coordination=self.coordination,
                               verifier=self.verifier(audit=[final], outputs=[done], effects=[effect]))
        self.assertEqual(result, {"status": "completed"})

    def test_verifier_does_not_conclude_for_a_job_outside_reconciliation(self):
        evidence = self.verifier()(RUN, self.job_id)
        self.assertEqual(evidence.destination, "indeterminate")

    def test_sweeper_quarantines_only_suspect_claims_and_never_releases(self):
        second = self.store.create_job(RUN, "document", "43", {**SOURCE, "list_item_id": 43}, self.digest)
        third = self.store.create_job(RUN, "document", "44", {**SOURCE, "list_item_id": 44}, self.digest)
        for job in (self.job_id, second, third):
            self.store.claim(RUN, job)
        verdicts = {self.job_id: "expired", second: "live", third: "unknown"}
        result = sweep_stale_claims(self.store, run_id=RUN, coordination=self.coordination,
                                    lease_probe=lambda run, job, observed: verdicts[job])
        self.assertEqual(result["quarantined"], [self.job_id])
        self.assertEqual(sorted(result["skipped"]), sorted([second, third]))
        self.assertTrue(result["complete"])
        self.assertEqual(self.row()["state"], "reconciliation")
        self.assertEqual(self.row(second)["state"], "claimed")
        self.assertIsNone(self.store.claim(RUN, self.job_id))

    def test_sweeper_marks_in_flight_intent_as_uncertain_write(self):
        self.interrupted()
        sweep_stale_claims(self.store, run_id=RUN, coordination=self.coordination,
                           lease_probe=lambda *args: "interrupted")
        self.assertEqual(self.store.observe_job(RUN, self.job_id)["reconciliation"],
                         {"prior_state": "claimed", "reason": "uncertain_write"})

    def test_sweeper_probe_errors_and_lost_coordination_change_nothing(self):
        self.store.claim(RUN, self.job_id)

        def failing(*args):
            raise AzureError("probe down")

        result = sweep_stale_claims(self.store, run_id=RUN, coordination=self.coordination,
                                    lease_probe=failing)
        self.assertEqual((result["failed"], result["quarantined"]), ([self.job_id], []))
        self.coordination.verify_enterprise_worker.side_effect = EnterpriseWorkerError("lost")
        with self.assertRaises(EnterpriseWorkerError):
            sweep_stale_claims(self.store, run_id=RUN, coordination=self.coordination,
                               lease_probe=lambda *args: "expired")
        self.assertEqual(self.row()["state"], "claimed")

    def test_sweep_then_verify_round_trip_is_the_only_way_back(self):
        self.interrupted()
        sweep_stale_claims(self.store, run_id=RUN, coordination=self.coordination,
                           lease_probe=lambda *args: "expired", quiet_seconds=QUIET)
        self.assertIsNone(self.store.claim(RUN, self.job_id))
        self.now += timedelta(seconds=QUIET + 1)
        self.assertEqual(self.reconcile(self.verifier()), {"status": "pending"})
        self.assertIsNotNone(self.store.claim(RUN, self.job_id))

    def test_failed_finish_write_after_processor_is_quarantined(self):
        self.document.return_value = {"status": "success", "run_reference": f"E{RUN}_{self.job_id}"}
        self.store.finish = Mock(side_effect=AzureError("finish lost"))
        with self.assertRaises(AzureError):
            self.run_message()
        self.assertEqual(self.store.observe_job(RUN, self.job_id)["reconciliation"],
                         {"prior_state": "claimed", "reason": "finish_failure"})
        self.assertEqual(self.row()["intent"], "in_flight")
        self.assertIsNone(self.store.claim(RUN, self.job_id))

    def test_failed_finish_and_failed_quarantine_both_surface(self):
        self.document.return_value = {"status": "success", "run_reference": f"E{RUN}_{self.job_id}"}
        self.store.finish = Mock(side_effect=AzureError("finish lost"))
        self.store.quarantine_failed_claim = Mock(side_effect=AzureError("quarantine lost"))
        with self.assertRaises(ExceptionGroup):
            self.run_message()

    def test_marker_clears_only_after_verified_reconciliation(self):
        clear = Mock()
        self.reconciling()
        with self.assertRaises(EnterpriseStorageError):
            release_enterprise_marker(self.store, run_id=RUN, expected_job_count=1,
                                      coordination=self.coordination, clear_marker=clear)
        self.reconcile(self.verifier(audit=[{"status": "success", "final": True}],
                                     outputs=[{"id": "f", "complete": True}]))
        with self.assertRaises(EnterpriseStorageError):
            release_enterprise_marker(self.store, run_id=RUN, expected_job_count=2,
                                      coordination=self.coordination, clear_marker=clear)
        clear.assert_not_called()
        self.assertEqual(release_enterprise_marker(
            self.store, run_id=RUN, expected_job_count=1, coordination=self.coordination,
            clear_marker=clear), {"status": "marker_cleared", "verified_jobs": 1})
        clear.assert_called_once_with(RUN)

    def test_marker_stays_set_when_coordination_is_lost(self):
        clear = Mock()
        self.coordination.verify_enterprise_worker.side_effect = EnterpriseWorkerError("lost")
        with self.assertRaises(EnterpriseWorkerError):
            release_enterprise_marker(self.store, run_id=RUN, expected_job_count=1,
                                      coordination=self.coordination, clear_marker=clear)
        clear.assert_not_called()

    def test_invalid_intent_fields_are_rejected(self):
        key = (f"{RUN}-{self.job_id[:2]}", self.job_id)
        row, version = self.table.rows[key]
        for changes in ({"intent": "in_flight"}, {"intent": "x", "intent_id": "y"}, {"fence": -1},
                        {"fence": True}, {"intent_id": "a" * 32}):
            with self.subTest(changes=changes):
                self.table.rows[key] = ({**row, **changes}, version)
                with self.assertRaises(EnterpriseStorageError):
                    self.store.observe_job(RUN, self.job_id)


if __name__ == "__main__":
    unittest.main()
