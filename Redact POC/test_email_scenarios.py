import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import make_email_scenarios as scenarios
from email_reader import is_truncated, read_email, walk


class SyntheticScenarioTests(unittest.TestCase):
    def test_paired_formats_preserve_nested_content_and_limit(self):
        with tempfile.TemporaryDirectory() as tmp:
            output = Path(tmp) / "corpus"
            with patch.object(scenarios, "OUTPUT", output):
                scenarios.main()
            for name, messages in scenarios.SCENARIOS.items():
                for extension in (".eml", ".msg"):
                    with self.subTest(name=name, extension=extension):
                        mail = read_email(output / f"{name}{extension}")
                        parsed = list(walk(mail))
                        self.assertEqual(
                            [m["subject"] for m in parsed],
                            [subject for subject, _ in messages[:6]],
                        )
                        self.assertEqual(is_truncated(mail), len(messages) > 6)
                        self.assertIn(messages[min(len(messages), 6) - 1][1][:60],
                                      parsed[-1]["body"])

    def test_existing_output_is_not_overwritten(self):
        with tempfile.TemporaryDirectory() as tmp:
            output = Path(tmp)
            sentinel = output / "keep.txt"
            sentinel.write_text("keep", encoding="utf-8")
            with patch.object(scenarios, "OUTPUT", output):
                with self.assertRaises(FileExistsError):
                    scenarios.main()
            self.assertEqual(sentinel.read_text(encoding="utf-8"), "keep")


if __name__ == "__main__":
    unittest.main()
