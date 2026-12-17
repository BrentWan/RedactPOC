import ast
import json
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
            self.assertNotIn(".env", expected)
            requirements = (target / "requirements.txt").read_text(encoding="utf-8")
            self.assertIn("--extra-index-url=https://pypi.apryse.com", requirements)
            self.assertIn("apryse-sdk==12.3.0", requirements)
            self.assertIn("APRYSE_LICENSE_KEY",
                          (target / "pdf_document.py").read_text(encoding="utf-8"))
            for path in target.glob("*.py"):
                ast.parse(path.read_text(encoding="utf-8"), filename=path.name, feature_version=(3, 12))

    def test_build_does_not_overwrite_existing_directory(self):
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory) / "existing"
            target.mkdir()
            marker = target / "keep.txt"
            marker.write_text("unchanged", encoding="utf-8")
            with self.assertRaises(FileExistsError):
                build(target)
            self.assertEqual(marker.read_text(encoding="utf-8"), "unchanged")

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
