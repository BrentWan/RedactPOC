import os
import unittest
from contextlib import ExitStack
from unittest.mock import MagicMock, Mock, patch

from batch_runner import BATCH_START_BUDGET_SECONDS, run_batch
from initiation_control import ControlRequestBlocked
from reset_poc import WORKING_LIBRARIES, ResetError
from test_run_poc import LISTS, RULES


SETTINGS = {"site_url": "https://example.invalid", "ai": {"api_key_env_var": "TEST_BATCH_AI_KEY"}}
DOCUMENT = {"list_item_id": 42, "folders": ("Shared",)}
EMAIL = {"message_id": "immutable-message", "folders": ("Shared",)}


class BatchTests(unittest.TestCase):
    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.graph = Mock()
        self.lock = MagicMock()
        self.lock.reset_boundary.return_value = None
        self.control = self.patch("InitiationControl").return_value
        self.control.claim.return_value = {"item_id": "1", "etag": "v2", "action": "test"}
        self.patch("resolve_libraries").return_value = ("site", {"main_server": {}})
        self.patch("find_columns").return_value = {}
        self.patch("working_columns").return_value = {}
        self.existing = self.patch("existing_copies")
        self.existing.return_value = ({}, {})
        self.patch("Reader")
        self.patch("snapshot").return_value = (RULES, LISTS, "digest", {})
        self.doc_sources = self.patch("documents")
        self.doc_sources.return_value = [DOCUMENT]
        self.email_sources = self.patch("messages")
        self.email_sources.return_value = [EMAIL]
        self.patch("pricing_for")
        self.audit = self.patch("AuditLog").return_value
        self.audit.graph.pages.return_value = []
        self.audit.base = "/audit"
        self.audit.columns = {"outcome": "Outcome", "message_id": "MessageID"}
        for name in ("CopyApi", "WorkingDownload", "NewFileUpload", "MailMime"):
            self.patch(name)
        self.document = self.patch("process_document_chain")
        self.document.return_value = {"status": "to_be_checked"}
        self.email = self.patch("process_email")
        self.email.return_value = {"status": "awaiting_email_review"}
        self.stack.enter_context(patch.dict(os.environ, {"TEST_BATCH_AI_KEY": "test-key"}))

    def patch(self, name):
        return self.stack.enter_context(patch("batch_runner." + name))

    def test_runs_both_sources_and_finishes_after_processing(self):
        result = run_batch(self.graph, SETTINGS, self.lock)
        self.assertEqual(result["status"], "finished")
        self.assertEqual(result["counts"], {"document_to_be_checked": 1,
                                            "email_awaiting_email_review": 1})
        self.audit.ensure_document_clear.assert_called_once_with(42)
        self.audit.ensure_email_clear.assert_called_once_with("immutable-message", allow_previous=True)
        self.document.assert_called_once()
        self.email.assert_called_once()
        self.control.finish.assert_called_once_with(self.control.claim.return_value)

    def test_long_batch_defers_between_documents_and_resumes_remaining_work(self):
        other = {"list_item_id": 43, "folders": ("Shared",)}
        self.doc_sources.return_value = [DOCUMENT, other]
        self.email_sources.return_value = []
        with patch("batch_runner.time.monotonic", side_effect=[0, 1, BATCH_START_BUDGET_SECONDS]):
            result = run_batch(self.graph, SETTINGS, self.lock)
        self.assertEqual(result, {"status": "deferred", "counts": {"document_to_be_checked": 1}})
        self.control.defer_test.assert_called_once_with(self.control.claim.return_value)
        self.control.finish.assert_not_called()
        self.assertEqual(self.document.call_args.args[-2]["list_item_id"], 42)

        self.existing.return_value = ({42: {"library": "to_be_checked"}}, {})
        self.document.reset_mock()
        with patch("batch_runner.time.monotonic", return_value=0):
            result = run_batch(self.graph, SETTINGS, self.lock)
        self.assertEqual(result["status"], "finished")
        self.assertEqual(self.document.call_args.args[-2]["list_item_id"], 43)
        self.control.finish.assert_called_once()

    def test_long_batch_defers_before_starting_an_email(self):
        with patch("batch_runner.time.monotonic", side_effect=[0, 1, BATCH_START_BUDGET_SECONDS]):
            result = run_batch(self.graph, SETTINGS, self.lock)
        self.assertEqual(result["status"], "deferred")
        self.document.assert_called_once()
        self.email.assert_not_called()
        self.control.defer_test.assert_called_once()
        self.control.finish.assert_not_called()

    def test_slow_preflight_stops_instead_of_requeueing_without_progress(self):
        with patch("batch_runner.time.monotonic", side_effect=[0, BATCH_START_BUDGET_SECONDS]), \
             self.assertRaisesRegex(ResetError, "preparation exceeded"):
            run_batch(self.graph, SETTINGS, self.lock)
        self.document.assert_not_called()
        self.email.assert_not_called()
        self.control.defer_test.assert_not_called()
        self.control.finish.assert_not_called()

    def test_dynamic_destinations_are_loaded_before_working_copy_inventory(self):
        settings = {**SETTINGS, "dynamic_destinations": True}
        key = "library:medical review"
        def destinations(graph, config, lock, site_id, libraries, rules):
            libraries[key] = {"drive_id": "custom", "list_id": "custom"}
            return {key: libraries[key]}
        check = self.patch("_destinations")
        check.side_effect = destinations
        run_batch(self.graph, settings, self.lock)
        check.assert_called_once()
        self.assertIn(key, self.existing.call_args.args[1])

    def test_dynamic_reset_inventories_tracked_destinations_before_and_after(self):
        self.control.claim.return_value["action"] = "reset"
        settings = {**SETTINGS, "dynamic_destinations": True}
        key = "library:medical review"
        dynamic = {key: {"drive_id": "custom", "list_id": "custom"}}
        self.patch("_destinations").return_value = dynamic
        plan = {"files": {**{k: [] for k in WORKING_LIBRARIES}, key: []},
                "folders": {**{k: [] for k in WORKING_LIBRARIES}, key: []},
                "source": [], "messages": []}
        inventory = self.patch("inventory")
        inventory.return_value = plan
        self.patch("apply_reset").return_value = {"deleted": 1}
        result = run_batch(self.graph, settings, self.lock)
        self.assertEqual(result["status"], "reset_finished")
        self.assertEqual(inventory.call_count, 2)
        self.assertTrue(all(call.kwargs["dynamic_libraries"] == dynamic
                            for call in inventory.call_args_list))

    def test_processing_failure_does_not_finish_or_continue(self):
        self.document.side_effect = ResetError("write could not be verified")
        with self.assertRaisesRegex(ResetError, "write could not be verified"):
            run_batch(self.graph, SETTINGS, self.lock)
        self.control.finish.assert_not_called()
        self.email.assert_not_called()

    def test_pending_document_audit_blocks_before_any_processing_and_releases_lock(self):
        self.doc_sources.return_value = [DOCUMENT, {"list_item_id": 16, "folders": ("Shared",)}]
        self.audit.unresolved_document_audits.return_value = [
            {"kind": "unresolved_document_audit", "audit_item_id": "74",
             "main_server_id": 16, "status": "pending"}]
        result = run_batch(self.graph, SETTINGS, self.lock)
        self.assertEqual(result, {"status": "blocked",
                                  "reason": "Unresolved or invalid audit item 74; no items were processed."})
        self.document.assert_not_called()
        self.email.assert_not_called()
        self.control.finish.assert_called_once_with(self.control.claim.return_value)
        self.lock.__exit__.assert_called_once_with(None, None, None)

    def test_unrelated_pending_audit_does_not_block_batch(self):
        self.audit.unresolved_document_audits.return_value = [
            {"kind": "unresolved_document_audit", "audit_item_id": "74",
             "main_server_id": 16, "status": "pending"}]
        self.assertEqual(run_batch(self.graph, SETTINGS, self.lock)["status"], "finished")

    def test_invalid_audit_blocks_without_logging_untrusted_identifier(self):
        self.audit.unresolved_document_audits.return_value = [
            {"kind": "unidentified_unresolved_audit", "audit_item_id": "private text"}]
        result = run_batch(self.graph, SETTINGS, self.lock)
        self.assertEqual(result["status"], "blocked")
        self.assertNotIn("private text", result["reason"])
        self.document.assert_not_called()
        self.control.finish.assert_called_once()

    def test_rule_failure_logs_phase_without_reference_data(self):
        self.stack.enter_context(patch("batch_runner.snapshot", side_effect=ResetError("sensitive-name")))
        with self.assertLogs("batch_runner", level="INFO") as captured:
            with self.assertRaises(ResetError):
                run_batch(self.graph, SETTINGS, self.lock)
        self.assertIn("validate rules and reference lists", captured.output[-1])
        self.assertNotIn("sensitive-name", str(captured.output))
        self.control.finish.assert_not_called()
        self.document.assert_not_called()
        self.email.assert_not_called()

    def test_no_request_does_not_discover_or_process(self):
        self.control.claim.return_value = None
        self.assertEqual(run_batch(self.graph, SETTINGS, self.lock), {"status": "not_requested"})
        self.doc_sources.assert_not_called()
        self.email_sources.assert_not_called()
        self.control.finish.assert_not_called()

    def test_blocked_reset_does_not_process_or_finish(self):
        self.control.claim.side_effect = ControlRequestBlocked("Automated reset is not ready")
        self.assertEqual(run_batch(self.graph, SETTINGS, self.lock),
                         {"status": "blocked", "reason": "Automated reset is not ready"})
        self.doc_sources.assert_not_called()
        self.email_sources.assert_not_called()
        self.control.finish.assert_not_called()

    def test_unknown_claim_fails_before_processing(self):
        self.control.claim.return_value = {"item_id": "1", "etag": "v2", "action": "unknown"}
        with self.assertRaisesRegex(ResetError, "Unsupported initiation action"):
            run_batch(self.graph, SETTINGS, self.lock)
        self.doc_sources.assert_not_called()
        self.control.finish.assert_not_called()

    def test_eligible_email_is_processed_despite_existing_copy_and_completed_audit(self):
        self.existing.return_value = ({}, {EMAIL["message_id"]: {"library": "processing"}})
        self.audit.graph.pages.return_value = [
            {"fields": {"Outcome": "To Be Checked", "MessageID": EMAIL["message_id"]}}]
        result = run_batch(self.graph, SETTINGS, self.lock)
        self.assertEqual(result["counts"]["email_awaiting_email_review"], 1)
        self.email.assert_called_once()
        self.control.finish.assert_called_once()

    def test_completed_email_before_reset_boundary_can_be_processed_again(self):
        self.lock.reset_boundary.return_value = 10
        self.audit.graph.pages.return_value = [
            {"id": "10", "fields": {"Outcome": "To Be Checked", "MessageID": EMAIL["message_id"]}}]
        run_batch(self.graph, SETTINGS, self.lock)
        self.audit.ensure_email_clear.assert_called_once_with(EMAIL["message_id"], allow_previous=True)
        self.email.assert_called_once()

    def test_completed_email_after_reset_boundary_is_processed_when_eligible(self):
        self.lock.reset_boundary.return_value = 10
        self.audit.graph.pages.return_value = [
            {"id": "11", "fields": {"Outcome": "To Be Checked", "MessageID": EMAIL["message_id"]}}]
        result = run_batch(self.graph, SETTINGS, self.lock)
        self.assertEqual(result["counts"]["email_awaiting_email_review"], 1)
        self.email.assert_called_once()

    def test_invalid_audit_id_with_reset_boundary_stops_processing(self):
        self.lock.reset_boundary.return_value = 10
        self.audit.graph.pages.return_value = [{"id": "invalid", "fields": {}}]
        with self.assertRaisesRegex(ResetError, "invalid list item ID"):
            run_batch(self.graph, SETTINGS, self.lock)
        self.document.assert_not_called()
        self.email.assert_not_called()
        self.control.finish.assert_not_called()

    def test_reset_verifies_scope_before_saving_boundary_and_finishing(self):
        self.control.claim.return_value["action"] = "reset"
        plan = {"files": {key: [] for key in WORKING_LIBRARIES},
                "folders": {key: [] for key in WORKING_LIBRARIES},
                "source": [{"id": "123"}], "messages": []}
        self.patch("inventory").return_value = plan
        apply = self.patch("apply_reset")
        apply.return_value = {"deleted": 1}
        self.audit.graph.pages.return_value = [{"id": "14", "fields": {}}]
        result = run_batch(self.graph, SETTINGS, self.lock)
        self.assertEqual(result, {"status": "reset_finished", "counts": {"deleted": 1}})
        apply.assert_called_once_with(self.graph, plan)
        self.lock.set_reset_boundary.assert_called_once_with("/audit", 14)
        self.control.finish.assert_called_once_with(self.control.claim.return_value)
        self.doc_sources.assert_not_called()

    def test_partial_reset_does_not_save_boundary_or_finish(self):
        self.control.claim.return_value["action"] = "reset"
        self.patch("inventory").return_value = {}
        self.patch("apply_reset").side_effect = ResetError("partial reset")
        with self.assertRaisesRegex(ResetError, "partial reset"):
            run_batch(self.graph, SETTINGS, self.lock)
        self.lock.set_reset_boundary.assert_not_called()
        self.control.finish.assert_not_called()

    def test_changed_final_reset_scope_does_not_save_boundary(self):
        self.control.claim.return_value["action"] = "reset"
        plan = {"files": {key: [] for key in WORKING_LIBRARIES},
                "folders": {key: [] for key in WORKING_LIBRARIES},
                "source": [{"id": "123"}], "messages": []}
        remaining = {**plan, "messages": ["new-message"]}
        self.patch("inventory").side_effect = [plan, remaining]
        self.patch("apply_reset").return_value = {"deleted": 1}
        with self.assertRaisesRegex(ResetError, "final scope changed"):
            run_batch(self.graph, SETTINGS, self.lock)
        self.lock.set_reset_boundary.assert_not_called()
        self.control.finish.assert_not_called()

    def test_unverified_boundary_does_not_finish_reset(self):
        self.control.claim.return_value["action"] = "reset"
        plan = {"files": {key: [] for key in WORKING_LIBRARIES},
                "folders": {key: [] for key in WORKING_LIBRARIES},
                "source": [{"id": "123"}], "messages": []}
        self.patch("inventory").return_value = plan
        self.patch("apply_reset").return_value = {"deleted": 1}
        self.lock.set_reset_boundary.side_effect = ResetError("boundary unverified")
        with self.assertRaisesRegex(ResetError, "boundary unverified"):
            run_batch(self.graph, SETTINGS, self.lock)
        self.control.finish.assert_not_called()

    def test_remaining_folder_does_not_finish_reset(self):
        self.control.claim.return_value["action"] = "reset"
        plan = {"files": {key: [] for key in WORKING_LIBRARIES},
                "folders": {key: [] for key in WORKING_LIBRARIES},
                "source": [], "messages": []}
        remaining = {**plan, "folders": {**plan["folders"], "processing": [{"id": "new"}]}}
        self.patch("inventory").side_effect = [plan, remaining]
        self.patch("apply_reset").return_value = {"deleted": 0, "folders_deleted": 1}
        with self.assertRaisesRegex(ResetError, "final scope changed"):
            run_batch(self.graph, SETTINGS, self.lock)
        self.lock.set_reset_boundary.assert_not_called()
        self.control.finish.assert_not_called()

    def test_missing_ai_credential_stops_before_processing(self):
        with patch.dict(os.environ, {"TEST_BATCH_AI_KEY": ""}):
            with self.assertRaisesRegex(ResetError, "credential is unavailable"):
                run_batch(self.graph, SETTINGS, self.lock)
        self.document.assert_not_called()
        self.email.assert_not_called()
        self.control.finish.assert_not_called()

    def test_duplicate_source_stops_before_processing(self):
        self.doc_sources.return_value = [DOCUMENT, DOCUMENT]
        with self.assertRaisesRegex(ResetError, "duplicate identities"):
            run_batch(self.graph, SETTINGS, self.lock)
        self.document.assert_not_called()
        self.control.finish.assert_not_called()


if __name__ == "__main__":
    unittest.main()
