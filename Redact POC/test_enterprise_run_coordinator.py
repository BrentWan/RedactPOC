import io
import unittest
import urllib.error
from unittest.mock import Mock

from azure.core.exceptions import ResourceNotFoundError

from audit_log import AuditError, AuditLog
from enterprise_audit_delta import AuditDeltaObservation
from enterprise_audit_delta_reader import AuditDeltaReader
from enterprise_discovery import DiscoveryError, DiscoveryPlanner, InMemoryCheckpointStore, InMemoryManifestQueue
from enterprise_identity import enterprise_job_id
from enterprise_lifecycle_adapters import (
    AuditIndexSync, StateAgeTracker, TableCheckpointStore, entry_job_id, outcome_state,
)
from enterprise_run_coordinator import RunCoordinator
from enterprise_storage import EnterpriseStorage, ReconciliationEvidence, decode_work_message
from reset_poc import ResetError
from test_audit_log import FakeGraph, SETTINGS
from test_enterprise_audit_delta import page, record
from test_enterprise_storage import RUN, SNAPSHOT, FakeContainer, FakeQueue, FakeTable


def document(number):
    return {"kind": "document", "source": {
        "list_item_id": number, "drive_item_id": f"drive-{number}", "name": f"fictional-{number}.txt",
        "content_etag": "v1", "list_etag": "v2", "folders": ("synthetic",)}}


def email(name):
    return {"kind": "email", "source": {
        "message_id": name, "change_key": "v1", "folder_id": "folder", "folders": ()}}


class PagedEntries:
    def __init__(self, pages):
        self.pages = pages

    def list_page(self, token):
        index = int(token or 0)
        return self.pages[index], (str(index + 1) if index + 1 < len(self.pages) else None)


PAGES = [[document(1), document(2), email("m1")], [document(3), document(4)], [email("m2")]]


def job_of(entry):
    return entry_job_id(entry)


class LifecycleBase(unittest.TestCase):
    pages = PAGES

    def setUp(self):
        self.table, self.queue = FakeTable(), FakeQueue()
        self.storage = EnterpriseStorage(self.table, self.queue, FakeContainer())
        self.digest = self.storage.write_snapshot(RUN, SNAPSHOT)
        self.now = [1000]
        self.coordinator = self.make_coordinator()

    def make_coordinator(self, **kwargs):
        return RunCoordinator(
            self.storage, self.table, RUN, self.digest, PagedEntries(self.pages), manifest_size=2,
            clock=lambda: self.now[0], stuck_after_seconds=600, **kwargs)

    def row(self, entry):
        job = job_of(entry)
        return self.table.rows[(f"{RUN}-{job[:2]}", job)][0]

    def drain(self, outcome="completed", status="success", only=None):
        """Simulated workers: claim, record write intent, finish."""
        handled = []
        while self.queue.messages:
            run_id, job_id = decode_work_message(self.queue.messages.pop(0))
            claim = self.storage.claim(run_id, job_id)
            if claim is None or (only is not None and job_id not in only):
                continue  # duplicate message or already claimed elsewhere
            self.storage.begin_write_intent(claim)
            self.storage.finish(claim, outcome, processing_status=status)
            handled.append(job_id)
        return handled


class EndToEndTests(LifecycleBase):
    def test_discover_dispatch_work_and_verify(self):
        checkpoint = self.coordinator.discover()
        self.assertTrue(checkpoint["complete"])
        self.assertEqual((checkpoint["discovered"], checkpoint["manifests"]), (6, 4))
        self.assertEqual(len(self.queue.messages), 6)
        self.assertFalse(self.coordinator.verify()["verified_complete"])
        self.assertEqual(self.coordinator.status()["state_counts"], {"pending": 6})

        self.assertEqual(len(self.drain()), 6)
        result = self.coordinator.verify()
        self.assertTrue(result["verified_complete"], result["problems"])
        self.assertEqual(result["report"]["state_counts"], {"succeeded": 6})
        self.assertEqual(result["reconciled"], {"verified_jobs": 6})
        self.assertFalse(result["authorizes_marker_release"])

    def test_resumed_partial_discovery_is_not_complete(self):
        self.coordinator.discover(max_pages=1)
        self.drain()
        result = self.coordinator.verify()
        self.assertFalse(result["verified_complete"])
        self.assertIn("discovery is not recorded as complete", result["problems"])

    def test_lost_checkpoint_replays_without_duplicate_jobs(self):
        self.coordinator.discover(max_pages=2)
        del self.table.rows[("checkpoint-" + RUN, "discovery")]
        self.assertIsNone(self.coordinator.checkpoints.load())
        self.assertFalse(self.coordinator.verify()["verified_complete"])
        checkpoint = self.make_coordinator().discover()
        self.assertEqual(checkpoint["discovered"], 6)
        self.assertEqual(checkpoint["cross_page_duplicates"], 0)
        self.drain()  # replayed publications are duplicate messages; claims reject them
        self.assertTrue(self.coordinator.verify()["verified_complete"])
        self.assertEqual(self.storage.observe_run_inventory(RUN)["state_counts"]["completed"], 6)

    def test_lost_queue_messages_are_republished_from_storage(self):
        self.coordinator.discover()
        self.queue.messages.clear()
        cursor, sent = None, 0
        while True:
            result = self.coordinator.republish(100, 256, cursor)
            sent += result["published"]
            cursor = result["continuation"]
            if cursor is None:
                break
        self.assertEqual(sent, 6)
        self.drain()
        self.assertTrue(self.coordinator.verify()["verified_complete"])

    def test_missing_job_record_blocks_verification(self):
        self.coordinator.discover()
        self.drain()
        victim = job_of(PAGES[0][0])
        del self.table.rows[(f"{RUN}-{victim[:2]}", victim)]
        result = self.coordinator.verify()
        self.assertFalse(result["verified_complete"])
        self.assertEqual(result["report"]["missing"], [victim])
        self.assertIn("the storage inventory differs from the ledger", result["problems"])


class DuplicateTests(LifecycleBase):
    pages = [[document(1), document(2)], [document(2), document(3)], [document(1), email("m")]]

    def test_cross_page_duplicates_are_dropped_and_reported(self):
        checkpoint = self.coordinator.discover()
        self.assertEqual(checkpoint["discovered"], 4)
        self.assertEqual(checkpoint["cross_page_duplicates"], 2)
        self.assertEqual(sorted(checkpoint["duplicate_sample"]),
                         sorted([job_of(document(1)), job_of(document(2))]))
        self.assertEqual(len(self.queue.messages), 4)
        self.drain()
        self.assertTrue(self.coordinator.verify()["verified_complete"])

    def test_replay_after_lost_checkpoint_is_not_counted_as_duplicate_twice(self):
        self.coordinator.discover(max_pages=2)
        del self.table.rows[("checkpoint-" + RUN, "discovery")]
        checkpoint = self.make_coordinator().discover()
        self.assertEqual((checkpoint["discovered"], checkpoint["cross_page_duplicates"]), (4, 2))

    def test_later_page_owner_in_ledger_fails_closed(self):
        self.coordinator.discover()
        planner = DiscoveryPlanner(RUN, self.coordinator.entries, InMemoryManifestQueue(),
                                   self.coordinator.ledger, InMemoryCheckpointStore(), 2)
        planner.checkpoints.save({"run_id": RUN, "next_token": None, "pages": 0, "discovered": 0,
                                  "manifests": 0, "complete": False})
        planner.source = type("S", (), {"list_page": lambda self, t: ([job_of(document(3))], None)})()
        with self.assertRaisesRegex(DiscoveryError, "later page"):
            planner.run()


class FailureTests(LifecycleBase):
    pages = [[document(1), document(2)]]

    def setUp(self):
        super().setUp()
        self.coordinator.discover()
        self.first, self.second = document(1), document(2)

    def claim_first_without_finishing(self):
        first_id = job_of(self.first)
        while self.queue.messages:
            run_id, job_id = decode_work_message(self.queue.messages.pop(0))
            if job_id == first_id:
                self.storage.claim(run_id, job_id)  # worker dies here
            else:
                claim = self.storage.claim(run_id, job_id)
                self.storage.begin_write_intent(claim)
                self.storage.finish(claim, "completed", processing_status="success")

    def test_stuck_claim_is_reported_by_age_and_never_complete(self):
        self.claim_first_without_finishing()
        self.assertEqual(self.coordinator.status()["stuck"], [])
        self.now[0] += 601
        status = self.coordinator.status()
        self.assertEqual(status["stuck"], [job_of(self.first)])
        self.assertFalse(self.coordinator.verify()["verified_complete"])

    def test_reconciliation_is_blocked_not_complete_until_evidence(self):
        self.claim_first_without_finishing()
        job = job_of(self.first)
        self.storage.quarantine_uncertain_claim(RUN, job)
        status = self.coordinator.status()
        self.assertEqual((status["blocked"], status["stuck"]), ([job], [job]))
        self.assertIsNone(status["eta_hours"])
        result = self.coordinator.verify()
        self.assertFalse(result["verified_complete"])
        self.assertEqual(result["report"]["blocked"], [job])
        self.assertEqual(result["report"]["state_counts"], {"succeeded": 1})

        row = self.row(self.first)
        self.storage.resolve_reconciliation(ReconciliationEvidence(
            RUN, job, row["intent_id"], row["fence"], "absent", None, "fictional-verifier"))
        self.assertEqual(self.coordinator.republish(100, 256)["published"], 1)
        self.drain()
        self.assertTrue(self.coordinator.verify()["verified_complete"])

    def test_complete_evidence_settles_a_reconciliation_job(self):
        run_id, job_id = decode_work_message(self.queue.messages.pop(0))
        claim = self.storage.claim(run_id, job_id)
        intent = self.storage.begin_write_intent(claim)
        self.storage.quarantine_uncertain_claim(run_id, job_id, reason="uncertain_write")
        self.assertEqual(self.coordinator.status()["blocked"], [job_id])
        evidence = ReconciliationEvidence(
            RUN, job_id, intent, self.table.rows[(f"{RUN}-{job_id[:2]}", job_id)][0]["fence"],
            "complete", "success", "fictional-verifier")
        self.storage.resolve_reconciliation(evidence)
        self.drain()
        self.assertTrue(self.coordinator.verify()["verified_complete"])

    def test_awaiting_follow_up_is_not_complete(self):
        self.drain(outcome="held", status="awaiting_label_review")
        result = self.coordinator.verify()
        self.assertFalse(result["verified_complete"])
        self.assertEqual(sorted(result["report"]["stuck"]),
                         sorted([job_of(self.first), job_of(self.second)]))

    def test_uncertain_held_result_is_terminal_and_reported(self):
        self.drain(outcome="held", status="uncertain")
        result = self.coordinator.verify()
        self.assertTrue(result["verified_complete"], result["problems"])
        self.assertEqual(result["report"]["state_counts"], {"uncertain": 2})


class AdapterTests(unittest.TestCase):
    def test_outcome_state_mapping(self):
        cases = {
            ("completed", "success"): "succeeded", ("held", "uncertain"): "uncertain",
            ("held", "existing"): "skipped", ("held", "stopped"): "held:stopped",
            ("held", None): "held_unverified", ("completed", None): "held_unverified",
            ("reconciliation", None): "reconciliation", ("claimed", None): "claimed",
        }
        for (state, status), expected in cases.items():
            self.assertEqual(outcome_state({"state": state, "processing_status": status}), expected)

    def test_tracker_ages_from_first_observation_of_a_state(self):
        tracker = StateAgeTracker()
        self.assertEqual(tracker.observe("a", "claimed", 10), 10)
        self.assertEqual(tracker.observe("a", "claimed", 99), 10)
        self.assertEqual(tracker.observe("a", "pending", 120), 120)

    def test_checkpoint_store_rejects_regression_and_concurrent_writer(self):
        table = FakeTable()
        store = TableCheckpointStore(table, RUN)
        store.save({"run_id": RUN, "pages": 2})
        with self.assertRaisesRegex(DiscoveryError, "backwards"):
            store.save({"run_id": RUN, "pages": 1})
        stale = TableCheckpointStore(table, RUN)
        stale._get = lambda: table.get_entity(partition_key="checkpoint-" + RUN, row_key="discovery")
        entity = stale._get()
        store.save({"run_id": RUN, "pages": 3})
        stale._get = lambda: entity
        with self.assertRaisesRegex(DiscoveryError, "concurrently"):
            stale.save({"run_id": RUN, "pages": 4})

    def test_dispatch_never_republishes_claimed_jobs(self):
        table, queue = FakeTable(), FakeQueue()
        storage = EnterpriseStorage(table, queue, FakeContainer())
        digest = storage.write_snapshot(RUN, SNAPSHOT)
        coordinator = RunCoordinator(storage, table, RUN, digest, PagedEntries([[document(1)]]),
                                     clock=lambda: 0, stuck_after_seconds=1)
        coordinator.discover()
        claim = storage.claim(RUN, job_of(document(1)))
        self.assertIsNotNone(claim)
        self.assertFalse(coordinator.planner.queue.enqueue(
            "again", {"run_id": RUN, "item_ids": [job_of(document(1))]}))
        self.assertEqual(len(queue.messages), 1)

    def test_missing_job_observation_is_omitted(self):
        table = FakeTable()
        storage = EnterpriseStorage(table, FakeQueue(), FakeContainer())
        from enterprise_lifecycle_adapters import StorageOutcomes
        self.assertEqual(list(StorageOutcomes(storage, RUN).states([enterprise_job_id("document", "9")])), [])


class AuditSyncTests(unittest.TestCase):
    def setUp(self):
        self.audit = AuditLog(FakeGraph(), SETTINGS)
        self.audit.graph.request = Mock()
        self.reader = AuditDeltaReader(self.audit)
        self.initial = self.reader.initial_link
        self.endpoint = self.initial.split("?")[0]
        self.first = self.endpoint + "?token=first"
        self.second = self.endpoint + "?token=second"
        self.sync = AuditIndexSync(self.audit, self.reader)

    def test_blockers_gate_then_clear_on_delta_and_resync_on_410(self):
        self.assertIsNone(self.sync.blockers())
        self.assertFalse(self.sync.clear)
        self.audit.graph.request.side_effect = [
            page([record("1", MessageID="message")], delta_link=self.first),
            page([record("1", Outcome="Success")], delta_link=self.second),
        ]
        self.sync.sync()
        self.assertFalse(self.sync.clear)
        self.assertEqual(self.sync.blockers()["email_issues"], {"unresolved_email_audit": 1})
        self.sync.sync()
        self.assertTrue(self.sync.clear)

        gone = ResetError("GET failed with HTTP 410")
        cause = urllib.error.HTTPError(self.second, 410, "gone", {}, io.BytesIO())
        self.addCleanup(cause.close)
        gone.__cause__ = cause
        self.audit.graph.request.side_effect = [
            gone, page([record("2", Outcome="invalid")], delta_link=self.first)]
        self.sync.sync()
        self.assertEqual(self.sync.resyncs, 1)
        self.assertEqual(self.sync.blockers()["email_issues"], {"invalid_audit_outcome": 1})

    def test_failed_read_keeps_prior_index_but_is_not_clear(self):
        self.audit.graph.request.side_effect = [
            page([], delta_link=self.first), ResetError("fictional failure")]
        self.sync.sync()
        self.assertTrue(self.sync.clear)
        with self.assertRaises(AuditError):
            self.sync.sync()
        self.assertFalse(self.sync.clear)
        self.assertEqual(self.sync.last_error, "AuditError")

    def test_coordinator_requires_clear_audit(self):
        table, queue = FakeTable(), FakeQueue()
        storage = EnterpriseStorage(table, queue, FakeContainer())
        digest = storage.write_snapshot(RUN, SNAPSHOT)
        coordinator = RunCoordinator(
            storage, table, RUN, digest, PagedEntries([[document(1)]]), audit_sync=self.sync,
            clock=lambda: 0, stuck_after_seconds=1)
        coordinator.discover()
        run_id, job_id = decode_work_message(queue.messages.pop())
        claim = storage.claim(run_id, job_id)
        storage.begin_write_intent(claim)
        storage.finish(claim, "completed", processing_status="success")
        self.assertIn("the audit index is unsynchronized or has blockers",
                      coordinator.verify()["problems"])
        self.audit.graph.request.side_effect = [page([], delta_link=self.first)]
        self.sync.sync()
        result = coordinator.verify()
        self.assertTrue(result["verified_complete"], result["problems"])


if __name__ == "__main__":
    unittest.main()
