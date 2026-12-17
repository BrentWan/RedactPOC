import unittest
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from unittest.mock import Mock, patch

from reconciliation_preview import main
from reset_poc import WORKING_LIBRARIES, ResetError
from working_inventory import existing_copies, reconciliation_report, working_columns
from working_metadata import AI_QUEUE_NOTE, REDACTED_COPY_NOTE, TRANSFORMED_COPY_NOTE


def configuration():
    libraries = {key: {"drive_id": key, "list_id": key} for key in WORKING_LIBRARIES}
    settings = {key: {"column_display_names": {
        "main_server_id": "Main Server ID", "source_message_id": "Source Message ID",
        "processing_notes": "Processing Notes", "source_filepath": "Src_Filepath"}}
        for key in WORKING_LIBRARIES}
    return libraries, settings


class FakeGraph:
    def __init__(self):
        self.files = {key: [] for key in WORKING_LIBRARIES}
        self.fields = {}
        self.multiline = True

    def pages(self, path):
        if path.endswith("/columns"):
            return iter([
                {"displayName": "Main Server ID", "name": "MainServerID", "number": {}},
                {"displayName": "Source Message ID", "name": "SourceMessageID",
                 "text": {"allowMultipleLines": self.multiline}},
                {"displayName": "Processing Notes", "name": "ProcessingNotes", "text": {}},
                {"displayName": "Src_Filepath", "name": "Src_Filepath", "text": {}},
            ])
        drive = path.split("/drives/")[1].split("/")[0]
        return iter(self.files[drive])

    def request(self, path):
        item = path.split("/items/")[1].split("/")[0]
        return {"id": item, "eTag": "list-etag", "fields": self.fields[item]}

    def add(self, library, item, fields):
        self.files[library].append({"id": item, "name": item, "file": {}, "eTag": "file-etag"})
        self.fields[item] = fields


class WorkingInventoryTests(unittest.TestCase):
    def test_existing_copy_in_dynamic_library_blocks_duplicate_document(self):
        graph = FakeGraph()
        key = "library:medical review"
        graph.files["custom-drive"] = []
        graph.add("custom-drive", "review-copy", {"MainServerID": 42})
        graph.add("processing", "other-copy", {"MainServerID": 42})
        libraries, settings = configuration()
        libraries[key] = {"drive_id": "custom-drive", "list_id": "dynamic-list"}
        columns = working_columns(graph, "site", libraries, settings)
        with self.assertRaisesRegex(ResetError, "multiple working copies"):
            existing_copies(graph, libraries, columns)

    def test_existing_document_and_email_are_correlated_across_libraries(self):
        graph = FakeGraph()
        graph.add("processing", "doc", {"MainServerID": 42.0})
        graph.add("to_be_checked", "mail", {"SourceMessageID": "immutable-id"})
        libraries, settings = configuration()
        columns = working_columns(graph, "site", libraries, settings)
        docs, emails = existing_copies(graph, libraries, columns)
        self.assertEqual(docs[42]["library"], "processing")
        self.assertEqual(emails["immutable-id"]["library"], "to_be_checked")

    def test_duplicate_or_unidentified_working_copies_stop(self):
        graph = FakeGraph()
        graph.add("processing", "first", {"MainServerID": 42})
        graph.add("processed", "second", {"MainServerID": 42})
        libraries, settings = configuration()
        columns = working_columns(graph, "site", libraries, settings)
        with self.assertRaisesRegex(ResetError, "multiple working copies"):
            existing_copies(graph, libraries, columns)
        graph.fields["second"] = {}
        with self.assertRaisesRegex(ResetError, "missing or ambiguous"):
            existing_copies(graph, libraries, columns)

    def test_multiple_email_copies_do_not_block_separate_attempts(self):
        graph = FakeGraph()
        graph.add("processing", "first", {"SourceMessageID": "immutable-id"})
        graph.add("to_be_checked", "second", {"SourceMessageID": "immutable-id"})
        libraries, settings = configuration()
        columns = working_columns(graph, "site", libraries, settings)
        _, emails = existing_copies(graph, libraries, columns)
        self.assertIn("immutable-id", emails)
        self.assertEqual(reconciliation_report(graph, libraries, columns)[0]["kind"], "duplicate_email")

    def test_invalid_source_id_and_short_message_column_stop(self):
        graph = FakeGraph()
        libraries, settings = configuration()
        graph.multiline = False
        with self.assertRaisesRegex(ResetError, "multiple lines"):
            working_columns(graph, "site", libraries, settings)
        graph.multiline = True
        columns = working_columns(graph, "site", libraries, settings)
        graph.add("uncertain", "doc", {"MainServerID": 1.5})
        with self.assertRaisesRegex(ResetError, "invalid Main Server ID"):
            existing_copies(graph, libraries, columns)

    def test_preview_identifies_possible_redaction_pair_but_inventory_still_blocks(self):
        graph = FakeGraph()
        graph.add("processing", "output", {"MainServerID": 42, "ProcessingNotes": REDACTED_COPY_NOTE})
        graph.add("ai_to_review", "queue", {"MainServerID": 42, "ProcessingNotes": AI_QUEUE_NOTE})
        libraries, settings = configuration()
        columns = working_columns(graph, "site", libraries, settings)
        issues = reconciliation_report(graph, libraries, columns)
        self.assertEqual(len(issues), 1)
        self.assertEqual(issues[0]["kind"], "possible_pending_redaction")
        self.assertEqual(issues[0]["main_server_id"], 42)
        self.assertEqual({copy["drive_item_id"] for copy in issues[0]["copies"]}, {"output", "queue"})
        self.assertTrue(all(copy["list_etag"] == "list-etag" for copy in issues[0]["copies"]))
        with self.assertRaisesRegex(ResetError, "multiple working copies"):
            existing_copies(graph, libraries, columns)

    def test_other_duplicates_are_not_assumed_to_be_redaction_pairs(self):
        graph = FakeGraph()
        graph.add("processing", "output", {"MainServerID": 42, "ProcessingNotes": REDACTED_COPY_NOTE})
        graph.add("ai_to_review", "queue", {"MainServerID": 42, "ProcessingNotes": "Other"})
        graph.add("processing", "mail1", {"SourceMessageID": "private-message-id"})
        graph.add("processed", "mail2", {"SourceMessageID": "private-message-id"})
        libraries, settings = configuration()
        columns = working_columns(graph, "site", libraries, settings)
        issues = reconciliation_report(graph, libraries, columns)
        self.assertEqual({issue["kind"] for issue in issues}, {"duplicate_document", "duplicate_email"})
        self.assertNotIn("private-message-id", repr(issues))
        graph.fields["queue"]["ProcessingNotes"] = AI_QUEUE_NOTE
        graph.add("uncertain", "third", {"MainServerID": 42})
        issues = reconciliation_report(graph, libraries, columns)
        self.assertIn("duplicate_document", {issue["kind"] for issue in issues})

    def test_preview_identifies_pending_transformed_copy(self):
        graph = FakeGraph()
        graph.add("processing", "output", {"MainServerID": 42, "ProcessingNotes": TRANSFORMED_COPY_NOTE})
        graph.add("ai_to_review", "queue", {"MainServerID": 42, "ProcessingNotes": AI_QUEUE_NOTE})
        libraries, settings = configuration()
        columns = working_columns(graph, "site", libraries, settings)
        self.assertEqual(reconciliation_report(graph, libraries, columns)[0]["kind"],
                         "possible_pending_redaction")

    def test_preview_reports_uncorrelated_and_invalid_copies(self):
        graph = FakeGraph()
        graph.add("processing", "partial", {})
        graph.add("processing", "ambiguous", {"MainServerID": 42, "SourceMessageID": "mail"})
        graph.add("processing", "invalid", {"MainServerID": True})
        graph.add("processing", "valid", {"MainServerID": 43})
        libraries, settings = configuration()
        columns = working_columns(graph, "site", libraries, settings)
        issues = reconciliation_report(graph, libraries, columns)
        self.assertEqual(len(issues), 3)
        self.assertEqual({issue["copies"][0]["drive_item_id"] for issue in issues},
                         {"partial", "ambiguous", "invalid"})
        self.assertTrue(all(issue["kind"] == "invalid_correlation" for issue in issues))

    def test_preview_does_not_hide_unavailable_metadata(self):
        graph = FakeGraph()
        graph.add("processing", "doc", {"MainServerID": 42})
        libraries, settings = configuration()
        columns = working_columns(graph, "site", libraries, settings)
        graph.request = Mock(return_value={"id": "doc", "fields": {"MainServerID": 42}})
        with self.assertRaisesRegex(ResetError, "incomplete list metadata"):
            reconciliation_report(graph, libraries, columns)

    def test_preview_command_is_read_only_and_returns_nonzero_for_issues(self):
        graph = FakeGraph()
        graph.add("processing", "partial", {})
        libraries, settings = configuration()
        settings["auth"] = {}
        output, warning = StringIO(), StringIO()
        with patch("reconciliation_preview.load_env_file"), \
             patch("reconciliation_preview.load_settings", return_value=settings), \
             patch("reconciliation_preview.get_token", return_value="token"), \
             patch("reconciliation_preview.Graph", return_value=graph), \
             patch("reconciliation_preview.resolve_libraries", return_value=("site", libraries)), \
             patch("reconciliation_preview.AuditLog") as audit, \
             redirect_stdout(output), redirect_stderr(warning):
            audit.return_value.unresolved_document_audits.return_value = [{
                "kind": "unresolved_document_audit", "audit_item_id": "17",
                "main_server_id": 42, "status": "pending"}]
            self.assertEqual(main(), 1)
        self.assertIn('"invalid_correlation"', output.getvalue())
        self.assertIn('"unresolved_document_audit"', output.getvalue())
        self.assertIn("no item is approved or changed", warning.getvalue())

    def test_preview_command_reports_errors(self):
        output = StringIO()
        with patch("reconciliation_preview.load_env_file", side_effect=OSError("unavailable")), \
             redirect_stderr(output):
            self.assertEqual(main(), 2)
        self.assertIn("stopped: unavailable", output.getvalue())

    def test_preview_reports_audit_only_interruption(self):
        graph = FakeGraph()
        libraries, settings = configuration()
        settings["auth"] = {}
        output = StringIO()
        with patch("reconciliation_preview.load_env_file"), \
             patch("reconciliation_preview.load_settings", return_value=settings), \
             patch("reconciliation_preview.get_token", return_value="token"), \
             patch("reconciliation_preview.Graph", return_value=graph), \
             patch("reconciliation_preview.resolve_libraries", return_value=("site", libraries)), \
             patch("reconciliation_preview.AuditLog") as audit, \
             redirect_stdout(output), redirect_stderr(StringIO()):
            audit.return_value.unresolved_document_audits.return_value = [{
                "kind": "unresolved_document_audit", "audit_item_id": "17",
                "main_server_id": 42, "status": "failed"}]
            self.assertEqual(main(), 1)
        self.assertIn('"status": "failed"', output.getvalue())


if __name__ == "__main__":
    unittest.main()
