import ast
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from build_deployment import MARKER, MODULES, build, refresh_vscode


class DeploymentBuildTests(unittest.TestCase):
    def test_build_contains_only_explicit_sources_and_no_secret_file(self):
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory) / "deployment"
            build(target)
            expected = set(MODULES) | {"function_app.py", "host.json", "requirements.txt",
                                       "sharepoint-settings.json"}
            self.assertEqual({path.name for path in target.iterdir()}, expected)
            settings = json.loads((target / "sharepoint-settings.json").read_text(encoding="utf-8"))
            self.assertEqual(settings["auth"], {"method": "managed_identity"})
            self.assertIn("http_retry.py", {path.name for path in target.iterdir()})
            self.assertEqual(
                settings["redaction_initiation"]["column_display_names"].get(
                    "processing_mode", "Processing Mode"),
                json.loads((Path(__file__).parent.parent / "Redact POC" /
                            "sharepoint-settings.json").read_text(encoding="utf-8"))
                ["redaction_initiation"]["column_display_names"].get("processing_mode", "Processing Mode"))
            self.assertNotIn(".env", expected)
            requirements = (target / "requirements.txt").read_text(encoding="utf-8")
            self.assertIn("--extra-index-url=https://pypi.apryse.com", requirements)
            self.assertIn("apryse-sdk==12.3.0", requirements)
            self.assertIn("APRYSE_LICENSE_KEY",
                          (target / "pdf_document.py").read_text(encoding="utf-8"))
            for path in target.glob("*.py"):
                ast.parse(path.read_text(encoding="utf-8"), filename=path.name, feature_version=(3, 12))
            subprocess.run([sys.executable, "-I", "-c",
                            "import sys; sys.path.insert(0, sys.argv[1]); import batch_runner",
                            str(target)], check=True)

    def test_build_does_not_overwrite_existing_directory(self):
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory) / "existing"
            target.mkdir()
            marker = target / "keep.txt"
            marker.write_text("unchanged", encoding="utf-8")
            with self.assertRaises(FileExistsError):
                build(target)
            self.assertEqual(marker.read_text(encoding="utf-8"), "unchanged")

    def test_build_uses_explicit_environment_settings(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            settings_path = root / "client-settings.json"
            settings_path.write_text(json.dumps({
                "auth": {"client_secret_env_var": "CLIENT_SECRET"},
                "site_url": "https://example.invalid/client",
                "email": {"shared_mailbox": "client@example.invalid"},
            }), encoding="utf-8")
            target = root / "deployment"
            subprocess.run([sys.executable, str(Path(__file__).with_name("build_deployment.py")),
                            str(target), "--settings", str(settings_path)],
                           check=True, capture_output=True, text=True)
            settings = json.loads((target / "sharepoint-settings.json").read_text(encoding="utf-8"))
            self.assertEqual(settings, {
                "auth": {"method": "managed_identity"},
                "site_url": "https://example.invalid/client",
                "email": {"shared_mailbox": "client@example.invalid"},
            })

    def test_missing_explicit_settings_does_not_fall_back_to_local(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            target = root / "deployment"
            with self.assertRaisesRegex(ValueError, "SharePoint settings"):
                build(target, settings_path=root / "missing.json")
            self.assertFalse(target.exists())

    def test_vscode_refresh_rejects_explicit_environment_settings(self):
        result = subprocess.run(
            [sys.executable, str(Path(__file__).with_name("build_deployment.py")),
             "--refresh-vscode", "--settings", "client-settings.json"],
            capture_output=True, text=True)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("--settings cannot be used with --refresh-vscode", result.stderr)

    def test_vscode_refresh_rebuilds_staging_and_excludes_secrets(self):
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory) / "deployment"
            refresh_vscode(target)
            (target / "run_email.py").write_text("stale", encoding="utf-8")
            refresh_vscode(target)
            self.assertNotEqual((target / "run_email.py").read_text(encoding="utf-8"), "stale")
            self.assertEqual({path.name for path in target.iterdir()},
                             set(MODULES) | {"function_app.py", "host.json", "requirements.txt",
                                             "sharepoint-settings.json", MARKER})
            self.assertFalse((target / ".env").exists())

    def test_vscode_refresh_refuses_unmanaged_or_unexpected_files(self):
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory) / "deployment"
            target.mkdir()
            with self.assertRaisesRegex(ValueError, "not marked"):
                refresh_vscode(target)
            target.rmdir()
            refresh_vscode(target)
            extra = target / "do-not-remove.txt"
            extra.write_text("keep", encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "unexpected item"):
                refresh_vscode(target)
            self.assertEqual(extra.read_text(encoding="utf-8"), "keep")


if __name__ == "__main__":
    unittest.main()
