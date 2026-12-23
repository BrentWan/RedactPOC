import ast
import json
import re
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import build_deployment
from build_deployment import PROJECT, PROJECT_FILES, POC, POC_MODULES, build

ENTRY = ("worker_handler", "worker_runtime", "worker_settings", "function_app",
         "launcher_handler", "launcher_runtime", "launcher_settings", "launcher_sources")


def local_imports(path, known):
    found = set()
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if isinstance(node, ast.Import):
            names = [alias.name.split(".")[0] for alias in node.names]
        elif isinstance(node, ast.ImportFrom) and node.module and not node.level:
            names = [node.module.split(".")[0]]
        else:
            continue
        found.update(name for name in names if name in known)
    return found


class BuildDeploymentTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)

    def test_output_contains_exactly_the_required_files(self):
        output = build(self.root / "out")
        names = sorted(item.name for item in output.iterdir())
        self.assertEqual(names, sorted(set(POC_MODULES) | set(PROJECT_FILES)))
        self.assertEqual(len(names), len(POC_MODULES) + len(PROJECT_FILES))
        for name in POC_MODULES:
            self.assertEqual((output / name).read_bytes(), (POC / name).read_bytes())

    def test_output_has_no_tests_env_caches_settings_or_builder(self):
        output = build(self.root / "out")
        for item in output.rglob("*"):
            self.assertTrue(item.is_file(), item.name)
            self.assertFalse(item.name.startswith("test_") or item.name == "build_deployment.py", item.name)
            self.assertFalse(item.name.startswith(".env") or item.suffix == ".pyc", item.name)
            self.assertNotIn(item.name, {"local.settings.json", "sharepoint-settings.json"})
            self.assertNotIn("__pycache__", item.parts)

    def test_module_list_is_the_full_import_closure_of_the_entry_points(self):
        known = {path.stem for path in POC.glob("*.py")} | {name for name in ENTRY}
        wanted, todo = set(), list(ENTRY)
        while todo:
            name = todo.pop()
            path = PROJECT / f"{name}.py" if name in ENTRY else POC / f"{name}.py"
            for dependency in local_imports(path, known):
                if dependency not in wanted | set(ENTRY):
                    wanted.add(dependency)
                    todo.append(dependency)
        self.assertEqual(wanted, {name[:-3] for name in POC_MODULES})
        for name in ("enterprise_verifier", "enterprise_readers"):
            self.assertNotIn(f"{name}.py", POC_MODULES)  # not imported by the worker; keep the package minimal

    def test_requirements_use_the_apryse_index_without_a_key(self):
        lines = (PROJECT / "requirements.txt").read_text(encoding="utf-8").splitlines()
        self.assertEqual(lines[0], "--extra-index-url=https://pypi.apryse.com")
        for line in lines:
            self.assertIsNone(re.search(r"://[^/@\s]+@|token|password|key=", line, re.IGNORECASE), line)
        for package in ("azure-functions", "azure-identity", "azure-storage-blob", "azure-storage-queue",
                        "azure-data-tables", "apryse-sdk"):
            self.assertTrue(any(line.startswith(package) for line in lines), package)

    def test_shipped_text_files_contain_no_secret_values(self):
        output = build(self.root / "out")
        pattern = re.compile(r"(AccountKey|SharedAccessSignature|sig=|DefaultEndpointsProtocol|"
                             r"BEGIN (RSA |EC )?PRIVATE KEY)", re.IGNORECASE)
        for item in output.iterdir():
            self.assertIsNone(pattern.search(item.read_text(encoding="utf-8")), item.name)

    def test_refuses_existing_destination_and_missing_or_linked_sources(self):
        (self.root / "taken").mkdir()
        with self.assertRaises(FileExistsError):
            build(self.root / "taken")
        with mock.patch.object(build_deployment, "POC", self.root):
            with self.assertRaises(ValueError):
                build(self.root / "out")
        self.assertFalse((self.root / "out").exists())

    def test_optional_settings_force_managed_identity_and_reject_secrets(self):
        source = self.root / "settings.json"
        source.write_text(json.dumps({"site_url": "https://fictional.example/sites/x",
                                      "auth": {"method": "client_secret", "client_secret_env_var": "X"}}),
                          encoding="utf-8")
        output = build(self.root / "out", settings_path=source)
        written = json.loads((output / "sharepoint-settings.json").read_text(encoding="utf-8"))
        self.assertEqual(written["auth"], {"method": "managed_identity"})
        self.assertEqual(written["site_url"], "https://fictional.example/sites/x")
        source.write_text(json.dumps({"ai": {"client_secret": "fictional"}}), encoding="utf-8")
        with self.assertRaises(ValueError):
            build(self.root / "out2", settings_path=source)
        self.assertFalse((self.root / "out2").exists())


if __name__ == "__main__":
    unittest.main()
