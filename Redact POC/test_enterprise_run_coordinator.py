import io
import time
import tracemalloc
import unittest
import urllib.error
from unittest.mock import Mock

from datetime import datetime, timezone

from azure.core.exceptions import ResourceNotFoundError

from audit_log import AuditError, AuditLog
from enterprise_audit_delta import AuditDeltaObservation
from enterprise_audit_delta_reader import AuditDeltaReader
from enterprise_discovery import DiscoveryError, DiscoveryPlanner, InMemoryCheckpointStore, InMemoryManifestQueue
from enterprise_identity import enterprise_job_id
from enterprise_lifecycle_adapters import (
    AuditIndexSync, TableCheckpointStore, entry_job_id, outcome_state,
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


def clocked(now):
    return lambda: datetime.fromtimestamp(now[0], tz=timezone.utc)


class LifecycleBase(unittest.TestCase):
    pages = PAGES

    def setUp(self):
        self.now = [1000]
        self.table, self.queue = FakeTable(), FakeQueue()
        self.storage = EnterpriseStorage(self.table, self.queue, FakeContainer(), clock=clocked(self.now))
        self.digest = self.storage.write_snapshot(RUN, SNAPSHOT)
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


class StorageTimestampTests(LifecycleBase):
    pages = [[document(1), document(2)]]

    def setUp(self):
        super().setUp()
        self.coordinator.discover()
        self.first = job_of(document(1))

    def test_age_comes_from_storage_change_time_not_monitor_observation(self):
        self.now[0] += 601
        restarted = self.make_coordinator()  # a fresh monitor has observed nothing yet
        self.assertEqual(sorted(restarted.status()["stuck"]),
                         sorted([job_of(document(1)), job_of(document(2))]))

    def test_every_state_change_refreshes_the_change_time(self):
        self.now[0] += 100
        claim = self.storage.claim(RUN, self.first)
        self.assertEqual(self.row(document(1))["changed_at"], "1970-01-01T00:18:20.000000Z")
        self.now[0] += 50
        self.storage.begin_write_intent(claim)
        self.assertEqual(self.row(document(1))["changed_at"], "1970-01-01T00:19:10.000000Z")

    def test_reconciliation_stays_blocked_whatever_its_age(self):
        self.now[0] += 100
        self.storage.claim(RUN, self.first)
        self.storage.quarantine_uncertain_claim(RUN, self.first)
        for elapsed in (0, 10 ** 7):
            self.now[0] += elapsed
            status = self.coordinator.status()
            self.assertEqual(status["blocked"], [self.first])
            self.assertIn(self.first, status["stuck"])
            self.assertFalse(self.coordinator.verify()["verified_complete"])

    def test_row_without_any_change_time_is_reported_stuck_not_fresh(self):
        del self.row(document(1))["changed_at"]
        status = self.coordinator.status()
        self.assertEqual(status["stuck"], [self.first])

    def test_terminal_row_with_in_flight_intent_is_not_complete(self):
        claim = self.storage.claim(RUN, self.first)
        self.storage.begin_write_intent(claim)
        self.storage.finish(claim, "completed", processing_status="success")
        self.row(document(1))["intent"] = "in_flight"
        self.assertEqual(outcome_state(self.storage.list_jobs_page(
            RUN, page_size=10, first_shard=int(self.first[:2], 16),
            end_shard=int(self.first[:2], 16) + 1)["jobs"][0]), "held_unverified")


class SqliteTable:
    """Table fake whose rows live in SQLite (C memory), so tracemalloc sees only Python-side growth."""

    def __init__(self):
        import sqlite3
        self.db = sqlite3.connect(":memory:")
        self.db.execute("create table t (p text, r text, v integer, body text, primary key (p, r))")

    def create_entity(self, *, entity):
        import json
        from azure.core.exceptions import ResourceExistsError
        try:
            self.db.execute("insert into t values (?,?,1,?)",
                            (entity["PartitionKey"], entity["RowKey"], json.dumps(dict(entity))))
        except Exception as error:
            if "UNIQUE" in str(error):
                raise ResourceExistsError("duplicate") from None
            raise

    def get_entity(self, *, partition_key, row_key):
        import json
        from azure.data.tables import TableEntity
        found = self.db.execute("select v, body from t where p=? and r=?", (partition_key, row_key)).fetchone()
        if found is None:
            raise ResourceNotFoundError("missing")
        entity = TableEntity(json.loads(found[1]))
        entity._metadata = {"etag": str(found[0]), "timestamp": None}
        return entity

    def update_entity(self, *, entity, mode, etag, match_condition):
        import json
        from azure.core.exceptions import ResourceModifiedError
        done = self.db.execute("update t set v=v+1, body=? where p=? and r=? and v=?",
                               (json.dumps(dict(entity)), entity["PartitionKey"], entity["RowKey"], int(etag)))
        if done.rowcount != 1:
            raise ResourceModifiedError("conflict")


class CountingQueue:
    def __init__(self):
        self.sent = 0

    def send_message(self, content, *, time_to_live):
        self.sent += 1


class GeneratedPages:
    """Entry source producing each page on demand, so the source itself holds nothing."""

    def __init__(self, jobs, page_size=500):
        self.jobs, self.page_size = jobs, page_size

    def list_page(self, token):
        start = int(token or 0)
        end = min(start + self.page_size, self.jobs)
        return [document(number) for number in range(start + 1, end + 1)], (str(end) if end < self.jobs else None)


class DiscoveryScaleTests(unittest.TestCase):
    def discover(self, jobs):
        table = SqliteTable()
        self.addCleanup(table.db.close)
        queue = CountingQueue()
        storage = EnterpriseStorage(table, queue, FakeContainer(), clock=clocked([5000]))
        digest = storage.write_snapshot(RUN, SNAPSHOT)
        coordinator = RunCoordinator(storage, table, RUN, digest, GeneratedPages(jobs), clock=lambda: 5000,
                                     stuck_after_seconds=600)
        tracemalloc.start()
        try:
            checkpoint = coordinator.discover()
            peak = tracemalloc.get_traced_memory()[1]
        finally:
            tracemalloc.stop()
        self.assertEqual((checkpoint["discovered"], checkpoint["complete"]), (jobs, True))
        self.assertEqual(queue.sent, jobs)
        return peak

    def test_discovery_memory_does_not_grow_with_the_run(self):
        small = self.discover(5000)
        large = self.discover(50000)
        self.assertLess(large, small * 1.5 + 512 * 1024, f"5k peak {small}, 50k peak {large}")
        self.assertLess(large, 6 * 1024 * 1024, f"50k peak {large}")

    def test_discovery_resumes_after_a_crash_without_restaging_or_duplicating(self):
        table = SqliteTable()
        queue = CountingQueue()
        storage = EnterpriseStorage(table, queue, FakeContainer(), clock=clocked([5000]))
        digest = storage.write_snapshot(RUN, SNAPSHOT)

        def build():
            return RunCoordinator(storage, table, RUN, digest, GeneratedPages(1200), clock=lambda: 5000,
                                  stuck_after_seconds=600)

        build().discover(max_pages=1)
        checkpoint = build().discover()
        self.assertEqual((checkpoint["discovered"], checkpoint["pages"]), (1200, 3))
        self.assertEqual(storage.read_discovery_page(RUN, job_of(document(1))), 0)
        self.assertEqual(storage.read_discovery_page(RUN, job_of(document(1200))), 2)
        again = build().discover()
        self.assertEqual(again["discovered"], 1200)
        self.assertEqual(queue.sent, 1200)

    def test_a_job_staged_by_a_later_page_fails_closed(self):
        table = SqliteTable()
        storage = EnterpriseStorage(table, CountingQueue(), FakeContainer(), clock=clocked([5000]))
        digest = storage.write_snapshot(RUN, SNAPSHOT)
        coordinator = RunCoordinator(storage, table, RUN, digest, PagedEntries([[document(1)], [document(2)]]),
                                     clock=lambda: 5000, stuck_after_seconds=600)
        storage.stage_discovered_batch(RUN, snapshot_digest=digest, entries=[document(1)], max_items=10,
                                       discovery_page=5)
        with self.assertRaisesRegex(DiscoveryError, "later page"):
            coordinator.discover()

    def test_a_staged_job_without_page_tracking_fails_closed(self):
        table = SqliteTable()
        storage = EnterpriseStorage(table, CountingQueue(), FakeContainer(), clock=clocked([5000]))
        digest = storage.write_snapshot(RUN, SNAPSHOT)
        storage.stage_discovered_batch(RUN, snapshot_digest=digest, entries=[document(1)], max_items=10)
        coordinator = RunCoordinator(storage, table, RUN, digest, PagedEntries([[document(1)]]),
                                     clock=lambda: 5000, stuck_after_seconds=600)
        with self.assertRaises(DiscoveryError):
            coordinator.discover()


class ScaleTests(unittest.TestCase):
    JOBS = 50000

    def build(self):
        now = [5000]
        table = FakeTable()
        storage = EnterpriseStorage(table, FakeQueue(), FakeContainer(), clock=clocked(now))
        digest = storage.write_snapshot(RUN, SNAPSHOT)
        ids = [enterprise_job_id("document", str(number)) for number in range(1, self.JOBS + 1)]
        stamp = "1970-01-01T01:23:20.000000Z"
        for job_id in ids:
            table.rows[(f"{RUN}-{job_id[:2]}", job_id)] = ({
                "PartitionKey": f"{RUN}-{job_id[:2]}", "RowKey": job_id, "run_id": RUN, "kind": "document",
                "source": "{}", "snapshot_digest": digest, "state": "completed", "claim_token": "",
                "processing_status": "success", "intent": "committed", "intent_id": "i", "changed_at": stamp},
                1)
        for start in range(0, self.JOBS, 100):
            storage.record_ledger_entry(RUN, f"manifest-{start:06d}", ids[start:start + 100], start // 100)
        storage.write_checkpoint(RUN, "discovery", {
            "run_id": RUN, "next_token": None, "pages": 500, "discovered": self.JOBS, "manifests": 500,
            "complete": True, "cross_page_duplicates": 0, "duplicate_sample": []}, progress=500)
        return now, table, storage, ids

    def test_streaming_verification_of_50k_jobs_is_bounded_in_memory_and_time(self):
        now, table, storage, ids = self.build()
        coordinator = RunCoordinator(storage, table, RUN, "0" * 64, PagedEntries([]), clock=lambda: 5000,
                                     stuck_after_seconds=600)
        reads = []
        point_read = table.get_entity
        table.get_entity = lambda **kwargs: reads.append(kwargs) or point_read(**kwargs)
        tracemalloc.start()
        started = time.monotonic()
        try:
            result = coordinator.verify()
            status = coordinator.status()
            peak = tracemalloc.get_traced_memory()[1]
        finally:
            tracemalloc.stop()
        elapsed = time.monotonic() - started
        self.assertTrue(result["verified_complete"], result["problems"])
        self.assertEqual(result["report"]["discovered"], self.JOBS)
        self.assertEqual(result["inventory"]["state_counts"]["completed"], self.JOBS)
        self.assertEqual(result["reconciled"], {"verified_jobs": self.JOBS})
        self.assertEqual(status["terminal"], self.JOBS)
        self.assertLessEqual(len(reads), 1)  # the checkpoint; never one read per job
        self.assertLess(peak, 15 * 1024 * 1024, f"peak {peak} bytes")
        self.assertLess(elapsed, 120, f"{elapsed:.1f}s")

    def test_verification_reads_each_job_partition_once_and_returns_status(self):
        now, table, storage, ids = self.build()
        coordinator = RunCoordinator(storage, table, RUN, "0" * 64, PagedEntries([]), clock=lambda: 5000,
                                     stuck_after_seconds=600)
        queried = {}
        plain = table.query_entities

        def counting(query_filter, *, parameters, **kwargs):
            queried[parameters["partition"]] = queried.get(parameters["partition"], 0) + 1
            return plain(query_filter, parameters=parameters, **kwargs)

        table.query_entities = counting
        result = coordinator.verify()
        jobs = [count for partition, count in queried.items() if partition.startswith(f"{RUN}-")]
        self.assertEqual((len(jobs), max(jobs)), (256, 1))
        self.assertEqual(result["status"]["terminal"], self.JOBS)

    def test_reconciliation_stays_blocked_by_any_unsettled_or_uncommitted_job(self):
        now, table, storage, ids = self.build()
        coordinator = RunCoordinator(storage, table, RUN, "0" * 64, PagedEntries([]), clock=lambda: 5000,
                                     stuck_after_seconds=600)
        self.assertEqual(coordinator.verify()["reconciled"], {"verified_jobs": self.JOBS})
        key = (f"{RUN}-{ids[0][:2]}", ids[0])
        row, version = table.rows[key]
        for change in ({"intent": "in_flight"}, {"state": "claimed", "claim_token": "c" * 32}):
            with self.subTest(change=change):
                table.rows[key] = ({**row, **change}, version)
                result = coordinator.verify()
                self.assertFalse(result["verified_complete"])
                self.assertIsNone(result["reconciled"])
                self.assertFalse(result["authorizes_marker_release"])
        table.rows[key] = (row, version)

    def test_lists_are_capped_but_counts_stay_exact_when_many_jobs_are_missing(self):
        now, table, storage, ids = self.build()
        for job_id in ids[:3000]:
            del table.rows[(f"{RUN}-{job_id[:2]}", job_id)]
        coordinator = RunCoordinator(storage, table, RUN, "0" * 64, PagedEntries([]), clock=lambda: 5000,
                                     stuck_after_seconds=600, max_listed=50)
        report = coordinator.verify()["report"]
        self.assertEqual((len(report["missing"]), report["counts"]["missing"]), (50, 3000))
        self.assertTrue(report["truncated"])
        self.assertFalse(report["verified_complete"])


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

    def test_checkpoint_store_rejects_regression_and_concurrent_writer(self):
        storage = EnterpriseStorage(FakeTable(), FakeQueue(), FakeContainer())
        store = TableCheckpointStore(storage, RUN)
        self.assertIsNone(store.load())
        store.save({"run_id": RUN, "pages": 2})
        with self.assertRaisesRegex(DiscoveryError, "backwards"):
            store.save({"run_id": RUN, "pages": 1})
        stale = TableCheckpointStore(storage, RUN)
        self.assertEqual(stale.load()["pages"], 2)
        store.save({"run_id": RUN, "pages": 3})
        with self.assertRaisesRegex(DiscoveryError, "concurrently"):
            stale.save({"run_id": RUN, "pages": 4})
        racing = TableCheckpointStore(storage, RUN)
        racing._loaded = True  # believes no checkpoint exists
        with self.assertRaisesRegex(DiscoveryError, "concurrently"):
            racing.save({"run_id": RUN, "pages": 5})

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
