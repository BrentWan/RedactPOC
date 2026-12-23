import io
import unittest
from unittest.mock import Mock, patch

from openpyxl import Workbook

from queue_ai_document import queue_ai_document
from reset_poc import ResetError
from test_run_poc import LISTS, RULES
from test_stage_documents import (COLUMNS, LIBRARIES as BASE_LIBRARIES, SOURCE as BASE_SOURCE,
                                  FakeAudit, FakeGraph, assert_source_note)
from test_word_image_assessment import word_with_image
from test_word_cid_image import word_with_cid_link
from test_excel_image_assessment import workbook_with_image
from test_excel_link_assessment import workbook_with_external_link


LIBRARIES = {**BASE_LIBRARIES, "ai_to_review": {"drive_id": "queue-drive", "list_id": "queue-list"}}
SOURCE = {**BASE_SOURCE, "name": "example.txt"}
COLUMNS_WORKING = {
    "processing": {"main_server_id": "SourceID", "source_message_id": "MessageID"},
    "ai_to_review": {"main_server_id": "SourceID", "source_message_id": "MessageID"},
}
STAGED = {"status": "staged", "drive_item_id": "copy", "audit_item_id": "audit-id",
          "run_reference": "04122026_1301_1"}


class QueueTests(unittest.TestCase):
    def setUp(self):
        self.graph = FakeGraph(SOURCE)
        self.audit = FakeAudit()
        self.audit.pending = {"audit-id": 42}
        self.downloader = Mock()
        self.downloader.download.return_value = b"hello"
        self.original = {"id": "file", "name": SOURCE["name"], "eTag": "file-version",
                         "size": 5, "file": {"hashes": {"quickXorHash": "hash"}}}
        self.working = {"id": "copy", "name": SOURCE["name"], "eTag": "work-version",
                        "size": 5, "file": {"hashes": {"quickXorHash": "hash"}},
                        "parentReference": {"driveId": "working-drive"}}
        self.queued = {"id": "queued", "name": SOURCE["name"], "eTag": "queue-version",
                       "size": 5, "file": {"hashes": {"quickXorHash": "hash"}},
                       "parentReference": {"driveId": "queue-drive", "id": "folder"}}

    def queue(self, source=SOURCE, rules=RULES, correlation_error=None):
        def item(*args):
            return {"source-drive": self.original, "working-drive": self.working,
                    "queue-drive": self.queued}[args[1]].copy()

        request = self.graph.request

        def graph_request(path, method="GET", body=None, etag=None):
            if "/listItem?" in path:
                return {"eTag": "list-version", "fields": {"SourceID": 42, "MessageID": None}}
            if method == "DELETE":
                self.graph.calls.append((path, method, body, etag))
                return {}
            return request(path, method=method, body=body, etag=etag)

        with patch("queue_ai_document._item", side_effect=item), \
             patch.object(self.graph, "request", side_effect=graph_request), \
             patch("queue_ai_document.ensure_folder_path", return_value="folder") as folders, \
             patch("queue_ai_document.copy_item", return_value="queued") as copy, \
             patch("queue_ai_document.set_correlation", side_effect=correlation_error) as correlation, \
             patch("queue_ai_document.set_document_notes") as notes, \
             patch("queue_ai_document._mark_stopped") as mark_stopped, \
             patch("queue_ai_document.route_held_document",
                   side_effect=lambda *args: args[-1]) as route_held:
            result = queue_ai_document(self.graph, None, self.downloader, self.audit, "site", LIBRARIES,
                                       COLUMNS, COLUMNS_WORKING, {"email": {"max_embedded_depth": 5}},
                                       rules, LISTS, source, STAGED)
            self.notes, self.mark_stopped, self.route_held = notes, mark_stopped, route_held
        return result, folders, copy, correlation

    def test_moves_only_verified_processing_copy_and_preserves_audit(self):
        result, folders, copy, correlation = self.queue()
        self.assertEqual(result["status"], "queued_for_ai")
        self.assertEqual(result["run_reference"], STAGED["run_reference"])
        folders.assert_called_once_with(self.graph, "queue-drive", SOURCE["folders"])
        self.assertEqual(copy.call_args.args[2:5], ("working-drive", "copy", "work-version"))
        self.assertEqual(correlation.call_args.kwargs["main_server_id"], 42)
        self.assertEqual(correlation.call_args.kwargs["source_filepath"],
                         "Main Server/Private/example.txt")
        self.assertTrue(correlation.call_args.kwargs["allow_matching_document"])
        deleted = [call for call in self.graph.calls if call[1] == "DELETE"]
        self.assertEqual(deleted, [("/drives/working-drive/items/copy", "DELETE", None, "work-version")])
        self.assertEqual(self.audit.finished, [])

    def test_failed_correlation_does_not_delete_processing_copy(self):
        with self.assertRaisesRegex(ResetError, "reconcile Processing and AI To Review"):
            self.queue(correlation_error=ResetError("correlation failed"))
        self.assertFalse(any(call[1] == "DELETE" for call in self.graph.calls))

    def test_wrong_pending_audit_cannot_queue(self):
        self.audit.pending["audit-id"] = 43
        with self.assertRaisesRegex(ResetError, "pending audit"):
            self.queue()
        self.assertEqual(self.graph.calls, [])

    def test_changed_queue_copy_does_not_delete_processing_copy(self):
        self.queued["file"] = {"hashes": {"quickXorHash": "changed"}}
        with self.assertRaisesRegex(ResetError, "queue copy changed"):
            self.queue()
        self.assertFalse(any(call[1] == "DELETE" for call in self.graph.calls))

    def test_no_content_rules_does_not_queue(self):
        with self.assertRaisesRegex(ResetError, "No content rule"):
            self.queue(rules=RULES[:2])
        self.assertFalse(any(call[1] == "DELETE" for call in self.graph.calls))

    def test_folder_stop_prevents_copy(self):
        source = {**SOURCE, "folders": ("Don't Share",)}
        self.graph.source = source
        self.graph.folder = source["folders"]
        with self.assertRaisesRegex(ResetError, "Folder rules"):
            self.queue(source)
        self.assertFalse(any(call[1] == "DELETE" for call in self.graph.calls))
        self.downloader.download.assert_not_called()

    def test_pdf_is_queued_for_ai_without_local_extraction_or_download(self):
        source = {**SOURCE, "name": "example.pdf"}
        self.graph.source = source
        self.original["name"] = self.working["name"] = self.queued["name"] = source["name"]
        result, folders, copy, _ = self.queue(source)
        self.assertEqual(result["status"], "queued_for_ai")
        self.downloader.download.assert_not_called()
        folders.assert_called_once()
        copy.assert_called_once()
        self.assertEqual(self.audit.finished, [])

    def test_exact_name_stop_is_recorded_without_queue_or_model(self):
        self.downloader.download.return_value = b"Jane Example"
        rules = [dict(rule) for rule in RULES]
        rules[3]["Matched Action"] = "Stop"
        result, folders, copy, _ = self.queue(rules=rules)
        self.assertEqual(result["status"], "stopped")
        self.assertIn("Staff", result["reason"])
        self.notes.assert_called_once()
        self.mark_stopped.assert_called_once()
        self.assertEqual(self.mark_stopped.call_args.kwargs,
                         {"reference": STAGED["run_reference"], "outcome": "Stopped"})
        self.assertEqual(self.audit.finished[0][1], "Stopped")
        folders.assert_not_called()
        copy.assert_not_called()
        self.assertFalse(any(call[1] == "DELETE" for call in self.graph.calls))

    def test_word_image_precheck_still_applies_text_stop_rules(self):
        source = {**SOURCE, "name": "example.docx"}
        self.graph.source = source
        data = word_with_image("Jane Example attended")
        self.downloader.download.return_value = data
        for item in (self.original, self.working, self.queued):
            item["name"] = source["name"]
            item["size"] = len(data)
        rules = [dict(rule) for rule in RULES]
        rules[3]["Matched Action"] = "Stop"
        result, folders, copy, _ = self.queue(source=source, rules=rules)
        self.assertEqual(result["status"], "stopped")
        folders.assert_not_called()
        copy.assert_not_called()

    def test_cid_word_precheck_queues_original_for_assessment(self):
        source = {**SOURCE, "name": "example.docx"}
        self.graph.source = source
        data = word_with_cid_link()
        self.downloader.download.return_value = data
        for item in (self.original, self.working, self.queued):
            item["name"] = source["name"]
            item["size"] = len(data)
        result, _, copy, _ = self.queue(source=source)
        self.assertEqual(result["status"], "queued_for_ai")
        copy.assert_called_once()

    def test_external_workbook_is_queued_only_when_opted_in(self):
        source = {**SOURCE, "name": "example.xlsx"}
        self.graph.source = source
        data = workbook_with_external_link()
        self.downloader.download.return_value = data
        for item in (self.original, self.working, self.queued):
            item["name"] = source["name"]
            item["size"] = len(data)
        result, _, copy, _ = self.queue(source=source)
        self.assertEqual(result["status"], "held")
        copy.assert_not_called()
        with patch("queue_ai_document.excel_ignores_external_links", return_value=True), \
             patch("queue_ai_document.excel_ignores_formulas", return_value=True):
            result, _, copy, _ = self.queue(source=source)
        self.assertEqual(result["status"], "queued_for_ai")
        copy.assert_called_once()

    def test_excel_with_logo_is_queued_and_text_stop_still_applies(self):
        source = {**SOURCE, "name": "example.xlsx"}
        self.graph.source = source
        data = workbook_with_image("Jane Example attended.")
        self.downloader.download.return_value = data
        for item in (self.original, self.working, self.queued):
            item["name"] = source["name"]
            item["size"] = len(data)
        result, _, copy, _ = self.queue(source)
        self.assertEqual(result["status"], "queued_for_ai")
        copy.assert_called_once()
        rules = [dict(rule) for rule in RULES]
        rules[3]["Matched Action"] = "Stop"
        result, _, copy, _ = self.queue(source, rules=rules)
        self.assertEqual(result["status"], "stopped")
        copy.assert_not_called()

    def test_structured_stop_ignores_descriptive_text_in_precheck(self):
        self.downloader.download.return_value = b"Jane Example"
        rules = [dict(rule) for rule in RULES]
        rules[3]["Matched Action"] = "Stop"
        rules[3]["If Matched"] = "This description is not the action"
        result, folders, copy, _ = self.queue(rules=rules)
        self.assertEqual(result["status"], "stopped")
        folders.assert_not_called()
        copy.assert_not_called()

    def test_unsupported_content_is_held_before_queue_with_notes(self):
        self.downloader.download.return_value = b"\xff"
        result, folders, copy, _ = self.queue()
        self.assertEqual(result["status"], "held")
        self.assertIn("encoding", result["reason"])
        self.assertIn("during pre-AI content extraction", result["reason"])
        self.assertIn("AI was not called", result["reason"])
        self.notes.assert_called_once()
        self.mark_stopped.assert_not_called()
        self.assertEqual(self.audit.finished, [])
        self.route_held.assert_called_once()
        folders.assert_not_called()
        copy.assert_not_called()

    def test_workbook_with_unverified_formula_queues_for_text_assessment(self):
        source = {**SOURCE, "name": "example.xlsx"}
        self.graph.source = source
        book = Workbook()
        book.active["A1"] = "Ordinary workbook text"
        book.active["A2"] = '=CONCAT("value",A1)'
        stream = io.BytesIO()
        book.save(stream)
        book.close()
        data = stream.getvalue()
        self.downloader.download.return_value = data
        for item in (self.original, self.working, self.queued):
            item["name"] = source["name"]
            item["size"] = len(data)
        result, _, copy, _ = self.queue(source)
        self.assertEqual(result["status"], "queued_for_ai")
        copy.assert_called_once()

    def test_working_copy_changed_during_precheck_is_not_queued(self):
        def download(*_):
            self.working["eTag"] = "changed"
            return b"hello"
        self.downloader.download.side_effect = download
        with self.assertRaisesRegex(ResetError, "changed during precheck"):
            self.queue()
        self.assertFalse(any(call[1] == "DELETE" for call in self.graph.calls))

    def test_exact_stop_persists_processing_source_and_audit(self):
        self.downloader.download.return_value = b"Jane Example"
        rules = [dict(rule) for rule in RULES]
        rules[3]["Matched Action"] = "Stop"
        working_fields = {"SourceID": 42, "MessageID": None}
        columns = {"processing": {**COLUMNS_WORKING["processing"], "processing_notes": "Notes"}}
        request = self.graph.request

        def graph_request(path, method="GET", body=None, etag=None):
            if "/listItem?" in path:
                return {"id": "working-item", "eTag": "working-list-version",
                        "fields": working_fields.copy()}
            if "/lists/working-list/items/working-item/fields" in path:
                if method == "PATCH":
                    self.assertEqual(etag, "working-list-version")
                    working_fields.update(body)
                    return {}
                return working_fields.copy()
            return request(path, method=method, body=body, etag=etag)

        def item(*args):
            return (self.original if args[1] == "source-drive" else self.working).copy()

        with patch("queue_ai_document._item", side_effect=item), \
             patch.object(self.graph, "request", side_effect=graph_request), \
             patch("queue_ai_document.copy_item") as copy:
            result = queue_ai_document(
                self.graph, None, self.downloader, self.audit, "site", LIBRARIES,
                COLUMNS, columns, {"email": {"max_embedded_depth": 5}}, rules, LISTS, SOURCE, STAGED)
        self.assertEqual(result["status"], "stopped")
        self.assertEqual(working_fields["Notes"], result["reason"])
        self.assertEqual(self.graph.fields["Status"], "No")
        assert_source_note(self, self.graph.fields["Notes"], STAGED["run_reference"],
                           "Stopped", result["reason"])
        self.assertTrue(self.graph.fields["Date"])
        self.assertEqual(self.audit.finished, [("audit-id", "Stopped", result["reason"])])
        copy.assert_not_called()


if __name__ == "__main__":
    unittest.main()
