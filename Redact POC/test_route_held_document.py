import unittest
from unittest.mock import Mock, patch

from audit_log import AuditError
from prepare_redacted_document import PreparedRedaction
from queue_ai_document import queue_ai_document
from reset_poc import ResetError
from route_held_document import route_held_document, route_redacted_output
from stage_documents import _RetryPermit
from test_run_poc import LISTS, RULES
from test_stage_documents import (COLUMNS, LIBRARIES as BASE_LIBRARIES, SOURCE, FakeAudit, FakeGraph,
                                  assert_source_note)
from working_metadata import AI_QUEUE_NOTE, REDACTED_COPY_NOTE, TRANSFORMED_COPY_NOTE


LIBRARIES = {**BASE_LIBRARIES, "uncertain": {"drive_id": "uncertain-drive", "list_id": "uncertain-list"}}
WORKING_COLUMNS = {
    key: {"main_server_id": "SourceID", "source_message_id": "MessageID",
          "processing_notes": "Notes", "source_filepath": "Src_Filepath"}
    for key in ("processing", "uncertain")
}
HELD = {"status": "held", "drive_item_id": "copy", "audit_item_id": "audit-id",
        "run_reference": "04122026_1301_1", "reason": "Content extraction incomplete: unsupported"}


class RoutingTests(unittest.TestCase):
    def setUp(self):
        self.graph = FakeGraph(SOURCE)
        self.audit = FakeAudit()
        self.audit.pending = {"audit-id": 42}
        self.original = {"id": "file", "name": SOURCE["name"], "eTag": "file-version",
                         "size": 5, "file": {"hashes": {"quickXorHash": "hash"}}}
        self.working = {"id": "copy", "name": SOURCE["name"], "eTag": "work-version",
                        "size": 5, "file": {"hashes": {"quickXorHash": "hash"}},
                        "parentReference": {"driveId": "working-drive"}}
        self.destination = {"id": "target", "name": SOURCE["name"], "eTag": "dest-version",
                            "size": 5, "file": {"hashes": {"quickXorHash": "hash"}},
                            "parentReference": {"driveId": "uncertain-drive", "id": "folder"}}
        self.destination_fields = {}
        self.source_note = HELD["reason"]
        self.fail_delete = False

    def route(self, source=SOURCE):
        request = self.graph.request

        def graph_request(path, method="GET", body=None, etag=None):
            if "/drives/working-drive/items/copy/listItem?" in path:
                return {"fields": {"SourceID": 42, "MessageID": None, "Notes": self.source_note}}
            if "/drives/uncertain-drive/items/target/listItem?" in path:
                return {"id": "target-item", "eTag": "list-etag", "fields": self.destination_fields.copy()}
            if "/lists/uncertain-list/items/target-item/fields" in path:
                if method == "PATCH":
                    self.assertEqual(etag, "list-etag")
                    self.destination_fields.update(body)
                    return {}
                return self.destination_fields.copy()
            if method == "DELETE":
                self.graph.calls.append((path, method, body, etag))
                if self.fail_delete:
                    raise ResetError("DELETE failed")
                return {}
            return request(path, method=method, body=body, etag=etag)

        def item(*args):
            return {"source-drive": self.original, "working-drive": self.working,
                    "uncertain-drive": self.destination}[args[1]].copy()

        with patch("route_held_document._item", side_effect=item), \
             patch.object(self.graph, "request", side_effect=graph_request), \
             patch("route_held_document.ensure_folder_path", return_value="folder") as folder, \
             patch("route_held_document.copy_item", return_value="target") as copy:
            result = route_held_document(self.graph, None, self.audit, "site", LIBRARIES,
                                         COLUMNS, WORKING_COLUMNS, source, HELD)
        return result, folder, copy

    def test_routes_copy_and_records_source_and_audit(self):
        result, folder, copy = self.route()
        self.assertEqual(result["status"], "uncertain")
        self.assertEqual(result["run_reference"], HELD["run_reference"])
        folder.assert_called_once_with(self.graph, "uncertain-drive", SOURCE["folders"])
        self.assertEqual(copy.call_args.args[2:5], ("working-drive", "copy", "work-version"))
        self.assertEqual(self.destination_fields, {"SourceID": 42, "Notes": HELD["reason"],
                                                   "Src_Filepath": "Main Server/Private/example.docx"})
        deletes = [call for call in self.graph.calls if call[1] == "DELETE"]
        self.assertEqual(deletes, [("/drives/working-drive/items/copy", "DELETE", None, "work-version")])
        self.assertEqual(self.graph.fields["Status"], "No")
        assert_source_note(self, self.graph.fields["Notes"], HELD["run_reference"],
                           "Uncertain", HELD["reason"])
        self.assertTrue(self.graph.fields["Date"])
        self.assertEqual(self.audit.finished, [("audit-id", "Uncertain", HELD["reason"])])

    def test_retry_uses_separate_uncertain_folder(self):
        permit = _RetryPermit(42, "file-version", "list-version", "old", "old-version", "a" * 32)
        source = {**SOURCE, "expected_status": "No", "_retry_permit": permit}
        self.graph.fields["Status"] = "No"
        result, folder, _ = self.route(source)
        folder.assert_called_once_with(
            self.graph, "uncertain-drive", ("__RedactIT_Retry_" + "a" * 32, *SOURCE["folders"]))
        self.assertEqual(result["destination_key"], "uncertain")

    def test_changed_reason_does_not_copy_or_delete(self):
        self.source_note = "different"
        with self.assertRaisesRegex(ResetError, "processing notes"):
            self.route()
        self.assertFalse(any(call[1] == "DELETE" for call in self.graph.calls))
        self.assertEqual(self.graph.fields["Status"], "not yet")

    def test_routes_copy_with_inherited_source_correlation(self):
        self.destination_fields = {"SourceID": 42.0, "Notes": "inherited"}
        result, _, _ = self.route()
        self.assertEqual(result["status"], "uncertain")
        self.assertEqual(self.destination_fields["Notes"], HELD["reason"])
        self.assertEqual(self.destination_fields["SourceID"], 42)

    def test_unverified_destination_does_not_delete_processing_copy(self):
        self.destination["file"] = {"hashes": {"quickXorHash": "different"}}
        with self.assertRaisesRegex(ResetError, "reconcile Processing, Uncertain"):
            self.route()
        self.assertFalse(any(call[1] == "DELETE" for call in self.graph.calls))
        self.assertEqual(self.audit.finished, [])

    def test_delete_failure_leaves_source_and_audit_pending_for_reconciliation(self):
        self.fail_delete = True
        with self.assertRaisesRegex(ResetError, "handoff incomplete"):
            self.route()
        self.assertEqual(self.graph.fields["Status"], "not yet")
        self.assertEqual(self.audit.finished, [])
        self.assertEqual(self.destination_fields["SourceID"], 42)

    def test_invalid_audit_rejected_before_copy(self):
        self.audit.pending["audit-id"] = 43
        with self.assertRaisesRegex(ResetError, "pending audit"):
            self.route()
        self.assertEqual(self.graph.calls, [])

    def test_audit_failure_after_source_update_requires_reconciliation(self):
        self.audit.finish_item = Mock(side_effect=AuditError("audit failure"))
        with self.assertRaisesRegex(ResetError, "reconcile Processing, Uncertain"):
            self.route()
        self.assertEqual(self.graph.fields["Status"], "No")
        self.assertEqual(self.destination_fields["SourceID"], 42)

    def test_precheck_routes_unsupported_content_without_ai(self):
        libraries = {**LIBRARIES, "ai_to_review": {"drive_id": "queue-drive", "list_id": "queue-list"}}
        processing_fields = {"SourceID": 42, "MessageID": None}
        request = self.graph.request
        downloader = Mock()
        downloader.download.return_value = b"invalid"

        def graph_request(path, method="GET", body=None, etag=None):
            if "/drives/working-drive/items/copy/listItem?" in path:
                return {"id": "working-item", "eTag": "list-etag", "fields": processing_fields.copy()}
            if "/lists/working-list/items/working-item/fields" in path:
                if method == "PATCH":
                    processing_fields.update(body)
                    return {}
                return processing_fields.copy()
            if "/drives/uncertain-drive/items/target/listItem?" in path:
                return {"id": "target-item", "eTag": "dest-list-etag", "fields": self.destination_fields.copy()}
            if "/lists/uncertain-list/items/target-item/fields" in path:
                if method == "PATCH":
                    self.destination_fields.update(body)
                    return {}
                return self.destination_fields.copy()
            if method == "DELETE":
                self.graph.calls.append((path, method, body, etag))
                return {}
            return request(path, method=method, body=body, etag=etag)

        def item(*args):
            return {"source-drive": self.original, "working-drive": self.working,
                    "uncertain-drive": self.destination}[args[1]].copy()

        staged = {**HELD, "status": "staged"}
        with patch.object(self.graph, "request", side_effect=graph_request), \
             patch("queue_ai_document._item", side_effect=item), \
             patch("route_held_document._item", side_effect=item), \
             patch("route_held_document.ensure_folder_path", return_value="folder"), \
             patch("route_held_document.copy_item", return_value="target") as copy, \
             patch("queue_ai_document.copy_item") as ai_copy:
            result = queue_ai_document(
                self.graph, None, downloader, self.audit, "site", libraries, COLUMNS,
                WORKING_COLUMNS, {"email": {"max_embedded_depth": 5}}, RULES, LISTS, SOURCE, staged)
        self.assertEqual(result["status"], "uncertain")
        self.assertIn("Invalid document format", result["reason"])
        self.assertEqual(processing_fields["Notes"], result["reason"])
        self.assertEqual(self.destination_fields["Notes"], result["reason"])
        self.assertEqual(self.graph.fields["Status"], "No")
        self.assertEqual(self.audit.finished[0][1], "Uncertain")
        copy.assert_called_once()
        ai_copy.assert_not_called()


class RedactedReviewRoutingTests(unittest.TestCase):
    def setUp(self):
        self.graph = Mock()
        self.audit = FakeAudit()
        self.audit.pending = {"audit-id": 42}
        self.libraries = {
            "main_server": {"drive_id": "source-drive"},
            "ai_to_review": {"drive_id": "queue-drive"},
            "processing": {"drive_id": "processing-drive"},
            "to_be_checked": {"drive_id": "review-drive"},
        }
        self.queued = {"drive_item_id": "queue", "audit_item_id": "audit-id",
                       "run_reference": "04122026_1301_1"}
        self.evaluation = {"outcome": "to_be_checked", "drive_item_id": "queue",
                           "audit_item_id": "audit-id", "working_etag": "queue-version",
                           "reason": "Wider context requires review",
                           "names_to_redact": ["jane example"]}
        self.prepared = PreparedRedaction("queue", "queue-version", b"redacted")
        self.saved = {"drive_item_id": "output", "working_etag": "output-version"}
        self.columns = {key: {"main_server_id": "SourceID", "source_message_id": "MessageID",
                              "processing_notes": "Notes"}
                        for key in ("ai_to_review", "processing", "to_be_checked")}
        self.downloader = Mock()
        self.downloader.download.return_value = b"redacted"
        self.fail_delete = False
        def file(item_id, drive, etag, size, hash_value, parent="folder"):
            return {"id": item_id, "name": SOURCE["name"], "eTag": etag, "size": size,
                    "file": {"hashes": {"quickXorHash": hash_value}},
                    "parentReference": {"driveId": drive, "id": parent}}
        self.items = {
            "source-drive": file("file", "source-drive", "file-version", 10, "source-hash"),
            "queue-drive": file("queue", "queue-drive", "queue-version", 10, "source-hash"),
            "processing-drive": file("output", "processing-drive", "output-version", 8, "output-hash"),
            "review-drive": file("destination", "review-drive", "destination-version", 8, "output-hash"),
        }

    def route(self, label_sets=(set(), set(), set()), destination_key="to_be_checked",
              source_labels=None, label_policy=None):
        success = destination_key == "processed"
        skip_labels = label_policy == {"skip_checks": True}
        change = ("identified names redacted; " if self.evaluation.get("names_to_redact") else "")
        if self.evaluation.get("remove_word_cid_links"):
            change += "external CID image links removed; embedded images retained; "
        reason = ("Wider context requires review; " + change
                  + ("label preservation not checked (POC)." if skip_labels
                     else "source-label preservation verified." if success
                     else "human review required. Confirm source-label preservation before sharing."))
        if skip_labels and not success:
            reason += " Human review required."
        def request(path, method="GET", **_kwargs):
            if method == "DELETE" and self.fail_delete:
                raise ResetError("DELETE failed")
            processing_note = (TRANSFORMED_COPY_NOTE if self.evaluation["outcome"] == "ready"
                               else REDACTED_COPY_NOTE)
            notes = {"queue-drive": AI_QUEUE_NOTE, "processing-drive": processing_note,
                     "review-drive": reason}
            drive = path.split("/")[2]
            return {"fields": {"SourceID": 42, "MessageID": None, "Notes": notes[drive]}}
        self.graph.request.side_effect = request
        with patch("route_held_document._check_source", return_value="/source"), \
             patch("route_held_document._item", side_effect=lambda _g, drive, _id: self.items[drive].copy()), \
             patch("route_held_document.source_label_ids", return_value=source_labels or set(),
                   side_effect=AssertionError("unexpected label check") if skip_labels else None), \
             patch("route_held_document.working_label_ids",
                   side_effect=AssertionError("unexpected label check") if skip_labels else label_sets), \
             patch("route_held_document.ensure_folder_path", return_value="folder"), \
             patch("route_held_document.copy_item", return_value="destination"), \
             patch("route_held_document.set_correlation"), \
             patch("route_held_document._mark_processed" if success
                   else "route_held_document._mark_stopped") as mark:
            result = route_redacted_output(self.graph, Mock(), self.downloader, self.audit, "site",
                                           self.libraries, COLUMNS, self.columns, SOURCE, self.queued,
                                           self.evaluation, self.prepared, self.saved,
                                           destination_key=destination_key,
                                           label_policy=(label_policy or {"required": False}) if success else label_policy)
        return result, mark

    def test_verified_redacted_output_goes_to_review_and_completes_audit(self):
        result, mark = self.route()
        self.assertEqual(result["status"], "to_be_checked")
        self.assertEqual(self.audit.finished[0][1], "To Be Checked")
        self.assertIn("source-label preservation", self.audit.finished[0][2])
        self.assertEqual([call.kwargs["etag"] for call in self.graph.request.call_args_list
                          if call.kwargs.get("method") == "DELETE"],
                         ["output-version", "queue-version"])
        mark.assert_called_once()
        self.assertEqual(mark.call_args.kwargs,
                         {"reference": self.queued["run_reference"], "outcome": "To Be Checked"})

    def test_verified_redacted_output_uses_rule_selected_library(self):
        key = "library:medical review"
        self.libraries[key] = self.libraries["to_be_checked"]
        self.columns[key] = self.columns["to_be_checked"]
        self.evaluation["outcome"] = key
        result, mark = self.route(destination_key=key)
        self.assertEqual(result["status"], "to_be_checked")
        self.assertEqual(self.audit.finished[0][1], "To Be Checked")
        mark.assert_called_once()

    def test_verified_redacted_output_can_complete_when_no_extra_label_required(self):
        self.libraries["processed"] = self.libraries["to_be_checked"]
        self.columns["processed"] = self.columns["to_be_checked"]
        self.evaluation["outcome"] = "ready_after_redaction"
        result, mark = self.route(destination_key="processed")
        self.assertEqual(result["status"], "success")
        self.assertEqual(self.audit.finished[0][1], "Success")
        mark.assert_called_once()
        self.assertEqual(mark.call_args.kwargs, {"reference": self.queued["run_reference"]})

    def test_verified_cid_transformation_completes_without_claiming_name_redaction(self):
        self.libraries["processed"] = self.libraries["to_be_checked"]
        self.columns["processed"] = self.columns["to_be_checked"]
        self.evaluation.update(outcome="ready", names_to_redact=[], remove_word_cid_links=True)
        result, mark = self.route(destination_key="processed")
        self.assertEqual(result["status"], "success")
        self.assertIn("external CID image links removed", result["reason"])
        self.assertNotIn("names redacted", result["reason"])
        mark.assert_called_once()

    def test_success_without_explicit_label_policy_fails_closed(self):
        self.evaluation["outcome"] = "ready_after_redaction"
        with self.assertRaisesRegex(ResetError, "explicit label policy"):
            route_redacted_output(self.graph, Mock(), self.downloader, self.audit, "site",
                                  self.libraries, COLUMNS, self.columns, SOURCE, self.queued,
                                  self.evaluation, self.prepared, self.saved, destination_key="processed")

    def test_missing_run_reference_is_rejected_before_handoff(self):
        self.queued.pop("run_reference")
        with self.assertRaisesRegex(ResetError, "run reference"):
            self.route()
        self.graph.request.assert_not_called()
        self.assertEqual(self.audit.finished, [])

    def test_poc_redacted_output_completes_without_label_extraction(self):
        self.libraries["processed"] = self.libraries["to_be_checked"]
        self.columns["processed"] = self.columns["to_be_checked"]
        self.evaluation["outcome"] = "ready_after_redaction"
        result, mark = self.route(destination_key="processed", label_policy={"skip_checks": True})
        self.assertEqual(result["status"], "success")
        self.assertIn("label preservation not checked", self.audit.finished[0][2])
        mark.assert_called_once()

    def test_poc_review_handoff_skips_label_extraction(self):
        result, mark = self.route(label_policy={"skip_checks": True})
        self.assertEqual(result["status"], "to_be_checked")
        self.assertIn("label preservation not checked", self.audit.finished[0][2])
        mark.assert_called_once()

    def test_required_label_preserves_existing_restrictive_source_label(self):
        self.libraries["processed"] = self.libraries["to_be_checked"]
        self.columns["processed"] = self.columns["to_be_checked"]
        self.evaluation["outcome"] = "ready_after_redaction"
        restricted = {"22222222-2222-4222-8222-222222222222"}
        policy = {"required": True, "label_id": "11111111-1111-4111-8111-111111111111"}
        result, mark = self.route(label_sets=(restricted, restricted, restricted),
                                  source_labels=restricted, destination_key="processed",
                                  label_policy=policy)
        self.assertEqual(result["status"], "success")
        mark.assert_called_once()

    def test_required_label_on_unlabelled_source_must_be_present(self):
        self.libraries["processed"] = self.libraries["to_be_checked"]
        self.columns["processed"] = self.columns["to_be_checked"]
        self.evaluation["outcome"] = "ready_after_redaction"
        policy = {"required": True, "label_id": "11111111-1111-4111-8111-111111111111"}
        result, mark = self.route(destination_key="processed", label_policy=policy)
        self.assertEqual(result["status"], "awaiting_label_assignment")
        mark.assert_not_called()
        self.assertEqual(self.audit.finished, [])

    def test_required_label_on_output_can_complete_if_source_unlabelled(self):
        self.libraries["processed"] = self.libraries["to_be_checked"]
        self.columns["processed"] = self.columns["to_be_checked"]
        self.evaluation["outcome"] = "ready_after_redaction"
        public = {"11111111-1111-4111-8111-111111111111"}
        policy = {"required": True, "label_id": next(iter(public))}
        result, mark = self.route(label_sets=(set(), public, public),
                                  destination_key="processed", label_policy=policy)
        self.assertEqual(result["status"], "success")
        mark.assert_called_once()

    def test_unknown_ai_cost_prevents_success_before_copy_or_source_update(self):
        self.libraries["processed"] = self.libraries["to_be_checked"]
        self.columns["processed"] = self.columns["to_be_checked"]
        self.evaluation["outcome"] = "ready_after_redaction"
        self.audit.unknown_cost.add("audit-id")
        result, mark = self.route(destination_key="processed")
        self.assertEqual(result["status"], "awaiting_cost_reconciliation")
        mark.assert_not_called()
        self.graph.request.assert_not_called()
        self.assertEqual(self.audit.finished, [])

    def test_mismatching_output_labels_hold_with_an_explicit_audit_note(self):
        result, mark = self.route(({"original"}, set()))
        self.assertEqual(result["status"], "awaiting_label_review")
        self.assertIn("labels differ", self.audit.notes[-1][1])
        self.graph.request.assert_not_called()
        mark.assert_not_called()
        self.assertEqual(self.audit.finished, [])

    def test_source_label_mismatch_does_not_send_copy_to_review(self):
        result, mark = self.route(source_labels={"label"})
        self.assertEqual(result["status"], "awaiting_label_review")
        self.assertIn("Source and assessed copy", self.audit.notes[-1][1])
        self.assertFalse(any(call.kwargs.get("method") == "DELETE"
                             for call in self.graph.request.call_args_list))
        mark.assert_not_called()
        self.assertEqual(self.audit.finished, [])

    def test_source_version_change_during_label_check_prevents_handoff(self):
        with patch("route_held_document._check_source",
                   side_effect=["/source", ResetError("Source changed")]), \
             patch("route_held_document._item",
                   side_effect=lambda _g, drive, _id: self.items[drive].copy()), \
             patch("route_held_document.source_label_ids", return_value=set()), \
             patch("route_held_document.working_label_ids", side_effect=[set(), set()]), \
             patch("route_held_document.copy_item") as copy:
            with self.assertRaisesRegex(ResetError, "Source changed"):
                route_redacted_output(self.graph, Mock(), self.downloader, self.audit, "site",
                                      self.libraries, COLUMNS, self.columns, SOURCE, self.queued,
                                      self.evaluation, self.prepared, self.saved)
        copy.assert_not_called()
        self.assertEqual(self.audit.finished, [])

    def test_label_check_failure_is_reported_as_pending(self):
        result, mark = self.route((ResetError("HTTP 423"),))
        self.assertEqual(result["status"], "awaiting_label_review")
        self.assertIn("HTTP 423", self.audit.notes[-1][1])
        self.graph.request.assert_not_called()
        mark.assert_not_called()

    def test_mismatching_destination_labels_never_deletes_copies(self):
        with self.assertRaisesRegex(ResetError, "labels differ"):
            self.route((set(), set(), {"different"}))
        self.assertFalse(any(call.kwargs.get("method") == "DELETE"
                             for call in self.graph.request.call_args_list))
        self.assertEqual(self.audit.finished, [])

    def test_unverified_destination_is_not_used_to_remove_working_copies(self):
        self.downloader.download.side_effect = [b"redacted", b"redacted", b"incorrect"]
        with self.assertRaisesRegex(ResetError, "content or location"):
            self.route()
        self.assertFalse(any(call.kwargs.get("method") == "DELETE"
                             for call in self.graph.request.call_args_list))
        self.assertEqual(self.audit.finished, [])

    def test_delete_failure_requires_reconciliation_and_does_not_finish_audit(self):
        self.fail_delete = True
        with self.assertRaisesRegex(ResetError, "handoff incomplete; reconcile"):
            self.route()
        self.assertEqual(self.audit.finished, [])


if __name__ == "__main__":
    unittest.main()
