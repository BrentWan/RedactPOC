import json
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch

from azure.core import MatchConditions
from azure.core.exceptions import ResourceExistsError, ResourceModifiedError, ResourceNotFoundError
from azure.data.tables import TableEntity, UpdateMode

from enterprise_storage import EnterpriseStorage, EnterpriseStorageError


RUN = "a" * 32
SNAPSHOT = {"rules": [{"rule": "synthetic"}], "lists": {"staff": ["fictional"]}}
SOURCE = {"list_item_id": 42, "drive_item_id": "drive-item", "name": "fictional.txt",
          "content_etag": "v1", "list_etag": "v2", "folders": ("synthetic",)}
EMAIL = {"message_id": "message", "change_key": "v1", "folder_id": "folder", "folders": ()}


class FakeTable:
    def __init__(self):
        self.rows = {}
        self.lock = threading.Lock()

    def create_entity(self, *, entity):
        key = (entity["PartitionKey"], entity["RowKey"])
        with self.lock:
            if key in self.rows:
                raise ResourceExistsError("duplicate")
            self.rows[key] = (dict(entity), 1)

    def get_entity(self, *, partition_key, row_key):
        with self.lock:
            key = (partition_key, row_key)
            if key not in self.rows:
                raise ResourceNotFoundError("missing")
            value, version = self.rows[key]
            result = TableEntity(value)
            result._metadata = {"etag": str(version), "timestamp": None}
            return result

    def update_entity(self, *, entity, mode, etag, match_condition):
        if mode != UpdateMode.REPLACE or match_condition != MatchConditions.IfNotModified:
            raise AssertionError("A conditional replacement is required")
        key = (entity["PartitionKey"], entity["RowKey"])
        with self.lock:
            _, version = self.rows[key]
            if etag != str(version):
                raise ResourceModifiedError("conflict")
            self.rows[key] = (dict(entity), version + 1)

    def query_entities(self, query_filter, *, parameters):
        if query_filter != "PartitionKey eq @partition and state eq @state":
            raise AssertionError("A partition-scoped pending query is required")
        with self.lock:
            matching = [(dict(row), version) for (partition, _), (row, version) in self.rows.items()
                        if partition == parameters["partition"] and row["state"] == parameters["state"]]
        for row, version in matching:
            entity = TableEntity(row)
            entity._metadata = {"etag": str(version), "timestamp": None}
            yield entity


class FakeBlob:
    def __init__(self):
        self.data = None

    def upload_blob(self, data, *, overwrite):
        if overwrite:
            raise AssertionError("Snapshots must not be overwritten")
        if self.data is not None:
            raise ResourceExistsError("exists")
        self.data = data

    def download_blob(self):
        return self

    def readall(self):
        if self.data is None:
            raise ResourceNotFoundError("missing")
        return self.data


class FakeContainer:
    def __init__(self):
        self.blobs = {}

    def get_blob_client(self, name):
        return self.blobs.setdefault(name, FakeBlob())


class FakeQueue:
    def __init__(self):
        self.messages = []
        self.lifetimes = []

    def send_message(self, content, *, time_to_live):
        self.messages.append(content)
        self.lifetimes.append(time_to_live)


class EnterpriseStorageTests(unittest.TestCase):
    def setUp(self):
        self.table = FakeTable()
        self.queue = FakeQueue()
        self.container = FakeContainer()
        self.store = EnterpriseStorage(self.table, self.queue, self.container)
        self.snapshot_digest = self.store.write_snapshot(RUN, SNAPSHOT)

    def add_document(self):
        return self.store.create_job(RUN, "document", "42", SOURCE, self.snapshot_digest)

    def test_snapshot_is_immutable_and_readback_is_verified(self):
        self.assertEqual(self.store.write_snapshot(RUN, SNAPSHOT), self.snapshot_digest)
        self.assertEqual(self.store.read_snapshot(RUN, self.snapshot_digest), SNAPSHOT)
        with self.assertRaisesRegex(EnterpriseStorageError, "does not match"):
            self.store.write_snapshot(RUN, {"rules": [], "lists": {}})
        self.container.blobs[f"{RUN}.json"].data = b"{}"
        with self.assertRaisesRegex(EnterpriseStorageError, "integrity"):
            self.store.read_snapshot(RUN, self.snapshot_digest)

    def test_idempotent_discovery_and_conflicting_metadata(self):
        job_id = self.add_document()
        self.assertEqual(self.add_document(), job_id)
        with self.assertRaisesRegex(EnterpriseStorageError, "Conflicting"):
            self.store.create_job(RUN, "document", "42",
                                  {**SOURCE, "content_etag": "v2"}, self.snapshot_digest)
        self.assertEqual(len(self.table.rows), 1)
        self.assertIsNone(self.store.claim(RUN, job_id))

    def test_conflicting_rediscovery_invalidates_an_existing_claim(self):
        job_id = self.add_document()
        claim = self.store.claim(RUN, job_id)
        with self.assertRaisesRegex(EnterpriseStorageError, "Conflicting"):
            self.store.create_job(RUN, "document", "42",
                                  {**SOURCE, "content_etag": "changed"}, self.snapshot_digest)
        with self.assertRaisesRegex(EnterpriseStorageError, "no longer valid"):
            self.store.finish(claim, "completed")
        self.assertIsNone(self.store.claim(RUN, job_id))

    def test_queue_message_contains_only_run_and_job_identifiers(self):
        job_id = self.add_document()
        self.store.publish(RUN, job_id)
        message = json.loads(self.queue.messages[0])
        self.assertEqual(message, {"run_id": RUN, "job_id": job_id})
        self.assertEqual(self.queue.lifetimes, [-1])
        self.assertNotIn("fictional", self.queue.messages[0])
        self.store.claim(RUN, job_id)
        with self.assertRaisesRegex(EnterpriseStorageError, "pending"):
            self.store.publish(RUN, job_id)

    def test_pending_republication_recovers_interrupted_dispatch_and_is_run_scoped(self):
        job_ids = [
            self.store.create_job(RUN, "document", str(number), {**SOURCE, "list_item_id": number},
                                  self.snapshot_digest)
            for number in range(1, 5)
        ]
        other_run = "b" * 32
        other_digest = self.store.write_snapshot(other_run, SNAPSHOT)
        self.store.create_job(other_run, "document", "42", SOURCE, other_digest)
        completed = self.store.claim(RUN, job_ids[0])
        self.store.finish(completed, "completed")
        in_flight = self.store.claim(RUN, job_ids[1])

        original_send = self.queue.send_message
        attempts = 0

        def interrupted(content, *, time_to_live):
            nonlocal attempts
            attempts += 1
            original_send(content, time_to_live=time_to_live)
            if attempts == 2:
                raise RuntimeError("queue response lost")

        with patch.object(self.queue, "send_message", side_effect=interrupted):
            with self.assertRaisesRegex(RuntimeError, "queue response lost"):
                self.store.republish_pending(RUN)
        self.assertEqual(self.store.republish_pending(RUN), 2)
        messages = [json.loads(message) for message in self.queue.messages]
        self.assertEqual({message["run_id"] for message in messages}, {RUN})
        self.assertEqual({message["job_id"] for message in messages}, set(job_ids[2:]))
        self.assertEqual(len(messages), 4)
        self.assertEqual(self.queue.lifetimes, [-1] * 4)
        self.store.finish(in_flight, "held")

    def test_pending_republication_racing_with_claim_cannot_create_a_second_claim(self):
        job_id = self.add_document()
        original_send = self.queue.send_message
        claims = []

        def claim_before_send(content, *, time_to_live):
            claims.append(self.store.claim(RUN, job_id))
            original_send(content, time_to_live=time_to_live)

        with patch.object(self.queue, "send_message", side_effect=claim_before_send):
            self.assertEqual(self.store.republish_pending(RUN), 1)
        self.assertIsNotNone(claims[0])
        self.assertIsNone(self.store.claim(RUN, job_id))

    def test_pending_republication_refuses_invalid_job_records(self):
        job_id = self.add_document()
        key = (f"{RUN}-{job_id[:2]}", job_id)
        self.table.rows[key][0]["snapshot_digest"] = "invalid"
        with self.assertRaises(EnterpriseStorageError):
            self.store.republish_pending(RUN)
        self.assertEqual(self.queue.messages, [])

    def test_only_one_worker_can_claim_even_on_duplicate_delivery(self):
        job_id = self.add_document()
        barrier = threading.Barrier(8)
        original = self.table.get_entity

        def concurrent_read(**kwargs):
            entity = original(**kwargs)
            barrier.wait(timeout=10)
            return entity

        with patch.object(self.table, "get_entity", side_effect=concurrent_read):
            with ThreadPoolExecutor(max_workers=8) as executor:
                claims = list(executor.map(lambda _: self.store.claim(RUN, job_id), range(8)))
        winners = [claim for claim in claims if claim is not None]
        self.assertEqual(len(winners), 1)
        self.assertEqual(winners[0].source, SOURCE)
        self.store.finish(winners[0], "held")
        self.assertIsNone(self.store.claim(RUN, job_id))

    def test_crashed_claim_is_not_automatically_retried(self):
        job_id = self.store.create_job(RUN, "email", "message", EMAIL, self.snapshot_digest)
        original = self.store.claim(RUN, job_id)
        restarted = EnterpriseStorage(self.table, self.queue, self.container)
        self.assertIsNone(restarted.claim(RUN, job_id))
        with self.assertRaisesRegex(EnterpriseStorageError, "no longer valid"):
            restarted.finish(type(original)(original.run_id, original.job_id, "0" * 32,
                                             original.kind, original.source,
                                             original.snapshot_digest), "completed")
        restarted.finish(original, "completed")

    def test_terminal_verification_rejects_mismatched_results(self):
        job_id = self.add_document()
        claim = self.store.claim(RUN, job_id)
        self.store.finish(claim, "held", processing_status="uncertain")
        self.store.verify_finished(RUN, job_id, outcome="held", processing_status="uncertain")
        for outcome, status in (("completed", "success"), ("held", "stopped"),
                                ("completed", "uncertain"), ("held", "success")):
            with self.subTest(outcome=outcome, status=status), self.assertRaises(EnterpriseStorageError):
                self.store.verify_finished(RUN, job_id, outcome=outcome, processing_status=status)

    def test_source_id_must_match_the_payload(self):
        with self.assertRaisesRegex(EnterpriseStorageError, "identity does not match"):
            self.store.create_job(RUN, "document", "different", SOURCE, self.snapshot_digest)
        with self.assertRaisesRegex(EnterpriseStorageError, "identity does not match"):
            self.store.create_job(RUN, "email", "different", EMAIL, self.snapshot_digest)
        self.assertEqual(self.table.rows, {})

    def test_missing_etag_or_bad_claim_state_fails_closed(self):
        job_id = self.add_document()
        entity = self.table.get_entity(partition_key=f"{RUN}-{job_id[:2]}", row_key=job_id)
        entity.metadata["etag"] = None
        with patch.object(self.table, "get_entity", return_value=entity):
            with self.assertRaisesRegex(EnterpriseStorageError, "no version"):
                self.store.claim(RUN, job_id)
        self.assertIsNotNone(self.store.claim(RUN, job_id))

    def test_500_synthetic_jobs_with_duplicate_deliveries_are_only_claimed_once(self):
        jobs = []
        for number in range(500):
            if number % 2:
                source_id = f"message-{number}"
                kind = "email"
                source = {**EMAIL, "message_id": source_id}
            else:
                source_id = str(number + 1)
                kind = "document"
                source = {**SOURCE, "list_item_id": number + 1}
            job_id = self.store.create_job(RUN, kind, source_id, source, self.snapshot_digest)
            self.store.publish(RUN, job_id)
            jobs.extend((job_id, job_id))

        def worker(job_id):
            claim = self.store.claim(RUN, job_id)
            if claim is not None:
                self.store.finish(claim, "held" if claim.kind == "email" else "completed")
            return claim

        with ThreadPoolExecutor(max_workers=8) as executor:
            claims = [claim for claim in executor.map(worker, jobs) if claim is not None]
        self.assertEqual(len(claims), 500)
        self.assertEqual(len({claim.job_id for claim in claims}), 500)
        self.assertEqual(len(self.queue.messages), 500)


if __name__ == "__main__":
    unittest.main()
