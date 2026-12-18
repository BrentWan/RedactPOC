import json
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from unittest.mock import Mock, patch

from azure.core.exceptions import AzureError
from azure.storage.queue import QueueMessage

from cloud_lock import CloudRunLock
from enterprise_storage import EnterpriseStorage, EnterpriseStorageError
from enterprise_worker import (EnterpriseWorkerError, inspect_work_message, process_received_message,
                               process_work_message, receive_and_process_one)
from reset_poc import ResetError
from run_poc import PocError, snapshot
from test_enterprise_storage import EMAIL, RUN, SOURCE, FakeContainer, FakeQueue, FakeTable
from test_run_poc import FakeReader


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

    def test_corrupt_or_invalid_snapshot_never_calls_processor_and_leaves_claim_for_reconciliation(self):
        for invalid_rules in (False, True):
            with self.subTest(invalid_rules=invalid_rules):
                run_id = ("b" if invalid_rules else "c") * 32
                value = {"rules": [], "lists": {}} if invalid_rules else snapshot(FakeReader())[3]
                digest = self.store.write_snapshot(run_id, value)
                job_id = self.store.create_job(run_id, "document", "42", SOURCE, digest)
                if not invalid_rules:
                    self.container.blobs[f"{run_id}.json"].data = b"{}"
                with self.assertRaises(PocError if invalid_rules else EnterpriseStorageError):
                    self.run_message(json.dumps({"run_id": run_id, "job_id": job_id}))
                self.assertEqual(self.table.rows[(f"{run_id}-{job_id[:2]}", job_id)][0]["state"], "claimed")
        self.document.assert_not_called()

    def test_failure_or_unrecognized_result_leaves_claim_for_reconciliation(self):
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

    def test_processing_failure_does_not_acknowledge_delivery(self):
        job_id, content = self.job("document")
        self.document.side_effect = RuntimeError("fictional processing failure")
        queue = Mock()
        message = SimpleNamespace(id="queue-id", pop_receipt="receipt", content=content)
        with self.assertRaisesRegex(RuntimeError, "fictional processing failure"):
            process_received_message(self.store, queue, message, coordination=self.coordination,
                                     process_document=self.document, process_email=self.email)
        self.assertEqual(self.table.rows[(f"{RUN}-{job_id[:2]}", job_id)][0]["state"], "claimed")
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
        self.assertEqual(inspect(), {"state": "reconciliation", "processing_status": None})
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
        self.assertEqual(self.coordination.verify_enterprise_worker.call_count, 5)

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
