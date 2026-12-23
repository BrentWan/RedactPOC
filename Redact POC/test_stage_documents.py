import unittest
from datetime import datetime, timezone
from unittest.mock import patch

from reset_poc import ResetError
from stage_documents import _RetryPermit, _check_source, _mark_processed, _mark_stopped, stage_document
from test_run_poc import LISTS, RULES


LIBRARIES = {"main_server": {"drive_id": "source-drive", "list_id": "source-list"},
             "processing": {"drive_id": "working-drive", "list_id": "working-list"}}
COLUMNS = {"redaction_processed": "Status", "redaction_notes": "Notes", "redaction_date": "Date"}
SOURCE = {"drive_item_id": "file", "list_item_id": 42, "name": "example.docx",
          "folders": ("Private",), "content_etag": "file-version", "list_etag": "list-version"}
REFERENCE = "04122026_1301_1"


def assert_source_note(test, actual, reference, outcome, reason, previous=""):
    header, recorded, body = actual.split("\n", 2)
    test.assertEqual(header, f"Run reference: {reference}")
    test.assertEqual(recorded, f"Outcome: {outcome}")
    timestamp, text = body.split("\n", 1)
    test.assertTrue(timestamp.startswith("Recorded: "))
    test.assertIsNotNone(datetime.fromisoformat(timestamp.removeprefix("Recorded: ")).utcoffset())
    test.assertEqual(text, reason + ("\n\n" + previous if previous else ""))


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
        self.columns = [{"name": "Notes", "text": {"allowMultipleLines": True}}]

    def pages(self, path):
        self.calls.append((path, "GET", None, None))
        return iter(self.columns)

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
    def test_retry_candidate_cannot_start_the_normal_staging_chain(self):
        source = {**SOURCE, "expected_status": "No"}
        graph, audit = FakeGraph(source), FakeAudit()
        graph.fields["Status"] = "No"
        with patch("stage_documents.copy_item") as copy:
            with self.assertRaisesRegex(ResetError, "retry.*not enabled"):
                stage_document(graph, None, audit, "site", LIBRARIES, COLUMNS, {},
                               RULES, LISTS, source, {})
        self.assertEqual(graph.calls, [])
        self.assertEqual(audit.started, [])
        self.assertEqual(audit.finished, [])
        copy.assert_not_called()

    def test_retry_marker_cannot_use_normal_source_version_check(self):
        graph = FakeGraph(SOURCE)
        with self.assertRaisesRegex(ResetError, "retry.*not enabled"):
            _check_source(graph, "site", LIBRARIES, COLUMNS, {**SOURCE, "expected_status": "No"})
        self.assertEqual(graph.calls, [])

    def test_retry_requires_a_matching_permit_and_uncertain_copy(self):
        permit = _RetryPermit(42, "file-version", "list-version", "old", "old-etag", "a" * 32)
        source = {**SOURCE, "expected_status": "No", "_retry_permit": permit}
        graph, audit = FakeGraph(source), FakeAudit()
        graph.fields["Status"] = "No"
        with patch("stage_documents.copy_item") as copy:
            with self.assertRaisesRegex(ResetError, "not authorized"):
                stage_document(graph, None, audit, "site", LIBRARIES, COLUMNS, {},
                               RULES, LISTS, source,
                               {42: {"library": "uncertain", "drive_item_id": "old", "etag": "changed"}})
        self.assertEqual(audit.started, [])
        copy.assert_not_called()
        with patch("stage_documents.ensure_folder_path", return_value="folder"), \
             patch("stage_documents.copy_item", return_value="new"), \
             patch("stage_documents.set_correlation"):
            result = stage_document(
                graph, None, audit, "site", LIBRARIES, COLUMNS, {}, RULES, LISTS, source,
                {42: {"library": "uncertain", "drive_item_id": "old", "etag": "old-etag"}})
        self.assertEqual(result["status"], "staged")
        self.assertEqual(audit.started[0]["retry_document"], True)

    def test_retry_permit_cannot_authorize_other_versions_or_sources(self):
        for permit in (
                _RetryPermit(43, "file-version", "list-version", "old", "v", "a" * 32),
                _RetryPermit(42, "other", "list-version", "old", "v", "a" * 32),
                _RetryPermit(42, "file-version", "list-version", "old", "*", "a" * 32),
                _RetryPermit(42, "file-version", "list-version", "old", "v", "../bad")):
            graph = FakeGraph(SOURCE)
            with self.subTest(permit=permit), self.assertRaisesRegex(ResetError, "retry.*not enabled"):
                _check_source(graph, "site", LIBRARIES, COLUMNS,
                              {**SOURCE, "expected_status": "No", "_retry_permit": permit})
            self.assertEqual(graph.calls, [])

    def test_folder_stop_writes_source_notes_and_audit_without_copy(self):
        source = {**SOURCE, "folders": ("Don't Share",)}
        graph, audit = FakeGraph(source), FakeAudit()
        graph.fields["Notes"] = "Earlier stop"
        with patch("stage_documents.copy_item") as copy, \
             patch("stage_documents.ensure_folder_path") as folders:
            result = stage_document(graph, None, audit, "site", LIBRARIES, COLUMNS, {},
                                    RULES, LISTS, source, {})
        self.assertEqual(result["status"], "stopped")
        self.assertEqual(graph.fields["Status"], "No")
        self.assertIn("Private", graph.fields["Notes"])
        assert_source_note(self, graph.fields["Notes"], REFERENCE, "Stopped",
                           result["reason"])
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

    def test_folder_uncertain_records_the_audit_outcome_and_reference(self):
        graph, audit = FakeGraph(SOURCE), FakeAudit()
        with patch("stage_documents.folder_decision", return_value=("uncertain", "Needs review")):
            result = stage_document(graph, None, audit, "site", LIBRARIES, COLUMNS, {},
                                    RULES, LISTS, SOURCE, {})
        assert_source_note(self, graph.fields["Notes"], REFERENCE, "Uncertain", "Needs review")
        self.assertEqual(audit.finished, [("audit-id", "Uncertain", result["reason"])])

    def test_existing_copy_does_not_duplicate(self):
        graph, audit = FakeGraph(SOURCE), FakeAudit()
        graph.fields["Notes"] = "Earlier attempt"
        with patch("stage_documents.copy_item") as copy:
            result = stage_document(graph, None, audit, "site", LIBRARIES, COLUMNS, {},
                                    RULES, LISTS, SOURCE, {42: {"library": "to_be_checked"}})
        self.assertEqual(result["status"], "existing")
        self.assertEqual(audit.finished[0][1], "Uncertain")
        self.assertEqual(graph.fields["Status"], "not yet")
        self.assertEqual(graph.fields["Notes"], "Earlier attempt")
        self.assertNotIn("Date", graph.fields)
        self.assertFalse(any(call[1] == "PATCH" for call in graph.calls))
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


class SourceHistoryTests(unittest.TestCase):
    path = "/sites/site/lists/source-list/items/42"

    def setUp(self):
        patcher = patch("stage_documents.datetime")
        clock = patcher.start()
        self.addCleanup(patcher.stop)
        clock.now.return_value = datetime(2026, 12, 22, 13, 30, 0, tzinfo=timezone.utc)

    def note(self, reason, outcome="Stopped", reference=REFERENCE):
        return (f"Run reference: {reference}\nOutcome: {outcome}\n"
                f"Recorded: 2026-12-22T13:30:00+00:00\n{reason}")

    def test_retry_marker_cannot_be_used_to_mark_source_even_when_status_is_not_yet(self):
        graph = FakeGraph(SOURCE)
        with self.assertRaisesRegex(ResetError, "retry.*not enabled"):
            _mark_processed(graph, self.path, COLUMNS, {**SOURCE, "expected_status": "No"},
                            "Success", reference=REFERENCE)
        self.assertEqual(graph.calls, [])

    def test_normal_runs_replace_old_source_notes(self):
        graph = FakeGraph(SOURCE)
        old = "Legacy note\r\n\n  older detail  \n"
        graph.fields["Notes"] = old
        _mark_stopped(graph, self.path, COLUMNS, SOURCE, "Review",
                      reference=REFERENCE, outcome="To Be Checked")
        review = self.note("Review", "To Be Checked")
        self.assertEqual(graph.fields["Notes"], review)
        graph.fields["Status"] = "not yet"
        _mark_processed(graph, self.path, COLUMNS, SOURCE, "Success", reference="other-reference")
        self.assertEqual(graph.fields["Notes"], self.note("Success", "Success", "other-reference"))
        self.assertEqual(graph.fields["Status"], "Yes")
        self.assertEqual(graph.fields["Date"], "2026-12-22T00:00:00Z")
        self.assertTrue(all(call[3] == SOURCE["list_etag"]
                            for call in graph.calls if call[1] == "PATCH"))

    def test_blank_and_repeated_notes(self):
        for old in (None, ""):
            with self.subTest(old=old):
                graph = FakeGraph(SOURCE)
                graph.fields["Notes"] = old
                _mark_stopped(graph, self.path, COLUMNS, SOURCE, "Same",
                              reference=REFERENCE, outcome="Stopped")
                graph.fields["Status"] = "not yet"
                _mark_stopped(graph, self.path, COLUMNS, SOURCE, "Same",
                              reference=REFERENCE, outcome="Stopped")
                self.assertEqual(graph.fields["Notes"], self.note("Same"))

    def test_uncertain_retry_preserves_previous_source_notes(self):
        permit = _RetryPermit(42, "file-version", "list-version", "old", "old-etag", "a" * 32)
        source = {**SOURCE, "expected_status": "No", "_retry_permit": permit}
        graph = FakeGraph(source)
        graph.fields.update(Status="No", Notes="Earlier uncertain attempt")
        _mark_processed(graph, self.path, COLUMNS, source, "Success", reference=REFERENCE)
        self.assertEqual(graph.fields["Notes"], self.note("Success", "Success")
                         + "\n\nEarlier uncertain attempt")

    def test_non_text_existing_notes_are_not_overwritten(self):
        for old in (False, 0, [], {}):
            with self.subTest(old=old):
                graph = FakeGraph(SOURCE)
                graph.fields["Notes"] = old
                with self.assertRaisesRegex(ResetError, "notes"):
                    _mark_stopped(graph, self.path, COLUMNS, SOURCE, "New",
                                  reference=REFERENCE, outcome="Stopped")
                self.assertEqual(graph.fields["Notes"], old)
                self.assertFalse(any(call[1] == "PATCH" for call in graph.calls))

    def test_column_metadata_and_limits_are_checked_before_writing(self):
        scenarios = [
            ([], "missing"),
            ([{"name": "Notes", "number": {}}], "not text"),
            ([{"name": "Notes", "text": {}}, {"name": "Notes", "text": {}}], "ambiguous"),
            ([{"name": "Notes", "text": {"appendChangesToExistingText": True}}], "append-only"),
            ([{"name": "Notes", "text": {"maxLength": "5"}}], "invalid length"),
            ([{"name": "Notes", "text": {"maxLength": 6}}], "exceed"),
        ]
        for columns, message in scenarios:
            with self.subTest(columns=columns):
                graph = FakeGraph(SOURCE)
                graph.fields["Notes"] = "Old"
                graph.columns = columns
                with self.assertRaisesRegex(ResetError, message):
                    _mark_stopped(graph, self.path, COLUMNS, SOURCE, "😀",
                                  reference=REFERENCE, outcome="Stopped")
                self.assertEqual(graph.fields["Notes"], "Old")
                self.assertFalse(any(call[1] == "PATCH" for call in graph.calls))

        graph = FakeGraph(SOURCE)
        graph.fields["Notes"] = "Old"
        expected = self.note("😀")
        length = len(expected.encode("utf-16-le")) // 2
        graph.columns[0]["text"]["maxLength"] = length - 1
        with self.assertRaisesRegex(ResetError, "exceed"):
            _mark_stopped(graph, self.path, COLUMNS, SOURCE, "😀", reference=REFERENCE, outcome="Stopped")
        self.assertEqual(graph.fields["Notes"], "Old")
        graph.columns[0]["text"]["maxLength"] = length
        _mark_stopped(graph, self.path, COLUMNS, SOURCE, "😀", reference=REFERENCE, outcome="Stopped")
        self.assertEqual(graph.fields["Notes"], expected)

    def test_invalid_reference_or_outcome_prevents_write(self):
        for reference, outcome in ((None, "Stopped"), (" ", "Stopped"), ("bad\nref", "Stopped"),
                                   ("ref", "No"), ("ref", "Success")):
            with self.subTest(reference=reference, outcome=outcome):
                graph = FakeGraph(SOURCE)
                graph.fields["Notes"] = "Old"
                with self.assertRaises(ResetError):
                    _mark_stopped(graph, self.path, COLUMNS, SOURCE, "New",
                                  reference=reference, outcome=outcome)
                self.assertEqual(graph.fields["Notes"], "Old")
                self.assertFalse(any(call[1] == "PATCH" for call in graph.calls))

    def test_invalid_unicode_and_missing_version_prevent_patch(self):
        for source, notes in ((SOURCE, "Old"), ({**SOURCE, "list_etag": "*"}, "Old"),
                              ({**SOURCE, "list_etag": ""}, "Old")):
            with self.subTest(source=source, notes=ascii(notes)):
                graph = FakeGraph(source)
                graph.fields["Notes"] = notes
                with self.assertRaises(ResetError):
                    _mark_stopped(graph, self.path, COLUMNS, source,
                                  "\ud800" if source == SOURCE else "New",
                                  reference=REFERENCE, outcome="Stopped")
                self.assertEqual(graph.fields["Notes"], notes)
                self.assertFalse(any(call[1] == "PATCH" for call in graph.calls))

    def test_changed_version_or_status_prevents_patch(self):
        for change in ("version", "status", "id", "fields"):
            with self.subTest(change=change):
                graph = FakeGraph(SOURCE)
                request = graph.request

                def changed(path, method="GET", body=None, etag=None):
                    result = request(path, method=method, body=body, etag=etag)
                    if path.endswith("?$expand=fields"):
                        if change == "version":
                            result["eTag"] = "new-version"
                        elif change == "status":
                            result["fields"]["Status"] = "No"
                        elif change == "id":
                            result["id"] = "43"
                        else:
                            result["fields"] = None
                    return result

                with patch.object(graph, "request", side_effect=changed):
                    with self.assertRaises(ResetError):
                        _mark_stopped(graph, self.path, COLUMNS, SOURCE, "New",
                                      reference=REFERENCE, outcome="Stopped")
                self.assertFalse(any(call[1] == "PATCH" for call in graph.calls))

    def test_failed_patch_and_mismatched_readback_surface(self):
        for failure in ("patch", "readback"):
            with self.subTest(failure=failure):
                graph = FakeGraph(SOURCE)
                graph.fields["Notes"] = "Old"
                request = graph.request

                def failing(path, method="GET", body=None, etag=None):
                    if failure == "patch" and method == "PATCH":
                        raise ResetError("write rejected")
                    result = request(path, method=method, body=body, etag=etag)
                    if failure == "readback" and path.endswith("/fields") and method == "GET":
                        result["Notes"] = "New"
                    return result

                with patch.object(graph, "request", side_effect=failing):
                    with self.assertRaises(ResetError):
                        _mark_stopped(graph, self.path, COLUMNS, SOURCE, "New",
                                      reference=REFERENCE, outcome="Stopped")


if __name__ == "__main__":
    unittest.main()
