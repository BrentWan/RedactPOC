import unittest
from contextlib import nullcontext
from types import ModuleType, SimpleNamespace
from unittest.mock import patch

import reset_folder
from reset_poc import ResetError


COLUMNS = {"redaction_processed": "Status", "redaction_notes": "Notes", "redaction_date": "Date"}
LIBRARY = {"drive_id": "drive", "list_id": "list"}
FUNCTION_TARGET = {"REDACT_FUNCTION_SUBSCRIPTION": "subscription-id",
                   "REDACT_FUNCTION_RESOURCE_GROUP": "resource-group",
                   "REDACT_FUNCTION_NAME": "function-app"}


class FolderGraph:
    def __init__(self):
        self.calls = []
        self.statuses = {"a": "No", "b": "Yes", "c": "no", "d": "not yet"}
        self.fields = {}

    def pages(self, path):
        if "/root/children" in path:
            return iter([{"id": "folder", "name": "From LC", "folder": {}}])
        if "/items/folder/children" in path:
            return iter([{"id": "a", "name": "a.pdf", "file": {}},
                         {"id": "b", "name": "b.pdf", "file": {}},
                         {"id": "sub", "name": "sub", "folder": {}}])
        if "/items/sub/children" in path:
            return iter([{"id": "c", "name": "c.docx", "file": {}},
                         {"id": "d", "name": "d.docx", "file": {}}])
        raise AssertionError(path)

    def request(self, path, method="GET", body=None, etag=None):
        self.calls.append((path, method, body, etag))
        if "/listItem?" in path:
            item = path.split("/items/")[1].split("/")[0].split("?")[0]
            if item == "work":
                return {"eTag": "list-work", "fields": {"Source": 1, "Message": None}}
            return {"id": item, "eTag": f"tag-{item}", "fields": {"Status": self.statuses[item]}}
        item = path.split("/items/")[1].split("/")[0].split("?")[0]
        if method == "DELETE":
            return {}
        if method == "PATCH":
            if etag != f"tag-{item}":
                raise ResetError("stale version")
            self.fields[item] = dict(body)
            return {}
        if "?$expand=fields" in path:
            return {"eTag": f"tag-{item}", "fields": {"Status": self.statuses[item]}}
        return self.fields[item]


class FolderResetTests(unittest.TestCase):
    def test_reads_storage_from_the_specific_function_without_printing_it(self):
        result = SimpleNamespace(returncode=0, stdout='[{"name":"AzureWebJobsStorage","value":"secret"}]')
        with patch.dict("os.environ", FUNCTION_TARGET), \
             patch.object(reset_folder.shutil, "which", return_value="az.cmd"), \
             patch.object(reset_folder.subprocess, "run", return_value=result) as run:
            self.assertEqual(reset_folder.function_storage_connection(), "secret")
        args = run.call_args.args[0]
        self.assertEqual(args[args.index("--subscription") + 1], "subscription-id")
        self.assertEqual(args[args.index("--resource-group") + 1], "resource-group")
        self.assertEqual(args[args.index("--name") + 1], "function-app")

    def test_missing_or_invalid_function_target_fails_before_azure_cli(self):
        for key in FUNCTION_TARGET:
            for value in ("", "  ", "--help"):
                with self.subTest(key=key, value=value), \
                     patch.dict("os.environ", {**FUNCTION_TARGET, key: value}, clear=True), \
                     patch.object(reset_folder.subprocess, "run") as run, \
                     self.assertRaisesRegex(ResetError, key):
                    reset_folder.function_storage_connection()
                run.assert_not_called()

    def test_storage_lookup_fails_closed_when_missing_or_inaccessible(self):
        for result in (SimpleNamespace(returncode=1, stdout=""),
                       SimpleNamespace(returncode=0, stdout="[]"),
                       SimpleNamespace(returncode=0, stdout="not json"),
                       SimpleNamespace(returncode=0, stdout='[{"name":"AzureWebJobsStorage",'
                                                               '"value":"@Microsoft.KeyVault(x)"}]')):
            with self.subTest(result=result), \
                 patch.dict("os.environ", FUNCTION_TARGET), \
                 patch.object(reset_folder.shutil, "which", return_value="az.cmd"), \
                 patch.object(reset_folder.subprocess, "run", return_value=result), \
                 self.assertRaises(ResetError):
                reset_folder.function_storage_connection()

    def test_selects_only_no_recursively_and_clears_three_fields(self):
        graph = FolderGraph()
        targets, skipped = reset_folder.inventory(graph, "site", LIBRARY, COLUMNS, "From LC")
        self.assertEqual([x["id"] for x in targets], ["a", "c"])
        self.assertEqual(skipped, 2)
        for item in targets:
            item["copy"] = None
        self.assertEqual(reset_folder.apply(graph, "site", {"main_server": LIBRARY}, COLUMNS, targets), (2, 0))
        self.assertEqual(graph.fields, {
            "a": {"Status": "not yet", "Notes": None, "Date": None},
            "c": {"Status": "not yet", "Notes": None, "Date": None},
        })
        self.assertFalse(any(call[1] == "DELETE" for call in graph.calls))

    def test_rejects_root_traversal_and_invalid_status(self):
        for path in ("", ".", "..\\other", "folder\\", "\\folder"):
            with self.subTest(path=path), self.assertRaises(ResetError):
                reset_folder.folder_parts(path)
        graph = FolderGraph()
        graph.statuses["b"] = None
        with self.assertRaisesRegex(ResetError, "invalid Redaction Processed"):
            reset_folder.inventory(graph, "site", LIBRARY, COLUMNS, "From LC")

    def test_stale_item_stops_with_partial_progress(self):
        graph = FolderGraph()
        targets, _ = reset_folder.inventory(graph, "site", LIBRARY, COLUMNS, "From LC")
        for item in targets:
            item["copy"] = None
        targets[1]["etag"] = "stale"
        with self.assertRaisesRegex(ResetError, "verified updates: 1"):
            reset_folder.apply(graph, "site", {"main_server": LIBRARY}, COLUMNS, targets)
        self.assertEqual(set(graph.fields), {"a"})

    def test_deletes_only_correlated_working_copy_then_resets_source(self):
        graph = FolderGraph()
        graph.statuses["1"] = "No"
        libraries = {"main_server": LIBRARY, "uncertain": {"drive_id": "work-drive"}}
        copy = {"library": "uncertain", "drive_item_id": "work", "etag": "work-tag",
                "list_etag": "list-work", "source_field": "Source", "message_field": "Message"}
        target = {"id": "1", "etag": "tag-1", "status": "no", "copy": copy}
        self.assertEqual(reset_folder.apply(graph, "site", libraries, COLUMNS, [target]), (1, 1))
        deletes = [call for call in graph.calls if call[1] == "DELETE"]
        self.assertEqual(deletes, [("/drives/work-drive/items/work", "DELETE", None, "work-tag")])
        self.assertEqual(graph.fields["1"], {"Status": "not yet", "Notes": None, "Date": None})

    def test_changed_copy_correlation_stops_before_deletion(self):
        graph = FolderGraph()
        graph.statuses["1"] = "No"
        libraries = {"main_server": LIBRARY, "uncertain": {"drive_id": "work-drive"}}
        copy = {"library": "uncertain", "drive_item_id": "work", "etag": "work-tag",
                "list_etag": "old-tag", "source_field": "Source", "message_field": "Message"}
        target = {"id": "1", "etag": "tag-1", "status": "no", "copy": copy}
        with self.assertRaisesRegex(ResetError, "Working copy metadata changed"):
            reset_folder.apply(graph, "site", libraries, COLUMNS, [target])
        self.assertFalse(any(call[1] in {"PATCH", "DELETE"} for call in graph.calls))

    def test_apply_stops_if_folder_changes_after_confirmation(self):
        graph = FolderGraph()
        reader = unittest.mock.Mock(site_id="site", _headers={"Authorization": "Bearer token"})
        reader._list_by_url.return_value = {"id": "list"}
        graph.request = unittest.mock.Mock(return_value={"id": "drive"})
        target = {"id": "1", "etag": "tag-1", "item_id": "a",
                  "path": ("From LC", "a.pdf"), "status": "no", "copy": None}
        cloud = ModuleType("cloud_lock")
        cloud.CloudRunLock = unittest.mock.Mock()
        cloud.CloudRunLock.from_connection_string.return_value = nullcontext()
        local = ModuleType("run_document")
        local.LocalRunLock = nullcontext
        with patch.object(reset_folder, "load_env_file"), \
             patch.object(reset_folder, "load_settings", return_value={
                 "site_url": "https://example.invalid", "main_server": {"library_url": "url"}}), \
             patch.object(reset_folder, "Reader", return_value=reader), \
             patch.object(reset_folder, "Graph", return_value=graph), \
             patch.object(reset_folder, "build_plan", side_effect=[
                 {"targets": [target]}, {"targets": []}]), \
             patch.object(reset_folder, "apply") as apply, \
             patch.object(reset_folder, "function_storage_connection", return_value="test"), \
             patch.dict("sys.modules", {"cloud_lock": cloud, "run_document": local}), \
             patch("builtins.input", return_value="RESET FOLDER"):
            self.assertEqual(reset_folder.main(["From LC", "--apply"]), 1)
            apply.assert_not_called()

    def test_plan_includes_already_reset_files_only_when_they_have_a_copy(self):
        targets = [{"id": "1", "status": "not yet"}, {"id": "2", "status": "not yet"},
                   {"id": "3", "status": "no"}]
        libraries = {"main_server": LIBRARY, "uncertain": {"drive_id": "work-drive"}}
        copies = {1: {"library": "uncertain", "drive_item_id": "work", "etag": "work-tag"}}
        columns = {"uncertain": {"main_server_id": "Source", "source_message_id": "Message"}}
        audit = unittest.mock.Mock()
        audit.unresolved_document_audits.return_value = []
        with patch.object(reset_folder, "working_libraries", return_value=libraries), \
             patch.object(reset_folder, "find_columns", return_value=COLUMNS), \
             patch.object(reset_folder, "inventory", return_value=(targets, 0)), \
             patch.object(reset_folder, "working_columns", return_value=columns), \
             patch.object(reset_folder, "existing_copies", return_value=(copies, {})), \
             patch.object(reset_folder, "AuditLog", return_value=audit):
            plan = reset_folder.build_plan(FolderGraph(), {}, None, "site", "From LC", True)
        self.assertEqual([item["id"] for item in plan["targets"]], ["1", "3"])

    def test_unresolved_audit_blocks_reset_even_with_a_working_copy(self):
        target = {"id": "1", "status": "not yet"}
        libraries = {"main_server": LIBRARY, "uncertain": {"drive_id": "work-drive"}}
        copies = {1: {"library": "uncertain", "drive_item_id": "work", "etag": "work-tag"}}
        columns = {"uncertain": {"main_server_id": "Source", "source_message_id": "Message"}}
        audit = unittest.mock.Mock()
        audit.unresolved_document_audits.return_value = [{
            "kind": "unresolved_document_audit", "main_server_id": 1, "audit_item_id": "42"}]
        with patch.object(reset_folder, "working_libraries", return_value=libraries), \
             patch.object(reset_folder, "find_columns", return_value=COLUMNS), \
             patch.object(reset_folder, "inventory", return_value=([target], 0)), \
             patch.object(reset_folder, "working_columns", return_value=columns), \
             patch.object(reset_folder, "existing_copies", return_value=(copies, {})), \
             patch.object(reset_folder, "AuditLog", return_value=audit), \
             self.assertRaisesRegex(ResetError, "audit item 42"):
            reset_folder.build_plan(FolderGraph(), {}, None, "site", "From LC", True)


if __name__ == "__main__":
    unittest.main()
