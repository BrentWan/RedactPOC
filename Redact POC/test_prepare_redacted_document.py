import io
import hashlib
import unittest
from email.message import EmailMessage
from unittest.mock import Mock, patch

from docx import Document
from openpyxl import Workbook, load_workbook
from pypdf import PdfReader
from reportlab.pdfgen import canvas

from extract_content import IncompleteContent
from prepare_redacted_document import prepare_redacted_document
from process_ai_document import process_ai_document
from redact_working_copy import redact
from reset_poc import ResetError
from test_run_poc import LISTS, RULES
from test_stage_documents import COLUMNS, LIBRARIES as BASE_LIBRARIES, SOURCE as BASE_SOURCE, FakeAudit, FakeGraph
from test_word_image_assessment import replace_part, word_with_emf, word_with_image
from test_word_cid_image import word_with_cid_link
from test_word_name_context import word_with_names
from word_image_assessment import extract_word_for_assessment, word_media_bytes
from test_excel_image_assessment import workbook_with_image
from test_powerpoint_document import powerpoint_fixture


LIBRARIES = {**BASE_LIBRARIES, "ai_to_review": {"drive_id": "queue-drive", "list_id": "queue-list"}}
WORKING_COLUMNS = {"ai_to_review": {"main_server_id": "SourceID", "source_message_id": "MessageID"}}
QUEUED = {"status": "queued_for_ai", "drive_item_id": "queued", "audit_item_id": "audit-id"}
EVALUATION = {"outcome": "ready_after_redaction", "names_to_redact": ["jane example"],
              "drive_item_id": "queued", "working_etag": "queue-version", "audit_item_id": "audit-id",
              "reason": "A listed person was identified"}
SETTINGS = {"email": {"max_embedded_depth": 5}}


def make_pdf(text):
    stream = io.BytesIO()
    pdf = canvas.Canvas(stream)
    pdf.drawString(72, 720, text)
    pdf.save()
    return stream.getvalue()


class PrepareTests(unittest.TestCase):
    def setUp(self):
        self.source = {**BASE_SOURCE, "name": "example.txt"}
        self.graph = FakeGraph(self.source)
        self.audit = FakeAudit()
        self.audit.pending = {"audit-id": 42}
        self.data = b"Jane Example attended."
        self.downloader = Mock()
        self.original = {"id": "file", "name": self.source["name"], "eTag": "file-version",
                         "size": len(self.data), "file": {"hashes": {"quickXorHash": "hash"}}}
        self.working = {"id": "queued", "name": self.source["name"], "eTag": "queue-version",
                        "size": len(self.data), "file": {"hashes": {"quickXorHash": "hash"}},
                        "parentReference": {"driveId": "queue-drive"}}

    def prepare(self, evaluation=EVALUATION):
        self.downloader.download.return_value = self.data
        request = self.graph.request

        def graph_request(path, **kwargs):
            if "/listItem?" in path:
                return {"fields": {"SourceID": 42, "MessageID": None}}
            return request(path, **kwargs)

        def item(*args):
            return (self.original if args[1] == "source-drive" else self.working).copy()

        with patch.object(self.graph, "request", side_effect=graph_request), \
             patch("prepare_redacted_document._item", side_effect=item):
            return prepare_redacted_document(self.graph, self.downloader, self.audit, "site", LIBRARIES,
                                             COLUMNS, WORKING_COLUMNS, SETTINGS, self.source,
                                             QUEUED, evaluation)

    def test_prepares_text_without_writes_or_exposing_content_in_repr(self):
        result = self.prepare()
        self.assertEqual(result.content, b"[REDACTED] attended.")
        self.assertNotIn("REDACTED", repr(result))
        self.assertNotIn("Jane", repr(result))
        self.assertEqual(self.data, b"Jane Example attended.")
        self.assertFalse(any(call[1] != "GET" for call in self.graph.calls))
        self.assertEqual(self.audit.finished, [])

    def test_word_split_runs_are_redacted_and_reextracted(self):
        self.source["name"] = "example.docx"
        self.original["name"] = self.working["name"] = self.source["name"]
        document = Document()
        paragraph = document.add_paragraph()
        paragraph.add_run("Jane ")
        paragraph.add_run("Example attended")
        stream = io.BytesIO()
        document.save(stream)
        self.data = stream.getvalue()
        self.original["size"] = self.working["size"] = len(self.data)
        result = self.prepare()
        self.assertEqual(Document(io.BytesIO(result.content)).paragraphs[0].text, "[REDACTED] attended")

    def test_word_redacts_full_and_contextually_identified_first_names(self):
        self.source["name"] = "example.docx"
        self.original["name"] = self.working["name"] = self.source["name"]
        self.data = word_with_names(["Jane ", "Example attended."], ["Ja", "ne spoke."])
        self.original["size"] = self.working["size"] = len(self.data)
        evaluation = {**EVALUATION, "names_to_redact": ["jane", "jane example"]}
        result = self.prepare(evaluation)
        paragraphs = [p.text for p in Document(io.BytesIO(result.content)).paragraphs]
        self.assertEqual(paragraphs, ["[REDACTED] attended.", "[REDACTED] spoke."])

    def test_workbook_formula_ignore_policy_is_used_during_preparation(self):
        self.source["name"] = "example.xlsx"
        self.original["name"] = self.working["name"] = self.source["name"]
        workbook = Workbook()
        workbook.active["A1"] = "Jane Example attended"
        workbook.active["A2"] = '="Jane Example"'
        stream = io.BytesIO()
        workbook.save(stream)
        workbook.close()
        self.data = stream.getvalue()
        self.original["size"] = self.working["size"] = len(self.data)
        with patch("test_prepare_redacted_document.SETTINGS",
                   {**SETTINGS, "excel": {"ignore_formulas": True}}):
            output = self.prepare().content
        result = load_workbook(io.BytesIO(output), data_only=False)
        try:
            self.assertEqual(result.active["A1"].value, "[REDACTED] attended")
            self.assertEqual(result.active["A2"].value, '="[REDACTED]"')
            self.assertEqual(result.active["A2"].data_type, "s")
        finally:
            result.close()

    def test_redacts_word_text_only_after_matching_image_assessment(self):
        self.source["name"] = "example.docx"
        self.original["name"] = self.working["name"] = self.source["name"]
        self.data = word_with_image("Jane Example attended")
        self.original["size"] = self.working["size"] = len(self.data)
        evaluation = {**EVALUATION, "assessed_word_sha256": hashlib.sha256(self.data).hexdigest()}
        result = self.prepare(evaluation)
        text, images = extract_word_for_assessment(result.content)
        self.assertIn("[REDACTED] attended", text)
        self.assertEqual(images, extract_word_for_assessment(self.data)[1])
        with self.assertRaisesRegex(ResetError, "does not match"):
            self.prepare({**evaluation, "assessed_word_sha256": "0" * 64})
        with self.assertRaises(IncompleteContent):
            self.prepare()

    def test_cid_link_removal_is_bound_to_source_and_preserves_images(self):
        self.source["name"] = "example.docx"
        self.original["name"] = self.working["name"] = self.source["name"]
        self.data = word_with_cid_link("Jane Example attended.")
        self.original["size"] = self.working["size"] = len(self.data)
        evaluation = {**EVALUATION, "outcome": "ready", "names_to_redact": [],
                      "remove_word_cid_links": True,
                      "assessed_word_sha256": hashlib.sha256(self.data).hexdigest()}
        result = self.prepare(evaluation)
        self.assertIn("Jane Example", extract_word_for_assessment(result.content)[0])
        self.assertEqual(word_media_bytes(result.content), word_media_bytes(self.data))
        with self.assertRaisesRegex(ResetError, "does not match"):
            self.prepare({**evaluation, "assessed_word_sha256": "0" * 64})
        with self.assertRaisesRegex(ResetError, "requires a verified"):
            self.prepare({key: value for key, value in evaluation.items() if key != "assessed_word_sha256"})
        redacted = self.prepare({**evaluation, "outcome": "ready_after_redaction",
                                 "names_to_redact": ["jane example"]})
        self.assertIn("[REDACTED]", extract_word_for_assessment(redacted.content)[0])

    def test_excel_logo_is_preserved_only_after_matching_image_assessment(self):
        from extract_content import extract_document_for_assessment
        from word_image_assessment import office_media_bytes

        self.source["name"] = "example.xlsx"
        self.original["name"] = self.working["name"] = self.source["name"]
        self.data = workbook_with_image("Jane Example attended.")
        self.original["size"] = self.working["size"] = len(self.data)
        evaluation = {**EVALUATION, "assessed_images_sha256": hashlib.sha256(self.data).hexdigest()}
        result = self.prepare(evaluation)
        text, _ = extract_document_for_assessment(self.source["name"], result.content, assessment_images=[])
        self.assertIn("[REDACTED] attended.", text)
        self.assertEqual(office_media_bytes(result.content, "xl"), office_media_bytes(self.data, "xl"))
        with self.assertRaisesRegex(ResetError, "does not match"):
            self.prepare({**evaluation, "assessed_images_sha256": "0" * 64})
        with self.assertRaises(IncompleteContent):
            self.prepare()

    def test_powerpoint_sanitization_and_images_are_bound_to_assessed_source(self):
        from extract_content import extract_bytes
        from word_image_assessment import office_media_bytes

        self.source["name"] = "example.pptx"
        self.original["name"] = self.working["name"] = self.source["name"]
        self.data = powerpoint_fixture(image=True, private_parts=True)
        self.original["size"] = self.working["size"] = len(self.data)
        digest = hashlib.sha256(self.data).hexdigest()
        evaluation = {**EVALUATION, "outcome": "ready", "names_to_redact": [],
                      "sanitize_powerpoint": True, "assessed_powerpoint_sha256": digest,
                      "assessed_images_sha256": digest}
        clean = self.prepare(evaluation).content
        self.assertIn("Jane Example", extract_bytes(self.source["name"], clean, assessment_images=[]))
        self.assertEqual(office_media_bytes(clean, "ppt"), office_media_bytes(self.data, "ppt"))
        with self.assertRaisesRegex(ResetError, "PowerPoint assessment does not match"):
            self.prepare({**evaluation, "assessed_powerpoint_sha256": "0" * 64})
        with self.assertRaisesRegex(ResetError, "image assessment does not match"):
            self.prepare({**evaluation, "assessed_images_sha256": "0" * 64})
        redacted = self.prepare({**evaluation, "outcome": "ready_after_redaction",
                                 "names_to_redact": ["jane example"]}).content
        self.assertIn("[REDACTED]", extract_bytes(self.source["name"], redacted, assessment_images=[]))
        self.assertEqual(office_media_bytes(redacted, "ppt"), office_media_bytes(self.data, "ppt"))

    def test_file_backed_email_with_assessed_office_images_is_redacted(self):
        from extract_content import extract_bytes

        self.source["name"] = "example.eml"
        self.original["name"] = self.working["name"] = self.source["name"]
        message = EmailMessage()
        message.set_content("Jane Example attended.")
        message.add_attachment(workbook_with_image("Jane Example attended."),
                               maintype="application", subtype="octet-stream", filename="totals.xlsx")
        self.data = message.as_bytes()
        self.original["size"] = self.working["size"] = len(self.data)
        evaluation = {**EVALUATION, "assessed_images_sha256": hashlib.sha256(self.data).hexdigest()}
        result = self.prepare(evaluation)
        images = []
        text = extract_bytes(self.source["name"], result.content, assessment_images=images)
        self.assertIn("[REDACTED] attended.", text)
        self.assertNotIn("Jane Example", text)
        self.assertEqual(len(images), 1)

    def test_redacts_word_while_preserving_original_emf_bytes(self):
        self.source["name"] = "example.docx"
        self.original["name"] = self.working["name"] = self.source["name"]
        self.data = word_with_emf("Jane Example attended")
        self.original["size"] = self.working["size"] = len(self.data)
        evaluation = {**EVALUATION, "assessed_word_sha256": hashlib.sha256(self.data).hexdigest()}
        result = self.prepare(evaluation)
        self.assertIn("[REDACTED] attended", extract_word_for_assessment(result.content)[0])
        self.assertEqual(word_media_bytes(result.content), word_media_bytes(self.data))

    def test_rejects_emf_byte_change_even_when_assessment_image_is_identical(self):
        self.source["name"] = "example.docx"
        self.original["name"] = self.working["name"] = self.source["name"]
        self.data = word_with_emf("Jane Example attended")
        self.original["size"] = self.working["size"] = len(self.data)
        evaluation = {**EVALUATION, "assessed_word_sha256": hashlib.sha256(self.data).hexdigest()}
        output = redact(self.source["name"], self.data, evaluation["names_to_redact"],
                        allow_word_images=True)
        def alter_reserved_pixel(data):
            altered = bytearray(data)
            altered[108 + 120 + 3] ^= 1
            return bytes(altered)
        altered = replace_part(output, "word/media/image1.emf", alter_reserved_pixel)
        self.assertEqual(extract_word_for_assessment(output)[1], extract_word_for_assessment(altered)[1])
        with patch("prepare_redacted_document.redact", return_value=altered), \
             self.assertRaisesRegex(IncompleteContent, "images changed"):
            self.prepare(evaluation)

    def test_name_in_path_is_held_without_download(self):
        self.source["folders"] = ("Jane Example",)
        self.graph.folder = self.source["folders"]
        with self.assertRaisesRegex(IncompleteContent, "source path"):
            self.prepare()
        self.downloader.download.assert_not_called()

    def test_unsupported_format_is_not_prepared(self):
        self.source["name"] = "example.bin"
        self.original["name"] = self.working["name"] = self.source["name"]
        with self.assertRaisesRegex(IncompleteContent, "not supported"):
            self.prepare()

    def test_pdf_redaction_uses_original_pdf_and_preserves_layout(self):
        self.source["name"] = "example.pdf"
        self.original["name"] = self.working["name"] = self.source["name"]
        self.data = make_pdf("Jane Example attended the review.")
        self.original["size"] = self.working["size"] = len(self.data)
        evaluation = {**EVALUATION, "pdf_transcription": "Jane Example attended the review."}
        redacted = make_pdf("[REDACTED] attended the review.")
        with patch("prepare_redacted_document.redact_pdf", return_value=redacted) as redact:
            result = self.prepare(evaluation)
        extracted = "\n".join(page.extract_text() or ""
                              for page in PdfReader(io.BytesIO(result.content)).pages)
        self.assertNotIn("Jane", extracted)
        self.assertIn("[REDACTED] attended the review.", extracted)
        redact.assert_called_once_with(self.data, ["jane example"])
        self.downloader.download.assert_called_once_with("queue-drive", "queued", len(self.data))
        self.assertEqual(self.audit.finished, [])

    def test_pdf_name_missing_from_transcription_is_held_before_download(self):
        self.source["name"] = "example.pdf"
        self.original["name"] = self.working["name"] = self.source["name"]
        evaluation = {**EVALUATION, "pdf_transcription": "No listed person appears here."}
        with self.assertRaisesRegex(IncompleteContent, "missing from the PDF transcription"):
            self.prepare(evaluation)
        self.downloader.download.assert_not_called()

    def test_pdf_without_assessment_transcription_is_not_prepared(self):
        self.source["name"] = "example.pdf"
        self.original["name"] = self.working["name"] = self.source["name"]
        with self.assertRaisesRegex(ResetError, "transcription from assessment"):
            self.prepare()

    def test_changed_copy_during_redaction_is_rejected(self):
        def download(*_):
            self.working["eTag"] = "changed"
            return self.data
        self.downloader.download.side_effect = download
        with self.assertRaisesRegex(ResetError, "changed during redaction"):
            self.prepare()

    def test_changed_evaluation_or_copy_is_rejected_before_download(self):
        self.working["eTag"] = "changed"
        with self.assertRaisesRegex(ResetError, "assessed source version"):
            self.prepare()
        self.downloader.download.assert_not_called()

    def test_process_prepares_redaction_but_does_not_finalize(self):
        request = self.graph.request
        self.downloader.download.return_value = self.data

        def graph_request(path, **kwargs):
            if "/listItem?" in path:
                return {"fields": {"SourceID": 42, "MessageID": None}}
            return request(path, **kwargs)

        def item(*args):
            return (self.original if args[1] == "source-drive" else self.working).copy()

        with patch.object(self.graph, "request", side_effect=graph_request), \
             patch("prepare_redacted_document._item", side_effect=item), \
             patch("process_ai_document.evaluate_staged_document", return_value=EVALUATION), \
             patch("process_ai_document.save_redacted_document",
                   return_value={"status": "awaiting_final_verification", "drive_item_id": "output"}) as save:
            result = process_ai_document(self.graph, None, self.downloader, self.audit, "site", LIBRARIES,
                                         COLUMNS, WORKING_COLUMNS, SETTINGS, RULES, LISTS, self.source, QUEUED,
                                         uploader=Mock(), label_policy={"required": False})
        self.assertEqual(result["status"], "awaiting_final_verification")
        self.assertEqual(save.call_args.args[-1].content, b"[REDACTED] attended.")
        self.assertEqual(self.audit.finished, [])
        self.assertFalse(any(call[1] != "GET" for call in self.graph.calls))


if __name__ == "__main__":
    unittest.main()
