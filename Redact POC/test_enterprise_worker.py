import json
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from time import monotonic
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit
from unittest.mock import Mock, patch
from xml.sax.saxutils import escape

from azure.core.credentials import AzureSasCredential
from azure.core.exceptions import AzureError, ServiceRequestError
from azure.core.pipeline.transport import HttpResponse, HttpTransport
from azure.core.utils import CaseInsensitiveDict
from azure.storage.queue import QueueClient, QueueMessage

from cloud_lock import CloudRunLock
from enterprise_storage import EnterpriseStorage, EnterpriseStorageError
from enterprise_worker import (EnterpriseWorkerError, WorkMessageReceipt, inspect_work_message,
                               process_owned_work_message, process_received_message, process_work_message,
                               receive_and_process_one, renew_work_message)
from reset_poc import ResetError
from run_poc import PocError, snapshot
from test_enterprise_storage import EMAIL, RUN, SOURCE, FakeContainer, FakeQueue, FakeTable
from test_run_poc import FakeReader


class FakeQueueHttpResponse(HttpResponse):
    def __init__(self, request, *, status, body=b"", headers=None):
        super().__init__(request, None)
        self.status_code = status
        self.headers = CaseInsensitiveDict({"Content-Type": "application/xml", **(headers or {})})
        self.content_type = self.headers["Content-Type"]
        self._body = body

    def body(self):
        return self._body


class FakeQueueTransport(HttpTransport):
    def __init__(self, responses):
        self.responses = iter(responses)
        self.requests = []

    def send(self, request, **kwargs):
        self.requests.append(request)
        response = next(self.responses)
        if isinstance(response, Exception):
            raise response
        return FakeQueueHttpResponse(request, **response)

    def open(self):
        pass

    def close(self):
        pass

    def __exit__(self, *args):
        self.close()


def fake_queue_message_xml(content):
    return (
        "<QueueMessagesList><QueueMessage>"
        "<MessageId>fictional-id</MessageId><PopReceipt>receipt-1</PopReceipt>"
        "<InsertionTime>Mon, 21 Dec 2026 12:00:00 GMT</InsertionTime>"
        "<ExpirationTime>Fri, 31 Dec 9999 23:59:59 GMT</ExpirationTime>"
        "<TimeNextVisible>Mon, 21 Dec 2026 12:01:00 GMT</TimeNextVisible>"
        f"<DequeueCount>1</DequeueCount><MessageText>{escape(content)}</MessageText>"
        "</QueueMessage></QueueMessagesList>"
    ).encode("utf-8")


class EnterpriseWorkerTests(unittest.TestCase):
    def setUp(self):
        self.table = FakeTable()
        self.container = FakeContainer()
        self.queue = FakeQueue()
        self.store = EnterpriseStorage(self.table, self.queue, self.container)
        self.reader = FakeReader()
        self.rules, self.lists, _, value = snapshot(self.reader)
        self.digest = self.store.write_snapshot(RUN, value)
        self.document = Mock()
        self.email = Mock()
        self.coordination = Mock()

    def job(self, kind):
        source = SOURCE if kind == "document" else EMAIL
        source_id = "42" if kind == "document" else "message"
        job_id = self.store.create_job(RUN, kind, source_id, source, self.digest)
        return job_id, json.dumps({"run_id": RUN, "job_id": job_id})

    def run_message(self, message, coordination=None):
        return process_work_message(self.store, message, process_document=self.document,
                                    process_email=self.email,
                                    coordination=coordination or self.coordination)

    def test_dispatches_each_kind_with_frozen_snapshot_and_its_audit_reference(self):
        for kind, handler in (("document", self.document), ("email", self.email)):
            with self.subTest(kind=kind):
                job_id, message = self.job(kind)
                reference = f"E{RUN}_{job_id}"
                handler.return_value = {"status": "success", "run_reference": reference}
                self.reader.rules.clear()
                result = self.run_message(message)
                self.assertEqual(result["status"], "completed")
                claim, rules, lists = handler.call_args.args
                self.assertEqual((claim.run_id, claim.job_id, claim.kind), (RUN, job_id, kind))
                self.assertEqual(rules, self.rules)
                self.assertEqual(lists, self.lists)
                row = self.table.rows[(f"{RUN}-{job_id[:2]}", job_id)][0]
                self.assertEqual((row["state"], row["processing_status"]), ("completed", "success"))
                self.assertEqual(self.run_message(message), {"status": "not_claimed"})
                handler.assert_called_once()

    def test_review_and_pending_outcomes_are_held_not_completed(self):
        for index, status in enumerate(("uncertain", "stopped", "existing", "to_be_checked",
                                        "awaiting_cost_reconciliation", "awaiting_email_review")):
            with self.subTest(status=status):
                source = {**SOURCE, "list_item_id": index + 1}
                job_id = self.store.create_job(RUN, "document", str(index + 1), source, self.digest)
                self.document.return_value = {"status": status, "run_reference": f"E{RUN}_{job_id}"}
                result = self.run_message(json.dumps({"run_id": RUN, "job_id": job_id}))
                row = self.table.rows[(f"{RUN}-{job_id[:2]}", job_id)][0]
                self.assertEqual((result["status"], row["state"], row["processing_status"]),
                                 ("held", "held", status))

    def test_bad_message_does_not_claim_or_process(self):
        job_id, _ = self.job("document")
        for message in ("not json", "[]", json.dumps({"run_id": RUN, "job_id": job_id, "extra": 1}),
                        '{"run_id":"' + RUN + '","run_id":"' + RUN + '","job_id":"' + job_id + '"}',
                        json.dumps({"run_id": RUN, "job_id": "invalid"})):
            with self.subTest(message=message), self.assertRaises(EnterpriseWorkerError):
                self.run_message(message)
        self.assertEqual(self.table.rows[(f"{RUN}-{job_id[:2]}", job_id)][0]["state"], "pending")
        self.document.assert_not_called()
        self.email.assert_not_called()

    def test_corrupt_or_invalid_snapshot_quarantines_without_processing_or_acknowledgement(self):
        for invalid_rules in (False, True):
            with self.subTest(invalid_rules=invalid_rules):
                run_id = ("b" if invalid_rules else "c") * 32
                value = {"rules": [], "lists": {}} if invalid_rules else snapshot(FakeReader())[3]
                digest = self.store.write_snapshot(run_id, value)
                job_id = self.store.create_job(run_id, "document", "42", SOURCE, digest)
                if not invalid_rules:
                    self.container.blobs[f"{run_id}.json"].data = b"{}"
                queue = Mock()
                content = json.dumps({"run_id": run_id, "job_id": job_id})
                delivery = SimpleNamespace(id="queue-id", pop_receipt="receipt", content=content)
                with self.assertRaises(PocError if invalid_rules else EnterpriseStorageError):
                    process_received_message(self.store, queue, delivery, coordination=self.coordination,
                                             process_document=self.document, process_email=self.email)
                self.assertEqual(self.store.observe_job(run_id, job_id), {
                    "state": "reconciliation", "processing_status": None,
                    "reconciliation": {"prior_state": "claimed", "reason": "snapshot_failure"},
                })
                self.assertIsNone(self.store.claim(run_id, job_id))
                queue.delete_message.assert_not_called()
        self.document.assert_not_called()
        self.email.assert_not_called()

    def test_snapshot_and_quarantine_failures_are_both_surfaced_without_acknowledgement(self):
        for index, failed_operation in enumerate(("coordination", "quarantine")):
            with self.subTest(failed_operation=failed_operation):
                source = {**SOURCE, "list_item_id": index + 1}
                job_id = self.store.create_job(RUN, "document", str(index + 1), source, self.digest)
                content = json.dumps({"run_id": RUN, "job_id": job_id})
                delivery = SimpleNamespace(id="queue-id", pop_receipt="receipt", content=content)
                queue = Mock()
                coordination = Mock()
                if failed_operation == "coordination":
                    coordination.verify_enterprise_worker.side_effect = [
                        None, ResetError("coordination lost")]
                with patch.object(self.store, "read_snapshot", side_effect=AzureError("snapshot unavailable")):
                    with patch.object(self.store, "quarantine_failed_claim",
                                      side_effect=AzureError("table unavailable")) as quarantine:
                        with self.assertRaises(ExceptionGroup) as raised:
                            process_received_message(
                                self.store, queue, delivery, coordination=coordination,
                                process_document=self.document, process_email=self.email)
                expected = "coordination lost" if failed_operation == "coordination" else "table unavailable"
                self.assertEqual([str(error) for error in raised.exception.exceptions],
                                 ["snapshot unavailable", expected])
                if failed_operation == "coordination":
                    quarantine.assert_not_called()
                else:
                    quarantine.assert_called_once()
                self.assertEqual(self.table.rows[(f"{RUN}-{job_id[:2]}", job_id)][0]["state"], "claimed")
                queue.delete_message.assert_not_called()
        self.document.assert_not_called()
        self.email.assert_not_called()

    def test_snapshot_failure_with_uncertain_quarantine_readback_is_surfaced(self):
        job_id, content = self.job("document")
        delivery = SimpleNamespace(id="queue-id", pop_receipt="receipt", content=content)
        queue = Mock()
        read_entity = self.table.get_entity
        read_count = 0

        def fail_readback(**kwargs):
            nonlocal read_count
            read_count += 1
            if read_count == 3:
                raise AzureError("quarantine readback unavailable")
            return read_entity(**kwargs)

        with patch.object(self.store, "read_snapshot", side_effect=AzureError("snapshot unavailable")):
            with patch.object(self.table, "get_entity", side_effect=fail_readback):
                with self.assertRaises(ExceptionGroup) as raised:
                    process_received_message(self.store, queue, delivery, coordination=self.coordination,
                                             process_document=self.document, process_email=self.email)
        self.assertEqual([str(error) for error in raised.exception.exceptions],
                         ["snapshot unavailable", "quarantine readback unavailable"])
        self.assertEqual(self.store.observe_job(RUN, job_id)["reconciliation"]["reason"], "snapshot_failure")
        queue.delete_message.assert_not_called()
        self.document.assert_not_called()

    def test_snapshot_failure_does_not_replace_a_conflicting_reconciliation(self):
        job_id, content = self.job("document")
        delivery = SimpleNamespace(id="queue-id", pop_receipt="receipt", content=content)
        queue = Mock()

        def conflicting_read(*args):
            with self.assertRaises(EnterpriseStorageError):
                self.store.create_job(RUN, "document", "42",
                                      {**SOURCE, "content_etag": "changed"}, self.digest)
            raise AzureError("snapshot unavailable")

        with patch.object(self.store, "read_snapshot", side_effect=conflicting_read):
            with self.assertRaises(ExceptionGroup) as raised:
                process_received_message(self.store, queue, delivery, coordination=self.coordination,
                                         process_document=self.document, process_email=self.email)
        self.assertEqual(str(raised.exception.exceptions[0]), "snapshot unavailable")
        self.assertIn("claim is no longer valid", str(raised.exception.exceptions[1]))
        self.assertEqual(self.store.observe_job(RUN, job_id)["reconciliation"],
                         {"prior_state": "claimed", "reason": "metadata_conflict"})
        queue.delete_message.assert_not_called()
        self.document.assert_not_called()

    def test_failure_or_unrecognized_result_quarantines_claim_for_reconciliation(self):
        results = (RuntimeError("synthetic failure"), {"status": "surprise"},
                   {"status": "success", "run_reference": "wrong"})
        for index, result in enumerate(results):
            with self.subTest(result=result):
                source = {**SOURCE, "list_item_id": index + 1}
                job_id = self.store.create_job(RUN, "document", str(index + 1), source, self.digest)
                self.document.side_effect = result if isinstance(result, Exception) else None
                self.document.return_value = result
                with self.assertRaises(RuntimeError if isinstance(result, Exception) else EnterpriseWorkerError):
                    self.run_message(json.dumps({"run_id": RUN, "job_id": job_id}))
                self.assertEqual(self.table.rows[(f"{RUN}-{job_id[:2]}", job_id)][0]["state"],
                                 "reconciliation")

    def test_processor_and_quarantine_failures_are_both_surfaced(self):
        job_id, message = self.job("document")
        self.document.side_effect = RuntimeError("processing failed")
        with patch.object(self.store, "quarantine_failed_claim", side_effect=AzureError("table unavailable")):
            with self.assertRaises(ExceptionGroup) as raised:
                self.run_message(message)
        self.assertEqual([str(error) for error in raised.exception.exceptions],
                         ["processing failed", "table unavailable"])
        self.assertEqual(self.table.rows[(f"{RUN}-{job_id[:2]}", job_id)][0]["state"], "claimed")

    def test_processor_failure_with_lost_coordination_keeps_claim(self):
        job_id, message = self.job("document")
        self.document.side_effect = RuntimeError("processing failed")
        self.coordination.verify_enterprise_worker.side_effect = [
            None, None, ResetError("coordination lost")]
        with self.assertRaises(ExceptionGroup) as raised:
            self.run_message(message)
        self.assertEqual([str(error) for error in raised.exception.exceptions],
                         ["processing failed", "coordination lost"])
        self.assertEqual(self.table.rows[(f"{RUN}-{job_id[:2]}", job_id)][0]["state"], "claimed")

    def test_duplicate_delivery_cannot_start_a_second_processor(self):
        job_id, message = self.job("document")
        started = threading.Event()
        release = threading.Event()

        def process(claim, rules, lists):
            started.set()
            if not release.wait(5):
                raise RuntimeError("synthetic worker timed out")
            return {"status": "success", "run_reference": f"E{RUN}_{job_id}"}

        self.document.side_effect = process
        with ThreadPoolExecutor(max_workers=2) as executor:
            first = executor.submit(self.run_message, message)
            try:
                self.assertTrue(started.wait(5))
                second = executor.submit(self.run_message, message)
                self.assertEqual(second.result(timeout=5), {"status": "not_claimed"})
            finally:
                release.set()
            self.assertEqual(first.result(timeout=5)["status"], "completed")
        self.document.assert_called_once()

    def test_invalidated_claim_cannot_be_marked_complete(self):
        job_id, message = self.job("document")

        def invalidate(claim, rules, lists):
            with self.assertRaises(EnterpriseStorageError):
                self.store.create_job(RUN, "document", "42",
                                      {**SOURCE, "content_etag": "changed"}, self.digest)
            return {"status": "success", "run_reference": f"E{RUN}_{job_id}"}

        self.document.side_effect = invalidate
        with self.assertRaisesRegex(EnterpriseStorageError, "no longer valid"):
            self.run_message(message)
        row = self.table.rows[(f"{RUN}-{job_id[:2]}", job_id)][0]
        self.assertEqual(row["state"], "reconciliation")
        self.assertNotIn("processing_status", row)

    def test_worker_stops_at_each_coordination_failure(self):
        for failing_check in range(3):
            with self.subTest(failing_check=failing_check):
                source = {**SOURCE, "list_item_id": failing_check + 1}
                job_id = self.store.create_job(
                    RUN, "document", str(failing_check + 1), source, self.digest)
                self.document.reset_mock()
                self.document.side_effect = None
                self.document.return_value = {"status": "success", "run_reference": f"E{RUN}_{job_id}"}
                self.coordination.verify_enterprise_worker.side_effect = (
                    [None] * failing_check + [ResetError("coordination lost")])
                with self.assertRaisesRegex(ResetError, "coordination lost"):
                    self.run_message(json.dumps({"run_id": RUN, "job_id": job_id}))
                state = self.table.rows[(f"{RUN}-{job_id[:2]}", job_id)][0]["state"]
                self.assertEqual(state, "pending" if failing_check == 0 else "claimed")
                self.assertEqual(self.document.call_count, 1 if failing_check == 2 else 0)

    def test_both_worker_kinds_check_the_same_coordinator_lease(self):
        blob = Mock()
        properties = SimpleNamespace(metadata={})
        blob.get_blob_properties.return_value = properties
        blob.set_blob_metadata.side_effect = lambda value, lease: setattr(properties, "metadata", value)
        lock = CloudRunLock(Mock(), blob)
        with self.assertRaisesRegex(ResetError, "Enterprise.*lock retained"):
            with lock:
                lock.begin_enterprise(RUN)
                for kind, handler in (("document", self.document), ("email", self.email)):
                    job_id, message = self.job(kind)
                    handler.return_value = {"status": "success", "run_reference": f"E{RUN}_{job_id}"}
                    before = blob.get_blob_properties.call_count
                    self.assertEqual(self.run_message(message, lock)["status"], "completed")
                    self.assertEqual(blob.get_blob_properties.call_count - before, 3)
        self.assertTrue(all(call.kwargs == {"lease": blob.acquire_lease.return_value}
                            for call in blob.get_blob_properties.call_args_list))

    def test_worker_uses_the_matching_live_local_lock_and_rechecks_after_processing(self):
        job_id, message = self.job("document")
        blob = Mock()
        properties = SimpleNamespace(metadata={})
        blob.get_blob_properties.return_value = properties
        blob.set_blob_metadata.side_effect = lambda value, lease: setattr(properties, "metadata", value)
        lock = CloudRunLock(Mock(), blob)

        def lose_lease(claim, rules, lists):
            blob.get_blob_properties.side_effect = AzureError("lease lost")
            return {"status": "success", "run_reference": f"E{RUN}_{job_id}"}

        self.document.side_effect = lose_lease
        with self.assertRaisesRegex(ResetError, "coordination.*read"):
            with lock:
                lock.begin_enterprise(RUN)
                self.run_message(message, lock)
        self.assertEqual(self.table.rows[(f"{RUN}-{job_id[:2]}", job_id)][0]["state"], "claimed")
        blob.acquire_lease.return_value.release.assert_not_called()

    def test_worker_does_not_claim_a_job_for_a_different_run(self):
        job_id, message = self.job("document")
        blob = Mock()
        properties = SimpleNamespace(metadata={})
        blob.get_blob_properties.return_value = properties
        blob.set_blob_metadata.side_effect = lambda value, lease: setattr(properties, "metadata", value)
        lock = CloudRunLock(Mock(), blob)
        with self.assertRaisesRegex(ResetError, "not authorized"):
            with lock:
                lock.begin_enterprise("b" * 32)
                self.run_message(message, lock)
        self.assertEqual(self.table.rows[(f"{RUN}-{job_id[:2]}", job_id)][0]["state"], "pending")
        self.document.assert_not_called()
        self.email.assert_not_called()

    def test_received_message_is_deleted_only_after_terminal_state_is_verified(self):
        for index, status in enumerate(("success", "uncertain"), 1):
            with self.subTest(status=status):
                source = {**SOURCE, "list_item_id": index}
                job_id = self.store.create_job(RUN, "document", str(index), source, self.digest)
                self.document.return_value = {"status": status, "run_reference": f"E{RUN}_{job_id}"}
                message = SimpleNamespace(id="queue-id", pop_receipt="receipt",
                                          content=json.dumps({"run_id": RUN, "job_id": job_id}))
                queue = Mock()
                expected = "completed" if status == "success" else "held"

                def delete(message_id, pop_receipt):
                    row = self.table.rows[(f"{RUN}-{job_id[:2]}", job_id)][0]
                    self.assertEqual((row["state"], row["processing_status"]), (expected, status))
                    self.assertEqual((message_id, pop_receipt), ("queue-id", "receipt"))

                queue.delete_message.side_effect = delete
                result = process_received_message(
                    self.store, queue, message, coordination=self.coordination,
                    process_document=self.document, process_email=self.email)
                self.assertEqual(result["status"], expected)
                queue.delete_message.assert_called_once_with("queue-id", "receipt")

    def test_unclaimed_or_invalid_delivery_is_not_deleted(self):
        job_id, content = self.job("document")
        self.store.claim(RUN, job_id)
        queue = Mock()
        message = SimpleNamespace(id="queue-id", pop_receipt="receipt", content=content)
        result = process_received_message(self.store, queue, message, coordination=self.coordination,
                                          process_document=self.document, process_email=self.email)
        self.assertEqual(result, {"status": "not_claimed"})
        for invalid in (SimpleNamespace(id="", pop_receipt="receipt", content=content),
                        SimpleNamespace(id="queue-id", pop_receipt=None, content=content),
                        SimpleNamespace(id="queue-id", pop_receipt="receipt", content="bad")):
            with self.subTest(invalid=invalid), self.assertRaises(EnterpriseWorkerError):
                process_received_message(self.store, queue, invalid, coordination=self.coordination,
                                         process_document=self.document, process_email=self.email)
        queue.delete_message.assert_not_called()
        self.document.assert_not_called()

    def test_unverified_finish_or_failed_queue_delete_is_surfaced(self):
        job_id, content = self.job("document")
        self.document.return_value = {"status": "success", "run_reference": f"E{RUN}_{job_id}"}
        message = SimpleNamespace(id="queue-id", pop_receipt="receipt", content=content)
        queue = Mock()
        original_replace = self.store._replace

        def drop_finish(existing, updated):
            if updated["state"] != "completed":
                original_replace(existing, updated)

        with patch.object(self.store, "_replace", side_effect=drop_finish):
            with self.assertRaisesRegex(EnterpriseStorageError, "verified"):
                process_received_message(self.store, queue, message, coordination=self.coordination,
                                         process_document=self.document, process_email=self.email)
        queue.delete_message.assert_not_called()
        self.assertEqual(self.table.rows[(f"{RUN}-{job_id[:2]}", job_id)][0]["state"], "claimed")

        other_source = {**SOURCE, "list_item_id": 43}
        other_job = self.store.create_job(RUN, "document", "43", other_source, self.digest)
        self.document.return_value = {"status": "success", "run_reference": f"E{RUN}_{other_job}"}
        message.content = json.dumps({"run_id": RUN, "job_id": other_job})
        queue.delete_message.side_effect = AzureError("fictional delete failure")
        with self.assertRaises(AzureError):
            process_received_message(self.store, queue, message, coordination=self.coordination,
                                     process_document=self.document, process_email=self.email)
        self.assertEqual(self.table.rows[(f"{RUN}-{other_job[:2]}", other_job)][0]["state"], "completed")
        queue.delete_message.assert_called_once()

    def test_coordination_loss_after_finish_does_not_acknowledge_delivery(self):
        job_id, content = self.job("document")
        self.document.return_value = {"status": "success", "run_reference": f"E{RUN}_{job_id}"}
        self.coordination.verify_enterprise_worker.side_effect = [
            None, None, None, ResetError("coordination lost")]
        queue = Mock()
        message = SimpleNamespace(id="queue-id", pop_receipt="receipt", content=content)
        with self.assertRaisesRegex(ResetError, "coordination lost"):
            process_received_message(self.store, queue, message, coordination=self.coordination,
                                     process_document=self.document, process_email=self.email)
        self.assertEqual(self.table.rows[(f"{RUN}-{job_id[:2]}", job_id)][0]["state"], "completed")
        queue.delete_message.assert_not_called()

    def test_coordination_loss_during_terminal_read_blocks_acknowledgement(self):
        job_id, content = self.job("document")
        self.document.return_value = {"status": "success", "run_reference": f"E{RUN}_{job_id}"}
        message = SimpleNamespace(id="queue-id", pop_receipt="receipt", content=content)
        queue = Mock()
        verify_finished = self.store.verify_finished

        def lose_coordination(*args, **kwargs):
            verify_finished(*args, **kwargs)
            self.coordination.verify_enterprise_worker.side_effect = ResetError("coordination lost")

        with patch.object(self.store, "verify_finished", side_effect=lose_coordination):
            with self.assertRaisesRegex(ResetError, "coordination lost"):
                process_received_message(self.store, queue, message, coordination=self.coordination,
                                         process_document=self.document, process_email=self.email)
        self.assertEqual(self.table.rows[(f"{RUN}-{job_id[:2]}", job_id)][0]["state"], "completed")
        queue.delete_message.assert_not_called()

    def test_visibility_expiry_during_final_coordination_check_blocks_acknowledgement(self):
        job_id, content = self.job("document")
        clock = [100.0]
        self.document.return_value = {"status": "success", "run_reference": f"E{RUN}_{job_id}"}
        queue = Mock()
        queue.receive_messages.return_value = iter([
            QueueMessage(id="queue-id", pop_receipt="receipt", content=content)])
        verify_finished = self.store.verify_finished

        def slow_final_check(*args, **kwargs):
            verify_finished(*args, **kwargs)
            self.coordination.verify_enterprise_worker.side_effect = lambda run_id: clock.__setitem__(0, 110.0)

        with patch("enterprise_worker.monotonic", side_effect=lambda: clock[0]), \
                patch.object(self.store, "verify_finished", side_effect=slow_final_check):
            with self.assertRaisesRegex(EnterpriseWorkerError, "visibility deadline"):
                receive_and_process_one(
                    self.store, queue, run_id=RUN, visibility_timeout=10,
                    coordination=self.coordination, process_document=self.document,
                    process_email=self.email)
        self.assertEqual(self.table.rows[(f"{RUN}-{job_id[:2]}", job_id)][0]["state"], "completed")
        queue.delete_message.assert_not_called()

    def test_processing_failure_does_not_acknowledge_delivery(self):
        job_id, content = self.job("document")
        self.document.side_effect = RuntimeError("fictional processing failure")
        queue = Mock()
        message = SimpleNamespace(id="queue-id", pop_receipt="receipt", content=content)
        with self.assertRaisesRegex(RuntimeError, "fictional processing failure"):
            process_received_message(self.store, queue, message, coordination=self.coordination,
                                     process_document=self.document, process_email=self.email)
        self.assertEqual(self.table.rows[(f"{RUN}-{job_id[:2]}", job_id)][0]["state"], "reconciliation")
        queue.delete_message.assert_not_called()

    def test_inspection_observes_states_without_claiming_processing_or_deleting(self):
        job_id, content = self.job("document")
        key = (f"{RUN}-{job_id[:2]}", job_id)

        def inspect():
            return inspect_work_message(self.store, content, run_id=RUN)

        self.assertEqual(inspect(), {"state": "pending", "processing_status": None})
        claim = self.store.claim(RUN, job_id)
        self.assertEqual(inspect(), {"state": "claimed", "processing_status": None})
        self.store.finish(claim, "held", processing_status="uncertain")
        self.assertEqual(inspect(), {"state": "held", "processing_status": "uncertain"})
        with self.assertRaises(EnterpriseStorageError):
            self.store.create_job(RUN, "document", "42",
                                  {**SOURCE, "content_etag": "changed"}, self.digest)
        self.assertEqual(inspect(), {
            "state": "reconciliation", "processing_status": None,
            "reconciliation": {"prior_state": "held", "reason": "metadata_conflict"},
        })
        self.assertEqual(self.table.rows[key][0]["processing_status"], "uncertain")
        self.document.assert_not_called()
        self.email.assert_not_called()
        self.assertEqual(self.queue.messages, [])

    def test_inspection_surfaces_missing_or_invalid_results_and_storage_errors(self):
        job_id, content = self.job("document")
        key = (f"{RUN}-{job_id[:2]}", job_id)
        claim = self.store.claim(RUN, job_id)
        self.store.finish(claim, "completed")
        self.assertEqual(inspect_work_message(self.store, content, run_id=RUN),
                         {"state": "completed", "processing_status": None})
        row = self.table.rows[key][0]
        for invalid in ("uncertain", "", 4):
            row["processing_status"] = invalid
            with self.subTest(invalid=invalid), self.assertRaises(EnterpriseStorageError):
                inspect_work_message(self.store, content, run_id=RUN)
        row["processing_status"] = "success"
        self.assertEqual(inspect_work_message(self.store, content, run_id=RUN),
                         {"state": "completed", "processing_status": "success"})
        row["state"] = "held"
        with self.assertRaises(EnterpriseStorageError):
            inspect_work_message(self.store, content, run_id=RUN)
        row["state"] = "completed"
        row["claim_token"] = "invalid"
        with self.assertRaises(EnterpriseStorageError):
            inspect_work_message(self.store, content, run_id=RUN)
        with patch.object(self.table, "get_entity", side_effect=AzureError("fictional read failure")):
            with self.assertRaises(AzureError):
                inspect_work_message(self.store, content, run_id=RUN)

    def test_inspection_rejects_bad_or_other_run_messages_before_storage_read(self):
        job_id, content = self.job("document")
        with patch.object(self.table, "get_entity") as read:
            for run_id, message in (("bad", content), (RUN, "not json"),
                                    (RUN, json.dumps({"run_id": "b" * 32, "job_id": job_id}))):
                with self.subTest(run_id=run_id, message=message), self.assertRaises(EnterpriseWorkerError):
                    inspect_work_message(self.store, message, run_id=run_id)
            read.assert_not_called()

    def test_renewal_uses_latest_receipt_without_rewriting_message_content(self):
        job_id, content = self.job("document")
        message = QueueMessage(id="queue-id", pop_receipt="first", content=content)
        queue = Mock()
        queue.update_message.side_effect = [
            QueueMessage(id="queue-id", pop_receipt="second"),
            QueueMessage(id="queue-id", pop_receipt="third"),
        ]
        renewed = renew_work_message(queue, message, run_id=RUN, visibility_timeout=60,
                                     coordination=self.coordination)
        renewed = renew_work_message(queue, renewed, run_id=RUN, visibility_timeout=60,
                                     coordination=self.coordination)
        self.assertEqual((renewed.id, renewed.pop_receipt, renewed.content),
                         ("queue-id", "third", content))
        self.assertEqual(queue.update_message.call_args_list, [
            unittest.mock.call("queue-id", "first", visibility_timeout=60),
            unittest.mock.call("queue-id", "second", visibility_timeout=60),
        ])
        self.assertEqual(self.table.rows[(f"{RUN}-{job_id[:2]}", job_id)][0]["state"], "pending")
        queue.delete_message.assert_not_called()
        self.document.assert_not_called()
        self.document.return_value = {"status": "success", "run_reference": f"E{RUN}_{job_id}"}
        result = process_received_message(
            self.store, queue, renewed, coordination=self.coordination,
            process_document=self.document, process_email=self.email)
        self.assertEqual(result["status"], "completed")
        queue.delete_message.assert_called_once_with("queue-id", "third")

    def test_renewal_rejects_invalid_input_and_lost_coordination_before_update(self):
        job_id, content = self.job("document")
        message = QueueMessage(id="queue-id", pop_receipt="receipt", content=content)
        queue = Mock()
        cases = [
            (message, "invalid", 60),
            (message, RUN, 0),
            (message, RUN, True),
            (message, RUN, 604801),
            (QueueMessage(id="", pop_receipt="receipt", content=content), RUN, 60),
            (QueueMessage(id="queue-id", pop_receipt="", content=content), RUN, 60),
            (QueueMessage(id="queue-id", pop_receipt="receipt", content="bad"), RUN, 60),
            (QueueMessage(id="queue-id", pop_receipt="receipt",
                          content=json.dumps({"run_id": "b" * 32, "job_id": job_id})), RUN, 60),
        ]
        for item, run_id, timeout in cases:
            with self.subTest(run_id=run_id, timeout=timeout), self.assertRaises(EnterpriseWorkerError):
                renew_work_message(queue, item, run_id=run_id, visibility_timeout=timeout,
                                   coordination=self.coordination)
        self.coordination.verify_enterprise_worker.side_effect = ResetError("coordination lost")
        with self.assertRaisesRegex(ResetError, "coordination lost"):
            renew_work_message(queue, message, run_id=RUN, visibility_timeout=60,
                               coordination=self.coordination)
        queue.update_message.assert_not_called()

    def test_renewal_failures_and_invalid_responses_are_surfaced_without_acknowledgement(self):
        _, content = self.job("document")
        message = QueueMessage(id="queue-id", pop_receipt="receipt", content=content)
        queue = Mock()
        for response in (None, QueueMessage(id="other", pop_receipt="new"),
                         QueueMessage(id="queue-id", pop_receipt="")):
            queue.update_message.return_value = response
            with self.subTest(response=response), self.assertRaisesRegex(EnterpriseWorkerError, "reconcile"):
                renew_work_message(queue, message, run_id=RUN, visibility_timeout=60,
                                   coordination=self.coordination)
        queue.update_message.side_effect = AzureError("fictional uncertain renewal")
        with self.assertRaises(AzureError):
            renew_work_message(queue, message, run_id=RUN, visibility_timeout=60,
                               coordination=self.coordination)
        queue.delete_message.assert_not_called()

    def test_owned_worker_serializes_renewal_with_acknowledgement(self):
        job_id, content = self.job("document")
        message = QueueMessage(id="queue-id", pop_receipt="old", content=content)
        queue = Mock()
        receipt = WorkMessageReceipt(queue, message, run_id=RUN, coordination=self.coordination)
        processing = threading.Event()
        finish_processing = threading.Event()
        processing_returned = threading.Event()
        renewal_started = threading.Event()
        finish_renewal = threading.Event()

        def process(claim, rules, lists):
            processing.set()
            if not finish_processing.wait(5):
                raise RuntimeError("processing wait timed out")
            processing_returned.set()
            return {"status": "success", "run_reference": f"E{RUN}_{job_id}"}

        def renew(message_id, pop_receipt, *, visibility_timeout):
            renewal_started.set()
            if not finish_renewal.wait(5):
                raise RuntimeError("renewal wait timed out")
            return QueueMessage(id=message_id, pop_receipt="new")

        self.document.side_effect = process
        queue.update_message.side_effect = renew
        with ThreadPoolExecutor(max_workers=2) as executor:
            worker = executor.submit(process_owned_work_message, self.store, receipt,
                                     process_document=self.document, process_email=self.email)
            try:
                self.assertTrue(processing.wait(5))
                renewal = executor.submit(receipt.renew, 60)
                self.assertTrue(renewal_started.wait(5))
                finish_processing.set()
                self.assertTrue(processing_returned.wait(5))
                queue.delete_message.assert_not_called()
            finally:
                finish_processing.set()
                finish_renewal.set()
            renewal.result(timeout=5)
            self.assertEqual(worker.result(timeout=5)["status"], "completed")
        queue.update_message.assert_called_once_with("queue-id", "old", visibility_timeout=60)
        queue.delete_message.assert_called_once_with("queue-id", "new")
        with self.assertRaisesRegex(EnterpriseWorkerError, "receipt is unavailable"):
            receipt.renew(60)

    def test_uncertain_renewal_blocks_finish_and_acknowledgement(self):
        job_id, content = self.job("document")
        queue = Mock()
        queue.update_message.side_effect = AzureError("uncertain renewal")
        receipt = WorkMessageReceipt(
            queue, QueueMessage(id="queue-id", pop_receipt="old", content=content),
            run_id=RUN, coordination=self.coordination)
        processing = threading.Event()
        finish_processing = threading.Event()

        def process(claim, rules, lists):
            processing.set()
            if not finish_processing.wait(5):
                raise RuntimeError("processing wait timed out")
            return {"status": "success", "run_reference": f"E{RUN}_{job_id}"}

        self.document.side_effect = process
        with ThreadPoolExecutor(max_workers=1) as executor:
            worker = executor.submit(process_owned_work_message, self.store, receipt,
                                     process_document=self.document, process_email=self.email)
            try:
                self.assertTrue(processing.wait(5))
                with self.assertRaises(AzureError):
                    receipt.renew(60)
            finally:
                finish_processing.set()
            with self.assertRaisesRegex(EnterpriseWorkerError, "receipt is unavailable"):
                worker.result(timeout=5)
        self.assertEqual(self.table.rows[(f"{RUN}-{job_id[:2]}", job_id)][0]["state"], "claimed")
        queue.delete_message.assert_not_called()
        with self.assertRaisesRegex(EnterpriseWorkerError, "receipt is unavailable"):
            receipt.renew(60)

    def test_uncertain_acknowledgement_invalidates_receipt(self):
        job_id, content = self.job("document")
        queue = Mock()
        queue.delete_message.side_effect = AzureError("uncertain deletion")
        receipt = WorkMessageReceipt(
            queue, QueueMessage(id="queue-id", pop_receipt="old", content=content),
            run_id=RUN, coordination=self.coordination)
        self.document.return_value = {"status": "success", "run_reference": f"E{RUN}_{job_id}"}
        with self.assertRaises(AzureError):
            process_owned_work_message(self.store, receipt, process_document=self.document,
                                       process_email=self.email)
        with self.assertRaisesRegex(EnterpriseWorkerError, "receipt is unavailable"):
            process_owned_work_message(self.store, receipt, process_document=self.document,
                                       process_email=self.email)
        with self.assertRaisesRegex(EnterpriseWorkerError, "receipt is unavailable"):
            receipt.renew(60)
        queue.delete_message.assert_called_once_with("queue-id", "old")

    def test_unclaimed_delivery_closes_receipt_without_acknowledgement(self):
        job_id, content = self.job("document")
        self.store.claim(RUN, job_id)
        queue = Mock()
        receipt = WorkMessageReceipt(
            queue, QueueMessage(id="queue-id", pop_receipt="old", content=content),
            run_id=RUN, coordination=self.coordination)
        self.assertEqual(process_owned_work_message(
            self.store, receipt, process_document=self.document,
            process_email=self.email), {"status": "not_claimed"})
        with self.assertRaisesRegex(EnterpriseWorkerError, "receipt is unavailable"):
            receipt.renew(60)
        queue.update_message.assert_not_called()
        queue.delete_message.assert_not_called()

    def test_periodic_renewal_uses_latest_receipt_before_acknowledging(self):
        job_id, content = self.job("document")
        queue = Mock()
        queue.receive_messages.return_value = iter([
            QueueMessage(id="queue-id", pop_receipt="old", content=content)])
        renewal_started = threading.Event()
        finish_renewal = threading.Event()
        handler_returned = threading.Event()

        def renew(message_id, pop_receipt, *, visibility_timeout):
            renewal_started.set()
            if not finish_renewal.wait(5):
                raise RuntimeError("renewal wait timed out")
            return QueueMessage(id=message_id, pop_receipt="new")

        def process(claim, rules, lists):
            if not renewal_started.wait(5):
                raise RuntimeError("renewal did not start")
            handler_returned.set()
            return {"status": "success", "run_reference": f"E{RUN}_{job_id}"}

        queue.update_message.side_effect = renew
        self.document.side_effect = process
        with ThreadPoolExecutor(max_workers=1) as executor:
            worker = executor.submit(
                receive_and_process_one, self.store, queue, run_id=RUN, visibility_timeout=10,
                renewal_interval=1, coordination=self.coordination,
                process_document=self.document, process_email=self.email)
            try:
                self.assertTrue(handler_returned.wait(5))
                queue.delete_message.assert_not_called()
            finally:
                finish_renewal.set()
            self.assertEqual(worker.result(timeout=5)["status"], "completed")
        queue.update_message.assert_called_once_with("queue-id", "old", visibility_timeout=10)
        queue.delete_message.assert_called_once_with("queue-id", "new")

    def test_periodic_renewal_failure_leaves_claim_and_does_not_acknowledge(self):
        job_id, content = self.job("document")
        queue = Mock()
        queue.receive_messages.return_value = iter([
            QueueMessage(id="queue-id", pop_receipt="old", content=content)])
        renewal_started = threading.Event()

        def fail_renewal(message_id, pop_receipt, *, visibility_timeout):
            renewal_started.set()
            raise AzureError("uncertain renewal")

        def process(claim, rules, lists):
            if not renewal_started.wait(5):
                raise RuntimeError("renewal did not start")
            return {"status": "success", "run_reference": f"E{RUN}_{job_id}"}

        queue.update_message.side_effect = fail_renewal
        self.document.side_effect = process
        with self.assertRaises(ExceptionGroup) as raised:
            receive_and_process_one(
                self.store, queue, run_id=RUN, visibility_timeout=10, renewal_interval=1,
                coordination=self.coordination, process_document=self.document, process_email=self.email)
        receipt_error, renewal_error = raised.exception.exceptions
        self.assertIsInstance(receipt_error, EnterpriseWorkerError)
        self.assertIsInstance(renewal_error, AzureError)
        self.assertEqual(str(renewal_error), "uncertain renewal")
        self.assertEqual(self.table.rows[(f"{RUN}-{job_id[:2]}", job_id)][0]["state"], "claimed")
        queue.delete_message.assert_not_called()

    def test_simultaneous_processor_and_renewal_failures_remain_visible(self):
        job_id, content = self.job("document")
        queue = Mock()
        queue.receive_messages.return_value = iter([
            QueueMessage(id="queue-id", pop_receipt="old", content=content)])
        renewal_started = threading.Event()

        def fail_renewal(message_id, pop_receipt, *, visibility_timeout):
            renewal_started.set()
            raise AzureError("uncertain renewal")

        def fail_processing(claim, rules, lists):
            if not renewal_started.wait(5):
                raise RuntimeError("renewal did not start")
            raise RuntimeError("processor failed")

        queue.update_message.side_effect = fail_renewal
        self.document.side_effect = fail_processing
        with self.assertRaises(ExceptionGroup) as raised:
            receive_and_process_one(
                self.store, queue, run_id=RUN, visibility_timeout=10, renewal_interval=1,
                coordination=self.coordination, process_document=self.document, process_email=self.email)
        processing_group, renewal_error = raised.exception.exceptions
        self.assertIsInstance(processing_group, ExceptionGroup)
        self.assertEqual([str(error) for error in processing_group.exceptions],
                         ["processor failed", "The message receipt is unavailable; reconcile"])
        self.assertIsInstance(renewal_error, AzureError)
        self.assertEqual(str(renewal_error), "uncertain renewal")
        self.assertEqual(self.table.rows[(f"{RUN}-{job_id[:2]}", job_id)][0]["state"], "claimed")
        queue.delete_message.assert_not_called()

    def test_renewal_failure_during_finish_surfaces_without_acknowledging(self):
        job_id, content = self.job("document")
        queue = Mock()
        queue.receive_messages.return_value = iter([
            QueueMessage(id="queue-id", pop_receipt="old", content=content)])
        renewal_started = threading.Event()
        original_finish = self.store.finish
        self.document.return_value = {"status": "success", "run_reference": f"E{RUN}_{job_id}"}

        def fail_renewal(message_id, pop_receipt, *, visibility_timeout):
            renewal_started.set()
            raise AzureError("uncertain renewal")

        def finish_after_renewal_failure(*args, **kwargs):
            if not renewal_started.wait(5):
                raise RuntimeError("renewal did not start")
            return original_finish(*args, **kwargs)

        queue.update_message.side_effect = fail_renewal
        with patch.object(self.store, "finish", side_effect=finish_after_renewal_failure):
            with self.assertRaisesRegex(AzureError, "uncertain renewal"):
                receive_and_process_one(
                    self.store, queue, run_id=RUN, visibility_timeout=10, renewal_interval=1,
                    coordination=self.coordination, process_document=self.document, process_email=self.email)
        self.assertEqual(self.table.rows[(f"{RUN}-{job_id[:2]}", job_id)][0]["state"], "completed")
        queue.delete_message.assert_not_called()

    def test_invalid_periodic_renewal_configuration_does_not_receive_a_message(self):
        queue = Mock()
        for timeout, interval in ((10, 0), (10, -1), (10, True), (10, 1.5),
                                  (10, 10), (10, 11), (1, 1)):
            with self.subTest(timeout=timeout, interval=interval), self.assertRaises(EnterpriseWorkerError):
                receive_and_process_one(
                    self.store, queue, run_id=RUN, visibility_timeout=timeout,
                    renewal_interval=interval, coordination=self.coordination,
                    process_document=self.document, process_email=self.email)
        queue.receive_messages.assert_not_called()

    def test_processing_failure_stops_periodic_renewal_without_acknowledging(self):
        job_id, content = self.job("document")
        queue = Mock()
        queue.receive_messages.return_value = iter([
            QueueMessage(id="queue-id", pop_receipt="old", content=content)])
        renewal_started = threading.Event()

        def renew(message_id, pop_receipt, *, visibility_timeout):
            renewal_started.set()
            return QueueMessage(id=message_id, pop_receipt="new")

        def process(claim, rules, lists):
            if not renewal_started.wait(5):
                raise RuntimeError("renewal did not start")
            raise RuntimeError("processing failed")

        queue.update_message.side_effect = renew
        self.document.side_effect = process
        with self.assertRaisesRegex(RuntimeError, "processing failed"):
            receive_and_process_one(
                self.store, queue, run_id=RUN, visibility_timeout=10, renewal_interval=1,
                coordination=self.coordination, process_document=self.document, process_email=self.email)
        self.assertEqual(self.table.rows[(f"{RUN}-{job_id[:2]}", job_id)][0]["state"], "reconciliation")
        queue.update_message.assert_called_once()
        queue.delete_message.assert_not_called()

    def test_slow_receive_does_not_claim_after_visibility_deadline(self):
        job_id, content = self.job("document")
        clock = [100.0]
        queue = Mock()

        def receive(**kwargs):
            clock[0] = 110.0
            return iter([QueueMessage(id="queue-id", pop_receipt="old", content=content)])

        queue.receive_messages.side_effect = receive
        with patch("enterprise_worker.monotonic", side_effect=lambda: clock[0]):
            with self.assertRaisesRegex(EnterpriseWorkerError, "visibility deadline"):
                receive_and_process_one(
                    self.store, queue, run_id=RUN, visibility_timeout=10,
                    coordination=self.coordination, process_document=self.document,
                    process_email=self.email)
        self.assertEqual(self.table.rows[(f"{RUN}-{job_id[:2]}", job_id)][0]["state"], "pending")
        self.document.assert_not_called()
        queue.delete_message.assert_not_called()

    def test_visibility_expiry_during_processing_blocks_finish(self):
        job_id, content = self.job("document")
        clock = [100.0]
        queue = Mock()
        queue.receive_messages.return_value = iter([
            QueueMessage(id="queue-id", pop_receipt="old", content=content)])

        def process(claim, rules, lists):
            clock[0] = 110.0
            return {"status": "success", "run_reference": f"E{RUN}_{job_id}"}

        self.document.side_effect = process
        with patch("enterprise_worker.monotonic", side_effect=lambda: clock[0]):
            with self.assertRaisesRegex(EnterpriseWorkerError, "visibility deadline"):
                receive_and_process_one(
                    self.store, queue, run_id=RUN, visibility_timeout=10,
                    coordination=self.coordination, process_document=self.document,
                    process_email=self.email)
        self.assertEqual(self.table.rows[(f"{RUN}-{job_id[:2]}", job_id)][0]["state"], "claimed")
        queue.delete_message.assert_not_called()

    def test_visibility_expiry_during_verification_blocks_acknowledgement(self):
        job_id, content = self.job("document")
        clock = [100.0]
        queue = Mock()
        queue.receive_messages.return_value = iter([
            QueueMessage(id="queue-id", pop_receipt="old", content=content)])
        self.document.return_value = {"status": "success", "run_reference": f"E{RUN}_{job_id}"}
        verify_finished = self.store.verify_finished

        def slow_verify(*args, **kwargs):
            verify_finished(*args, **kwargs)
            clock[0] = 110.0

        with patch("enterprise_worker.monotonic", side_effect=lambda: clock[0]), \
                patch.object(self.store, "verify_finished", side_effect=slow_verify):
            with self.assertRaisesRegex(EnterpriseWorkerError, "visibility deadline"):
                receive_and_process_one(
                    self.store, queue, run_id=RUN, visibility_timeout=10,
                    coordination=self.coordination, process_document=self.document,
                    process_email=self.email)
        self.assertEqual(self.table.rows[(f"{RUN}-{job_id[:2]}", job_id)][0]["state"], "completed")
        queue.delete_message.assert_not_called()

    def test_renewal_extends_conservative_deadline_from_request_start(self):
        _, content = self.job("document")
        clock = [105.0]
        queue = Mock()

        def update(message_id, pop_receipt, *, visibility_timeout):
            clock[0] = 107.0
            return QueueMessage(id=message_id, pop_receipt="new")

        queue.update_message.side_effect = update
        receipt = WorkMessageReceipt(
            queue, QueueMessage(id="queue-id", pop_receipt="old", content=content),
            run_id=RUN, coordination=self.coordination, visibility_deadline=110.0)
        with patch("enterprise_worker.monotonic", side_effect=lambda: clock[0]):
            receipt.renew(10)
            clock[0] = 114.999
            receipt.verify_enterprise_worker(RUN)
            clock[0] = 115.0
            with self.assertRaisesRegex(EnterpriseWorkerError, "visibility deadline"):
                receipt.verify_enterprise_worker(RUN)
        queue.update_message.assert_called_once_with("queue-id", "old", visibility_timeout=10)

    def test_late_renewal_cannot_revalidate_receipt(self):
        _, content = self.job("document")
        clock = [109.0]
        queue = Mock()

        def late_update(message_id, pop_receipt, *, visibility_timeout):
            clock[0] = 110.0
            return QueueMessage(id=message_id, pop_receipt="new")

        queue.update_message.side_effect = late_update
        receipt = WorkMessageReceipt(
            queue, QueueMessage(id="queue-id", pop_receipt="old", content=content),
            run_id=RUN, coordination=self.coordination, visibility_deadline=110.0)
        with patch("enterprise_worker.monotonic", side_effect=lambda: clock[0]):
            with self.assertRaisesRegex(EnterpriseWorkerError, "visibility deadline"):
                receipt.renew(10)
            with self.assertRaisesRegex(EnterpriseWorkerError, "receipt is unavailable"):
                receipt.renew(10)
        queue.update_message.assert_called_once()
        queue.delete_message.assert_not_called()

    def test_expiry_during_coordination_prevents_renewal_request(self):
        _, content = self.job("document")
        clock = [109.0]
        queue = Mock()
        receipt = WorkMessageReceipt(
            queue, QueueMessage(id="queue-id", pop_receipt="old", content=content),
            run_id=RUN, coordination=self.coordination, visibility_deadline=110.0)
        self.coordination.verify_enterprise_worker.side_effect = lambda run_id: clock.__setitem__(0, 110.0)
        with patch("enterprise_worker.monotonic", side_effect=lambda: clock[0]):
            with self.assertRaisesRegex(EnterpriseWorkerError, "visibility deadline"):
                receipt.renew(10)
        queue.update_message.assert_not_called()

    def test_periodic_renewal_requires_original_receive_timing(self):
        _, content = self.job("document")
        queue = Mock()
        message = QueueMessage(id="queue-id", pop_receipt="old", content=content)
        with self.assertRaisesRegex(EnterpriseWorkerError, "receive start"):
            process_received_message(
                self.store, queue, message, coordination=self.coordination,
                process_document=self.document, process_email=self.email,
                visibility_timeout=10, renewal_interval=1)
        queue.update_message.assert_not_called()
        self.document.assert_not_called()

    def test_receive_one_processes_only_one_message_and_checks_the_run(self):
        job_id, content = self.job("document")
        self.document.return_value = {"status": "success", "run_reference": f"E{RUN}_{job_id}"}
        message = QueueMessage(content=content, id="queue-id", pop_receipt="receipt")
        queue = Mock()

        def one_message():
            yield message
            raise AssertionError("A second message was requested")

        queue.receive_messages.return_value = one_message()
        result = receive_and_process_one(
            self.store, queue, run_id=RUN, visibility_timeout=60, coordination=self.coordination,
            process_document=self.document, process_email=self.email)
        self.assertEqual(result["status"], "completed")
        queue.receive_messages.assert_called_once_with(
            messages_per_page=1, max_messages=1, visibility_timeout=60)
        queue.delete_message.assert_called_once_with("queue-id", "receipt")
        self.assertEqual(self.coordination.verify_enterprise_worker.call_count, 6)

    def test_real_queue_sdk_receive_renew_and_acknowledge_offline(self):
        job_id, content = self.job("document")
        self.document.return_value = {"status": "success", "run_reference": f"E{RUN}_{job_id}"}
        transport = FakeQueueTransport([
            {"status": 200, "body": fake_queue_message_xml(content)},
            {"status": 204, "headers": {"x-ms-popreceipt": "receipt-2",
                                       "x-ms-time-next-visible": "Mon, 21 Dec 2026 12:02:00 GMT"}},
            {"status": 204},
        ])
        queue = QueueClient("https://example.invalid", "synthetic",
                            credential=AzureSasCredential("sig=fictional"),
                            transport=transport, retry_total=0)
        started = monotonic()
        message = next(iter(queue.receive_messages(messages_per_page=1, max_messages=1, visibility_timeout=60)))
        receipt = WorkMessageReceipt(queue, message, run_id=RUN, coordination=self.coordination,
                                     visibility_deadline=started + 60)
        receipt.renew(60)
        result = process_owned_work_message(self.store, receipt, process_document=self.document,
                                            process_email=self.email)
        self.assertEqual(result["status"], "completed")
        self.assertEqual([request.method for request in transport.requests], ["GET", "PUT", "DELETE"])
        _, update, delete = transport.requests
        receive_query, update_query, delete_query = [
            parse_qs(urlsplit(request.url).query) for request in transport.requests]
        self.assertEqual(receive_query["numofmessages"], ["1"])
        self.assertEqual(receive_query["visibilitytimeout"], ["60"])
        self.assertEqual(update_query["popreceipt"], ["receipt-1"])
        self.assertEqual(update_query["visibilitytimeout"], ["60"])
        self.assertIsNone(update.body)
        self.assertEqual(delete_query["popreceipt"], ["receipt-2"])
        self.assertEqual(urlsplit(update.url).path, urlsplit(delete.url).path)

    def test_receive_one_with_real_queue_sdk_offline(self):
        job_id, content = self.job("document")
        self.document.return_value = {"status": "success", "run_reference": f"E{RUN}_{job_id}"}
        transport = FakeQueueTransport([
            {"status": 200, "body": fake_queue_message_xml(content)},
            {"status": 204},
        ])
        queue = QueueClient("https://example.invalid", "synthetic",
                            credential=AzureSasCredential("sig=fictional"),
                            transport=transport, retry_total=0)
        result = receive_and_process_one(
            self.store, queue, run_id=RUN, visibility_timeout=60, coordination=self.coordination,
            process_document=self.document, process_email=self.email)
        self.assertEqual(result["status"], "completed")
        self.assertEqual([request.method for request in transport.requests], ["GET", "DELETE"])
        self.assertEqual(parse_qs(urlsplit(transport.requests[1].url).query)["popreceipt"], ["receipt-1"])

    def test_real_queue_sdk_renewal_error_invalidates_receipt_offline(self):
        job_id, content = self.job("document")
        failures = (
            {"status": 404, "body": b"<Error><Code>MessageNotFound</Code><Message>fictional</Message></Error>",
             "headers": {"x-ms-error-code": "MessageNotFound"}},
            ServiceRequestError("fictional lost response"),
        )
        for failure in failures:
            with self.subTest(failure=failure):
                transport = FakeQueueTransport([
                    {"status": 200, "body": fake_queue_message_xml(content)}, failure,
                ])
                queue = QueueClient("https://example.invalid", "synthetic",
                                    credential=AzureSasCredential("sig=fictional"),
                                    transport=transport, retry_total=0)
                started = monotonic()
                message = next(iter(queue.receive_messages(
                    messages_per_page=1, max_messages=1, visibility_timeout=60)))
                receipt = WorkMessageReceipt(queue, message, run_id=RUN, coordination=self.coordination,
                                             visibility_deadline=started + 60)
                with self.assertRaises(AzureError):
                    receipt.renew(60)
                with self.assertRaisesRegex(EnterpriseWorkerError, "receipt is unavailable"):
                    process_owned_work_message(self.store, receipt, process_document=self.document,
                                               process_email=self.email)
                self.assertEqual([request.method for request in transport.requests], ["GET", "PUT"])
        self.assertEqual(self.table.rows[(f"{RUN}-{job_id[:2]}", job_id)][0]["state"], "pending")
        self.document.assert_not_called()

    def test_empty_queue_is_not_proof_of_run_completion(self):
        queue = Mock()
        for timeout in (1, 604800):
            with self.subTest(timeout=timeout):
                queue.receive_messages.return_value = iter(())
                result = receive_and_process_one(
                    self.store, queue, run_id=RUN, visibility_timeout=timeout, coordination=self.coordination,
                    process_document=self.document, process_email=self.email)
                self.assertEqual(result, {"status": "queue_empty"})
        self.document.assert_not_called()
        queue.delete_message.assert_not_called()

    def test_bad_or_interrupted_receive_is_not_reported_as_empty(self):
        queue = Mock()
        queue.receive_messages.return_value = iter([None])
        with self.assertRaises(EnterpriseWorkerError):
            receive_and_process_one(
                self.store, queue, run_id=RUN, visibility_timeout=60, coordination=self.coordination,
                process_document=self.document, process_email=self.email)

        def interrupted():
            yield from ()
            raise AzureError("fictional lazy receive failure")

        queue.receive_messages.return_value = interrupted()
        with self.assertRaises(AzureError):
            receive_and_process_one(
                self.store, queue, run_id=RUN, visibility_timeout=60, coordination=self.coordination,
                process_document=self.document, process_email=self.email)
        queue.delete_message.assert_not_called()

    def test_invalid_receive_configuration_and_lost_lock_do_not_read_queue(self):
        queue = Mock()
        for timeout in (None, 0, -1, True, 1.5, 604801):
            with self.subTest(timeout=timeout), self.assertRaises(EnterpriseWorkerError):
                receive_and_process_one(
                    self.store, queue, run_id=RUN, visibility_timeout=timeout, coordination=self.coordination,
                    process_document=self.document, process_email=self.email)
        with self.assertRaises(EnterpriseWorkerError):
            receive_and_process_one(
                self.store, queue, run_id="invalid", visibility_timeout=60, coordination=self.coordination,
                process_document=self.document, process_email=self.email)
        self.coordination.verify_enterprise_worker.side_effect = ResetError("coordination lost")
        with self.assertRaises(ResetError):
            receive_and_process_one(
                self.store, queue, run_id=RUN, visibility_timeout=60, coordination=self.coordination,
                process_document=self.document, process_email=self.email)
        queue.receive_messages.assert_not_called()

    def test_wrong_run_unclaimed_and_receive_failures_are_not_acknowledged(self):
        job_id, content = self.job("document")
        queue = Mock()
        wrong = json.dumps({"run_id": "b" * 32, "job_id": job_id})
        queue.receive_messages.return_value = iter([
            SimpleNamespace(id="queue-id", pop_receipt="receipt", content=wrong)])
        with self.assertRaisesRegex(EnterpriseWorkerError, "different run"):
            receive_and_process_one(
                self.store, queue, run_id=RUN, visibility_timeout=60, coordination=self.coordination,
                process_document=self.document, process_email=self.email)
        self.assertEqual(self.table.rows[(f"{RUN}-{job_id[:2]}", job_id)][0]["state"], "pending")
        self.store.claim(RUN, job_id)
        queue.receive_messages.return_value = iter([
            SimpleNamespace(id="queue-id", pop_receipt="receipt", content=content)])
        result = receive_and_process_one(
            self.store, queue, run_id=RUN, visibility_timeout=60, coordination=self.coordination,
            process_document=self.document, process_email=self.email)
        self.assertEqual(result, {"status": "not_claimed"})
        queue.receive_messages.side_effect = AzureError("fictional receive failure")
        with self.assertRaises(AzureError):
            receive_and_process_one(
                self.store, queue, run_id=RUN, visibility_timeout=60, coordination=self.coordination,
                process_document=self.document, process_email=self.email)
        queue.delete_message.assert_not_called()
        self.document.assert_not_called()


if __name__ == "__main__":
    unittest.main()
