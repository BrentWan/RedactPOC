import json
import unittest
from types import SimpleNamespace
from unittest.mock import Mock

from audit_log import AuditError, AuditLog
from cloud_lock import CloudRunLock
from enterprise_processors import EnterpriseProcessors
from enterprise_storage import EnterpriseStorage
from enterprise_worker import process_work_message
from reset_poc import ResetError
from run_poc import restore_snapshot, snapshot
from test_audit_log import FakeGraph as AuditGraph, SETTINGS as AUDIT_SETTINGS
from test_enterprise_storage import RUN, FakeContainer, FakeQueue, FakeTable
from test_run_poc import FakeReader
from test_stage_documents import COLUMNS, LIBRARIES, SOURCE, FakeGraph as SourceGraph


DOCUMENT = {**SOURCE, "folders": ("Don't Share",)}
EMAIL = {"message_id": "fictional-message", "change_key": "v1", "folder_id": "folder",
         "folders": ("Don't Share",)}
SETTINGS = {**AUDIT_SETTINGS, "email": {"shared_mailbox": "test@example.invalid", "max_embedded_depth": 5}}


class SyntheticGraph(AuditGraph):
    def __init__(self):
        super().__init__()
        self.headers = {}
        self.document = SourceGraph(DOCUMENT)
        self.email = {"id": EMAIL["message_id"], "changeKey": EMAIL["change_key"],
                      "parentFolderId": EMAIL["folder_id"], "categories": [],
                      "@odata.etag": '"v1"'}
        self.email_writes = 0

    def pages(self, path):
        if path == "/sites/site/lists/source-list/columns":
            return self.document.pages(path)
        return super().pages(path)

    def request(self, path, method="GET", body=None, etag=None):
        if path.startswith("/users/"):
            if method == "PATCH":
                if etag != self.email["@odata.etag"]:
                    raise ResetError("Mailbox version changed")
                self.email["categories"] = body["categories"]
                self.email["changeKey"] = "v2"
                self.email["@odata.etag"] = '"v2"'
                self.email_writes += 1
                return {}
            return self.email.copy()
        if path.startswith("/drives/") or "/lists/source-list/items/" in path:
            return self.document.request(path, method=method, body=body, etag=etag)
        return super().request(path, method=method, body=body, etag=etag)


class EnterpriseProcessorTests(unittest.TestCase):
    def setUp(self):
        self.graph = SyntheticGraph()
        self.store = EnterpriseStorage(FakeTable(), FakeQueue(), FakeContainer())
        self.digest = self.store.write_snapshot(RUN, snapshot(FakeReader())[3])
        self.processors = EnterpriseProcessors(
            self.graph, SETTINGS, "site", LIBRARIES, COLUMNS, {}, {})
        blob = Mock()
        properties = SimpleNamespace(metadata={})
        blob.get_blob_properties.return_value = properties
        blob.set_blob_metadata.side_effect = lambda value, lease: setattr(properties, "metadata", value)
        self.lock = CloudRunLock(Mock(), blob)

    def run_job(self, kind, source, source_id):
        job_id = self.store.create_job(RUN, kind, source_id, source, self.digest)
        message = json.dumps({"run_id": RUN, "job_id": job_id})
        result = process_work_message(
            self.store, message, coordination=self.lock,
            process_document=self.processors.document, process_email=self.processors.email)
        return job_id, result

    def test_synthetic_document_and_email_use_enterprise_audits_and_frozen_folder_rules(self):
        self.graph.document.fields["Notes"] = "Earlier attempt"
        with self.assertRaisesRegex(ResetError, "Enterprise.*lock retained"):
            with self.lock:
                self.lock.begin_enterprise(RUN)
                doc_id, doc = self.run_job("document", DOCUMENT, "42")
                email_id, email = self.run_job("email", EMAIL, EMAIL["message_id"])
        self.assertEqual((doc["status"], doc["processing_status"]), ("held", "stopped"))
        self.assertEqual((email["status"], email["processing_status"]), ("held", "awaiting_mailbox_update"))
        self.assertEqual(self.graph.document.fields["Status"], "No")
        self.assertIn(f"Run reference: E{RUN}_{doc_id}\nOutcome: Stopped\n",
                      self.graph.document.fields["Notes"])
        self.assertNotIn("Earlier attempt", self.graph.document.fields["Notes"])
        self.assertEqual(self.graph.email_writes, 1)
        audits = {fields["RunReference"]: fields for fields in self.graph.items.values()}
        self.assertEqual(audits[f"E{RUN}_{doc_id}"]["ProcessingMode"], "Enterprise")
        self.assertEqual(audits[f"E{RUN}_{doc_id}"]["Outcome"], "Stopped")
        self.assertEqual(audits[f"E{RUN}_{email_id}"]["ProcessingMode"], "Enterprise")
        self.assertNotIn("Outcome", audits[f"E{RUN}_{email_id}"])

    def test_unresolved_email_audit_blocks_enterprise_before_mailbox_change(self):
        previous = AuditLog(self.graph, SETTINGS, processing_mode="Manual")
        previous.start_item(message_id=EMAIL["message_id"])
        job_id = self.store.create_job(RUN, "email", EMAIL["message_id"], EMAIL, self.digest)
        with self.assertRaisesRegex(AuditError, "unresolved audit"):
            with self.lock:
                self.lock.begin_enterprise(RUN)
                process_work_message(
                    self.store, json.dumps({"run_id": RUN, "job_id": job_id}),
                    coordination=self.lock, process_document=self.processors.document,
                    process_email=self.processors.email)
        self.assertEqual(self.graph.email_writes, 0)
        self.assertEqual(len(self.graph.items), 1)
        self.assertEqual(self.store.table.rows[(f"{RUN}-{job_id[:2]}", job_id)][0]["state"], "reconciliation")
        self.assertIsNone(self.store.claim(RUN, job_id))

    def test_changed_email_source_quarantines_job_and_keeps_audit_pending(self):
        self.graph.email["changeKey"] = "changed"
        job_id = self.store.create_job(RUN, "email", EMAIL["message_id"], EMAIL, self.digest)
        with self.assertRaisesRegex(ResetError, "changed"):
            with self.lock:
                self.lock.begin_enterprise(RUN)
                process_work_message(
                    self.store, json.dumps({"run_id": RUN, "job_id": job_id}),
                    coordination=self.lock, process_document=self.processors.document,
                    process_email=self.processors.email)
        self.assertEqual(self.graph.email_writes, 0)
        self.assertEqual(self.store.table.rows[(f"{RUN}-{job_id[:2]}", job_id)][0]["state"], "reconciliation")
        self.assertIsNone(self.store.claim(RUN, job_id))
        audit = next(iter(self.graph.items.values()))
        self.assertEqual(audit["ProcessingMode"], "Enterprise")
        self.assertNotIn("Outcome", audit)

    def test_moved_document_stops_before_a_copy_and_quarantines_job(self):
        self.graph.document.folder = ("Moved",)
        job_id = self.store.create_job(RUN, "document", "42", DOCUMENT, self.digest)
        with self.assertRaisesRegex(ResetError, "folder changed"):
            with self.lock:
                self.lock.begin_enterprise(RUN)
                process_work_message(
                    self.store, json.dumps({"run_id": RUN, "job_id": job_id}),
                    coordination=self.lock, process_document=self.processors.document,
                    process_email=self.processors.email)
        self.assertEqual(self.graph.document.fields["Status"], "not yet")
        self.assertFalse(any(call[1] == "PATCH" for call in self.graph.document.calls))
        self.assertEqual(self.store.table.rows[(f"{RUN}-{job_id[:2]}", job_id)][0]["state"], "reconciliation")
        self.assertIsNone(self.store.claim(RUN, job_id))
        audit = next(iter(self.graph.items.values()))
        self.assertEqual((audit["ProcessingMode"], audit["Outcome"]), ("Enterprise", "Fail"))
    def test_fenced_out_claim_makes_no_mailbox_or_audit_write_and_missing_guard_is_refused(self):
        from dataclasses import replace
        from enterprise_write_guard import FencedOutError
        job_id = self.store.create_job(RUN, "email", EMAIL["message_id"], EMAIL, self.digest)
        claim = self.store.claim(RUN, job_id)
        with self.assertRaisesRegex(Exception, "no write guard"):
            self.processors.email(claim, {}, {})
        guard = Mock()
        guard.check.side_effect = FencedOutError("fenced")
        with self.assertRaises(FencedOutError):
            self.processors.email(replace(claim, guard=guard), self.rules(), {})
        self.assertEqual((self.graph.email_writes, len(self.graph.items)), (0, 0))

    def rules(self):
        return restore_snapshot(self.store.read_snapshot(RUN, self.digest))[0]


if __name__ == "__main__":
    unittest.main()
