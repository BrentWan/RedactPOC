import unittest
from unittest.mock import patch

from reset_poc import ResetError
from stage_documents import stage_document
from test_run_poc import LISTS, RULES


LIBRARIES = {"main_server": {"drive_id": "source-drive", "list_id": "source-list"},
             "processing": {"drive_id": "working-drive", "list_id": "working-list"}}
COLUMNS = {"redaction_processed": "Status", "redaction_notes": "Notes", "redaction_date": "Date"}
SOURCE = {"drive_item_id": "file", "list_item_id": 42, "name": "example.docx",
          "folders": ("Private",), "content_etag": "file-version", "list_etag": "list-version"}


class FakeAudit:
    def __init__(self):
        self.started = []
        self.finished = []
        self.notes = []
        self.unknown_cost = set()
        self.costs = {}
        self.confidences = {}
        self.formulas = {}

    def start_item(self, **kwargs):
        self.started.append(kwargs)
        return "audit-id", "04122026_1301_1"

    def finish_item(self, *args):
        self.finished.append(args)

    def note_pending(self, *args):
        self.notes.append(args)

    def begin_ai_request(self, item_id):
        self.unknown_cost.add(item_id)

    def record_ai_cost(self, item_id, amount):
        self.costs[item_id] = amount
        self.unknown_cost.discard(item_id)

    def record_ai_confidence(self, item_id, value):
        self.confidences[item_id] = value

    def invalidate_ai_confidence(self, item_id):
        self.confidences.pop(item_id, None)

    def is_ai_cost_unknown(self, item_id):
        return item_id in self.unknown_cost

    def record_formula_presence(self, item_id, present):
        self.formulas[item_id] = present


class FakeGraph:
    def __init__(self, source):
        self.source = source
        self.fields = {"Status": "not yet"}
        self.calls = []
        self.folder = source["folders"]

    def request(self, path, method="GET", body=None, etag=None):
        self.calls.append((path, method, body, etag))
        if "/drives/" in path:
            path_part = "/".join(self.folder)
            return {"id": self.source["drive_item_id"], "name": self.source["name"],
                    "eTag": self.source["content_etag"],
                    "parentReference": {"driveId": "source-drive",
                                        "path": "/drives/source-drive/root:/" + path_part}}
        if path.endswith("?$expand=fields"):
            return {"id": "42", "eTag": "list-version", "fields": self.fields.copy()}
        if method == "PATCH":
            self.fields.update(body)
            return {}
        return self.fields.copy()


class StageTests(unittest.TestCase):
    def test_folder_stop_writes_source_notes_and_audit_without_copy(self):
        source = {**SOURCE, "folders": ("Don't Share",)}
        graph, audit = FakeGraph(source), FakeAudit()
        with patch("stage_documents.copy_item") as copy, \
             patch("stage_documents.ensure_folder_path") as folders:
            result = stage_document(graph, None, audit, "site", LIBRARIES, COLUMNS, {},
                                    RULES, LISTS, source, {})
        self.assertEqual(result["status"], "stopped")
        self.assertEqual(graph.fields["Status"], "No")
        self.assertIn("Private", graph.fields["Notes"])
        self.assertEqual(audit.finished[0][1], "Stopped")
        copy.assert_not_called()
        folders.assert_not_called()
        self.assertFalse(any("/content" in call[0] for call in graph.calls))
        self.assertEqual([call for call in graph.calls if call[1] == "PATCH"][0][3], "list-version")

    def test_eligible_document_is_staged_with_correlation_and_pending_audit(self):
        graph, audit = FakeGraph(SOURCE), FakeAudit()
        with patch("stage_documents.ensure_folder_path", return_value="folder") as folders, \
             patch("stage_documents.copy_item", return_value="copy") as copy, \
             patch("stage_documents.set_correlation") as correlation:
            result = stage_document(graph, None, audit, "site", LIBRARIES, COLUMNS, {},
                                    RULES, LISTS, SOURCE, {})
        self.assertEqual(result["status"], "staged")
        self.assertEqual(result["drive_item_id"], "copy")
        self.assertEqual(audit.finished, [])
        self.assertFalse(any(call[1] == "PATCH" for call in graph.calls))
        folders.assert_called_once_with(graph, "working-drive", ("Private",))
        copy.assert_called_once()
        self.assertEqual(correlation.call_args.kwargs["main_server_id"], 42)
        self.assertEqual(correlation.call_args.kwargs["source_filepath"],
                         "Main Server/Private/example.docx")

    def test_existing_copy_does_not_duplicate(self):
        graph, audit = FakeGraph(SOURCE), FakeAudit()
        with patch("stage_documents.copy_item") as copy:
            result = stage_document(graph, None, audit, "site", LIBRARIES, COLUMNS, {},
                                    RULES, LISTS, SOURCE, {42: {"library": "to_be_checked"}})
        self.assertEqual(result["status"], "existing")
        self.assertEqual(audit.finished[0][1], "Uncertain")
        copy.assert_not_called()

    def test_source_move_stops_before_copy_and_records_failure(self):
        graph, audit = FakeGraph(SOURCE), FakeAudit()
        graph.folder = ("Other",)
        with patch("stage_documents.copy_item") as copy:
            with self.assertRaisesRegex(ResetError, "folder changed"):
                stage_document(graph, None, audit, "site", LIBRARIES, COLUMNS, {},
                               RULES, LISTS, SOURCE, {})
        self.assertEqual(audit.finished[0][1], "Fail")
        self.assertFalse(any(call[1] == "PATCH" for call in graph.calls))
        copy.assert_not_called()


if __name__ == "__main__":
    unittest.main()
