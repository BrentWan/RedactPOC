import io
import json
import unittest
from unittest.mock import Mock, patch
from urllib.error import HTTPError

from prepare_redacted_document import PreparedRedaction
from process_ai_document import process_ai_document
from reset_poc import ResetError
from save_redacted_document import NewFileUpload, save_redacted_document
from test_run_poc import LISTS, RULES
from test_stage_documents import COLUMNS, LIBRARIES as BASE_LIBRARIES, SOURCE, FakeAudit, FakeGraph


LIBRARIES = {**BASE_LIBRARIES, "ai_to_review": {"drive_id": "queue-drive", "list_id": "queue-list"}}
WORKING_COLUMNS = {
    key: {"main_server_id": "SourceID", "source_message_id": "MessageID",
          "processing_notes": "Notes", "source_filepath": "Src_Filepath"}
    for key in ("processing", "ai_to_review")
}
QUEUED = {"status": "queued_for_ai", "drive_item_id": "queued", "audit_item_id": "audit-id",
          "run_reference": "04122026_1301_1"}
EVALUATION = {"outcome": "ready_after_redaction", "drive_item_id": "queued",
              "working_etag": "queue-version", "audit_item_id": "audit-id"}
PREPARED = PreparedRedaction("queued", "queue-version", b"[REDACTED]")


class UploadTests(unittest.TestCase):
    def setUp(self):
        self.graph = Mock()
        self.graph.request.return_value = {"uploadUrl": "https://tenant.sharepoint.com/upload?token=secret"}
        self.uploader = NewFileUpload(self.graph, "https://tenant.sharepoint.com/sites/test")
        self.uploader.opener = Mock()

    def test_creates_new_file_without_overwrite_or_graph_bearer(self):
        response = io.BytesIO(json.dumps({"id": "new"}).encode())
        response.status = 201
        self.uploader.opener.open.return_value = response
        self.assertEqual(self.uploader.upload("drive", "folder", "test.docx", b"123"), "new")
        call = self.graph.request.call_args
        self.assertEqual(call.kwargs["body"]["item"]["@microsoft.graph.conflictBehavior"], "fail")
        self.assertIn("/items/folder:/test.docx:/createUploadSession", call.args[0])
        request = self.uploader.opener.open.call_args.args[0]
        self.assertEqual(request.method, "PUT")
        self.assertIsNone(request.get_header("Authorization"))
        self.assertEqual(request.get_header("Content-range"), "bytes 0-2/3")
        self.assertEqual(request.data, b"123")

    def test_untrusted_url_and_invalid_name_are_rejected(self):
        self.graph.request.return_value = {"uploadUrl": "https://elsewhere.invalid/upload"}
        with self.assertRaisesRegex(ResetError, "untrusted"):
            self.uploader.upload("drive", "folder", "test.docx", b"123")
        self.uploader.opener.open.assert_not_called()
        with self.assertRaisesRegex(ResetError, "filename"):
            self.uploader.upload("drive", "folder", "..\\source.docx", b"123")

    def test_upload_conflict_is_explicit(self):
        self.uploader.opener.open.side_effect = HTTPError("", 409, "", {}, None)
        with self.assertRaisesRegex(ResetError, "HTTP 409"):
            self.uploader.upload("drive", "folder", "test.docx", b"123")

    def test_success_without_new_file_status_is_rejected(self):
        response = io.BytesIO(json.dumps({"id": "existing"}).encode())
        response.status = 200
        self.uploader.opener.open.return_value = response
        with self.assertRaisesRegex(ResetError, "not confirmed as created"):
            self.uploader.upload("drive", "folder", "test.docx", b"123")


class SaveTests(unittest.TestCase):
    def setUp(self):
        self.graph = FakeGraph(SOURCE)
        self.audit = FakeAudit()
        self.audit.pending = {"audit-id": 42}
        self.uploader = Mock()
        self.uploader.upload.return_value = "output"
        self.downloader = Mock()
        self.downloader.download.return_value = PREPARED.content
        self.original = {"id": "file", "name": SOURCE["name"], "eTag": "file-version",
                         "size": 20, "file": {"hashes": {"quickXorHash": "hash"}}}
        self.working = {"id": "queued", "name": SOURCE["name"], "eTag": "queue-version",
                        "size": 20, "file": {"hashes": {"quickXorHash": "hash"}},
                        "parentReference": {"driveId": "queue-drive"}}
        self.output = {"id": "output", "name": SOURCE["name"], "eTag": "output-version",
                       "size": len(PREPARED.content), "file": {"hashes": {}},
                       "parentReference": {"driveId": "working-drive", "id": "folder"}}
        self.output_fields = {}

    def save(self, prepared=PREPARED):
        request = self.graph.request

        def graph_request(path, method="GET", body=None, etag=None):
            if "/drives/queue-drive/items/queued/listItem?" in path:
                return {"fields": {"SourceID": 42, "MessageID": None}}
            if "/drives/working-drive/items/output/listItem?" in path:
                return {"id": "output-item", "eTag": "list-etag", "fields": self.output_fields.copy()}
            if "/lists/working-list/items/output-item/fields" in path:
                if method == "PATCH":
                    self.assertEqual(etag, "list-etag")
                    self.output_fields.update(body)
                    return {}
                return self.output_fields.copy()
            return request(path, method=method, body=body, etag=etag)

        def item(*args):
            return {"source-drive": self.original, "queue-drive": self.working,
                    "working-drive": self.output}[args[1]].copy()

        with patch.object(self.graph, "request", side_effect=graph_request), \
             patch("save_redacted_document._item", side_effect=item), \
             patch("save_redacted_document.ensure_folder_path", return_value="folder") as folder:
            result = save_redacted_document(
                self.graph, self.uploader, self.downloader, self.audit, "site", LIBRARIES,
                COLUMNS, WORKING_COLUMNS, SOURCE, QUEUED, EVALUATION, prepared)
        return result, folder

    def test_saves_and_verifies_new_copy_without_label_or_source_updates(self):
        result, folder = self.save()
        self.assertEqual(result["status"], "awaiting_final_verification")
        self.assertEqual(result["drive_item_id"], "output")
        folder.assert_called_once_with(self.graph, "working-drive", SOURCE["folders"])
        self.uploader.upload.assert_called_once_with("working-drive", "folder", SOURCE["name"], PREPARED.content)
        self.assertEqual(self.output_fields["SourceID"], 42)
        self.assertEqual(self.output_fields["Src_Filepath"], "Main Server/Private/example.docx")
        self.assertIn("final verification", self.output_fields["Notes"])
        self.assertEqual(self.graph.fields["Status"], "not yet")
        self.assertEqual(self.audit.finished, [])
        self.assertFalse(any(call[1] == "DELETE" for call in self.graph.calls))
        self.assertFalse(any("SensitivityLabel" in call[0] for call in self.graph.calls))

    def test_saves_cid_transformation_with_accurate_pending_note(self):
        with patch.dict(EVALUATION, {"outcome": "ready", "names_to_redact": [],
                                     "remove_word_cid_links": True}):
            result, _ = self.save()
        self.assertEqual(result["status"], "awaiting_final_verification")
        self.assertTrue(self.output_fields["Notes"].startswith("Transformed copy saved"))

    def test_saves_powerpoint_transformation_without_name_redaction(self):
        with patch.dict(EVALUATION, {"outcome": "ready", "names_to_redact": [],
                                     "sanitize_powerpoint": True}):
            result, _ = self.save()
        self.assertEqual(result["status"], "awaiting_final_verification")
        self.assertTrue(self.output_fields["Notes"].startswith("Transformed copy saved"))

    def test_mismatched_download_keeps_both_copies_and_audit_pending(self):
        self.downloader.download.return_value = b"wrong"
        with self.assertRaisesRegex(ResetError, "reconcile Processing, AI To Review"):
            self.save()
        self.assertEqual(self.graph.fields["Status"], "not yet")
        self.assertEqual(self.audit.finished, [])
        self.assertFalse(any(call[1] == "DELETE" for call in self.graph.calls))

    def test_saves_redaction_for_a_rule_selected_review_library(self):
        with patch.dict(EVALUATION, {"outcome": "library:medical review"}):
            result, _ = self.save()
        self.assertEqual(result["status"], "awaiting_final_verification")
        self.assertEqual(result["drive_item_id"], "output")

    def test_changed_queue_copy_prevents_upload(self):
        self.working["eTag"] = "changed"
        with self.assertRaisesRegex(ResetError, "assessed source version"):
            self.save()
        self.uploader.upload.assert_not_called()

    def test_unrelated_prepared_copy_prevents_upload(self):
        with self.assertRaisesRegex(ResetError, "does not match"):
            self.save(PreparedRedaction("other", "queue-version", b"redacted"))
        self.uploader.upload.assert_not_called()

    def test_upload_failure_requires_reconciliation_and_preserves_audit(self):
        self.uploader.upload.side_effect = ResetError("HTTP 409")
        with self.assertRaisesRegex(ResetError, "reconcile Processing, AI To Review"):
            self.save()
        self.assertEqual(self.audit.finished, [])
        self.assertEqual(self.graph.fields["Status"], "not yet")

    def test_process_prepares_and_saves_redacted_copy(self):
        source = {**SOURCE, "name": "example.txt"}
        self.graph.source = source
        self.original["name"] = self.working["name"] = self.output["name"] = source["name"]
        original_content = b"Jane Example attended."
        redacted_content = b"[REDACTED] attended."
        self.original["size"] = self.working["size"] = len(original_content)
        self.output["size"] = len(redacted_content)
        self.downloader.download.side_effect = lambda drive, *_: (
            original_content if drive == "queue-drive" else redacted_content)
        evaluation = {**EVALUATION, "names_to_redact": ["jane example"], "reason": "Redact"}
        request = self.graph.request

        def graph_request(path, method="GET", body=None, etag=None):
            if "/drives/queue-drive/items/queued/listItem?" in path:
                return {"fields": {"SourceID": 42, "MessageID": None}}
            if "/drives/working-drive/items/output/listItem?" in path:
                return {"id": "output-item", "eTag": "list-etag", "fields": self.output_fields.copy()}
            if "/lists/working-list/items/output-item/fields" in path:
                if method == "PATCH":
                    self.output_fields.update(body)
                    return {}
                return self.output_fields.copy()
            return request(path, method=method, body=body, etag=etag)

        def item(*args):
            return {"source-drive": self.original, "queue-drive": self.working,
                    "working-drive": self.output}[args[1]].copy()

        with patch.object(self.graph, "request", side_effect=graph_request), \
             patch("prepare_redacted_document._item", side_effect=item), \
             patch("save_redacted_document._item", side_effect=item), \
             patch("save_redacted_document.ensure_folder_path", return_value="folder"), \
             patch("process_ai_document.evaluate_staged_document", return_value=evaluation):
            result = process_ai_document(
                self.graph, None, self.downloader, self.audit, "site", LIBRARIES,
                COLUMNS, WORKING_COLUMNS, {"email": {"max_embedded_depth": 5}}, RULES, LISTS,
                source, QUEUED, uploader=self.uploader, label_policy={"required": False})
        self.assertEqual(result["status"], "awaiting_final_verification")
        self.uploader.upload.assert_called_once_with("working-drive", "folder", source["name"], redacted_content)
        self.assertEqual(self.output_fields["SourceID"], 42)
        self.assertEqual(self.audit.finished, [])
        self.assertEqual(self.graph.fields["Status"], "not yet")


if __name__ == "__main__":
    unittest.main()
