import io
import unittest

from docx import Document

from extract_content import IncompleteContent
from test_run_poc import LISTS, RULES
from word_name_context import validate_word_name_context, word_name_candidates


def word_with_names(*paragraphs):
    document = Document()
    for parts in paragraphs:
        paragraph = document.add_paragraph()
        for part in parts:
            paragraph.add_run(part)
    stream = io.BytesIO()
    document.save(stream)
    return stream.getvalue()


class WordNameContextTests(unittest.TestCase):
    def test_detects_standalone_first_name_across_word_runs(self):
        data = word_with_names(["Jane ", "Example attended."], ["Ja", "ne spoke."])
        candidates, text = word_name_candidates(data, RULES, LISTS)
        self.assertEqual(candidates, [{"first_name": "jane", "reference_people": ["jane example"]}])
        self.assertIn("Jane spoke.", text)

    def test_full_name_alone_does_not_require_context(self):
        data = word_with_names(["Jane Example attended."])
        candidates, _ = word_name_candidates(data, RULES, LISTS)
        self.assertEqual(candidates, [])

    def test_context_results_are_validated_and_uncertainty_holds(self):
        candidates = [{"first_name": "jane", "reference_people": ["jane example"]}]
        self.assertEqual(validate_word_name_context(candidates, [
            {"first_name": "jane", "assessment": "all_target"}], ["jane example"]), ["jane"])
        self.assertEqual(validate_word_name_context(candidates, [
            {"first_name": "jane", "assessment": "all_other"}], ["jane example"]), [])
        for result in ([], [{"first_name": "jane", "assessment": "uncertain"}],
                       [{"first_name": "jane", "assessment": []}]):
            with self.subTest(result=result), self.assertRaises(IncompleteContent):
                validate_word_name_context(candidates, result, ["jane example"])


if __name__ == "__main__":
    unittest.main()
