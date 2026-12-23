import json
import threading
import unittest
from datetime import datetime, timedelta, timezone
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import parse_qs, urlsplit
from unittest.mock import patch

from azure.core import MatchConditions
from azure.core.credentials import AzureSasCredential
from azure.core.exceptions import (
    ResourceExistsError, ResourceModifiedError, ResourceNotFoundError, ServiceRequestError,
)
from azure.core.paging import ItemPaged
from azure.core.pipeline.transport import HttpResponse, HttpTransport
from azure.data.tables import TableClient, TableEntity, UpdateMode

from connected_sources import documents, messages
from enterprise_identity import enterprise_job_id
from enterprise_storage import EnterpriseStorage, EnterpriseStorageError
from run_poc import PocError, snapshot
from test_connected_sources import DocumentGraph, MailGraph
from test_run_poc import FakeReader


RUN = "a" * 32
SNAPSHOT = snapshot(FakeReader())[3]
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
            if key not in self.rows:
                raise ResourceNotFoundError("missing")
            _, version = self.rows[key]
            if etag != str(version):
                raise ResourceModifiedError("conflict")
            self.rows[key] = (dict(entity), version + 1)

    def query_entities(self, query_filter, *, parameters, results_per_page=None):
        if query_filter not in ("PartitionKey eq @partition",
                                "PartitionKey eq @partition and state eq @state",
                                "PartitionKey eq @partition and state eq @state and RowKey gt @after"):
            raise AssertionError("A partition-scoped query is required")
        with self.lock:
            matching = [(dict(row), version) for (partition, _), (row, version) in self.rows.items()
                        if partition == parameters["partition"]
                        and ("state" not in parameters or row["state"] == parameters["state"])
                        and ("after" not in parameters or row["RowKey"] > parameters["after"])]
        matching.sort(key=lambda item: item[0]["RowKey"])
        entities = []
        for row, version in matching:
            entity = TableEntity(row)
            entity._metadata = {"etag": str(version), "timestamp": None}
            entities.append(entity)
        return FakePagedQuery(parameters["partition"], entities, results_per_page)


class FakePagedQuery:
    """Mirrors the SDK pager: iterable, and by_page() with a PartitionKey/RowKey continuation token."""

    def __init__(self, partition, entities, page_size):
        self.partition = partition
        self.entities = entities
        self.page_size = page_size
        self.continuation_token = None

    def __iter__(self):
        return iter(self.entities)

    def by_page(self, continuation_token=None):
        return FakePages(self.partition, self.entities, self.page_size, continuation_token)


class FakePages:
    def __init__(self, partition, entities, page_size, token):
        after = token["RowKey"] if token else None
        self.remaining = [e for e in entities if after is None or e["RowKey"] > after]
        self.partition = partition
        self.page_size = page_size
        self.continuation_token = None
        self.started = False

    def __iter__(self):
        return self

    def __next__(self):
        if self.started and self.continuation_token is None:
            raise StopIteration
        self.started = True  # the service returns one (possibly empty) page per request
        size = self.page_size or len(self.remaining) or 1
        page, self.remaining = self.remaining[:size], self.remaining[size:]
        self.continuation_token = (
            {"PartitionKey": self.partition, "RowKey": page[-1]["RowKey"]} if self.remaining else None)
        return page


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


class FakeTableResponse(HttpResponse):
    def __init__(self, request, *, rows, headers):
        super().__init__(request, None)
        self.status_code = 200
        self.headers = {"Content-Type": "application/json", **headers}
        self._body = json.dumps({"value": rows}).encode("utf-8")

    def body(self):
        return self._body


class FakeTableTransport(HttpTransport):
    def __init__(self, responses):
        self.responses = iter(responses)
        self.requests = []

    def send(self, request, **kwargs):
        self.requests.append(request)
        response = next(self.responses)
        if isinstance(response, Exception):
            raise response
        rows, headers = response
        return FakeTableResponse(request, rows=rows, headers=headers)

    def open(self):
        pass

    def close(self):
        pass

    def __exit__(self, *args):
        self.close()


class EnterpriseStorageTests(unittest.TestCase):
    def setUp(self):
        self.table = FakeTable()
        self.queue = FakeQueue()
        self.container = FakeContainer()
        self.store = EnterpriseStorage(self.table, self.queue, self.container)
        self.snapshot_digest = self.store.write_snapshot(RUN, SNAPSHOT)

    def add_document(self):
        return self.store.create_job(RUN, "document", "42", SOURCE, self.snapshot_digest)

    def test_discovered_batch_stages_jobs_without_publishing(self):
        entries = [{"kind": "document", "source": SOURCE}, {"kind": "email", "source": EMAIL}]
        result = self.store.stage_discovered_batch(
            RUN, snapshot_digest=self.snapshot_digest, entries=entries, max_items=2)
        self.assertEqual(result, {"observed": 2})
        self.assertEqual(len(self.table.rows), 2)
        self.assertEqual(self.queue.messages, [])
        for kind, source_id in (("document", "42"), ("email", "message")):
            job_id = enterprise_job_id(kind, source_id)
            self.assertEqual(self.table.rows[(f"{RUN}-{job_id[:2]}", job_id)][0]["state"], "pending")

    def test_discovery_batch_accepts_existing_source_discovery_shapes(self):
        found_documents = list(documents(DocumentGraph(), {"drive_id": "drive"},
                                         {"redaction_processed": "Status"}))
        found_emails = list(messages(MailGraph(), {
            "email": {"shared_mailbox": "mailbox", "mail_folder_path": "Inbox/Redact Emails"}}))
        entries = ([{"kind": "document", "source": item} for item in found_documents]
                   + [{"kind": "email", "source": item} for item in found_emails])
        self.assertEqual(self.store.stage_discovered_batch(
            RUN, snapshot_digest=self.snapshot_digest, entries=entries, max_items=3), {"observed": 3})
        for entry in entries:
            source = entry["source"]
            source_id = str(source["list_item_id"]) if entry["kind"] == "document" else source["message_id"]
            claim = self.store.claim(RUN, enterprise_job_id(entry["kind"], source_id))
            self.assertEqual(claim.source, source)
        self.assertEqual(self.queue.messages, [])

    def test_discovery_batch_validates_all_sources_before_writing(self):
        document = {"kind": "document", "source": SOURCE}
        invalid_batches = (
            ([document, document], 2),
            ([document, {"kind": "email", "source": {}}], 2),
            ([document, {"kind": "document", "source": {**SOURCE, "list_item_id": 43, "name": "x" * 40000}}], 2),
            ([document, {"kind": "email", "source": EMAIL}], 1),
            (iter([document]), 1),
            ([document], True),
            ([document], 1001),
        )
        for entries, limit in invalid_batches:
            with self.subTest(limit=limit), self.assertRaises(EnterpriseStorageError):
                self.store.stage_discovered_batch(
                    RUN, snapshot_digest=self.snapshot_digest, entries=entries, max_items=limit)
            self.assertEqual(self.table.rows, {})
        self.assertEqual(self.queue.messages, [])

    def test_discovery_batch_requires_a_verified_snapshot_before_writing(self):
        self.container.blobs[f"{RUN}.json"].data = b"{}"
        with self.assertRaisesRegex(EnterpriseStorageError, "integrity"):
            self.store.stage_discovered_batch(
                RUN, snapshot_digest=self.snapshot_digest,
                entries=[{"kind": "document", "source": SOURCE}], max_items=1)
        self.assertEqual(self.table.rows, {})
        self.assertEqual(self.queue.messages, [])

    def test_discovery_batch_rejects_unrestorable_snapshot_before_writing(self):
        invalid_snapshots = (
            ({"rules": [], "lists": {}}, "snapshot is invalid"),
            ({**SNAPSHOT, "rules": [{"Active": "invalid"}]}, "Invalid Active"),
            ({**SNAPSHOT, "lists": {**SNAPSHOT["lists"],
                                    "former staff list": ["NOT NORMALISED"]}},
             "reference-list snapshot is invalid"),
        )
        for index, (value, message) in enumerate(invalid_snapshots):
            with self.subTest(message=message):
                run_id = f"{index:032x}"
                digest = self.store.write_snapshot(run_id, value)
                with self.assertRaisesRegex(PocError, message):
                    self.store.stage_discovered_batch(
                        run_id, snapshot_digest=digest,
                        entries=[{"kind": "document", "source": SOURCE}], max_items=1)
                self.assertEqual(self.table.rows, {})
                self.assertEqual(self.queue.messages, [])

    def test_discovery_batch_captures_sources_before_snapshot_read(self):
        source = {**SOURCE, "extra": {"label": "original"}}
        read_snapshot = self.store.read_snapshot

        def mutate_source(*args):
            source["extra"]["label"] = "changed"
            return read_snapshot(*args)

        with patch.object(self.store, "read_snapshot", side_effect=mutate_source):
            self.store.stage_discovered_batch(
                RUN, snapshot_digest=self.snapshot_digest,
                entries=[{"kind": "document", "source": source}], max_items=1)
        job_id = enterprise_job_id("document", "42")
        row = self.table.rows[(f"{RUN}-{job_id[:2]}", job_id)][0]
        self.assertEqual(json.loads(row["source"])["extra"]["label"], "original")

    def test_interrupted_discovery_batch_can_be_replayed_without_publishing(self):
        entries = [{"kind": "document", "source": SOURCE}, {"kind": "email", "source": EMAIL}]
        create = self.table.create_entity
        count = 0

        def interrupt(*, entity):
            nonlocal count
            count += 1
            if count == 2:
                raise RuntimeError("fictional interrupted write")
            return create(entity=entity)

        with patch.object(self.table, "create_entity", side_effect=interrupt):
            with self.assertRaisesRegex(RuntimeError, "interrupted write"):
                self.store.stage_discovered_batch(
                    RUN, snapshot_digest=self.snapshot_digest, entries=entries, max_items=2)
        self.assertEqual(len(self.table.rows), 1)
        self.assertEqual(self.queue.messages, [])
        result = self.store.stage_discovered_batch(
            RUN, snapshot_digest=self.snapshot_digest, entries=entries, max_items=2)
        self.assertEqual(result, {"observed": 2})
        self.assertEqual(len(self.table.rows), 2)
        self.assertEqual(self.queue.messages, [])

    def test_empty_or_repeated_discovery_batch_does_not_prove_completion(self):
        entry = {"kind": "document", "source": SOURCE}
        self.assertEqual(self.store.stage_discovered_batch(
            RUN, snapshot_digest=self.snapshot_digest, entries=[], max_items=1), {"observed": 0})
        for _ in range(2):
            self.assertEqual(self.store.stage_discovered_batch(
                RUN, snapshot_digest=self.snapshot_digest, entries=[entry], max_items=1), {"observed": 1})
        self.assertEqual(len(self.table.rows), 1)
        self.assertEqual(self.queue.messages, [])

    def test_conflicting_staged_source_requires_reconciliation(self):
        job_id = self.add_document()
        claim = self.store.claim(RUN, job_id)
        with self.assertRaisesRegex(EnterpriseStorageError, "Conflicting"):
            self.store.stage_discovered_batch(
                RUN, snapshot_digest=self.snapshot_digest,
                entries=[{"kind": "document", "source": {**SOURCE, "content_etag": "changed"}}],
                max_items=1)
        self.assertEqual(self.table.rows[(f"{RUN}-{job_id[:2]}", job_id)][0]["state"], "reconciliation")
        with self.assertRaisesRegex(EnterpriseStorageError, "no longer valid"):
            self.store.finish(claim, "completed")
        self.assertEqual(self.queue.messages, [])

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
        self.assertEqual(self.store.observe_job(RUN, job_id)["reconciliation"],
                         {"prior_state": "claimed", "reason": "metadata_conflict"})
        with self.assertRaisesRegex(EnterpriseStorageError, "no longer valid"):
            self.store.finish(claim, "completed")
        self.assertIsNone(self.store.claim(RUN, job_id))

    def test_every_state_change_records_a_utc_change_time_from_the_injected_clock(self):
        now = [datetime(2026, 12, 23, 9, 0, 0, tzinfo=timezone.utc)]
        store = EnterpriseStorage(self.table, self.queue, self.container, clock=lambda: now[0])
        job_id = store.create_job(RUN, "document", "42", SOURCE, self.snapshot_digest)
        row = self.table.rows[(f"{RUN}-{job_id[:2]}", job_id)][0]
        self.assertEqual(row["changed_at"], "2026-12-23T09:00:00.000000Z")
        for step in ("claim", "intent", "finish"):
            now[0] += timedelta(minutes=5)
            if step == "claim":
                claim = store.claim(RUN, job_id)
            elif step == "intent":
                store.begin_write_intent(claim)
            else:
                store.finish(claim, "completed", processing_status="success")
            self.assertEqual(self.table.rows[(f"{RUN}-{job_id[:2]}", job_id)][0]["changed_at"],
                             now[0].strftime("%Y-%m-%dT%H:%M:%S.%fZ"))
        listed = store.list_jobs_page(RUN, page_size=5, first_shard=int(job_id[:2], 16),
                                      end_shard=int(job_id[:2], 16) + 1)["jobs"][0]
        self.assertEqual(listed["changed_at"], now[0])
        with self.assertRaisesRegex(EnterpriseStorageError, "timezone-aware"):
            EnterpriseStorage(self.table, self.queue, self.container, clock=datetime.now).create_job(
                RUN, "email", "message", EMAIL, self.snapshot_digest)

    def test_rows_without_a_change_time_list_with_an_unknown_time(self):
        job_id = self.add_document()
        del self.table.rows[(f"{RUN}-{job_id[:2]}", job_id)][0]["changed_at"]
        job = next(self.store.iter_jobs(RUN, first_shard=int(job_id[:2], 16),
                                        end_shard=int(job_id[:2], 16) + 1))
        self.assertIsNone(job["changed_at"])

    def seed_jobs(self, count):
        ids = []
        for number in range(1, count + 1):
            ids.append(self.store.create_job(RUN, "document", str(number),
                                             {**SOURCE, "list_item_id": number}, self.snapshot_digest))
        return ids

    def test_job_listing_pages_are_bounded_ordered_and_resumable(self):
        ids = self.seed_jobs(40)
        claim = self.store.claim(RUN, ids[3])
        seen, cursor, pages = [], None, 0
        while True:
            result = self.store.list_jobs_page(RUN, page_size=7, continuation=cursor)
            self.assertLessEqual(len(result["jobs"]), 7)
            seen.extend(result["jobs"])
            pages += 1
            cursor = result["continuation"]
            if cursor is None:
                break
        self.assertEqual(sorted(job["job_id"] for job in seen), sorted(ids))
        order = [(job["job_id"][:2], job["job_id"]) for job in seen]
        self.assertEqual(order, sorted(order))
        self.assertGreaterEqual(pages, 256)
        self.assertEqual(next(j for j in seen if j["job_id"] == ids[3])["state"], "claimed")
        counts = self.store.count_jobs(RUN)
        self.assertEqual((counts["total"], counts["state_counts"]["pending"],
                          counts["state_counts"]["claimed"]), (40, 39, 1))
        self.assertEqual([j["job_id"] for j in self.store.iter_jobs(RUN, state="claimed")], [ids[3]])
        self.assertIsNotNone(claim)

    def test_job_listing_is_partition_aware_and_validates_its_inputs(self):
        ids = self.seed_jobs(30)
        low = [job_id for job_id in ids if int(job_id[:2], 16) < 128]
        listed = [j["job_id"] for j in self.store.iter_jobs(RUN, page_size=3, first_shard=0, end_shard=128)]
        self.assertEqual(sorted(listed), sorted(low))
        cursor = self.store.list_jobs_page(RUN, page_size=3, first_shard=0, end_shard=128)["continuation"]
        for kwargs in ({"page_size": 3, "first_shard": 0, "end_shard": 129},
                       {"page_size": 4, "first_shard": 0, "end_shard": 128},
                       {"page_size": 3, "first_shard": 0, "end_shard": 128, "state": "pending"}):
            with self.subTest(kwargs=kwargs), self.assertRaisesRegex(EnterpriseStorageError, "continuation"):
                self.store.list_jobs_page(RUN, continuation=cursor, **kwargs)
        for kwargs in ({"page_size": 0}, {"page_size": 1001}, {"page_size": True},
                       {"page_size": 5, "first_shard": 5, "end_shard": 5},
                       {"page_size": 5, "end_shard": 257}, {"page_size": 5, "state": "bogus"}):
            with self.subTest(kwargs=kwargs), self.assertRaises(EnterpriseStorageError):
                self.store.list_jobs_page(RUN, **kwargs)

    def test_job_listing_marks_invalid_records_without_trusting_them(self):
        job_id = self.add_document()
        self.table.rows[(f"{RUN}-{job_id[:2]}", job_id)][0]["state"] = "bogus"
        job = next(self.store.iter_jobs(RUN, first_shard=int(job_id[:2], 16),
                                        end_shard=int(job_id[:2], 16) + 1))
        self.assertEqual((job["job_id"], job["state"]), (job_id, "invalid_record"))
        self.assertEqual(self.store.count_jobs(RUN)["state_counts"]["invalid_record"], 1)

    def test_checkpoint_writes_are_conditional_and_monotonic(self):
        self.assertIsNone(self.store.read_checkpoint(RUN, "discovery"))
        first = self.store.write_checkpoint(RUN, "discovery", {"pages": 1}, progress=1)
        self.assertEqual(first.value, {"pages": 1})
        with self.assertRaisesRegex(EnterpriseStorageError, "concurrently"):
            self.store.write_checkpoint(RUN, "discovery", {"pages": 2}, progress=2)
        second = self.store.write_checkpoint(RUN, "discovery", {"pages": 2}, progress=2,
                                             expected_version=first.version)
        with self.assertRaisesRegex(EnterpriseStorageError, "concurrently"):
            self.store.write_checkpoint(RUN, "discovery", {"pages": 3}, progress=3,
                                        expected_version=first.version)
        with self.assertRaisesRegex(EnterpriseStorageError, "backwards"):
            self.store.write_checkpoint(RUN, "discovery", {"pages": 1}, progress=1,
                                        expected_version=second.version)
        self.assertEqual(self.store.read_checkpoint(RUN, "discovery").value, {"pages": 2})
        for bad in ({"name": "a/b"}, {"progress": -1}, {"value": []}, {"value": {"x": "y" * 40000}}):
            args = {"name": "discovery", "value": {}, "progress": 0, **bad}
            with self.subTest(bad=bad), self.assertRaises(EnterpriseStorageError):
                self.store.write_checkpoint(RUN, args["name"], args["value"], progress=args["progress"])

    def test_ledger_rows_are_create_only_streamed_and_replay_checked(self):
        ids = self.seed_jobs(5)
        self.store.record_ledger_entry(RUN, "manifest-a", ids[:3], 0)
        self.store.record_ledger_entry(RUN, "manifest-a", ids[:3], 0)
        self.store.record_ledger_entry(RUN, "manifest-b", ids[3:], 1)
        with self.assertRaisesRegex(EnterpriseStorageError, "differs"):
            self.store.record_ledger_entry(RUN, "manifest-a", ids[:2], 0)
        entries = list(self.store.iter_ledger_entries(RUN, page_size=1))
        self.assertEqual([(e.key, e.item_ids, e.page) for e in entries],
                         [("manifest-a", tuple(ids[:3]), 0), ("manifest-b", tuple(ids[3:]), 1)])
        for bad in (["not-a-digest"], [ids[0]] * 600):
            with self.subTest(bad=len(bad)), self.assertRaises(EnterpriseStorageError):
                self.store.record_ledger_entry(RUN, "manifest-c", bad, 0)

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

    def test_bounded_republication_resumes_across_partitions_without_exceeding_limits(self):
        jobs = [self.store.create_job(RUN, "document", str(number), {**SOURCE, "list_item_id": number},
                                      self.snapshot_digest) for number in range(1, 21)]
        self.store.claim(RUN, jobs[0])
        other_run = "b" * 32
        other_digest = self.store.write_snapshot(other_run, SNAPSHOT)
        self.store.create_job(other_run, "document", "42", SOURCE, other_digest)
        cursor = None
        total = 0
        for _ in range(300):
            batch = self.store.republish_pending_batch(RUN, max_messages=2, max_partitions=3,
                                                       continuation=cursor)
            self.assertLessEqual(batch["published"], 2)
            self.assertLessEqual(batch["partitions_queried"], 3)
            total += batch["published"]
            cursor = batch["continuation"]
            if cursor is None:
                break
        else:
            self.fail("Synthetic pass did not finish")
        messages = [json.loads(message) for message in self.queue.messages]
        self.assertEqual(total, 19)
        self.assertEqual({message["job_id"] for message in messages}, set(jobs[1:]))
        self.assertEqual(len(messages), 19)
        self.assertEqual({message["run_id"] for message in messages}, {RUN})
        self.assertEqual(self.queue.lifetimes, [-1] * 19)

    def test_bounded_republication_does_not_return_a_cursor_after_uncertain_send(self):
        job_id = self.add_document()
        cursor = {"run_id": RUN, "shard": int(job_id[:2], 16), "after": None}
        send = self.queue.send_message

        def lose_response(content, *, time_to_live):
            send(content, time_to_live=time_to_live)
            raise RuntimeError("queue response lost")

        with patch.object(self.queue, "send_message", side_effect=lose_response):
            with self.assertRaisesRegex(RuntimeError, "queue response lost"):
                self.store.republish_pending_batch(RUN, max_messages=1, max_partitions=1,
                                                   continuation=cursor)
        result = self.store.republish_pending_batch(RUN, max_messages=1, max_partitions=1,
                                                    continuation=cursor)
        self.assertEqual(result["published"], 1)
        self.assertEqual(len(self.queue.messages), 2)
        self.assertIsNotNone(self.store.claim(RUN, job_id))
        self.assertIsNone(self.store.claim(RUN, job_id))

    def test_bounded_republication_resumes_within_a_partition(self):
        source_ids = []
        for number in range(1, 10000):
            if enterprise_job_id("document", str(number)).startswith("00"):
                source_ids.append(number)
                if len(source_ids) == 3:
                    break
        self.assertEqual(len(source_ids), 3)
        jobs = {self.store.create_job(RUN, "document", str(number), {**SOURCE, "list_item_id": number},
                                      self.snapshot_digest) for number in source_ids}
        cursor = None
        for index in range(3):
            result = self.store.republish_pending_batch(RUN, max_messages=1, max_partitions=1,
                                                        continuation=cursor)
            self.assertEqual(result["published"], 1)
            self.assertEqual(result["partitions_queried"], 1)
            cursor = result["continuation"]
            self.assertEqual(cursor["shard"], 0)
            self.assertEqual(cursor["after"], sorted(jobs)[index])
        self.assertEqual({json.loads(message)["job_id"] for message in self.queue.messages}, jobs)
        self.assertEqual(len(self.queue.messages), 3)

    def test_bounded_republication_rejects_repeated_rows_before_sending_twice(self):
        job_id = self.add_document()
        cursor = {"run_id": RUN, "shard": int(job_id[:2], 16), "after": None}
        original_query = self.table.query_entities

        def duplicate(query, *, parameters, results_per_page):
            for entity in original_query(query, parameters=parameters, results_per_page=results_per_page):
                yield entity
                yield entity

        with patch.object(self.table, "query_entities", side_effect=duplicate):
            with self.assertRaisesRegex(EnterpriseStorageError, "ordering"):
                self.store.republish_pending_batch(RUN, max_messages=2, max_partitions=1,
                                                   continuation=cursor)
        self.assertEqual(len(self.queue.messages), 1)

    def test_bounded_republication_surfaces_interrupted_page_after_partial_send(self):
        job_id = self.add_document()
        cursor = {"run_id": RUN, "shard": int(job_id[:2], 16), "after": None}
        original_query = self.table.query_entities

        def interrupted(query, *, parameters, results_per_page):
            yield from original_query(query, parameters=parameters, results_per_page=results_per_page)
            raise RuntimeError("fictional paging failure")

        with patch.object(self.table, "query_entities", side_effect=interrupted):
            with self.assertRaisesRegex(RuntimeError, "paging failure"):
                self.store.republish_pending_batch(RUN, max_messages=2, max_partitions=1,
                                                   continuation=cursor)
        self.assertEqual(len(self.queue.messages), 1)
        self.store.republish_pending_batch(RUN, max_messages=1, max_partitions=1, continuation=cursor)
        self.assertEqual(len(self.queue.messages), 2)

    def test_bounded_republication_can_race_with_a_claim_without_a_second_claim(self):
        job_id = self.add_document()
        cursor = {"run_id": RUN, "shard": int(job_id[:2], 16), "after": None}
        send = self.queue.send_message
        claims = []

        def claim_before_send(content, *, time_to_live):
            claims.append(self.store.claim(RUN, job_id))
            send(content, time_to_live=time_to_live)

        with patch.object(self.queue, "send_message", side_effect=claim_before_send):
            result = self.store.republish_pending_batch(
                RUN, max_messages=1, max_partitions=1, continuation=cursor)
        self.assertEqual(result["published"], 1)
        self.assertIsNotNone(claims[0])
        self.assertIsNone(self.store.claim(RUN, job_id))

    def test_bounded_republication_rejects_invalid_limits_and_cursors_before_query(self):
        cases = [
            (0, 1, None), (True, 1, None), (1, 0, None), (1, 257, None),
            (1, True, None), (1, 1, {}), (1, 1, {"run_id": "b" * 32, "shard": 0, "after": None}),
            (1, 1, {"run_id": RUN, "shard": True, "after": None}),
            (1, 1, {"run_id": RUN, "shard": 256, "after": None}),
            (1, 1, {"run_id": RUN, "shard": 0, "after": "ff" * 32}),
        ]
        with patch.object(self.table, "query_entities") as query:
            for messages, partitions, cursor in cases:
                with self.subTest(messages=messages, partitions=partitions, cursor=cursor), \
                        self.assertRaises(EnterpriseStorageError):
                    self.store.republish_pending_batch(RUN, max_messages=messages,
                                                       max_partitions=partitions, continuation=cursor)
            query.assert_not_called()
        self.assertEqual(self.queue.messages, [])

    def test_service_page_republication_resumes_with_sdk_continuation(self):
        first = self.add_document()
        shard = first[:2]
        second_number = next(number for number in range(1, 10000)
                             if number != 42 and enterprise_job_id("document", str(number)).startswith(shard))
        second = self.store.create_job(
            RUN, "document", str(second_number), {**SOURCE, "list_item_id": second_number}, self.snapshot_digest)
        jobs = sorted((first, second))
        partition = f"{RUN}-{shard}"
        rows = [self.table.get_entity(partition_key=partition, row_key=job_id) for job_id in jobs]
        service_token = {"PartitionKey": partition, "RowKey": "opaque-next"}
        requests = []

        def get_page(token):
            requests.append(token)
            return (service_token, [rows[0]]) if token is None else (None, [rows[1]])

        cursor = {"run_id": RUN, "shard": int(shard, 16), "table_token": None,
                  "last": None, "page_size": 1}
        with patch.object(self.table, "query_entities", side_effect=lambda *args, **kwargs: ItemPaged(
                get_page, lambda response: response)) as query:
            first_result = self.store.republish_pending_page(RUN, max_messages=1, continuation=cursor)
            self.assertEqual(first_result["published"], 1)
            self.assertEqual(first_result["pages_queried"], 1)
            self.assertEqual(first_result["continuation"]["table_token"], service_token)
            self.assertEqual(first_result["continuation"]["last"], jobs[0])
            second_result = self.store.republish_pending_page(
                RUN, max_messages=1, continuation=first_result["continuation"])
        self.assertEqual(second_result["published"], 1)
        self.assertEqual(second_result["continuation"]["shard"], int(shard, 16) + 1)
        self.assertEqual(requests, [None, service_token])
        self.assertEqual(query.call_count, 2)
        self.assertEqual(query.call_args_list[0], query.call_args_list[1])
        self.assertEqual(query.call_args.args[0], "PartitionKey eq @partition and state eq @state")
        self.assertEqual(query.call_args.kwargs["parameters"], {"partition": partition, "state": "pending"})
        self.assertEqual(query.call_args.kwargs["results_per_page"], 1)
        self.assertEqual([json.loads(message)["job_id"] for message in self.queue.messages], jobs)

    def test_service_page_uses_real_tables_sdk_without_network(self):
        job_id = self.add_document()
        shard = int(job_id[:2], 16)
        partition = f"{RUN}-{shard:02x}"
        row = dict(self.table.get_entity(partition_key=partition, row_key=job_id))
        row["odata.etag"] = 'W/"synthetic"'
        transport = FakeTableTransport([
            ([], {"x-ms-continuation-NextPartitionKey": partition,
                  "x-ms-continuation-NextRowKey": "synthetic-next"}),
            ([row], {}),
        ])
        client = TableClient("https://example.invalid", "synthetic",
                             credential=AzureSasCredential("sig=fictional"), transport=transport)
        store = EnterpriseStorage(client, self.queue, self.container)
        cursor = {"run_id": RUN, "shard": shard, "table_token": None,
                  "last": None, "page_size": 5}
        first = store.republish_pending_page(RUN, max_messages=5, continuation=cursor)
        self.assertEqual(first["published"], 0)
        self.assertEqual(first["continuation"]["table_token"],
                         {"PartitionKey": partition, "RowKey": "synthetic-next"})
        second = store.republish_pending_page(RUN, max_messages=5, continuation=first["continuation"])
        self.assertEqual(second["published"], 1)
        self.assertEqual([json.loads(message)["job_id"] for message in self.queue.messages], [job_id])
        self.assertEqual(len(transport.requests), 2)
        query1, query2 = [parse_qs(urlsplit(request.url).query) for request in transport.requests]
        self.assertEqual(query1["$top"], ["5"])
        self.assertEqual(query1["$filter"], query2["$filter"])
        self.assertEqual(query1["$top"], query2["$top"])
        self.assertEqual(query2["NextPartitionKey"], [partition])
        self.assertEqual(query2["NextRowKey"], ["synthetic-next"])

    def test_investigation_page_uses_real_sdk_nullable_token(self):
        job_id = self.add_document()
        self.store.claim(RUN, job_id)
        shard = int(job_id[:2], 16)
        partition = f"{RUN}-{shard:02x}"
        row = dict(self.table.get_entity(partition_key=partition, row_key=job_id))
        row["odata.etag"] = 'W/"synthetic"'
        transport = FakeTableTransport([
            ([], {"x-ms-continuation-NextRowKey": "synthetic-next"}),
            ([row], {}),
        ])
        client = TableClient("https://example.invalid", "synthetic",
                             credential=AzureSasCredential("sig=fictional"), transport=transport)
        store = EnterpriseStorage(client, self.queue, self.container)
        cursor = {"run_id": RUN, "state": "claimed", "shard": shard, "table_token": None,
                  "last": None, "page_size": 5}
        first = store.observe_investigation_page(RUN, state="claimed", max_items=5, continuation=cursor)
        self.assertEqual(first["job_ids"], [])
        self.assertEqual(first["continuation"]["table_token"],
                         {"PartitionKey": None, "RowKey": "synthetic-next"})
        second = store.observe_investigation_page(
            RUN, state="claimed", max_items=5, continuation=first["continuation"])
        self.assertEqual(second["job_ids"], [job_id])
        query = parse_qs(urlsplit(transport.requests[1].url).query)
        self.assertNotIn("NextPartitionKey", query)
        self.assertEqual(query["NextRowKey"], ["synthetic-next"])
        self.assertEqual(self.queue.messages, [])

    def test_sdk_paging_surfaces_transport_failure_without_sending(self):
        transport = FakeTableTransport([ServiceRequestError("synthetic transport failure")])
        client = TableClient("https://example.invalid", "synthetic",
                             credential=AzureSasCredential("sig=fictional"),
                             transport=transport, retry_total=0)
        store = EnterpriseStorage(client, self.queue, self.container)
        with self.assertRaisesRegex(ServiceRequestError, "synthetic transport failure"):
            store.republish_pending_page(RUN, max_messages=1)
        self.assertEqual(len(transport.requests), 1)
        self.assertEqual(self.queue.messages, [])

    def test_sdk_page_without_entity_version_does_not_send(self):
        job_id = self.add_document()
        shard = int(job_id[:2], 16)
        row = dict(self.table.get_entity(partition_key=f"{RUN}-{shard:02x}", row_key=job_id))
        transport = FakeTableTransport([([row], {})])
        client = TableClient("https://example.invalid", "synthetic",
                             credential=AzureSasCredential("sig=fictional"), transport=transport)
        store = EnterpriseStorage(client, self.queue, self.container)
        cursor = {"run_id": RUN, "shard": shard, "table_token": None,
                  "last": None, "page_size": 1}
        with self.assertRaisesRegex(EnterpriseStorageError, "no version"):
            store.republish_pending_page(RUN, max_messages=1, continuation=cursor)
        self.assertEqual(self.queue.messages, [])

    def test_empty_service_page_keeps_its_continuation(self):
        token = {"PartitionKey": f"{RUN}-00", "RowKey": "next"}
        calls = []

        def get_page(current):
            calls.append(current)
            return token, []

        with patch.object(self.table, "query_entities", return_value=ItemPaged(
                get_page, lambda response: response)):
            result = self.store.republish_pending_page(RUN, max_messages=10)
        self.assertEqual(result["published"], 0)
        self.assertEqual(result["continuation"]["shard"], 0)
        self.assertEqual(result["continuation"]["table_token"], token)
        self.assertEqual(calls, [None])
        self.assertEqual(self.queue.messages, [])

    def test_service_page_rejects_duplicate_and_cross_partition_rows(self):
        job_id = self.add_document()
        shard = int(job_id[:2], 16)
        row = self.table.get_entity(partition_key=f"{RUN}-{shard:02x}", row_key=job_id)
        foreign = TableEntity(dict(row))
        foreign["PartitionKey"] = f"{RUN}-{(shard + 1) % 256:02x}"
        cursor = {"run_id": RUN, "shard": shard, "table_token": None, "last": None, "page_size": 2}
        for rows in ([row, row], [foreign]):
            with self.subTest(rows=rows), patch.object(
                    self.table, "query_entities", return_value=ItemPaged(
                        lambda token: (None, rows), lambda response: response)):
                with self.assertRaises(EnterpriseStorageError):
                    self.store.republish_pending_page(RUN, max_messages=2, continuation=cursor)
        self.assertEqual(self.queue.messages, [])

    def test_service_page_rejects_invalid_cursor_and_repeated_token(self):
        token = {"PartitionKey": None, "RowKey": "next"}
        cursor = {"run_id": RUN, "shard": 0, "table_token": token, "last": None, "page_size": 1}
        invalid = [{**cursor, "page_size": True}, {**cursor, "page_size": 1.0},
                   {**cursor, "table_token": {"PartitionKey": 5, "RowKey": None}},
                   {**cursor, "run_id": "b" * 32}]
        with patch.object(self.table, "query_entities") as query:
            for value in invalid:
                with self.subTest(value=value), self.assertRaises(EnterpriseStorageError):
                    self.store.republish_pending_page(RUN, max_messages=1, continuation=value)
            query.assert_not_called()
        with patch.object(self.table, "query_entities", return_value=ItemPaged(
                lambda current: (token, []), lambda response: response)):
            with self.assertRaisesRegex(EnterpriseStorageError, "did not advance"):
                self.store.republish_pending_page(RUN, max_messages=1, continuation=cursor)
        self.assertEqual(self.queue.messages, [])

    def test_service_page_rejects_oversized_or_invalid_responses_before_sending(self):
        job_id = self.add_document()
        shard = int(job_id[:2], 16)
        row = self.table.get_entity(partition_key=f"{RUN}-{shard:02x}", row_key=job_id)
        cursor = {"run_id": RUN, "shard": shard, "table_token": None, "last": None, "page_size": 1}
        for response in ((None, [row, row]), ({"bad": "token"}, [row])):
            with self.subTest(response=response), patch.object(
                    self.table, "query_entities", return_value=ItemPaged(
                        lambda token: response, lambda value: value)):
                with self.assertRaises(EnterpriseStorageError):
                    self.store.republish_pending_page(RUN, max_messages=1, continuation=cursor)
        self.assertEqual(self.queue.messages, [])

    def test_service_page_interruption_does_not_send_partial_page(self):
        job_id = self.add_document()
        shard = int(job_id[:2], 16)
        row = self.table.get_entity(partition_key=f"{RUN}-{shard:02x}", row_key=job_id)
        cursor = {"run_id": RUN, "shard": shard, "table_token": None, "last": None, "page_size": 2}

        def interrupted():
            yield row
            raise RuntimeError("interrupted page")

        with patch.object(self.table, "query_entities", return_value=ItemPaged(
                lambda token: (None, interrupted()), lambda response: response)):
            with self.assertRaisesRegex(RuntimeError, "interrupted page"):
                self.store.republish_pending_page(RUN, max_messages=2, continuation=cursor)
        self.assertEqual(self.queue.messages, [])

    def test_service_page_surfaces_uncertain_send_and_does_not_authorize_retry(self):
        job_id = self.add_document()
        shard = int(job_id[:2], 16)
        row = self.table.get_entity(partition_key=f"{RUN}-{shard:02x}", row_key=job_id)
        cursor = {"run_id": RUN, "shard": shard, "table_token": None, "last": None, "page_size": 1}
        send = self.queue.send_message

        def lose_response(content, *, time_to_live):
            send(content, time_to_live=time_to_live)
            raise RuntimeError("queue response lost")

        with patch.object(self.table, "query_entities", side_effect=lambda *args, **kwargs: ItemPaged(
                lambda token: (None, [row]), lambda response: response)), \
                patch.object(self.queue, "send_message", side_effect=lose_response):
            with self.assertRaisesRegex(RuntimeError, "queue response lost"):
                self.store.republish_pending_page(RUN, max_messages=1, continuation=cursor)
        self.assertEqual(len(self.queue.messages), 1)
        self.assertIsNotNone(self.store.claim(RUN, job_id))
        self.assertIsNone(self.store.claim(RUN, job_id))

    def test_investigation_page_observes_quarantine_without_writing(self):
        job_id = self.add_document()
        self.store.quarantine_failed_claim(self.store.claim(RUN, job_id))
        shard = int(job_id[:2], 16)
        partition = f"{RUN}-{shard:02x}"
        row = self.table.get_entity(partition_key=partition, row_key=job_id)
        original_rows = {key: (dict(value), version) for key, (value, version) in self.table.rows.items()}
        token = {"PartitionKey": None, "RowKey": "next"}
        requests = []

        def get_page(current):
            requests.append(current)
            return (token, []) if current is None else (None, [row])

        cursor = {"run_id": RUN, "state": "reconciliation", "shard": shard, "table_token": None,
                  "last": None, "page_size": 5}
        with patch.object(self.table, "query_entities", side_effect=lambda *args, **kwargs: ItemPaged(
                get_page, lambda response: response)) as query, \
                patch.object(self.table, "update_entity") as update, \
                patch.object(self.queue, "send_message") as send:
            empty = self.store.observe_investigation_page(
                RUN, state="reconciliation", max_items=5, continuation=cursor)
            self.assertEqual(empty["job_ids"], [])
            self.assertEqual(empty["continuation"]["shard"], shard)
            self.assertEqual(empty["continuation"]["table_token"], token)
            result = self.store.observe_investigation_page(
                RUN, state="reconciliation", max_items=5, continuation=empty["continuation"])
            update.assert_not_called()
            send.assert_not_called()
        self.assertEqual(result["job_ids"], [job_id])
        self.assertEqual(result["pages_queried"], 1)
        self.assertEqual(requests, [None, token])
        self.assertEqual(query.call_args_list[0], query.call_args_list[1])
        self.assertEqual(query.call_args.kwargs["parameters"],
                         {"partition": partition, "state": "reconciliation"})
        self.assertEqual(query.call_args.kwargs["results_per_page"], 5)
        self.assertEqual(self.table.rows, original_rows)

    def test_investigation_cursor_is_bound_to_run_state_and_page_size(self):
        cursor = {"run_id": RUN, "state": "claimed", "shard": 0, "table_token": None,
                  "last": None, "page_size": 2}
        with patch.object(self.table, "query_entities") as query:
            for run_id, state, size, value in (
                    (RUN, "held", 2, cursor), (RUN, "claimed", 3, cursor),
                    ("b" * 32, "claimed", 2, cursor), (RUN, "pending", 2, cursor),
                    (RUN, "claimed", True, cursor)):
                with self.subTest(run_id=run_id, state=state, size=size), \
                        self.assertRaises(EnterpriseStorageError):
                    self.store.observe_investigation_page(
                        run_id, state=state, max_items=size, continuation=value)
            query.assert_not_called()

    def test_investigation_page_omits_rows_whose_state_no_longer_matches(self):
        job_id = self.add_document()
        claim = self.store.claim(RUN, job_id)
        shard = int(job_id[:2], 16)
        partition = f"{RUN}-{shard:02x}"
        cursor = {"run_id": RUN, "state": "held", "shard": shard, "table_token": None,
                  "last": None, "page_size": 1}

        def page(*args, **kwargs):
            row = self.table.get_entity(partition_key=partition, row_key=job_id)
            return ItemPaged(lambda token: (None, [row]), lambda response: response)

        with patch.object(self.table, "query_entities", side_effect=page):
            result = self.store.observe_investigation_page(
                RUN, state="held", max_items=1, continuation=cursor)
            self.assertEqual(result["job_ids"], [])
            self.store.finish(claim, "held", processing_status="uncertain")
            result = self.store.observe_investigation_page(
                RUN, state="held", max_items=1, continuation=cursor)
        self.assertEqual(result["job_ids"], [job_id])

    def test_investigation_page_finishes_pass_after_last_partition(self):
        cursor = {"run_id": RUN, "state": "claimed", "shard": 255, "table_token": None,
                  "last": None, "page_size": 1}
        with patch.object(self.table, "query_entities", return_value=ItemPaged(
                lambda token: (None, []), lambda response: response)):
            result = self.store.observe_investigation_page(
                RUN, state="claimed", max_items=1, continuation=cursor)
        self.assertEqual(result, {"job_ids": [], "pages_queried": 1, "continuation": None})

    def test_investigation_page_rejects_bad_rows_and_surfaces_interruption(self):
        job_id = self.add_document()
        self.store.claim(RUN, job_id)
        shard = int(job_id[:2], 16)
        row = self.table.get_entity(partition_key=f"{RUN}-{shard:02x}", row_key=job_id)
        cursor = {"run_id": RUN, "state": "claimed", "shard": shard, "table_token": None,
                  "last": None, "page_size": 2}

        def interrupted():
            yield row
            raise RuntimeError("interrupted query")

        for rows, error in (([row, row], EnterpriseStorageError), (interrupted(), RuntimeError)):
            with self.subTest(error=error), patch.object(
                    self.table, "query_entities", return_value=ItemPaged(
                        lambda token: (None, rows), lambda response: response)):
                with self.assertRaises(error):
                    self.store.observe_investigation_page(
                        RUN, state="claimed", max_items=2, continuation=cursor)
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

    def test_failed_claim_is_quarantined_without_authorizing_retry(self):
        job_id = self.add_document()
        claim = self.store.claim(RUN, job_id)
        self.store.quarantine_failed_claim(claim)
        row = self.table.rows[(f"{RUN}-{job_id[:2]}", job_id)][0]
        self.assertEqual((row["state"], row["prior_state"], row["claim_token"]),
                         ("reconciliation", "claimed", ""))
        self.assertEqual(row["reconciliation_reason"], "processor_failure")
        self.assertIsNone(self.store.claim(RUN, job_id))
        with self.assertRaisesRegex(EnterpriseStorageError, "no longer valid"):
            self.store.finish(claim, "completed", processing_status="success")
        self.assertEqual(self.store.republish_pending(RUN), 0)

    def test_reconciliation_observation_reports_recorded_causes_without_mutation(self):
        conflict = self.add_document()
        with self.assertRaisesRegex(EnterpriseStorageError, "Conflicting"):
            self.store.create_job(RUN, "document", "42",
                                  {**SOURCE, "content_etag": "changed"}, self.snapshot_digest)
        failed = self.store.create_job(RUN, "email", "message", EMAIL, self.snapshot_digest)
        self.store.quarantine_failed_claim(self.store.claim(RUN, failed))
        before = {key: (dict(row), version) for key, (row, version) in self.table.rows.items()}

        self.assertEqual(self.store.observe_job(RUN, conflict), {
            "state": "reconciliation", "processing_status": None,
            "reconciliation": {"prior_state": "pending", "reason": "metadata_conflict"},
        })
        self.assertEqual(self.store.observe_job(RUN, failed), {
            "state": "reconciliation", "processing_status": None,
            "reconciliation": {"prior_state": "claimed", "reason": "processor_failure"},
        })
        self.assertEqual(self.table.rows, before)
        self.assertEqual(self.queue.messages, [])

    def test_reconciliation_observation_handles_legacy_and_invalid_details(self):
        job_id = self.add_document()
        with self.assertRaises(EnterpriseStorageError):
            self.store.create_job(RUN, "document", "42",
                                  {**SOURCE, "content_etag": "changed"}, self.snapshot_digest)
        row = self.table.rows[(f"{RUN}-{job_id[:2]}", job_id)][0]
        row.pop("reconciliation_reason", None)
        self.assertEqual(self.store.observe_job(RUN, job_id)["reconciliation"],
                         {"prior_state": "pending", "reason": None})
        row.pop("prior_state")
        self.assertEqual(self.store.observe_job(RUN, job_id)["reconciliation"],
                         {"prior_state": None, "reason": None})
        for field, value in (("prior_state", "reconciliation"),
                             ("reconciliation_reason", "unknown"),
                             ("reconciliation_reason", ["processor_failure"])):
            with self.subTest(field=field, value=value):
                row[field] = value
                with self.assertRaisesRegex(EnterpriseStorageError, "reconciliation details"):
                    self.store.observe_job(RUN, job_id)
                del row[field]
        row.update(prior_state="pending", reconciliation_reason="processor_failure")
        with self.assertRaisesRegex(EnterpriseStorageError, "reconciliation details"):
            self.store.observe_job(RUN, job_id)

    def test_quarantine_rejects_stale_claim_and_surfaces_uncertain_write(self):
        job_id = self.add_document()
        claim = self.store.claim(RUN, job_id)
        with self.assertRaisesRegex(EnterpriseStorageError, "quarantine reason"):
            self.store.quarantine_failed_claim(claim, reason="unrecognised")
        self.assertEqual(self.table.rows[(f"{RUN}-{job_id[:2]}", job_id)][0]["state"], "claimed")
        invalid = type(claim)(claim.run_id, claim.job_id, "0" * 32, claim.kind,
                              claim.source, claim.snapshot_digest)
        with self.assertRaisesRegex(EnterpriseStorageError, "no longer valid"):
            self.store.quarantine_failed_claim(invalid)
        self.assertEqual(self.table.rows[(f"{RUN}-{job_id[:2]}", job_id)][0]["state"], "claimed")
        with patch.object(self.table, "update_entity", side_effect=RuntimeError("uncertain write")):
            with self.assertRaisesRegex(RuntimeError, "uncertain write"):
                self.store.quarantine_failed_claim(claim)
        with patch.object(self.table, "update_entity", side_effect=ResourceModifiedError("changed")) as update:
            with self.assertRaisesRegex(EnterpriseStorageError, "changed before quarantine"):
                self.store.quarantine_failed_claim(claim)
            update.assert_called_once()

    def test_quarantine_requires_verified_readback(self):
        job_id = self.add_document()
        claim = self.store.claim(RUN, job_id)
        with patch.object(self.table, "update_entity"):
            with self.assertRaisesRegex(EnterpriseStorageError, "could not be verified"):
                self.store.quarantine_failed_claim(claim)
        self.assertEqual(self.table.rows[(f"{RUN}-{job_id[:2]}", job_id)][0]["state"], "claimed")

    def test_finish_rejects_contradictory_outcome_before_writing(self):
        job_id = self.add_document()
        claim = self.store.claim(RUN, job_id)
        key = (f"{RUN}-{job_id[:2]}", job_id)
        original = self.table.rows[key]
        for outcome, status in (("completed", "uncertain"), ("held", "success")):
            with self.subTest(outcome=outcome, status=status):
                with self.assertRaisesRegex(EnterpriseStorageError, "processing status"):
                    self.store.finish(claim, outcome, processing_status=status)
                self.assertEqual(self.table.rows[key], original)
        self.store.finish(claim, "completed", processing_status="success")
        self.store.verify_finished(RUN, job_id, outcome="completed", processing_status="success")
        self.assertEqual(self.queue.messages, [])

    def test_terminal_verification_rejects_mismatched_results(self):
        job_id = self.add_document()
        claim = self.store.claim(RUN, job_id)
        self.store.finish(claim, "held", processing_status="uncertain")
        self.store.verify_finished(RUN, job_id, outcome="held", processing_status="uncertain")
        for outcome, status in (("completed", "success"), ("held", "stopped"),
                                ("completed", "uncertain"), ("held", "success")):
            with self.subTest(outcome=outcome, status=status), self.assertRaises(EnterpriseStorageError):
                self.store.verify_finished(RUN, job_id, outcome=outcome, processing_status=status)

    def test_inventory_observes_run_states_without_modifying_jobs(self):
        jobs = [self.store.create_job(RUN, "document", str(number), {**SOURCE, "list_item_id": number},
                                      self.snapshot_digest) for number in range(1, 7)]
        self.store.claim(RUN, jobs[1])
        self.store.finish(self.store.claim(RUN, jobs[2]), "completed", processing_status="success")
        self.store.finish(self.store.claim(RUN, jobs[3]), "held", processing_status="uncertain")
        self.store.quarantine_failed_claim(self.store.claim(RUN, jobs[4]))
        self.store.finish(self.store.claim(RUN, jobs[5]), "held")
        other_run = "b" * 32
        other_digest = self.store.write_snapshot(other_run, SNAPSHOT)
        self.store.create_job(other_run, "document", "42", SOURCE, other_digest)
        before = {key: (dict(row), version) for key, (row, version) in self.table.rows.items()}

        result = self.store.observe_run_inventory(RUN)

        self.assertEqual(result, {
            "state_counts": {"pending": 1, "claimed": 1, "completed": 1, "held": 2, "reconciliation": 1},
            "terminal_without_processing_status": 1,
        })
        self.assertEqual(self.table.rows, before)
        self.assertEqual(self.queue.messages, [])

    def test_inventory_surfaces_incomplete_queries_and_invalid_records(self):
        job_id = self.add_document()
        original_query = self.table.query_entities

        def interrupted(query, *, parameters):
            yield from original_query(query, parameters=parameters)
            if parameters["partition"] == f"{RUN}-ff":
                raise RuntimeError("fictional paging failure")

        with patch.object(self.table, "query_entities", side_effect=interrupted):
            with self.assertRaisesRegex(RuntimeError, "paging failure"):
                self.store.observe_run_inventory(RUN)
        self.table.rows[(f"{RUN}-{job_id[:2]}", job_id)][0]["state"] = "invalid"
        with self.assertRaises(EnterpriseStorageError):
            self.store.observe_run_inventory(RUN)

    def test_inventory_rejects_invalid_terminal_result_and_does_not_infer_completion(self):
        empty = self.store.observe_run_inventory(RUN)
        self.assertEqual(empty, {
            "state_counts": {"pending": 0, "claimed": 0, "completed": 0, "held": 0, "reconciliation": 0},
            "terminal_without_processing_status": 0,
        })
        job_id = self.add_document()
        claim = self.store.claim(RUN, job_id)
        self.store.finish(claim, "completed", processing_status="success")
        self.table.rows[(f"{RUN}-{job_id[:2]}", job_id)][0]["processing_status"] = "uncertain"
        with self.assertRaisesRegex(EnterpriseStorageError, "recorded job result is invalid"):
            self.store.observe_run_inventory(RUN)

    def test_inventory_rejects_duplicate_or_cross_partition_rows(self):
        job_id = self.add_document()
        original_query = self.table.query_entities

        def duplicate(query, *, parameters):
            for entity in original_query(query, parameters=parameters):
                yield entity
                yield entity

        with patch.object(self.table, "query_entities", side_effect=duplicate):
            with self.assertRaisesRegex(EnterpriseStorageError, "Duplicate"):
                self.store.observe_run_inventory(RUN)

        row = self.table.get_entity(partition_key=f"{RUN}-{job_id[:2]}", row_key=job_id)

        def wrong_partition(query, *, parameters):
            if parameters["partition"] != row["PartitionKey"]:
                yield row

        with patch.object(self.table, "query_entities", side_effect=wrong_partition):
            with self.assertRaisesRegex(EnterpriseStorageError, "partition"):
                self.store.observe_run_inventory(RUN)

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
