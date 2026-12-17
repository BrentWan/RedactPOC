import contextlib
import io
from pathlib import Path
import tempfile
import unittest

from review_inventory import inventory, main
from unittest.mock import patch


class InventoryTests(unittest.TestCase):
    def test_exact_folder_match_inherits_and_other_files_require_review(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            flagged = root / "Service" / "Do Not Share" / "Nested"
            flagged.mkdir(parents=True)
            (flagged / "record.txt").write_text("synthetic", encoding="utf-8")
            similar = root / "Service" / "Do Not Share Later"
            similar.mkdir()
            (similar / "other.txt").write_text("synthetic", encoding="utf-8")

            report = inventory(root, ["do not share"])
            records = {record["path"]: record for record in report["records"]}
            self.assertEqual(records[str(flagged.relative_to(root))]["decision"], "review_exclusion")
            self.assertEqual(records[str((flagged / "record.txt").relative_to(root))]["decision"], "review_exclusion")
            self.assertEqual(records[str((similar / "other.txt").relative_to(root))]["decision"], "review_required")
            self.assertEqual((flagged / "record.txt").read_text(encoding="utf-8"), "synthetic")

    def test_limit_fails_instead_of_producing_partial_report(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            (root / "one.txt").touch()
            (root / "two.txt").touch()
            with self.assertRaisesRegex(ValueError, "limit exceeded"):
                inventory(root, ["Do Not Share"], limit=1)

    def test_invalid_rule_and_missing_directory_fail(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            with self.assertRaisesRegex(ValueError, "single"):
                inventory(root, ["folder\\child"])
            with self.assertRaisesRegex(ValueError, "does not exist"):
                inventory(root / "missing", ["Do Not Share"])

    def test_junction_is_rejected(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            (root / "linked").mkdir()
            with patch("review_inventory.os.path.isjunction", side_effect=lambda path: Path(path).name == "linked"):
                with self.assertRaisesRegex(ValueError, "junctions"):
                    inventory(root, ["Do Not Share"])

    def test_cli_failure_has_no_report(self):
        with contextlib.redirect_stdout(io.StringIO()) as output:
            with contextlib.redirect_stderr(io.StringIO()):
                with patch("sys.argv", ["review_inventory.py", "missing", "--flag-folder", "Do Not Share"]):
                    self.assertEqual(main(), 1)
            self.assertEqual(output.getvalue(), "")


if __name__ == "__main__":
    unittest.main()
