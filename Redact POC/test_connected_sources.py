import unittest

from connected_sources import documents, messages
from reset_poc import ResetError


class DocumentGraph:
    def pages(self, path):
        if "/root/children" in path:
            return iter([{"id": "nested", "name": "Don't Share", "folder": {}},
                         {"id": "lock", "name": "~$book.xlsx", "file": {}, "eTag": "v1"},
                         {"id": "done", "name": "done.docx", "file": {}, "eTag": "v1"}])
        if "/items/nested/children" in path:
            return iter([{"id": "new", "name": "new.docx", "file": {}, "eTag": "v2"}])
        raise AssertionError(path)

    def request(self, path):
        if "/done/listItem" in path:
            return {"id": "1", "eTag": "l1", "fields": {"Status": "No"}}
        if "/new/listItem" in path:
            return {"id": "2", "eTag": "l2", "fields": {"Status": "not yet"}}
        raise AssertionError(path)


class MailGraph:
    def request(self, path):
        return {"id": "inbox"}

    def pages(self, path):
        if "/inbox/childFolders" in path:
            return iter([{"id": "root", "displayName": "Redact Emails"}])
        if "/root/childFolders" in path:
            return iter([{"id": "nested", "displayName": "Subfolder"}])
        if "/nested/childFolders" in path:
            return iter([])
        if "/root/messages" in path:
            return iter([{"id": "done", "changeKey": "a", "categories": ["redaction processed"]},
                         {"id": "pending", "changeKey": "c", "categories": ["Redaction Processing"]},
                         {"id": "other-redact", "changeKey": "d", "categories": ["Other", "REDACT custom"]},
                         {"id": "uncategorised", "changeKey": "e", "categories": []}])
        if "/nested/messages" in path:
            return iter([{"id": "new", "changeKey": "b", "categories": ["Other"]}])
        raise AssertionError(path)


class SourceTests(unittest.TestCase):
    def test_documents_include_nested_paths_and_only_not_yet(self):
        items = list(documents(DocumentGraph(), {"drive_id": "drive"},
                               {"redaction_processed": "Status"}))
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["folders"], ("Don't Share",))
        self.assertEqual((items[0]["list_item_id"], items[0]["content_etag"]), (2, "v2"))

    def test_unknown_status_stops_instead_of_skipping(self):
        class InvalidGraph(DocumentGraph):
            def request(self, path):
                entry = super().request(path)
                entry["fields"]["Status"] = None
                return entry
        with self.assertRaisesRegex(ResetError, "unsupported processing status"):
            list(documents(InvalidGraph(), {"drive_id": "drive"},
                           {"redaction_processed": "Status"}))

    def test_retry_discovery_only_returns_selected_no_sources(self):
        items = list(documents(DocumentGraph(), {"drive_id": "drive"},
                               {"redaction_processed": "Status"}, retry_ids={1, 2, 3}))
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["list_item_id"], 1)
        self.assertEqual(items[0]["expected_status"], "No")
        self.assertEqual(list(documents(DocumentGraph(), {"drive_id": "drive"},
                                        {"redaction_processed": "Status"}, retry_ids={2})), [])

    def test_retry_discovery_rejects_invalid_id_sets(self):
        for retry_ids in ([1], {True}, {0}, {"1"}, {2 ** 53 + 1}):
            with self.subTest(retry_ids=retry_ids), self.assertRaisesRegex(ResetError, "Retry source IDs"):
                list(documents(DocumentGraph(), {"drive_id": "drive"},
                               {"redaction_processed": "Status"}, retry_ids=retry_ids))

    def test_retry_discovery_rejects_non_integral_source_identity(self):
        class InvalidGraph(DocumentGraph):
            def request(self, path):
                entry = super().request(path)
                if "/done/listItem" in path:
                    entry["id"] = True
                return entry

        with self.assertRaisesRegex(ResetError, "invalid list item ID"):
            list(documents(InvalidGraph(), {"drive_id": "drive"},
                           {"redaction_processed": "Status"}, retry_ids={1}))

    def test_mailbox_recurses_and_excludes_processed_categories(self):
        settings = {"email": {"shared_mailbox": "mailbox", "mail_folder_path": "Inbox/Redact Emails"}}
        items = list(messages(MailGraph(), settings))
        self.assertEqual(items, [{"message_id": "uncategorised", "change_key": "e", "folder_id": "root",
                                  "folders": ()},
                                 {"message_id": "new", "change_key": "b", "folder_id": "nested",
                                  "folders": ("Subfolder",)}])

    def test_shortcut_is_rejected(self):
        graph = DocumentGraph()
        graph.pages = lambda path: iter([{"id": "link", "name": "shortcut", "remoteItem": {}}])
        with self.assertRaisesRegex(ResetError, "shortcut"):
            list(documents(graph, {"drive_id": "drive"}, {"redaction_processed": "Status"}))


if __name__ == "__main__":
    unittest.main()
