import copy
import json
import os
import tempfile
import unittest
from pathlib import Path

import enterprise_config_check as check

HERE = Path(__file__).resolve().parent
SUB = "aaaaaaaa-1111-4222-8333-bbbbbbbbbbbb"


def good():
    return {
        "schema_version": 1,
        "deployment_kind": "pilot",
        "client": {"name": "Fictional Client Ltd", "tenant_id": "11111111-2222-4333-8444-555555555555"},
        "azure": {"subscription_id": SUB, "resource_group": "rg-fictional-pilot", "region": "uksouth"},
        "identities": {
            "coordinator_managed_identity_client_id": "10000000-0000-4000-8000-000000000001",
            "coordinator_principal_object_id": "10000000-0000-4000-8000-000000000002",
            "worker_managed_identity_client_id": "10000000-0000-4000-8000-000000000003",
            "worker_principal_object_id": "10000000-0000-4000-8000-000000000004",
        },
        "storage": {"enterprise_account": "stfictentpilot", "existing_function_account": "stfictfunc",
                    "admission_table": "admission", "allow_shared_key_access": False},
        "hosting": {"coordinator_function_app": "func-fict-coord", "worker_function_app": "func-fict-worker"},
        "sharepoint": {
            "site_url": "https://fictclient.sharepoint.com/sites/Pilot",
            "access_model": "sites_selected",
            "library_urls": {k: f"https://fictclient.sharepoint.com/sites/Pilot/{k}" for k in check.LIBRARIES},
            "list_urls": {k: f"https://fictclient.sharepoint.com/sites/Pilot/Lists/{k}" for k in check.LISTS},
        },
        "mailbox": {"shared_mailbox": "pilot@fictclient.onmicrosoft.com", "mail_folder_path": "Inbox/Pilot",
                    "access_scoped_to_mailbox": True},
        "ai": {"responses_endpoint": "https://fict-ai.services.ai.azure.com/openai/v1/responses",
               "deployment": "fict-deploy", "authentication": "managed_identity",
               "pricing_basis_confirmed": True},
        "monitoring": {
            "log_analytics_workspace_resource_id":
                f"/subscriptions/{SUB}/resourceGroups/rg-fictional-pilot/providers/Microsoft.OperationalInsights/workspaces/law-fict",
            "alert_contact_group": "Pilot Alerts", "budget_alert_configured": True},
        "recovery": {"retention_days": 30, "recovery_test_reference": ""},
        "pilot": {"disposable_data_only": True, "approval_reference": "APPROVAL-FICT-1"},
    }


def mutated(path, value):
    config = good()
    node = config
    parts = path.split(".")
    for part in parts[:-1]:
        node = node[part]
    if value is KeyError:
        del node[parts[-1]]
    else:
        node[parts[-1]] = value
    return config


class ConfigCheckTests(unittest.TestCase):
    def test_fictional_configuration_passes(self):
        self.assertEqual([], check.validate(good()))

    def test_template_fails_closed_on_placeholders(self):
        config = check.load_config(HERE / "enterprise_config.template.json")
        problems = check.validate(config)
        self.assertTrue(problems)
        self.assertIn("client.tenant_id: placeholder or untrimmed value", problems)
        self.assertNotIn("unknown setting", " ".join(problems))
        self.assertEqual(2, check.main([str(HERE / "no-such-file.json")]))
        self.assertEqual(1, check.main([str(HERE / "enterprise_config.template.json")]))

    def test_missing_unknown_and_empty_values_fail(self):
        self.assertTrue(check.validate(mutated("azure.region", KeyError)))
        self.assertTrue(check.validate(mutated("azure.region", "")))
        self.assertTrue(check.validate(mutated("azure.region", 5)))
        config = good()
        config["extra"] = 1
        self.assertTrue(check.validate(config))
        self.assertTrue(check.validate([]))

    def test_embedded_secrets_fail_without_echoing_value(self):
        for path, value in (
            ("client.name", "AccountKey=abcdefghijklmnop"),
            ("ai.deployment", "x" * 44),
            ("mailbox.mail_folder_path", "Inbox?sv=2024-01-01&sig=abc"),
            ("ai.responses_endpoint", "https://fict.services.ai.azure.com/?api-key=1"),
        ):
            problems = check.validate(mutated(path, value))
            self.assertTrue(problems, path)
            self.assertFalse(any(value in p for p in problems))
        config = good()
        config["client"]["client_secret"] = "s"
        self.assertTrue(any("secret-like" in p for p in check.validate(config)))

    def test_unsafe_security_settings_fail(self):
        for path, value in (
            ("storage.allow_shared_key_access", True),
            ("sharepoint.access_model", "sites_fullcontrol"),
            ("ai.authentication", "api_key"),
            ("mailbox.access_scoped_to_mailbox", False),
            ("monitoring.budget_alert_configured", False),
            ("pilot.disposable_data_only", False),
            ("storage.existing_function_account", "stfictentpilot"),
            ("hosting.worker_function_app", "func-fict-coord"),
            ("identities.worker_principal_object_id", "10000000-0000-4000-8000-000000000002"),
            ("sharepoint.library_urls.processed", "https://other.sharepoint.com/sites/Pilot/x"),
            ("recovery.retention_days", True),
            ("deployment_kind", "dev"),
        ):
            self.assertTrue(check.validate(mutated(path, value)), path)

    def test_production_requires_recovery_test_reference(self):
        config = mutated("deployment_kind", "production")
        self.assertTrue(check.validate(config))
        config["recovery"]["recovery_test_reference"] = "REC-1"
        self.assertEqual([], check.validate(config))

    def test_originating_environment_is_rejected(self):
        source = HERE.parent / "sharepoint-settings.example.json"
        if not source.exists():
            self.skipTest("originating example settings not present")
        own = json.loads(source.read_text(encoding="utf-8"))
        host = own["site_url"].split("/")[2]
        self.assertTrue(check.OWN_ENVIRONMENT_HASHES)
        cases = (
            ("client.tenant_id", own["auth"]["tenant_id"]),
            ("identities.worker_managed_identity_client_id", own["auth"]["client_id"].upper()),
            ("sharepoint.site_url", f"https://{host}/sites/Pilot"),
            ("mailbox.shared_mailbox", own["email"]["shared_mailbox"]),
            ("ai.responses_endpoint", own["ai"]["responses_endpoint"]),
        )
        for path, value in cases:
            problems = check.validate(mutated(path, value))
            self.assertTrue(any("originating POC environment" in p for p in problems), path)

    def test_extra_denied_hash_and_cli(self):
        digest = check._hash(SUB)
        self.assertTrue(any("originating" in p for p in check.validate(good(), [digest])))
        with tempfile.TemporaryDirectory(dir=HERE) as folder:
            path = os.path.join(folder, "c.json")
            with open(path, "w", encoding="utf-8") as handle:
                json.dump(good(), handle)
            self.assertEqual(0, check.main([path]))
            self.assertEqual(1, check.main([path, "--deny-hash", digest]))
            with open(path, "w", encoding="utf-8") as handle:
                handle.write('{"a": 1, "a": 2}')
            self.assertEqual(2, check.main([path]))


if __name__ == "__main__":
    unittest.main()
