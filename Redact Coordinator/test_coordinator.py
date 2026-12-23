import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

import azure.functions as func

from auth_settings_preview import compare_auth_settings, preview_auth_settings
from build_deployment import build
from function_app import admissions, app


TENANT = "00000000-0000-0000-0000-000000000001"
COORDINATOR = "00000000-0000-0000-0000-000000000002"
WORKER = "00000000-0000-0000-0000-000000000003"
PRINCIPAL = "00000000-0000-0000-0000-000000000004"


class CoordinatorTests(unittest.TestCase):
    def test_admissions_stay_unavailable_even_with_spoofed_identity_headers(self):
        for headers in ({}, {"x-ms-client-principal": "fictional", "authorization": "Bearer fictional"}):
            with self.subTest(headers=headers):
                request = func.HttpRequest(method="POST", url="/api/admissions", headers=headers, body=b"{}")
                response = admissions(request)
                self.assertEqual(response.status_code, 503)
                self.assertEqual(response.get_body(), b"Enterprise admissions are unavailable.")

    def test_only_admission_route_is_exposed_and_requires_a_function_key(self):
        functions = app.get_functions()
        self.assertEqual(len(functions), 1)
        binding = json.loads(functions[0].get_function_json())["bindings"][0]
        self.assertEqual(binding["route"], "admissions")
        self.assertEqual(binding["name"], "req")
        self.assertEqual(binding["methods"], ["POST"])
        self.assertEqual(binding["authLevel"].casefold(), "function")

    def test_deployment_build_is_separate_and_excludes_configuration(self):
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory) / "coordinator"
            build(target)
            self.assertEqual({path.name for path in target.iterdir()},
                             {"function_app.py", "coordinator_storage.py", "worker_identity.py", "host.json",
                              "requirements.txt"})
            subprocess.run([sys.executable, "-B", "-c",
                            "import coordinator_storage; from function_app import app; "
                            "assert len(app.get_functions()) == 1"],
                           cwd=target, check=True, capture_output=True, text=True)
            with self.assertRaises(FileExistsError):
                build(target)
            self.assertEqual({path.name for path in target.iterdir()},
                             {"function_app.py", "coordinator_storage.py", "worker_identity.py", "host.json",
                              "requirements.txt"})

    def test_auth_preview_requires_matching_application_and_principal(self):
        result = preview_auth_settings(cloud="global", tenant_id=TENANT, coordinator_app_id=COORDINATOR,
                                       worker_app_id=WORKER, worker_object_id=PRINCIPAL)
        properties = result["properties"]
        self.assertEqual(properties["platform"], {"enabled": True})
        self.assertEqual(properties["globalValidation"], {
            "requireAuthentication": True, "unauthenticatedClientAction": "Return401", "excludedPaths": []})
        self.assertEqual(properties["httpSettings"], {"requireHttps": True})
        self.assertEqual(properties["identityProviders"], {"azureActiveDirectory": {
            "enabled": True,
            "registration": {"clientId": COORDINATOR,
                             "openIdIssuer": f"https://login.microsoftonline.com/{TENANT}/v2.0"},
            "validation": {"allowedAudiences": [COORDINATOR],
                           "defaultAuthorizationPolicy": {"allowedApplications": [WORKER],
                                                          "allowedPrincipals": {"identities": [PRINCIPAL]}}},
        }})

    def test_auth_preview_is_environment_specific(self):
        settings = {"cloud": "global", "tenant_id": TENANT, "coordinator_app_id": COORDINATOR,
                    "worker_app_id": WORKER, "worker_object_id": PRINCIPAL}
        for cloud, host in (("us-government", "login.microsoftonline.us"),
                            ("china", "login.partner.microsoftonline.cn")):
            with self.subTest(cloud=cloud):
                result = preview_auth_settings(**{**settings, "cloud": cloud, "tenant_id": PRINCIPAL})
                issuer = result["properties"]["identityProviders"]["azureActiveDirectory"]["registration"]["openIdIssuer"]
                self.assertEqual(issuer, f"https://{host}/{PRINCIPAL}/v2.0")

    def test_auth_preview_rejects_missing_invalid_or_shared_identities(self):
        settings = {"cloud": "global", "tenant_id": TENANT, "coordinator_app_id": COORDINATOR,
                    "worker_app_id": WORKER, "worker_object_id": PRINCIPAL}
        for key in ("tenant_id", "coordinator_app_id", "worker_app_id", "worker_object_id"):
            for value in (None, "", "00000000-0000-0000-0000-000000000000",
                          "00000000-0000-0000-0000-00000000000A"):
                with self.subTest(key=key, value=value), self.assertRaises(ValueError):
                    preview_auth_settings(**{**settings, key: value})
        for invalid in ({"cloud": "unknown"}, {"cloud": []}, {"worker_app_id": COORDINATOR}):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                preview_auth_settings(**{**settings, **invalid})

    def test_auth_comparison_checks_preview_and_rejects_broader_access(self):
        settings = {"cloud": "global", "tenant_id": TENANT, "coordinator_app_id": COORDINATOR,
                    "worker_app_id": WORKER, "worker_object_id": PRINCIPAL}
        expected = preview_auth_settings(**settings)
        self.assertEqual(compare_auth_settings(expected, **settings), [])
        properties = expected["properties"]
        principals = properties["identityProviders"]["azureActiveDirectory"]["validation"][
            "defaultAuthorizationPolicy"]["allowedPrincipals"]
        principals["groups"] = ["fictional-group"]
        properties["globalValidation"]["requireAuthentication"] = False
        properties["identityProviders"]["google"] = {"enabled": True}
        properties["platform"]["configFilePath"] = "fictional-sensitive"
        mismatches = compare_auth_settings(expected, **settings)
        self.assertEqual(set(mismatches), {
            "properties.globalValidation.requireAuthentication",
            "properties.identityProviders.azureActiveDirectory.validation.defaultAuthorizationPolicy.allowedPrincipals.groups",
            "properties.identityProviders.otherProviders",
            "properties.platform.configFilePath",
        })
        self.assertNotIn("fictional", str(mismatches))

    def test_auth_comparison_fails_closed_for_missing_or_malformed_fields(self):
        settings = {"cloud": "global", "tenant_id": TENANT, "coordinator_app_id": COORDINATOR,
                    "worker_app_id": WORKER, "worker_object_id": PRINCIPAL}
        for actual in (None, {}, {"properties": None}):
            with self.subTest(actual=actual):
                self.assertTrue(compare_auth_settings(actual, **settings))
        actual = preview_auth_settings(**settings)
        actual["properties"]["platform"]["enabled"] = 1
        actual["properties"]["identityProviders"]["customOpenIdConnectProviders"] = {"unknown": {}}
        mismatches = compare_auth_settings(actual, **settings)
        self.assertIn("properties.platform.enabled", mismatches)
        self.assertIn("properties.identityProviders.otherProviders", mismatches)

    def test_auth_comparison_detects_each_changed_preview_control(self):
        settings = {"cloud": "global", "tenant_id": TENANT, "coordinator_app_id": COORDINATOR,
                    "worker_app_id": WORKER, "worker_object_id": PRINCIPAL}
        cases = (
            (("platform", "enabled"), False),
            (("globalValidation", "requireAuthentication"), False),
            (("globalValidation", "unauthenticatedClientAction"), "AllowAnonymous"),
            (("globalValidation", "excludedPaths"), ["/api/admissions"]),
            (("httpSettings", "requireHttps"), False),
            (("identityProviders", "azureActiveDirectory", "enabled"), False),
            (("identityProviders", "azureActiveDirectory", "registration", "clientId"), WORKER),
            (("identityProviders", "azureActiveDirectory", "registration", "openIdIssuer"), "https://wrong.invalid"),
            (("identityProviders", "azureActiveDirectory", "validation", "allowedAudiences"), [WORKER]),
            (("identityProviders", "azureActiveDirectory", "validation",
              "defaultAuthorizationPolicy", "allowedApplications"), [COORDINATOR]),
            (("identityProviders", "azureActiveDirectory", "validation",
              "defaultAuthorizationPolicy", "allowedPrincipals", "identities"), [WORKER]),
        )
        for path, replacement in cases:
            with self.subTest(path=path):
                actual = preview_auth_settings(**settings)
                parent = actual["properties"]
                for key in path[:-1]:
                    parent = parent[key]
                parent[path[-1]] = replacement
                self.assertIn("properties." + ".".join(path), compare_auth_settings(actual, **settings))

        actual = preview_auth_settings(**settings)
        providers = actual["properties"]["identityProviders"]
        providers["google"] = {"enabled": False}
        providers["customOpenIdConnectProviders"] = {}
        self.assertEqual(compare_auth_settings(actual, **settings), [])
        principals = providers["azureActiveDirectory"]["validation"]["defaultAuthorizationPolicy"]["allowedPrincipals"]
        principals["unknown"] = ["fictional"]
        self.assertIn("properties.identityProviders.azureActiveDirectory.validation.defaultAuthorizationPolicy."
                      "allowedPrincipals.other", compare_auth_settings(actual, **settings))

    def test_auth_comparison_cli_reports_only_paths_and_rejects_duplicate_keys(self):
        settings = {"cloud": "global", "tenant_id": TENANT, "coordinator_app_id": COORDINATOR,
                    "worker_app_id": WORKER, "worker_object_id": PRINCIPAL}
        args = []
        for key, value in settings.items():
            args.extend(["--" + key.replace("_", "-"), value])
        script = str(Path(__file__).with_name("auth_settings_preview.py"))
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "settings.json"
            actual = preview_auth_settings(**settings)
            path.write_text(json.dumps(actual), encoding="utf-8")
            result = subprocess.run([sys.executable, "-B", script, *args, "--compare-file", str(path)],
                                    capture_output=True, text=True)
            self.assertEqual(result.returncode, 0)
            self.assertEqual(json.loads(result.stdout), {"status": "preview_fields_match_only", "mismatches": []})
            actual["properties"]["platform"]["configFilePath"] = "fictional-sensitive"
            path.write_text(json.dumps(actual), encoding="utf-8")
            result = subprocess.run([sys.executable, "-B", script, *args, "--compare-file", str(path)],
                                    capture_output=True, text=True)
            self.assertNotEqual(result.returncode, 0)
            self.assertNotIn("fictional-sensitive", result.stdout + result.stderr)
            self.assertEqual(json.loads(result.stdout)["mismatches"], ["properties.platform.configFilePath"])
            path.write_text('{"properties": {}, "properties": {}}', encoding="utf-8")
            result = subprocess.run([sys.executable, "-B", script, *args, "--compare-file", str(path)],
                                    capture_output=True, text=True)
            self.assertNotEqual(result.returncode, 0)
            self.assertEqual(result.stdout, "")
            path.write_text('{"properties": NaN}', encoding="utf-8")
            result = subprocess.run([sys.executable, "-B", script, *args, "--compare-file", str(path)],
                                    capture_output=True, text=True)
            self.assertNotEqual(result.returncode, 0)
            self.assertEqual(result.stdout, "")
            path.write_text(" " * (1024 * 1024 + 1), encoding="utf-8")
            result = subprocess.run([sys.executable, "-B", script, *args, "--compare-file", str(path)],
                                    capture_output=True, text=True)
            self.assertNotEqual(result.returncode, 0)
            self.assertEqual(result.stdout, "")

    def test_auth_preview_cli_fails_without_emitting_invalid_configuration(self):
        result = subprocess.run(
            [sys.executable, "-B", str(Path(__file__).with_name("auth_settings_preview.py")),
             "--cloud", "global", "--tenant-id", "invalid", "--coordinator-app-id", COORDINATOR,
             "--worker-app-id", WORKER, "--worker-object-id", PRINCIPAL],
            capture_output=True, text=True)
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(result.stdout, "")
        self.assertIn("identity is required", result.stderr)

    def test_auth_preview_cli_emits_only_requested_identity_configuration(self):
        result = subprocess.run(
            [sys.executable, "-B", str(Path(__file__).with_name("auth_settings_preview.py")),
             "--cloud", "global", "--tenant-id", TENANT, "--coordinator-app-id", COORDINATOR,
             "--worker-app-id", WORKER, "--worker-object-id", PRINCIPAL],
            check=True, capture_output=True, text=True)
        self.assertIn("Preview only", result.stderr)
        self.assertEqual(json.loads(result.stdout), preview_auth_settings(
            cloud="global", tenant_id=TENANT, coordinator_app_id=COORDINATOR,
            worker_app_id=WORKER, worker_object_id=PRINCIPAL))


if __name__ == "__main__":
    unittest.main()
