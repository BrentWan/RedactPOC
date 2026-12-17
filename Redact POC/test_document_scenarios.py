import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from docx import Document
from openpyxl import load_workbook

import make_document_scenarios as scenarios
from extract_content import extract_bytes
from redact_working_copy import redact


class DocumentScenarioTests(unittest.TestCase):
    def test_examples_are_readable_and_include_nonvisible_content(self):
        with tempfile.TemporaryDirectory() as tmp:
            output = Path(tmp) / "corpus"
            with patch.object(scenarios, "OUTPUT", output):
                scenarios.main()
            self.assertEqual(len(list(output.glob("*.docx"))), 3)
            self.assertEqual(len(list(output.glob("*.xlsx"))), 2)

            resident = Document(output / "01 - Resident support review.docx")
            text = " ".join(p.text for p in resident.paragraphs)
            self.assertIn("April Dunning", text)
            self.assertIn("dizzy", text)
            self.assertGreater(len(text.split()), 180)
            self.assertTrue(resident.tables)

            rota = load_workbook(output / "04 - Staff rota with historical sheet.xlsx")
            try:
                self.assertEqual(rota["Previous staffing"].sheet_state, "hidden")
                self.assertEqual(rota["Previous staffing"]["B2"].value, "James Joe")
            finally:
                rota.close()

            reviews = load_workbook(output / "05 - Resident review log.xlsx")
            try:
                self.assertEqual(reviews["Review log"]["B2"].value, "April Dunning")
                self.assertEqual(reviews["Review log"]["C3"].value, "Health")
                self.assertEqual(reviews["Summary"]["B2"].data_type, "f")
            finally:
                reviews.close()

    def test_existing_directory_is_not_overwritten(self):
        with tempfile.TemporaryDirectory() as tmp:
            output = Path(tmp)
            sentinel = output / "keep.txt"
            sentinel.write_text("keep", encoding="utf-8")
            with patch.object(scenarios, "OUTPUT", output):
                with self.assertRaises(FileExistsError):
                    scenarios.main()
            self.assertEqual(sentinel.read_text(encoding="utf-8"), "keep")

    def test_both_fictional_excel_scenarios_can_be_redacted(self):
        with tempfile.TemporaryDirectory() as tmp:
            output = Path(tmp) / "corpus"
            with patch.object(scenarios, "OUTPUT", output):
                scenarios.main()
            for name, person in (("04 - Staff rota with historical sheet.xlsx", "James Joe"),
                                 ("05 - Resident review log.xlsx", "April Dunning")):
                with self.subTest(name=name):
                    result = redact(name, (output / name).read_bytes(), [person])
                    self.assertNotIn(person.casefold(), extract_bytes(name, result).casefold())


if __name__ == "__main__":
    unittest.main()
