import unittest

from reset_poc import ResetError
from working_metadata import document_source_filepath, set_correlation, set_document_notes


LIBRARIES = {"main_server": {"drive_id": "original", "list_id": "original"},
             "processing": {"drive_id": "working", "list_id": "working-list"}}
COLUMNS = {"processing": {"main_server_id": "MainServerID", "source_message_id": "SourceMessageID",
                          "processing_notes": "ProcessingNotes", "source_filepath": "Src_Filepath"}}


class FakeGraph:
    def __init__(self):
        self.fields = {}
        self.calls = []
        self.mismatch = False

    def request(self, path, method="GET", body=None, etag=None):
        self.calls.append((path, method, body, etag))
        if "/listItem?" in path:
            return {"id": "item", "eTag": "version", "fields": self.fields.copy()}
        if method == "PATCH":
            self.fields.update(body)
            return {}
        return {} if self.mismatch else self.fields.copy()


class WorkingMetadataTests(unittest.TestCase):
    def test_document_source_filepath_uses_full_original_path(self):
        self.assertEqual(document_source_filepath({"folders": ("Out of Hours",), "name": "filename"}),
                         "Main Server/Out of Hours/filename")
        self.assertEqual(document_source_filepath({"folders": (), "name": "filename"}),
                         "Main Server/filename")
        with self.assertRaisesRegex(ResetError, "source path"):
            document_source_filepath({"folders": ("bad/folder",), "name": "filename"})

    def test_document_notes_are_written_conditionally_and_keep_correlation(self):
        graph = FakeGraph()
        graph.fields = {"MainServerID": 42}
        set_document_notes(graph, "site", LIBRARIES, COLUMNS, "processing", "copy", 42, "Stopped",
                           expected_list_etag="version")
        self.assertEqual(graph.fields, {"MainServerID": 42, "ProcessingNotes": "Stopped"})
        self.assertEqual([call for call in graph.calls if call[1] == "PATCH"][0][3], "version")
        with self.assertRaisesRegex(ResetError, "correlation"):
            set_document_notes(graph, "site", LIBRARIES, COLUMNS, "processing", "copy", 43, "Stop",
                               expected_list_etag="version")
        with self.assertRaisesRegex(ResetError, "version"):
            set_document_notes(graph, "site", LIBRARIES, COLUMNS, "processing", "copy", 42, "Stop",
                               expected_list_etag="old-version")
        with self.assertRaisesRegex(ResetError, "working library"):
            set_document_notes(graph, "site", LIBRARIES, COLUMNS, "main_server", "source", 42, "Stop",
                               expected_list_etag="version")

    def test_document_and_email_correlation_are_written_and_verified(self):
        for document in (True, False):
            graph = FakeGraph()
            if document:
                set_correlation(graph, "site", LIBRARIES, COLUMNS, "processing", "copy",
                                main_server_id=42, source_filepath="Main Server/folder/file",
                                notes="Awaiting review")
                expected = {"MainServerID": 42, "Src_Filepath": "Main Server/folder/file"}
            else:
                set_correlation(graph, "site", LIBRARIES, COLUMNS, "processing", "copy",
                                message_id="message", notes="Awaiting review")
                expected = {"SourceMessageID": "message"}
            self.assertEqual(graph.fields, {**expected, "ProcessingNotes": "Awaiting review"})
            patch = [call for call in graph.calls if call[1] == "PATCH"][0]
            self.assertEqual(patch[3], "version")
            self.assertIn("/lists/working-list/", patch[0])

    def test_never_targets_main_server_or_overwrites_existing_correlation(self):
        graph = FakeGraph()
        with self.assertRaisesRegex(ResetError, "working library"):
            set_correlation(graph, "site", LIBRARIES, COLUMNS, "main_server", "source",
                            main_server_id=1, source_filepath="Main Server/file", notes="test")
        self.assertEqual(graph.calls, [])
        graph.fields["MainServerID"] = 9
        with self.assertRaisesRegex(ResetError, "already has source correlation"):
            set_correlation(graph, "site", LIBRARIES, COLUMNS, "processing", "copy",
                            main_server_id=1, source_filepath="Main Server/file", notes="test")
        self.assertFalse(any(call[1] == "PATCH" for call in graph.calls))

    def test_invalid_or_unverified_correlation_stops(self):
        graph = FakeGraph()
        with self.assertRaisesRegex(ResetError, "Exactly one"):
            set_correlation(graph, "site", LIBRARIES, COLUMNS, "processing", "copy",
                            main_server_id=1, message_id="id", notes="test")
        graph.mismatch = True
        with self.assertRaisesRegex(ResetError, "could not be verified"):
            set_correlation(graph, "site", LIBRARIES, COLUMNS, "processing", "copy",
                            message_id="id", notes="test")

    def test_verified_copy_can_keep_matching_document_correlation(self):
        graph = FakeGraph()
        graph.fields = {"MainServerID": 42.0, "ProcessingNotes": "old"}
        set_correlation(graph, "site", LIBRARIES, COLUMNS, "processing", "copy",
                        main_server_id=42, source_filepath="Main Server/file", notes="new",
                        allow_matching_document=True)
        self.assertEqual(graph.fields, {"MainServerID": 42, "ProcessingNotes": "new",
                                        "Src_Filepath": "Main Server/file"})
        self.assertEqual([call for call in graph.calls if call[1] == "PATCH"][0][3], "version")

    def test_verified_copy_rejects_conflicting_correlation(self):
        for fields, source_id in (({"MainServerID": 43}, 42),
                                  ({"MainServerID": 42, "SourceMessageID": "other"}, 42),
                                  ({"MainServerID": True}, 1), ({"SourceMessageID": "other"}, 42)):
            with self.subTest(fields=fields, source_id=source_id):
                graph = FakeGraph()
                graph.fields = fields.copy()
                with self.assertRaisesRegex(ResetError, "already has source correlation"):
                    set_correlation(graph, "site", LIBRARIES, COLUMNS, "processing", "copy",
                                    main_server_id=source_id, source_filepath="Main Server/file",
                                    notes="new", allow_matching_document=True)
                self.assertFalse(any(call[1] == "PATCH" for call in graph.calls))

    def test_conflicting_path_or_missing_path_is_rejected(self):
        graph = FakeGraph()
        with self.assertRaisesRegex(ResetError, "filepath is required"):
            set_correlation(graph, "site", LIBRARIES, COLUMNS, "processing", "copy",
                        main_server_id=42, notes="test")
        graph.fields = {"MainServerID": 42, "Src_Filepath": "Main Server/old"}
        with self.assertRaisesRegex(ResetError, "conflicting source filepath"):
            set_correlation(graph, "site", LIBRARIES, COLUMNS, "processing", "copy",
                        main_server_id=42, source_filepath="Main Server/new",
                        notes="test", allow_matching_document=True)
        self.assertFalse(any(call[1] == "PATCH" for call in graph.calls))

    def test_email_path_is_never_written_or_inherited(self):
        graph = FakeGraph()
        set_correlation(graph, "site", LIBRARIES, COLUMNS, "processing", "copy",
                        message_id="message", notes="test")
        self.assertNotIn("Src_Filepath", graph.fields)
        graph.fields["Src_Filepath"] = "Main Server/wrong"
        with self.assertRaisesRegex(ResetError, "conflicting source filepath"):
            set_correlation(graph, "site", LIBRARIES, COLUMNS, "processing", "copy",
                            message_id="message", notes="test", allow_matching_email=True)

    def test_verified_email_copy_accepts_only_matching_inherited_id(self):
        for fields, accepted in (({"SourceMessageID": "message"}, True),
                                 ({"SourceMessageID": "other"}, False),
                                 ({"SourceMessageID": "message", "MainServerID": 42}, False)):
            with self.subTest(fields=fields):
                graph = FakeGraph()
                graph.fields = fields.copy()
                if accepted:
                    set_correlation(graph, "site", LIBRARIES, COLUMNS, "processing", "copy",
                                    message_id="message", notes="new", allow_matching_email=True)
                    self.assertEqual(graph.fields["ProcessingNotes"], "new")
                else:
                    with self.assertRaisesRegex(ResetError, "already has source correlation"):
                        set_correlation(graph, "site", LIBRARIES, COLUMNS, "processing", "copy",
                                        message_id="message", notes="new", allow_matching_email=True)
                    self.assertFalse(any(call[1] == "PATCH" for call in graph.calls))


if __name__ == "__main__":
    unittest.main()
