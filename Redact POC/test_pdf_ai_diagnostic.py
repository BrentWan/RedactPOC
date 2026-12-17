import base64
import io
import json
import unittest
from unittest.mock import patch

from pypdf import PdfReader

import pdf_ai_diagnostic as diagnostic


def model_result(pages):
    return {"status": "completed", "output": [{"content": [{
        "type": "output_text", "text": json.dumps({"pages": pages}),
    }]}]}


class PdfDiagnosticTests(unittest.TestCase):
    def test_fixture_has_selectable_text_and_a_separate_image_only_page(self):
        pdf = PdfReader(io.BytesIO(diagnostic.fictional_pdf()))
        self.assertEqual(len(pdf.pages), 2)
        self.assertIn(diagnostic.EXPECTED[1][1], pdf.pages[0].extract_text())
        self.assertFalse(pdf.pages[1].extract_text().strip())
        images = pdf.pages[1]["/Resources"]["/XObject"].get_object()
        self.assertTrue(any(obj.get_object().get("/Subtype") == "/Image"
                            for obj in images.values()))

    def test_request_sends_pdf_inline_without_response_storage(self):
        response = model_result([])
        settings = {"ai": {"api_key_env_var": "PDF_TEST_KEY", "deployment": "test",
                           "responses_endpoint": "https://example.invalid/responses"}}
        with patch.dict("os.environ", {"PDF_TEST_KEY": "test"}), \
             patch("urllib.request.urlopen",
                   return_value=io.BytesIO(json.dumps(response).encode())) as send:
            diagnostic.request_transcription(settings, b"%PDF-test")
        payload = json.loads(send.call_args.args[0].data)
        self.assertFalse(payload["store"])
        item = payload["input"][0]["content"][0]
        self.assertEqual(item["type"], "input_file")
        self.assertEqual(base64.b64decode(item["file_data"].split(",", 1)[1]), b"%PDF-test")

    def test_missing_phrase_on_its_page_does_not_pass(self):
        pages = [{"page": 1, "text": " ".join(diagnostic.EXPECTED[1] + diagnostic.EXPECTED[2])},
                 {"page": 2, "text": diagnostic.EXPECTED[2][0]}]
        _, checks = diagnostic.evaluate(model_result(pages))
        self.assertTrue(all(found for _, found in checks[1]))
        self.assertFalse(checks[2][1][1])

    def test_incomplete_or_duplicate_pages_fail(self):
        with self.assertRaises(diagnostic.DiagnosticError):
            diagnostic.evaluate({"status": "incomplete", "output": []})
        with self.assertRaises(diagnostic.DiagnosticError):
            diagnostic.evaluate({"status": "completed", "output": [{"content": None}]})
        pages = [{"page": 1, "text": "a"}, {"page": 1, "text": "b"}]
        with self.assertRaises(diagnostic.DiagnosticError):
            diagnostic.evaluate(model_result(pages))


if __name__ == "__main__":
    unittest.main()
