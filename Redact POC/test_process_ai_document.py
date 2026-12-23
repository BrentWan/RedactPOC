import unittest
from unittest.mock import Mock, patch

from process_ai_document import process_ai_document
from extract_content import IncompleteContent
from reset_poc import ResetError
from run_poc import PocError
from test_estimate_ai_cost import SETTINGS as AI_SETTINGS
from test_run_poc import LISTS, RULES
from test_stage_documents import (COLUMNS, LIBRARIES as BASE_LIBRARIES, SOURCE, FakeAudit, FakeGraph,
                                  assert_source_note)
from working_metadata import AI_QUEUE_NOTE


LIBRARIES = {
    **BASE_LIBRARIES,
    "ai_to_review": {"drive_id": "queue-drive", "list_id": "queue-list"},
    "uncertain": {"drive_id": "uncertain-drive", "list_id": "uncertain-list"},
    "to_be_checked": {"drive_id": "checked-drive", "list_id": "checked-list"},
    "processed": {"drive_id": "processed-drive", "list_id": "processed-list"},
}
WORKING_COLUMNS = {
    key: {"main_server_id": "SourceID", "source_message_id": "MessageID",
          "processing_notes": "Notes", "source_filepath": "Src_Filepath"}
    for key in ("processing", "ai_to_review", "uncertain", "to_be_checked", "processed")
}
QUEUED = {"status": "queued_for_ai", "drive_item_id": "queued", "audit_item_id": "audit-id",
          "run_reference": "04122026_1301_1"}
RESULT = {"outcome": "uncertain", "names_to_redact": [], "reason": "Model uncertain",
          "working_etag": "queue-version", "drive_item_id": "queued", "audit_item_id": "audit-id"}


class ProcessAiTests(unittest.TestCase):
    def setUp(self):
        self.graph = FakeGraph(SOURCE)
        self.audit = FakeAudit()
        self.audit.pending = {"audit-id": 42}
        self.original = {"id": "file", "name": SOURCE["name"], "eTag": "file-version",
                         "size": 5, "file": {"hashes": {"quickXorHash": "hash"}}}
        self.working = {"id": "queued", "name": SOURCE["name"], "eTag": "queue-version",
                        "size": 5, "file": {"hashes": {"quickXorHash": "hash"}},
                        "parentReference": {"driveId": "queue-drive"}}
        self.destination_fields = {}
        self.wrong_destination_hash = False

    def process(self, evaluation, destination_key="uncertain", preparation_error=None,
                label_policy=None, source=SOURCE, source_labels=None, working_labels=None,
                fail_label_checks=False):
        destination = LIBRARIES[destination_key]
        request = self.graph.request

        def graph_request(path, method="GET", body=None, etag=None):
            if "/drives/queue-drive/items/queued/listItem?" in path:
                return {"fields": {"SourceID": 42, "MessageID": None, "Notes": AI_QUEUE_NOTE}}
            if f"/drives/{destination['drive_id']}/items/target/listItem?" in path:
                return {"id": "target-item", "eTag": "dest-list-etag", "fields": self.destination_fields.copy()}
            if f"/lists/{destination['list_id']}/items/target-item/fields" in path:
                if method == "PATCH":
                    self.destination_fields.update(body)
                    return {}
                return self.destination_fields.copy()
            if method == "DELETE":
                self.graph.calls.append((path, method, body, etag))
                return {}
            return request(path, method=method, body=body, etag=etag)

        def item(*args):
            drive = args[1]
            if drive == "source-drive":
                return self.original.copy()
            if drive == "queue-drive":
                return self.working.copy()
            return {"id": "target", "name": source["name"], "eTag": "target-version",
                    "size": 5, "file": {"hashes": {"quickXorHash": "bad" if self.wrong_destination_hash else "hash"}},
                    "parentReference": {"driveId": drive, "id": "folder"}}

        with patch("process_ai_document.evaluate_staged_document", return_value=evaluation), \
             patch("process_ai_document.prepare_redacted_document", side_effect=preparation_error,
                   return_value="prepared") as prepare, \
             patch("process_ai_document.save_redacted_document",
                   return_value={"status": "awaiting_final_verification", "drive_item_id": "saved",
                                 "working_etag": "saved-version"}) as save, \
             patch("process_ai_document.route_redacted_output",
                   side_effect=lambda *args, destination_key, **kwargs: {
                       "status": "success" if destination_key == "processed" else "to_be_checked",
                       "drive_item_id": "saved"}) as review, \
             patch.object(self.graph, "request", side_effect=graph_request), \
             patch("route_held_document._item", side_effect=item), \
             patch("route_held_document.source_label_ids", return_value=source_labels or set(),
                   side_effect=AssertionError("unexpected label check") if fail_label_checks else None), \
             patch("route_held_document.working_label_ids", return_value=working_labels or set(),
                   side_effect=AssertionError("unexpected label check") if fail_label_checks else None), \
             patch("route_held_document.ensure_folder_path", return_value="folder") as folder, \
             patch("route_held_document.copy_item", return_value="target") as copy:
            result = process_ai_document(self.graph, None, Mock(), self.audit, "site", LIBRARIES,
                                         COLUMNS, WORKING_COLUMNS, {}, RULES, LISTS, source, QUEUED,
                                         uploader=Mock(), label_policy=label_policy)
        self.prepare, self.save, self.review = prepare, save, review
        return result, folder, copy

    def test_routes_stopped_review_and_uncertain_with_source_and_audit(self):
        scenarios = [("do_not_share", "processing", "stopped", "Stopped"),
                     ("to_be_checked", "to_be_checked", "to_be_checked", "To Be Checked"),
                     ("configured_uncertain", "uncertain", "uncertain", "Uncertain"),
                     ("uncertain", "uncertain", "uncertain", "Uncertain")]
        for outcome, destination, status, audit_outcome in scenarios:
            with self.subTest(outcome=outcome):
                self.setUp()
                self.graph.fields["Notes"] = "Earlier attempt"
                evaluation = {**RESULT, "outcome": outcome, "reason": "Rule decision"}
                result, folder, copy = self.process(evaluation, destination)
                self.assertEqual(result["status"], status)
                folder.assert_called_once_with(self.graph, LIBRARIES[destination]["drive_id"], SOURCE["folders"])
                copy.assert_called_once()
                self.assertEqual(self.destination_fields, {"SourceID": 42, "Notes": "Rule decision",
                                                            "Src_Filepath": "Main Server/Private/example.docx"})
                deletes = [call for call in self.graph.calls if call[1] == "DELETE"]
                self.assertEqual(deletes, [("/drives/queue-drive/items/queued", "DELETE", None, "queue-version")])
                self.assertEqual(self.graph.fields["Status"], "No")
                assert_source_note(self, self.graph.fields["Notes"], QUEUED["run_reference"],
                                   audit_outcome, "Rule decision")
                self.assertTrue(self.graph.fields["Date"])
                self.assertEqual(self.audit.finished, [("audit-id", audit_outcome, "Rule decision")])

    def test_existing_person_assessment_is_recorded_only_in_audit(self):
        assessment = {"existing_staff_matches": [], "existing_resident_matches": ["current resident"],
                      "existing_ambiguous": []}
        self.audit.record_person_assessment = Mock()
        result, _, _ = self.process({**RESULT, "existing_assessment": assessment})
        self.assertEqual(result["status"], "uncertain")
        notes = self.audit.record_person_assessment.call_args.args[1]
        self.assertIn("current resident", notes)
        self.assertNotIn("current resident", self.destination_fields["Notes"])
        self.assertNotIn("current resident", self.graph.fields["Notes"])

    def test_routes_review_document_to_rule_selected_library(self):
        key = "library:medical review"
        library = {"drive_id": "custom-drive", "list_id": "custom-list"}
        columns = dict(WORKING_COLUMNS["to_be_checked"])
        with patch.dict(LIBRARIES, {key: library}), patch.dict(WORKING_COLUMNS, {key: columns}):
            result, folder, _ = self.process({**RESULT, "outcome": key, "reason": "Rule decision"}, key)
        self.assertEqual(result["status"], "to_be_checked")
        folder.assert_called_once_with(self.graph, "custom-drive", SOURCE["folders"])
        self.assertEqual(self.audit.finished, [("audit-id", "To Be Checked", "Rule decision")])

    def test_redaction_routes_when_no_additional_label_is_required(self):
        for outcome, names, expected in (("ready_after_redaction", ["jane example"], "success"),
                                          ("to_be_checked", ["jane example"], "to_be_checked")):
            with self.subTest(outcome=outcome):
                self.setUp()
                result, folder, copy = self.process({**RESULT, "outcome": outcome, "names_to_redact": names},
                                                    label_policy={"required": False})
                self.assertEqual(result["status"], expected)
                folder.assert_not_called()
                copy.assert_not_called()
                self.assertEqual(self.audit.finished, [])
                self.assertEqual(self.graph.calls, [])
                if names:
                    self.prepare.assert_called_once()
                    self.save.assert_called_once()
                    self.review.assert_called_once()
                    if outcome != "to_be_checked":
                        self.assertEqual(result["drive_item_id"], "saved")
                else:
                    self.prepare.assert_not_called()
                    self.save.assert_not_called()

    def test_unchanged_document_reaches_processed_when_labels_are_verified(self):
        self.graph.fields["Notes"] = "Earlier attempt"
        result, _, copy = self.process({**RESULT, "outcome": "ready", "names_to_redact": []},
                                       destination_key="processed", label_policy={"required": False})
        self.assertEqual(result["status"], "success")
        copy.assert_called_once()
        self.assertEqual(self.graph.fields["Status"], "Yes")
        assert_source_note(self, self.graph.fields["Notes"], QUEUED["run_reference"],
                           "Success", result["reason"])
        self.assertEqual(self.audit.finished[0][1], "Success")
        self.prepare.assert_not_called()
        self.save.assert_not_called()

    def test_ready_cid_document_routes_verified_transformed_copy(self):
        evaluation = {**RESULT, "outcome": "ready", "names_to_redact": [],
                      "remove_word_cid_links": True}
        result, folder, copy = self.process(evaluation, destination_key="processed",
                                            label_policy={"required": False})
        self.assertEqual(result["status"], "success")
        self.prepare.assert_called_once()
        self.save.assert_called_once()
        self.review.assert_called_once()
        folder.assert_not_called()
        copy.assert_not_called()

    def test_ready_powerpoint_routes_verified_transformed_copy(self):
        evaluation = {**RESULT, "outcome": "ready", "names_to_redact": [],
                      "sanitize_powerpoint": True}
        result, folder, copy = self.process(evaluation, destination_key="processed",
                                            label_policy={"required": False})
        self.assertEqual(result["status"], "success")
        self.prepare.assert_called_once()
        self.save.assert_called_once()
        self.review.assert_called_once()
        folder.assert_not_called()
        copy.assert_not_called()

    def test_unchanged_document_with_unknown_policy_remains_pending(self):
        result, _, copy = self.process({**RESULT, "outcome": "ready", "names_to_redact": []})
        self.assertEqual(result["status"], "awaiting_final_verification")
        copy.assert_not_called()
        self.assertEqual(self.audit.finished, [])

    def test_poc_unchanged_document_completes_without_label_extraction(self):
        result, _, copy = self.process({**RESULT, "outcome": "ready", "names_to_redact": []},
                                       destination_key="processed", label_policy={"skip_checks": True},
                                       fail_label_checks=True)
        self.assertEqual(result["status"], "success")
        self.assertIn("label preservation not checked", self.audit.finished[0][2])
        copy.assert_called_once()

    def test_unchanged_document_with_different_source_label_is_not_released(self):
        result, _, copy = self.process({**RESULT, "outcome": "ready", "names_to_redact": []},
                                       destination_key="processed", label_policy={"required": False},
                                       source_labels={"restricted"})
        self.assertEqual(result["status"], "awaiting_label_review")
        copy.assert_not_called()
        self.assertEqual(self.graph.fields["Status"], "not yet")
        self.assertEqual(self.audit.finished, [])

    def test_unchanged_document_with_unknown_ai_cost_is_not_released(self):
        self.audit.unknown_cost.add("audit-id")
        result, _, copy = self.process({**RESULT, "outcome": "ready", "names_to_redact": []},
                                       destination_key="processed", label_policy={"required": False})
        self.assertEqual(result["status"], "awaiting_cost_reconciliation")
        copy.assert_not_called()
        self.assertEqual(self.graph.fields["Status"], "not yet")
        self.assertEqual(self.audit.finished, [])

    def test_unchanged_document_preserves_existing_label_when_public_is_required(self):
        labels = {"22222222-2222-4222-8222-222222222222"}
        policy = {"required": True, "label_id": "11111111-1111-4111-8111-111111111111"}
        result, _, copy = self.process({**RESULT, "outcome": "ready", "names_to_redact": []},
                                       destination_key="processed", label_policy=policy,
                                       source_labels=labels, working_labels=labels)
        self.assertEqual(result["status"], "success")
        copy.assert_called_once()

    def test_unchanged_unlabelled_document_waits_when_public_is_required(self):
        policy = {"required": True, "label_id": "11111111-1111-4111-8111-111111111111"}
        result, _, copy = self.process({**RESULT, "outcome": "ready", "names_to_redact": []},
                                       destination_key="processed", label_policy=policy)
        self.assertEqual(result["status"], "awaiting_label_assignment")
        copy.assert_not_called()
        self.assertEqual(self.audit.finished, [])

    def test_uncertain_destination_notes_unredacted_names(self):
        evaluation = {**RESULT, "outcome": "configured_uncertain",
                      "names_to_redact": ["jane example"], "reason": "Rule decision"}
        result, _, _ = self.process(evaluation)
        self.assertEqual(result["status"], "uncertain")
        self.assertIn("without the requested name redaction", self.destination_fields["Notes"])
        self.prepare.assert_not_called()

    def test_pdf_redaction_outcomes_follow_the_rules(self):
        source = {**SOURCE, "name": "example.pdf"}
        self.graph.source = source
        self.original["name"] = self.working["name"] = source["name"]
        evaluation = {**RESULT, "outcome": "to_be_checked", "names_to_redact": ["jane example"],
                      "pdf_transcription": "Jane Example attended."}
        result, folder, copy = self.process(evaluation, label_policy={"required": False},
                                            source=source)
        self.assertEqual(result["status"], "to_be_checked")
        self.review.assert_called_once()
        folder.assert_not_called()
        copy.assert_not_called()
        self.assertEqual(self.audit.finished, [])

    def test_unconfigured_label_policy_keeps_redacted_output_pending(self):
        evaluation = {**RESULT, "outcome": "ready_after_redaction", "names_to_redact": ["jane example"]}
        result, _, _ = self.process(evaluation)
        self.assertEqual(result["status"], "awaiting_label_policy")
        self.assertEqual(result["label_check"]["status"], "policy_not_configured")
        self.assertEqual(self.graph.calls, [])
        self.assertEqual(self.audit.finished, [])
        self.assertIn("final verification", self.audit.notes[-1][1])

    def test_required_label_policy_is_checked_by_success_handoff(self):
        evaluation = {**RESULT, "outcome": "ready_after_redaction", "names_to_redact": ["jane example"]}
        policy = {"required": True, "label_id": "11111111-1111-4111-8111-111111111111"}
        result, _, _ = self.process(evaluation, label_policy=policy)
        self.assertEqual(result["status"], "success")
        self.assertEqual(self.review.call_args.kwargs["label_policy"], policy)

    def test_invalid_label_policy_is_rejected_before_save(self):
        evaluation = {**RESULT, "outcome": "to_be_checked", "names_to_redact": ["jane example"]}
        with patch("process_ai_document.evaluate_staged_document", return_value=evaluation), \
             patch("process_ai_document.prepare_redacted_document", return_value="prepared"), \
             patch("process_ai_document.save_redacted_document") as save:
            with self.assertRaisesRegex(ResetError, "valid required sensitivity label ID"):
                process_ai_document(self.graph, None, Mock(), self.audit, "site", LIBRARIES,
                                    COLUMNS, WORKING_COLUMNS, {}, RULES, LISTS, SOURCE, QUEUED,
                                    uploader=Mock(), label_policy={"required": True})
            save.assert_not_called()

    def test_failed_label_extraction_requires_reconciliation(self):
        evaluation = {**RESULT, "outcome": "to_be_checked", "names_to_redact": ["jane example"]}
        policy = {"required": True, "label_id": "11111111-1111-4111-8111-111111111111"}
        with patch("process_ai_document.check_working_label", side_effect=ResetError("HTTP 423")):
            with self.assertRaisesRegex(ResetError, "saved.*reconcile.*HTTP 423"):
                self.process(evaluation, label_policy=policy)
        self.assertEqual(self.audit.finished, [])

    def test_unsupported_redaction_routes_to_uncertain(self):
        evaluation = {**RESULT, "outcome": "ready_after_redaction",
                      "names_to_redact": ["jane example"]}
        result, _, _ = self.process(evaluation, preparation_error=IncompleteContent("not supported"))
        self.assertEqual(result["status"], "uncertain")
        self.assertIn("Redaction incomplete: not supported", result["reason"])
        self.assertEqual(self.graph.fields["Status"], "No")
        self.assertEqual(self.audit.finished[0][1], "Uncertain")

    def test_changed_queue_version_blocks_routing(self):
        self.working["eTag"] = "changed"
        with self.assertRaisesRegex(ResetError, "assessed source version"):
            self.process(RESULT)
        self.assertFalse(any(call[1] == "DELETE" for call in self.graph.calls))
        self.assertEqual(self.audit.finished, [])

    def test_evaluation_for_different_item_is_rejected(self):
        with self.assertRaisesRegex(ResetError, "does not match"):
            self.process({**RESULT, "drive_item_id": "different"})
        self.assertEqual(self.graph.calls, [])

    def test_unverified_destination_does_not_remove_queue_copy(self):
        self.wrong_destination_hash = True
        with self.assertRaisesRegex(ResetError, "reconcile AI To Review, Uncertain"):
            self.process(RESULT)
        self.assertFalse(any(call[1] == "DELETE" for call in self.graph.calls))
        self.assertEqual(self.audit.finished, [])

    def test_inconsistent_redaction_result_is_not_success(self):
        with self.assertRaisesRegex(ResetError, "inconsistent"):
            self.process({**RESULT, "outcome": "ready", "names_to_redact": ["jane example"]})
        self.assertEqual(self.graph.calls, [])

    def test_model_failure_flows_from_evaluation_to_uncertain(self):
        source = {**SOURCE, "name": "example.txt"}
        self.graph.source = source
        self.original["name"] = self.working["name"] = source["name"]
        request = self.graph.request
        downloader = Mock()
        downloader.download.return_value = b"hello"

        def graph_request(path, method="GET", body=None, etag=None):
            if "/drives/queue-drive/items/queued/listItem?" in path:
                return {"fields": {"SourceID": 42, "MessageID": None}}
            if "/drives/uncertain-drive/items/target/listItem?" in path:
                return {"id": "target-item", "eTag": "list-etag", "fields": self.destination_fields.copy()}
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
            drive = args[1]
            if drive == "source-drive":
                return self.original.copy()
            if drive == "queue-drive":
                return self.working.copy()
            return {"id": "target", "name": source["name"], "eTag": "target-version",
                    "size": 5, "file": {"hashes": {"quickXorHash": "hash"}},
                    "parentReference": {"driveId": drive, "id": "folder"}}

        with patch.object(self.graph, "request", side_effect=graph_request), \
             patch("evaluate_staged_document._item", side_effect=item), \
             patch("route_held_document._item", side_effect=item), \
             patch("evaluate_staged_document.classify", side_effect=PocError("model unavailable")), \
             patch("route_held_document.ensure_folder_path", return_value="folder"), \
             patch("route_held_document.copy_item", return_value="target"):
            result = process_ai_document(self.graph, None, downloader, self.audit, "site", LIBRARIES,
                                         COLUMNS, WORKING_COLUMNS,
                                         {**AI_SETTINGS, "email": {"max_embedded_depth": 5}},
                                         RULES, LISTS, source, QUEUED, uploader=Mock(), label_policy=None)
        self.assertEqual(result["status"], "uncertain")
        self.assertIn("model unavailable", result["reason"])
        self.assertEqual(self.destination_fields["Notes"], result["reason"])
        self.assertEqual(self.graph.fields["Status"], "No")
        self.assertEqual(self.audit.finished[0][1], "Uncertain")


if __name__ == "__main__":
    unittest.main()
