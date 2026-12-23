import json
import subprocess
import sys
import unittest
from pathlib import Path

from storage_access_preview import preview_storage_access


SUBSCRIPTION = "00000000-0000-0000-0000-000000000001"
COORDINATOR = "00000000-0000-0000-0000-000000000002"
WORKER = "00000000-0000-0000-0000-000000000003"


class StorageAccessPreviewTests(unittest.TestCase):
    def setUp(self):
        self.settings = {
            "subscription_id": SUBSCRIPTION,
            "resource_group": "client-test_group",
            "enterprise_account": "enterprise123",
            "existing_function_account": "existing123",
            "table_name": "Admission",
            "coordinator_object_id": COORDINATOR,
            "worker_object_id": WORKER,
        }

    def test_preview_identifies_candidate_grant_at_specific_table_scope(self):
        preview = preview_storage_access(**self.settings)
        account = (f"/subscriptions/{SUBSCRIPTION}/resourceGroups/client-test_group"
                   "/providers/Microsoft.Storage/storageAccounts/enterprise123")
        self.assertEqual(preview["status"], "offline_preview_only_not_verified")
        self.assertEqual(preview["enterprise_storage_account_scope"], account)
        self.assertEqual(preview["candidate_coordinator_grant"]["principal_object_id"], COORDINATOR)
        self.assertEqual(preview["candidate_coordinator_grant"]["role"], "Storage Table Data Contributor")
        self.assertEqual(preview["candidate_coordinator_grant"]["scope"],
                         f"{account}/tableServices/default/tables/Admission")
        self.assertIn("table deletion", preview["candidate_coordinator_grant"]["warning"])
        self.assertEqual(preview["worker_principal_object_id"], WORKER)
        self.assertIn("inherited roles", " ".join(preview["requirements_not_verified"]))

    def test_candidate_custom_role_omits_management_and_deletion_permissions(self):
        preview = preview_storage_access(**self.settings)
        candidate = preview["candidate_custom_role_permissions"]
        prefix = "Microsoft.Storage/storageAccounts/tableServices/tables/entities/"
        self.assertEqual(candidate["status"], "unverified_not_a_role_definition")
        self.assertEqual(candidate["actions"], [])
        self.assertEqual(set(candidate["data_actions"]), {
            prefix + "read", prefix + "add/action", prefix + "update/action"})
        self.assertEqual(candidate["intended_assignment_scope"],
                         preview["candidate_coordinator_grant"]["scope"])
        self.assertIn("not restricted to particular rows", candidate["warning"])
        checks = " ".join(preview["requirements_not_verified"])
        self.assertIn("conditional updates and admission transactions", checks)
        self.assertIn("entity and table deletion are denied", checks)
        self.assertIn("worker reads and writes are denied", checks)

    def test_rejects_same_accounts_or_principals_and_malformed_scope(self):
        invalid = (
            {"enterprise_account": "existing123"},
            {"worker_object_id": COORDINATOR},
            {"subscription_id": ""},
            {"coordinator_object_id": "00000000-0000-0000-0000-000000000000"},
            {"worker_object_id": None},
            {"resource_group": ""}, {"resource_group": "group."},
            {"resource_group": "group/other"}, {"resource_group": "group%2Fother"},
            {"resource_group": "x" * 91},
            {"enterprise_account": "bad-account"}, {"existing_function_account": ""},
            {"table_name": "tables"}, {"table_name": "bad/name"},
        )
        for change in invalid:
            with self.subTest(change=change), self.assertRaises(ValueError):
                preview_storage_access(**{**self.settings, **change})

    def test_cli_prints_preview_or_fails_without_emitting_configuration(self):
        script = str(Path(__file__).with_name("storage_access_preview.py"))
        args = []
        for key, value in self.settings.items():
            args.extend(["--" + key.replace("_", "-"), value])
        result = subprocess.run([sys.executable, "-B", script, *args], check=True, capture_output=True, text=True)
        self.assertEqual(json.loads(result.stdout), preview_storage_access(**self.settings))
        self.assertIn("not verified or applied", result.stderr)

        invalid_args = [*args]
        invalid_args[invalid_args.index("--enterprise-account") + 1] = self.settings["existing_function_account"]
        result = subprocess.run([sys.executable, "-B", script, *invalid_args], capture_output=True, text=True)
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(result.stdout, "")
        self.assertIn("must be different", result.stderr)


if __name__ == "__main__":
    unittest.main()
