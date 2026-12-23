import unittest
import urllib.error
from copy import deepcopy
from io import BytesIO
from types import SimpleNamespace
from unittest.mock import Mock, patch

from audit_log import AuditLog
from reset_poc import ResetError
from retry_documents import discover_uncertain_documents, retry_document
from route_held_document import _route_copy
from test_audit_log import FakeGraph as AuditGraph, SETTINGS as AUDIT_SETTINGS
from test_connected_sources import DocumentGraph


LIBRARY = {"drive_id": "drive"}
COLUMNS = {"redaction_processed": "Status"}
AUDIT_COLUMNS = {"processing_notes": "Notes", "filename": "Filename",
                 "message_id": "MessageID", "outcome": "Outcome"}


def audit_item(item_id, source_id, outcome="Uncertain"):
    return {"id": str(item_id), "fields": {
        "Notes": f"Main Server list item ID: {source_id}\nPrior assessment",
        "Filename": "example.docx", "MessageID": None, "Outcome": outcome}}


class RetryDiscoveryTests(unittest.TestCase):
    def audit(self, entries):
        return SimpleNamespace(
            base="/audit", columns=AUDIT_COLUMNS,
            graph=SimpleNamespace(pages=lambda path: iter(entries)))

    def test_selects_only_correlated_uncertain_with_latest_uncertain_audit(self):
        existing = {1: {"library": "uncertain"}, 2: {"library": "to_be_checked"}}
        sources = discover_uncertain_documents(
            DocumentGraph(), LIBRARY, COLUMNS, existing,
            self.audit([audit_item(1, 1, "Stopped"), audit_item(2, 1)]))
        self.assertEqual([source["list_item_id"] for source in sources], [1])
        self.assertEqual(sources[0]["expected_status"], "No")

    def test_missing_source_or_latest_non_uncertain_audit_stops_retry(self):
        cases = [
            ({2: {"library": "uncertain"}}, [audit_item(1, 2)]),
            ({1: {"library": "uncertain"}}, []),
            ({1: {"library": "uncertain"}}, [audit_item(1, 1), audit_item(2, 1, "Success")]),
            ({1: {"library": "uncertain"}}, [audit_item(1, 1, None)]),
        ]
        for existing, entries in cases:
            with self.subTest(existing=existing, entries=entries), self.assertRaises(ResetError):
                discover_uncertain_documents(
                    DocumentGraph(), LIBRARY, COLUMNS, existing, self.audit(entries))

    def test_ambiguous_audit_identity_stops_retry(self):
        entry = audit_item(1, 1)
        entry["fields"]["MessageID"] = "email"
        with self.assertRaisesRegex(ResetError, "identity is invalid"):
            discover_uncertain_documents(
                DocumentGraph(), LIBRARY, COLUMNS, {1: {"library": "uncertain"}},
                self.audit([entry]))

    def test_duplicate_audit_ids_stop_retry(self):
        with self.assertRaisesRegex(ResetError, "Duplicate"):
            discover_uncertain_documents(
                DocumentGraph(), LIBRARY, COLUMNS, {1: {"library": "uncertain"}},
                self.audit([audit_item(1, 1), audit_item(1, 1, "Success")]))

    def test_unresolved_prior_attempt_blocks_newer_uncertain(self):
        for outcome in ("Fail", None, ""):
            with self.subTest(outcome=outcome), self.assertRaisesRegex(ResetError, "reconcile"):
                discover_uncertain_documents(
                    DocumentGraph(), LIBRARY, COLUMNS, {1: {"library": "uncertain"}},
                    self.audit([audit_item(1, 1, outcome), audit_item(2, 1)]))

    def test_invalid_prior_audit_cannot_be_hidden_by_newer_uncertain(self):
        invalid = audit_item(1, 1)
        invalid["fields"]["Notes"] = "Main Server list item ID: 1\n"
        with self.assertRaisesRegex(ResetError, "reconcile"):
            discover_uncertain_documents(
                DocumentGraph(), LIBRARY, COLUMNS, {1: {"library": "uncertain"}},
                self.audit([invalid, audit_item(2, 1)]))

    def test_malformed_document_identity_requires_reconciliation(self):
        invalid = audit_item(1, 1)
        invalid["fields"]["Notes"] = "Main Server list item ID: 01\nPrior assessment"
        with self.assertRaisesRegex(ResetError, "malformed.*reconcile"):
            discover_uncertain_documents(
                DocumentGraph(), LIBRARY, COLUMNS, {1: {"library": "uncertain"}},
                self.audit([invalid, audit_item(2, 1)]))

    def test_no_uncertain_documents_does_not_read_sources_or_audit(self):
        audit = SimpleNamespace()
        self.assertEqual(discover_uncertain_documents(
            None, LIBRARY, COLUMNS, {1: {"library": "processing"}}, audit), [])


class RetryGraph:
    def __init__(self):
        self.items = {
            ("main", "source"): self.item("source", "main", "source-version"),
            ("uncertain", "old"): self.item("old", "uncertain", "old-version"),
        }
        self.entries = {
            ("uncertain", "old"): {"id": "10", "eTag": "old-list-version",
                                    "fields": {"Source": 42, "Message": None}},
        }
        self.source_fields = {"Status": "No", "Notes": "previous"}
        self.source_version = "new-list-version"
        self.operations = []

    def pages(self, path):
        if path.endswith("/columns"):
            return iter([{"name": "Notes", "text": {"allowMultipleLines": True}}])
        raise AssertionError(path)

    @staticmethod
    def item(identity, drive, etag):
        return {"id": identity, "name": "example.docx", "eTag": etag, "size": 20,
                "file": {"hashes": {"quickXorHash": "content-hash"}},
                "parentReference": {"driveId": drive, "id": "folder",
                                    "path": f"/drives/{drive}/root:/Private"}}

    def request(self, path, method="GET", body=None, etag=None):
        self.operations.append((path, method, etag))
        if path.startswith("/sites/"):
            if path.endswith("/fields"):
                if method == "PATCH":
                    if etag != self.source_version:
                        raise ResetError("Source ETag mismatch")
                    self.source_fields.update(body)
                    self.source_version = "updated-list-version"
                    self.items[("main", "source")]["eTag"] = "metadata-update-version"
                    return {}
                return self.source_fields.copy()
            return {"id": "42", "eTag": self.source_version, "fields": self.source_fields.copy()}
        parts = path.split("?")[0].split("/")
        drive, identity = parts[2], parts[4]
        if path.endswith("/listItem?$expand=fields"):
            return deepcopy(self.entries[(drive, identity)])
        key = (drive, identity)
        if key not in self.items:
            raise ResetError("not found") from urllib.error.HTTPError(path, 404, "not found", {}, BytesIO())
        if method == "DELETE":
            if self.items[key]["eTag"] != etag:
                raise ResetError("ETag mismatch")
            del self.items[key]
            return {}
        if method == "PATCH":
            if self.items[key]["eTag"] != etag:
                raise ResetError("ETag mismatch")
            self.items[key]["parentReference"]["id"] = body["parentReference"]["id"]
            return deepcopy(self.items[key])
        return deepcopy(self.items[key])

    def complete(self, outcome, destination=None):
        self.items[("main", "source")]["eTag"] = "metadata-update-version"
        self.source_fields = {"Status": "Yes" if outcome == "Success" else "No",
                              "Notes": f"Run reference: ref\nOutcome: {outcome}\nRecorded: now\nnew\n\nprevious"}
        if destination:
            self.items[(destination, "new")] = self.item("new", destination, "new-version")
            if destination == "uncertain":
                self.items[(destination, "new")]["parentReference"]["path"] = (
                    "/drives/uncertain/root:/__RedactIT_Retry_" + "a" * 32 + "/Private")
            self.entries[(destination, "new")] = {
                "id": "11", "eTag": "new-list-version",
                "fields": {"Source": 42, "Message": None, "Path": "Main Server/Private/example.docx"}}


class RetryHandoffTests(unittest.TestCase):
    def setUp(self):
        self.graph = RetryGraph()
        self.libraries = {key: {"drive_id": key, "list_id": key + "-list"}
                          for key in ("main_server", "uncertain", "processed", "processing")}
        self.libraries["main_server"]["drive_id"] = "main"
        self.columns = {key: {"main_server_id": "Source", "source_message_id": "Message",
                              "source_filepath": "Path"}
                        for key in ("uncertain", "processed", "processing")}
        self.source = {"drive_item_id": "source", "list_item_id": 42, "name": "example.docx",
                       "folders": ("Private",), "content_etag": "source-version",
                       "list_etag": "new-list-version", "expected_status": "No"}
        self.existing = {42: {"library": "uncertain", "drive_item_id": "old", "etag": "old-version"}}
        self.audit = Mock()
        self.audit.columns = {"outcome": "Outcome", "run_reference": "Reference",
                              "processing_notes": "Notes", "filename": "Filename", "message_id": "Message"}
        self.audit.ensure_document_clear.return_value = [("1", "Uncertain", "old notes")]

    def run_retry(self, outcome, status, destination=None, mutate=None):
        notes = AuditLog._append_document_history(
            "Main Server list item ID: 42\nnew notes", [("1", "Uncertain", "old notes")])
        self.audit._read_item.return_value = ("audit-version", {
            "Outcome": outcome, "Reference": "ref", "Notes": notes,
            "Filename": "example.docx", "Message": None})

        def process(*args):
            self.assertIn(("uncertain", "old"), self.graph.items)
            self.graph.complete(outcome, destination)
            if mutate is not None:
                mutate()
            result = {"status": status, "audit_item_id": "2", "run_reference": "ref"}
            if destination:
                result.update(drive_item_id="new", destination_key=destination)
            return result

        with patch("retry_documents.process_document_chain", side_effect=process), \
             patch("retry_documents.ensure_folder_path", return_value="final-folder"):
            return retry_document(
                self.graph, None, None, None, self.audit, "site", self.libraries,
                {"redaction_processed": "Status", "redaction_notes": "Notes"}, self.columns,
                {}, [], {}, self.source, self.existing, "a" * 32)

    def test_success_retires_old_only_after_verified_new_outcome(self):
        result = self.run_retry("Success", "success", "processed")
        self.assertEqual(result["status"], "success")
        self.assertNotIn(("uncertain", "old"), self.graph.items)
        self.assertIn(("processed", "new"), self.graph.items)
        self.assertEqual(self.graph.source_fields["Status"], "Yes")
        delete = [operation for operation in self.graph.operations if operation[1] == "DELETE"]
        self.assertEqual(delete[0][2], "old-version")

    def test_repeated_uncertain_moves_verified_replacement_after_retirement(self):
        self.run_retry("Uncertain", "uncertain", "uncertain")
        self.assertNotIn(("uncertain", "old"), self.graph.items)
        self.assertEqual(self.graph.items[("uncertain", "new")]["parentReference"]["id"], "final-folder")
        methods = [operation[1] for operation in self.graph.operations]
        self.assertLess(methods.index("DELETE"), methods.index("PATCH"))

    def test_pending_or_inconsistent_outcomes_never_delete_old(self):
        for outcome, status in ((None, "awaiting_final_verification"), ("Success", "uncertain")):
            self.graph = RetryGraph()
            with self.subTest(outcome=outcome), self.assertRaisesRegex(ResetError, "incomplete"):
                self.run_retry(outcome, status)
            self.assertIn(("uncertain", "old"), self.graph.items)
            self.assertFalse(any(method == "DELETE" for _, method, _ in self.graph.operations))

    def test_modified_uncertain_copy_stops_before_processing(self):
        self.graph.items[("uncertain", "old")]["eTag"] = "modified"
        with patch("retry_documents.process_document_chain") as process:
            with self.assertRaisesRegex(ResetError, "changed"):
                retry_document(
                    self.graph, None, None, None, self.audit, "site", self.libraries,
                    {"redaction_processed": "Status", "redaction_notes": "Notes"}, self.columns,
                    {}, [], {}, self.source, self.existing, "a" * 32)
        process.assert_not_called()
        self.assertIn(("uncertain", "old"), self.graph.items)

    def test_changed_old_copy_after_processing_is_not_deleted(self):
        def mutate():
            self.graph.entries[("uncertain", "old")]["eTag"] = "changed"

        with self.assertRaisesRegex(ResetError, "changed during retry"):
            self.run_retry("Success", "success", "processed", mutate)
        self.assertIn(("uncertain", "old"), self.graph.items)
        self.assertIn(("processed", "new"), self.graph.items)
        self.assertFalse(any(method == "DELETE" for _, method, _ in self.graph.operations))

    def test_changed_source_or_replacement_does_not_delete_old(self):
        def change_source():
            self.graph.items[("main", "source")]["file"]["hashes"]["quickXorHash"] = "changed"

        def change_replacement():
            self.graph.entries[("processed", "new")]["fields"]["Path"] = "Main Server/other.docx"

        for mutate in (change_source, change_replacement):
            self.graph = RetryGraph()
            with self.subTest(mutate=mutate.__name__), self.assertRaisesRegex(ResetError, "reconcile"):
                self.run_retry("Success", "success", "processed", mutate)
            self.assertIn(("uncertain", "old"), self.graph.items)
            self.assertFalse(any(method == "DELETE" for _, method, _ in self.graph.operations))

    def test_failed_conditional_delete_keeps_both_copies(self):
        request = self.graph.request

        def fail_delete(path, method="GET", body=None, etag=None):
            if method == "DELETE":
                raise ResetError("Conditional delete failed; reconcile")
            return request(path, method=method, body=body, etag=etag)

        with patch.object(self.graph, "request", side_effect=fail_delete), \
             self.assertRaisesRegex(ResetError, "delete failed"):
            self.run_retry("Success", "success", "processed")
        self.assertIn(("uncertain", "old"), self.graph.items)
        self.assertIn(("processed", "new"), self.graph.items)

    def test_lost_source_or_audit_history_does_not_delete_old(self):
        def corrupt_source():
            self.graph.source_fields["Notes"] = "Run reference: ref\nOutcome: Success\nnew"

        def corrupt_audit():
            self.audit._read_item.return_value[1]["Notes"] = "Main Server list item ID: 42\nnew notes"

        for mutate in (corrupt_source, corrupt_audit):
            self.graph = RetryGraph()
            with self.subTest(mutate=mutate.__name__), self.assertRaisesRegex(ResetError, "unverified"):
                self.run_retry("Success", "success", "processed", mutate)
            self.assertIn(("uncertain", "old"), self.graph.items)
            self.assertFalse(any(method == "DELETE" for _, method, _ in self.graph.operations))

    def test_uncertain_move_failure_retains_the_verified_replacement(self):
        request = self.graph.request

        def fail_move(path, method="GET", body=None, etag=None):
            if method == "PATCH":
                raise ResetError("Move failed; reconcile")
            return request(path, method=method, body=body, etag=etag)

        with patch.object(self.graph, "request", side_effect=fail_move), \
             self.assertRaisesRegex(ResetError, "Move failed"):
            self.run_retry("Uncertain", "uncertain", "uncertain")
        self.assertNotIn(("uncertain", "old"), self.graph.items)
        self.assertIn(("uncertain", "new"), self.graph.items)

    def test_real_stage_and_audit_keep_previous_uncertain_attempt(self):
        audit_graph = AuditGraph()
        audit = AuditLog(audit_graph, AUDIT_SETTINGS, processing_mode="Sequential")
        previous_id, _ = audit.start_item(filename="example.docx", source_item_id=42)
        audit.finish_item(previous_id, "Uncertain", "Earlier assessment")
        with patch("stage_documents.folder_decision", return_value=("uncertain", "Still requires review")):
            result = retry_document(
                self.graph, None, None, None, audit, "site", self.libraries,
                {"redaction_processed": "Status", "redaction_notes": "Notes", "redaction_date": "Date"},
                self.columns, {}, [], {}, self.source, self.existing, "a" * 32)
        self.assertEqual(result["status"], "stopped")
        self.assertEqual(self.graph.source_fields["Status"], "No")
        self.assertIn("Still requires review\n\nprevious", self.graph.source_fields["Notes"])
        self.assertIn("Earlier assessment", audit_graph.items[result["audit_item_id"]]["ProcessingNotes"])
        self.assertIn(("uncertain", "old"), self.graph.items)

    def test_real_success_handoff_updates_source_and_preserves_audit_history(self):
        audit_graph = AuditGraph()
        audit = AuditLog(audit_graph, AUDIT_SETTINGS, processing_mode="Sequential")
        previous_id, _ = audit.start_item(filename="example.docx", source_item_id=42)
        audit.finish_item(previous_id, "Uncertain", "Earlier assessment")
        self.libraries["ai_to_review"] = {"drive_id": "queue", "list_id": "queue-list"}
        self.columns["ai_to_review"] = {
            "main_server_id": "Source", "source_message_id": "Message",
            "source_filepath": "Path", "processing_notes": "Notes"}
        self.graph.items[("queue", "queue-item")] = self.graph.item("queue-item", "queue", "queue-version")
        self.graph.entries[("queue", "queue-item")] = {
            "id": "12", "eTag": "queue-list-version",
            "fields": {"Source": 42, "Message": None, "Notes": "queued"}}

        def stage(*args):
            audit_id, reference = audit.start_item(filename="example.docx", source_item_id=42,
                                                   retry_document=True)
            return {"status": "staged", "drive_item_id": "staged",
                    "audit_item_id": audit_id, "run_reference": reference}

        def queue(*args):
            staged = args[-1]
            return {**staged, "status": "queued_for_ai", "drive_item_id": "queue-item"}

        def copy(*args):
            self.graph.items[("processed", "new")] = self.graph.item("new", "processed", "new-version")
            return "new"

        def correlate(*args, **kwargs):
            self.graph.entries[("processed", "new")] = {
                "id": "13", "eTag": "new-list-version",
                "fields": {"Source": 42, "Message": None, "Path": kwargs["source_filepath"]}}

        def process(graph, copy_api, downloader, active_audit, site_id, libraries, source_columns,
                    working_columns, settings, rules, lists, source, queued, **kwargs):
            return _route_copy(
                graph, copy_api, active_audit, site_id, libraries, source_columns, working_columns,
                source, item_id="queue-item", audit_id=queued["audit_item_id"],
                reference=queued["run_reference"], reason="Review passed", origin_key="ai_to_review",
                destination_key="processed", audit_outcome="Success", result_status="success",
                expected_etag="queue-version", expected_notes="queued", label_policy={"skip_checks": True})

        with patch("run_document.stage_document", side_effect=stage), \
             patch("run_document.queue_ai_document", side_effect=queue), \
             patch("run_document.process_ai_document", side_effect=process), \
             patch("route_held_document.ensure_folder_path", return_value="folder"), \
             patch("route_held_document.copy_item", side_effect=copy), \
             patch("route_held_document.set_correlation", side_effect=correlate):
            result = retry_document(
                self.graph, None, None, None, audit, "site", self.libraries,
                {"redaction_processed": "Status", "redaction_notes": "Notes", "redaction_date": "Date"},
                self.columns, {}, [], {}, self.source, self.existing, "a" * 32)
        self.assertEqual(result["status"], "success")
        self.assertEqual(self.graph.source_fields["Status"], "Yes")
        self.assertIn("Review passed", self.graph.source_fields["Notes"])
        self.assertTrue(self.graph.source_fields["Notes"].endswith("\n\nprevious"))
        self.assertIn("Earlier assessment", audit_graph.items[result["audit_item_id"]]["ProcessingNotes"])
        self.assertNotIn(("uncertain", "old"), self.graph.items)
        self.assertIn(("processed", "new"), self.graph.items)


if __name__ == "__main__":
    unittest.main()
