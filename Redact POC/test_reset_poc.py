import unittest
from unittest.mock import patch

import reset_poc


class FakeGraph:
    def __init__(self):
        self.calls = []
        self.categories = ["Important", "Redaction Processed", "Follow up"]
        self.fields = {}

    def request(self, path, method="GET", body=None, etag=None):
        self.calls.append((path, method, body, etag))
        if method == "PATCH" and path.endswith("/fields"):
            self.fields = dict(body)
            return self.fields
        if method == "GET" and path.endswith("/fields"):
            return self.fields
        if method == "PATCH" and "/messages/" in path:
            self.categories = list(body["categories"])
            return {}
        if method == "GET" and "/messages/" in path:
            return {"id": "message", "categories": self.categories, "@odata.etag": 'W/"message-tag"'}
        return {}


def sample_plan():
    libraries = {"main_server": {"drive_id": "source-drive", "list_id": "source-list"}}
    files = {"main_server": [{"id": "source-file", "eTag": "source-file-tag"}]}
    for key in reset_poc.WORKING_LIBRARIES:
        libraries[key] = {"drive_id": key}
        files[key] = []
    files["processing"] = [{"id": "work-file", "eTag": "work-tag"}]
    folders = {key: [] for key in reset_poc.WORKING_LIBRARIES}
    return {"site_id": "site", "libraries": libraries, "files": files, "folders": folders,
            "columns": {"redaction_processed": "Processed", "redaction_notes": "Notes",
                        "redaction_date": "Date"},
            "source": [{"id": "123", "etag": "list-tag"}],
            "mailbox": "/users/mailbox", "messages": ["message"]}


class ResetTests(unittest.TestCase):
    def test_reset_includes_tracked_library_but_not_main_server(self):
        graph = FakeGraph()
        plan = sample_plan()
        key = "library:medical review"
        plan["libraries"][key] = {"drive_id": "review-drive"}
        plan["files"][key] = [{"id": "review-file", "eTag": "review-tag"}]
        plan["folders"][key] = []
        counts = reset_poc.apply_reset(graph, plan)
        deletes = [call for call in graph.calls if call[1] == "DELETE"]
        self.assertIn(("/drives/review-drive/items/review-file", "DELETE", None, "review-tag"), deletes)
        self.assertFalse(any("source-drive" in call[0] for call in deletes))
        self.assertEqual(counts["deleted"], 2)

    def test_reset_rejects_source_drive_as_destination(self):
        plan = sample_plan()
        plan["libraries"]["library:unsafe"] = {"drive_id": "source-drive"}
        with self.assertRaisesRegex(reset_poc.ResetError, "duplicate"):
            reset_poc.apply_reset(FakeGraph(), plan)

    def test_reset_deletes_working_file_only_and_preserves_other_categories(self):
        graph = FakeGraph()
        counts = reset_poc.apply_reset(graph, sample_plan())
        self.assertEqual(counts, {"deleted": 1, "folders_deleted": 0,
                                  "source_updated": 1, "messages_updated": 1})
        deletes = [call for call in graph.calls if call[1] == "DELETE"]
        self.assertEqual(deletes, [("/drives/processing/items/work-file", "DELETE", None, "work-tag")])
        patches = [call for call in graph.calls if call[1] == "PATCH"]
        self.assertEqual(patches[0][2], {"Processed": "not yet", "Notes": None, "Date": None})
        self.assertEqual(patches[0][3], "list-tag")
        self.assertEqual(patches[1][3], 'W/"message-tag"')
        self.assertEqual(graph.categories, ["Important", "Follow up"])

    def test_missing_message_version_does_not_update_categories(self):
        class NoVersionGraph(FakeGraph):
            def request(self, path, method="GET", body=None, etag=None):
                result = super().request(path, method, body, etag)
                if method == "GET" and "/messages/" in path:
                    result.pop("@odata.etag", None)
                return result
        graph = NoVersionGraph()
        with self.assertRaisesRegex(reset_poc.ResetError, "missing its version"):
            reset_poc.apply_reset(graph, sample_plan())
        self.assertEqual(graph.categories, ["Important", "Redaction Processed", "Follow up"])
        self.assertFalse(any(call[1] == "PATCH" and "/messages/" in call[0] for call in graph.calls))

    def test_reset_clears_both_redaction_categories_and_preserves_others(self):
        graph = FakeGraph()
        graph.categories = ["Important", "redaction processing", "Redaction Processed", "Follow up"]
        reset_poc.apply_reset(graph, sample_plan())
        self.assertEqual(graph.categories, ["Important", "Follow up"])

    def test_stale_message_version_stops_reset(self):
        class StaleGraph(FakeGraph):
            def request(self, path, method="GET", body=None, etag=None):
                if method == "PATCH" and "/messages/" in path:
                    raise reset_poc.ResetError("PATCH failed with HTTP 412")
                return super().request(path, method, body, etag)
        graph = StaleGraph()
        with self.assertRaisesRegex(reset_poc.ResetError, "HTTP 412"):
            reset_poc.apply_reset(graph, sample_plan())
        self.assertEqual(graph.categories, ["Important", "Redaction Processed", "Follow up"])

    def test_failure_reports_partial_progress_and_stops(self):
        class FailGraph(FakeGraph):
            def request(self, path, method="GET", body=None, etag=None):
                if method == "PATCH":
                    raise reset_poc.ResetError("HTTP 403")
                return super().request(path, method, body, etag)
        graph = FailGraph()
        with self.assertRaisesRegex(reset_poc.ResetError, "'deleted': 1"):
            reset_poc.apply_reset(graph, sample_plan())
        self.assertFalse(any("/messages/" in call[0] for call in graph.calls))

    def test_recursive_scan_retains_folders_and_rejects_shortcuts(self):
        class FolderGraph:
            def __init__(self):
                self.paths = []

            def pages(self, path):
                self.paths.append(path)
                if "/root/children" in path:
                    return iter([{"id": "nested", "folder": {}}])
                return iter([{"id": "file", "file": {}, "eTag": "tag"}])
        graph = FolderGraph()
        self.assertEqual([item["id"] for item in reset_poc.files_in_drive(graph, "drive")], ["file"])
        self.assertEqual(len(graph.paths), 2)
        with patch.object(graph, "pages", return_value=iter([{"id": "link", "remoteItem": {}}])):
            with self.assertRaisesRegex(reset_poc.ResetError, "shortcut"):
                reset_poc.files_in_drive(graph, "drive")

    def test_working_scan_includes_nested_and_empty_folders_but_not_root(self):
        class TreeGraph:
            def request(self, path):
                self.assert_root(path)
                return {"id": "root-id"}

            def assert_root(self, path):
                if path != "/drives/drive/root?$select=id":
                    raise AssertionError(path)

            def pages(self, path):
                def item(item_id, name, parent, kind):
                    return {"id": item_id, "name": name, "eTag": "v1", kind: {},
                            "parentReference": {"id": parent, "driveId": "drive"}}
                if "/root/children" in path:
                    return iter([item("parent", "Parent", "root-id", "folder"),
                                 item("empty", "Empty", "root-id", "folder")])
                if "/parent/children" in path:
                    return iter([item("nested", "Nested", "parent", "folder")])
                if "/nested/children" in path:
                    return iter([item("file", "File", "nested", "file")])
                return iter([])
        files, folders = reset_poc.working_drive_contents(TreeGraph(), "drive")
        self.assertEqual([item["id"] for item in files], ["file"])
        self.assertEqual({item["id"] for item in folders}, {"parent", "nested", "empty"})
        self.assertEqual(next(item["depth"] for item in folders if item["id"] == "nested"), 2)

    def test_working_scan_rejects_wrong_parent_and_root_identity(self):
        class InvalidGraph:
            def __init__(self, item_id, parent_id):
                self.item_id, self.parent_id = item_id, parent_id

            def request(self, _path):
                return {"id": "root-id"}

            def pages(self, _path):
                return iter([{"id": self.item_id, "name": "folder", "folder": {}, "eTag": "v1",
                              "parentReference": {"id": self.parent_id, "driveId": "drive"}}])
        for item_id, parent_id in (("other", "wrong-parent"), ("root-id", "root-id")):
            with self.subTest(item_id=item_id, parent_id=parent_id):
                with self.assertRaisesRegex(reset_poc.ResetError, "identity, parent or version"):
                    reset_poc.working_drive_contents(InvalidGraph(item_id, parent_id), "drive")

    def test_working_scan_rejects_shortcuts(self):
        class ShortcutGraph:
            def request(self, _path):
                return {"id": "root-id"}

            def pages(self, _path):
                return iter([{"id": "link", "name": "link", "eTag": "v1", "folder": {},
                              "remoteItem": {}, "parentReference": {
                                  "id": "root-id", "driveId": "drive"}}])
        with self.assertRaisesRegex(reset_poc.ResetError, "shortcut"):
            reset_poc.working_drive_contents(ShortcutGraph(), "drive")

    def test_nested_folders_are_deleted_bottom_up_after_files(self):
        class FolderGraph(FakeGraph):
            def request(self, path, method="GET", body=None, etag=None):
                if method == "GET" and "?$select=id,name,folder,eTag,parentReference,remoteItem" in path:
                    folder_id = path.split("/items/")[1].split("?")[0]
                    parent_id = "root-id" if folder_id == "parent" else "parent"
                    return {"id": folder_id, "name": folder_id, "folder": {}, "eTag": folder_id + "-new",
                            "parentReference": {"id": parent_id, "driveId": "processing"}}
                return super().request(path, method, body, etag)

            def pages(self, _path):
                return iter([])
        plan = sample_plan()
        plan["folders"]["processing"] = [
            {"id": "parent", "name": "parent", "parent_id": "root-id", "depth": 1},
            {"id": "nested", "name": "nested", "parent_id": "parent", "depth": 2}]
        graph = FolderGraph()
        counts = reset_poc.apply_reset(graph, plan)
        deletes = [(path, etag) for path, method, _, etag in graph.calls if method == "DELETE"]
        self.assertEqual(deletes, [("/drives/processing/items/work-file", "work-tag"),
                                   ("/drives/processing/items/nested", "nested-new"),
                                   ("/drives/processing/items/parent", "parent-new")])
        self.assertEqual(counts["folders_deleted"], 2)

    def test_changed_or_nonempty_folder_stops_without_deleting_it(self):
        class UnsafeGraph(FakeGraph):
            def __init__(self, moved):
                super().__init__()
                self.moved = moved

            def request(self, path, method="GET", body=None, etag=None):
                if method == "GET" and "?$select=id,name,folder,eTag,parentReference,remoteItem" in path:
                    return {"id": "parent", "name": "parent", "folder": {}, "eTag": "new",
                            "parentReference": {"id": "other" if self.moved else "root-id",
                                                "driveId": "processing"}}
                return super().request(path, method, body, etag)

            def pages(self, _path):
                return iter([{"id": "unexpected"}])
        plan = sample_plan()
        plan["folders"]["processing"] = [
            {"id": "parent", "name": "parent", "parent_id": "root-id", "depth": 1}]
        for moved, error in ((True, "folder changed"), (False, "folder is not empty")):
            with self.subTest(moved=moved):
                graph = UnsafeGraph(moved)
                with self.assertRaisesRegex(reset_poc.ResetError, error):
                    reset_poc.apply_reset(graph, plan)
                self.assertFalse(any(method == "DELETE" and path.endswith("/parent")
                                     for path, method, _, _ in graph.calls))
                self.assertFalse(any(method == "PATCH" for _, method, _, _ in graph.calls))

    def test_duplicate_source_library_is_rejected_before_deletion(self):
        class SiteGraph:
            def request(self, _path):
                return {"id": "site"}
        settings = {"site_url": "https://example.sharepoint.com/sites/demo"}
        for key in ("main_server",) + reset_poc.WORKING_LIBRARIES:
            settings[key] = {"library_url": f"https://example.sharepoint.com/sites/demo/{key}"}
        settings["processing"]["library_url"] = settings["main_server"]["library_url"]
        with self.assertRaisesRegex(reset_poc.ResetError, "distinct"):
            reset_poc.resolve_libraries(SiteGraph(), settings)

    def test_reset_requires_not_yet_choice_before_applying(self):
        class ColumnGraph:
            def pages(self, _path):
                return iter([
                    {"displayName": "Redaction Processed", "name": "Processed",
                     "choice": {"choices": ["No", "Yes"]}},
                    {"displayName": "Redaction Notes", "name": "Notes"},
                    {"displayName": "Redaction Date", "name": "Date"},
                ])
        settings = {"main_server": {"column_display_names": {
            "redaction_processed": "Redaction Processed", "redaction_notes": "Redaction Notes",
            "redaction_date": "Redaction Date"}}}
        with self.assertRaisesRegex(reset_poc.ResetError, "not yet"):
            reset_poc.find_columns(ColumnGraph(), "site", {"list_id": "list"}, settings)

    def test_confirmation_required_before_changes(self):
        plan = sample_plan()
        settings = {"auth": {}, "site_url": "https://example", "email": {
            "shared_mailbox": "mailbox", "mail_folder_path": "Inbox/Redact Emails"}}
        with patch.object(reset_poc, "load_env_file"), \
             patch.object(reset_poc, "load_settings", return_value=settings), \
             patch.object(reset_poc, "get_token", return_value="token"), \
             patch.object(reset_poc, "inventory", return_value=plan), \
             patch.object(reset_poc, "show_preview"), \
             patch.object(reset_poc, "apply_reset") as apply, \
             patch("builtins.input", return_value="not confirmed"):
            self.assertEqual(reset_poc.main(["--apply"]), 1)
            apply.assert_not_called()
            self.assertEqual(reset_poc.main([]), 0)
            apply.assert_not_called()

    def test_manual_reset_reports_remaining_folder_as_failure(self):
        plan = sample_plan()
        remaining = {**plan, "files": {key: [] for key in plan["files"]},
                     "folders": {**plan["folders"], "processing": [{"id": "new"}]},
                     "messages": []}
        settings = {"auth": {}, "site_url": "https://example", "email": {
            "shared_mailbox": "mailbox", "mail_folder_path": "Inbox/Redact Emails"}}
        with patch.object(reset_poc, "load_env_file"), \
             patch.object(reset_poc, "load_settings", return_value=settings), \
             patch.object(reset_poc, "get_token", return_value="token"), \
             patch.object(reset_poc, "inventory", side_effect=[plan, remaining]), \
             patch.object(reset_poc, "show_preview"), \
             patch.object(reset_poc, "apply_reset", return_value={"folders_deleted": 1}), \
             patch("builtins.input", return_value="RESET"), \
             patch("sys.stderr") as stderr:
            self.assertEqual(reset_poc.main(["--apply"]), 1)
            self.assertIn("final scope changed", "".join(call.args[0] for call in stderr.write.call_args_list))

    def test_mailbox_scan_includes_subfolders_and_both_redaction_categories(self):
        class MailGraph:
            def request(self, _path):
                return {"id": "inbox"}

            def pages(self, path):
                if "/inbox/childFolders" in path:
                    return iter([{"id": "root", "displayName": "Redact Emails"}])
                if "/root/childFolders" in path:
                    return iter([{"id": "nested", "displayName": "Nested"}])
                if "/nested/childFolders" in path:
                    return iter([])
                if "/root/messages" in path:
                    return iter([{"id": "keep", "categories": ["Other"]},
                                 {"id": "pending", "categories": ["Redaction Processing"]}])
                if "/nested/messages" in path:
                    return iter([{"id": "reset", "categories": ["redaction processed", "Other"]}])
                raise AssertionError(f"Unexpected path {path}")
        settings = {"email": {"shared_mailbox": "mailbox", "mail_folder_path": "Inbox/Redact Emails"}}
        _, folders, messages = reset_poc.mailbox_items(MailGraph(), settings)
        self.assertEqual(folders, 2)
        self.assertEqual(messages, ["pending", "reset"])


if __name__ == "__main__":
    unittest.main()
