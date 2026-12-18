import importlib.util
import json
import os
import sys
import unittest
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import Mock, patch


class FakeApp:
    def __init__(self, **kwargs):
        self.triggers = []
        self.options = kwargs

    def _decorator(self, kind, **kwargs):
        self.triggers.append((kind, kwargs))
        return lambda function: function

    def route(self, **kwargs):
        return self._decorator("http", **kwargs)

    def timer_trigger(self, **kwargs):
        return self._decorator("timer", **kwargs)


class TriggerGateTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        fake = ModuleType("azure.functions")
        fake.FunctionApp = FakeApp
        fake.AuthLevel = SimpleNamespace(FUNCTION="function")
        fake.HttpRequest = object
        fake.HttpResponse = object
        fake.TimerRequest = object
        fake_azure = ModuleType("azure")
        fake_azure.functions = fake
        spec = importlib.util.spec_from_file_location(
            "redact_function_test", Path(__file__).with_name("function_app.py"))
        cls.module = importlib.util.module_from_spec(spec)
        with patch.dict(sys.modules, {"azure": fake_azure, "azure.functions": fake}):
            spec.loader.exec_module(cls.module)

    def test_timer_is_monitored_and_not_run_at_startup(self):
        kind, options = next(trigger for trigger in self.module.app.triggers if trigger[0] == "timer")
        self.assertEqual(kind, "timer")
        self.assertEqual(options["schedule"], "0 * * * * *")
        self.assertFalse(options["run_on_startup"])
        self.assertTrue(options["use_monitor"])

    def test_batch_start_budget_leaves_time_before_function_timeout(self):
        poc = str(Path(__file__).resolve().parent.parent / "Redact POC")
        with patch.object(sys, "path", [poc, *sys.path]):
            from batch_runner import BATCH_START_BUDGET_SECONDS
        config = json.loads(Path(__file__).with_name("host.json").read_text(encoding="utf-8"))
        hours, minutes, seconds = map(int, config["functionTimeout"].split(":"))
        timeout = hours * 3600 + minutes * 60 + seconds
        self.assertGreaterEqual(timeout - BATCH_START_BUDGET_SECONDS, 45 * 60)

    def test_diagnostics_is_key_protected_and_reports_incomplete_checks(self):
        routes = [options for kind, options in self.module.app.triggers if kind == "http"]
        self.assertIn({"route": "diagnostics", "methods": ["GET"]}, routes)
        self.assertEqual(self.module.app.options["http_auth_level"], "function")
        response = Mock()
        with patch.object(self.module.func, "HttpResponse", response), \
             patch.object(self.module, "_diagnostics",
                          return_value={"ai_credential": {"status": "missing"}}):
            self.module.diagnostics(None)
        self.assertEqual(response.call_args.kwargs["status_code"], 503)

    def test_disabled_timer_does_not_import_or_run_processor(self):
        with patch.dict(os.environ, {"REDACT_PROCESSING_ENABLED": "false"}):
            self.module.run_test(None)

    def test_invalid_enable_setting_fails_explicitly(self):
        with patch.dict(os.environ, {"REDACT_PROCESSING_ENABLED": "unexpected"}):
            with self.assertRaisesRegex(ValueError, "must be true or false"):
                self.module.run_test(None)

    def test_enabled_timer_calls_guarded_batch_with_managed_identity(self):
        poc = str(Path(__file__).resolve().parent.parent / "Redact POC")
        with patch.object(sys, "path", [poc, *sys.path]):
            import batch_runner
            import cloud_lock
            import reset_poc
            import sharepoint_reader

            settings = {"auth": {"method": "managed_identity"}}
            graph, lock = Mock(), Mock()
            with patch.dict(os.environ, {"REDACT_PROCESSING_ENABLED": "true",
                                        "AzureWebJobsStorage": "test-connection"}), \
                 patch.object(sharepoint_reader, "load_settings", return_value=settings), \
                 patch.object(sharepoint_reader, "get_token", return_value="token") as token, \
                 patch.object(reset_poc, "Graph", return_value=graph), \
                 patch.object(cloud_lock.CloudRunLock, "from_connection_string", return_value=lock), \
                 patch.object(batch_runner, "run_batch", return_value={"status": "finished"}) as batch:
                self.module.run_test(None)
            token.assert_called_once_with(settings["auth"])
            batch.assert_called_once_with(graph, settings, lock)

    def test_enabled_timer_rejects_client_secret_authentication(self):
        poc = str(Path(__file__).resolve().parent.parent / "Redact POC")
        with patch.object(sys, "path", [poc, *sys.path]):
            import sharepoint_reader

            with patch.dict(os.environ, {"REDACT_PROCESSING_ENABLED": "true"}), \
                 patch.object(sharepoint_reader, "load_settings", return_value={"auth": {}}), \
                 patch.object(sharepoint_reader, "get_token") as token:
                with self.assertRaisesRegex(RuntimeError, "reconciliation"):
                    self.module.run_test(None)
            token.assert_not_called()

    def test_diagnostics_reports_missing_ai_credential_without_disclosing_it(self):
        poc = str(Path(__file__).resolve().parent.parent / "Redact POC")
        with patch.object(sys, "path", [poc, *sys.path]):
            import reset_poc
            import sharepoint_reader

            settings = {"auth": {"method": "managed_identity"},
                        "ai": {"api_key_env_var": "TEST_DIAGNOSTIC_AI_KEY"}}
            graph = Mock()
            with patch.dict(os.environ, {"TEST_DIAGNOSTIC_AI_KEY": "", "AzureWebJobsStorage": "test",
                                        "APRYSE_LICENSE_KEY": ""}), \
                 patch.object(sharepoint_reader, "load_settings", return_value=settings), \
                 patch.object(sharepoint_reader, "get_token", return_value="token"), \
                 patch.object(reset_poc, "Graph", return_value=graph), \
                 patch.object(self.module, "_check_sharepoint") as sharepoint, \
                 patch.object(self.module, "_check_rules_and_references") as rules, \
                 patch.object(self.module, "_check_mailbox") as mailbox, \
                 patch.object(self.module, "_check_storage") as storage:
                results = self.module._diagnostics()
            self.assertEqual(results, {"identity": {"status": "ok"}, "sharepoint": {"status": "ok"},
                                       "mailbox": {"status": "ok"}, "storage": {"status": "ok"},
                                       "ai_credential": {"status": "missing"},
                                       "apryse_license": {"status": "missing"},
                                       "rules_and_references": {"status": "ok"}})
            sharepoint.assert_called_once_with(graph, settings)
            rules.assert_called_once_with(settings)
            mailbox.assert_called_once_with(graph, settings)
            storage.assert_called_once_with("test")

    def test_diagnostics_reports_graph_failure_without_error_details(self):
        poc = str(Path(__file__).resolve().parent.parent / "Redact POC")
        with patch.object(sys, "path", [poc, *sys.path]):
            import sharepoint_reader

            with patch.object(sharepoint_reader, "load_settings", return_value={"auth": {"method": "managed_identity"}}), \
                 patch.object(sharepoint_reader, "get_token",
                              side_effect=sharepoint_reader.SharePointError("secret details")), \
                 patch.object(self.module, "_check_storage"):
                result = self.module._diagnostics()
            self.assertEqual(result["identity"], {"status": "failed", "error": "SharePointError"})
            self.assertEqual(result["sharepoint"]["status"], "not_checked")
            self.assertEqual(result["mailbox"]["status"], "not_checked")
            self.assertEqual(result["storage"]["status"], "ok")

    def test_rules_diagnostics_identifies_unsupported_action_without_exposing_values(self):
        poc = str(Path(__file__).resolve().parent.parent / "Redact POC")
        with patch.object(sys, "path", [poc, *sys.path]):
            import reset_poc
            import run_poc
            import sharepoint_reader

            settings = {"auth": {"method": "managed_identity"},
                        "ai": {"api_key_env_var": "TEST_DIAGNOSTIC_AI_KEY"}}
            error = run_poc.PocError(
                "Rule 'sensitive-name' has an unsupported matched action: sensitive-value")
            with patch.dict(os.environ, {"TEST_DIAGNOSTIC_AI_KEY": "configured",
                                        "APRYSE_LICENSE_KEY": "configured"}), \
                 patch.object(sharepoint_reader, "load_settings", return_value=settings), \
                 patch.object(sharepoint_reader, "get_token", return_value="token"), \
                 patch.object(reset_poc, "Graph", return_value=Mock()), \
                 patch.object(self.module, "_check_sharepoint"), \
                 patch.object(self.module, "_check_rules_and_references", side_effect=error), \
                 patch.object(self.module, "_check_mailbox"), \
                 patch.object(self.module, "_check_storage"):
                result = self.module._diagnostics()
            self.assertEqual(result["rules_and_references"],
                             {"status": "failed", "error": "unsupported_matched_action"})
            self.assertNotIn("sensitive-name", str(result))
            self.assertNotIn("sensitive-value", str(result))

    def test_timer_failure_logs_safe_reason_without_sensitive_values(self):
        poc = str(Path(__file__).resolve().parent.parent / "Redact POC")
        with patch.object(sys, "path", [poc, *sys.path]):
            import batch_runner
            import cloud_lock
            import reset_poc
            import run_poc
            import sharepoint_reader

            error = run_poc.PocError(
                "Rule 'sensitive-name' has an unsupported matched action: sensitive-value")
            with patch.dict(os.environ, {"REDACT_PROCESSING_ENABLED": "true",
                                        "AzureWebJobsStorage": "test"}), \
                 patch.object(sharepoint_reader, "load_settings",
                              return_value={"auth": {"method": "managed_identity"}}), \
                 patch.object(sharepoint_reader, "get_token", return_value="token"), \
                 patch.object(reset_poc, "Graph"), \
                 patch.object(cloud_lock.CloudRunLock, "from_connection_string"), \
                 patch.object(batch_runner, "run_batch", side_effect=error), \
                 self.assertLogs(level="ERROR") as captured:
                with self.assertRaisesRegex(RuntimeError, "reconciliation"):
                    self.module.run_test(None)
            self.assertIn("unsupported_matched_action", str(captured.output))
            self.assertNotIn("sensitive-name", str(captured.output))
            self.assertNotIn("sensitive-value", str(captured.output))

    def test_structured_rule_errors_have_safe_diagnostic_categories(self):
        poc = str(Path(__file__).resolve().parent.parent / "Redact POC")
        with patch.object(sys, "path", [poc, *sys.path]):
            from run_poc import PocError
            from sharepoint_reader import SharePointError

            self.assertEqual(self.module._safe_error_code(
                SharePointError("redaction_rules: columns not found: ['private']")), "missing_rule_columns")
            self.assertEqual(self.module._safe_error_code(
                PocError("Rule 'private' has invalid redaction choices")), "invalid_rule_choices")
            self.assertEqual(self.module._safe_error_code(
                PocError("Rule 'private' has unexpected redaction choices")), "invalid_rule_choices")
            self.assertEqual(self.module._safe_error_code(
                PocError("Rule 'private' has invalid review choices")), "invalid_rule_choices")

    def test_sharepoint_diagnostics_reads_only_ids_from_each_configured_list(self):
        poc = str(Path(__file__).resolve().parent.parent / "Redact POC")
        keys = ("former_residents", "former_staff", "closed_services",
                "existing_residents", "existing_staff", "existing_services", "redaction_runs",
                "redaction_rules", "redaction_initiation", "main_server", "processing",
                "processed", "to_be_checked", "uncertain", "ai_to_review")
        settings = {"site_url": "https://example.sharepoint.com/sites/demo"}
        items = []
        for key in keys:
            url = settings["site_url"] + "/" + key
            settings[key] = {"list_url": url}
            items.append({"id": key, "webUrl": url})
        graph = Mock()
        graph.pages.return_value = items
        graph.request.side_effect = [{"id": "site"}] + [{"value": []} for _ in keys]
        with patch.object(sys, "path", [poc, *sys.path]):
            self.module._check_sharepoint(graph, settings)
        requests = graph.request.call_args_list
        self.assertEqual(len(requests), len(keys) + 1)
        self.assertTrue(all(call.args[0].endswith("/items?$select=id&$top=1") for call in requests[1:]))
        self.assertTrue(all(not call.kwargs for call in requests))

    def test_mailbox_diagnostics_reads_only_one_message_id(self):
        poc = str(Path(__file__).resolve().parent.parent / "Redact POC")
        graph = Mock()
        graph.request.return_value = {"value": []}
        with patch.object(sys, "path", [poc, *sys.path]):
            import reset_poc
            with patch.object(reset_poc, "mailbox_folder_paths",
                              return_value=("/users/mailbox", [("root", ())])):
                self.module._check_mailbox(graph, {})
        graph.request.assert_called_once_with("/users/mailbox/mailFolders/root/messages?$select=id&$top=1")


if __name__ == "__main__":
    unittest.main()
