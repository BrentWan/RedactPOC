import base64
import json
import hashlib
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from contextlib import nullcontext
from email.message import EmailMessage
from email import policy
from email.parser import BytesParser
from io import BytesIO, StringIO
from pathlib import Path
from unittest.mock import Mock, patch

from docx import Document
from openpyxl import Workbook

from audit_log import AuditLog
from extract_content import FormulaReport, IncompleteContent, MAX_BYTES, extract_bytes
from make_email_scenarios import build_msg
from redact_email import redact_email
from reset_poc import ResetError
from run_email import (MailMime, check_message, checked_copy, complete_email, main, move_email_copy,
                       process_email, save_redacted_email, mark_email_processing, mark_email_processed)
from run_poc import PocError, classify
from test_audit_log import FakeGraph as AuditGraph, SETTINGS as AUDIT_SETTINGS
from test_estimate_ai_cost import MODEL, SETTINGS as AI_SETTINGS, USAGE
from test_run_poc import EMPTY_EXISTING, LISTS, RULES, model_response_facts
from test_excel_image_assessment import workbook_with_image
from test_word_image_assessment import word_with_image


SOURCE = {"message_id": "immutable-message", "change_key": "version",
          "folder_id": "folder-id", "folders": ("Subfolder",)}
SETTINGS = {**AI_SETTINGS, "email": {"shared_mailbox": "test@example.invalid", "max_embedded_depth": 5}}
LIBRARIES = {key: {"drive_id": key, "list_id": key}
             for key in ("processing", "ai_to_review", "uncertain", "to_be_checked")}


def eml(*, attachment=False):
    message = EmailMessage()
    message["Subject"] = "Example"
    message["From"] = "example@example.invalid"
    message["To"] = "recipient@example.invalid"
    message.set_content("A routine project report.")
    if attachment:
        message.add_attachment(b"image", maintype="image", subtype="png", filename="image.png")
    return message.as_bytes()


class EmailExtractionTests(unittest.TestCase):
    def test_formula_attachment_is_inspected_and_redacted_as_text(self):
        book = Workbook()
        book.active["A1"] = '="Jane Example"'
        output = BytesIO()
        book.save(output)
        book.close()
        message = EmailMessage()
        message["Subject"] = "Example"
        message.set_content("See attached.")
        message.add_attachment(output.getvalue(), maintype="application",
                               subtype="octet-stream",
                               filename="report.xlsx")
        data = message.as_bytes()
        report = FormulaReport()
        text = extract_bytes("email.eml", data, formula_report=report, inspect_formulas=True)
        self.assertIn('="Jane Example"', text)
        self.assertTrue(report.formulas_present)
        redacted = redact_email(data, ["Jane Example"], (), 5, ignore_excel_formulas=True)
        parsed = BytesParser(policy=policy.default).parsebytes(redacted)
        attachment = next(parsed.iter_attachments()).get_payload(decode=True)
        from openpyxl import load_workbook
        result = load_workbook(BytesIO(attachment), data_only=False)
        try:
            self.assertEqual(result.active["A1"].value, '="[REDACTED]"')
            self.assertEqual(result.active["A1"].data_type, "s")
        finally:
            result.close()

    def test_html_body_and_attributes_are_read_with_plain_alternative(self):
        message = EmailMessage()
        message["Subject"] = "Example"
        message.set_content("The plain version.")
        message.add_alternative(
            '<html><body><p>Jane <b>Example</b> attended.</p>'
            '<a title="Other details" href="https://example.invalid/">Read more</a>'
            '</body></html>', subtype="html")
        text = extract_bytes("email.eml", message.as_bytes())
        self.assertIn("The plain version.", text)
        self.assertIn("Jane Example attended.", text)
        self.assertIn("Other details", text)
        self.assertIn("https://example.invalid/", text)

    def test_html_with_unread_image_or_active_content_is_held(self):
        for html in ('<p>Hello</p><img src="cid:image1">',
                     '<p>Hello</p><script>doSomething()</script>',
                     '<p style="background:url(example.png)">Hello</p>'):
            with self.subTest(html=html):
                message = EmailMessage()
                message.set_content(html, subtype="html")
                with self.assertRaisesRegex(IncompleteContent, "HTML"):
                    extract_bytes("email.eml", message.as_bytes())

    def test_malformed_html_transfer_encoding_is_held(self):
        message = (b"Content-Type: text/html; charset=utf-8\r\n"
                   b"Content-Transfer-Encoding: base64\r\n\r\n"
                   b"PHA+SGVsbG88L3A+!!!!")
        with self.assertRaisesRegex(IncompleteContent, "malformed"):
            extract_bytes("email.eml", message)

    def test_attachment_filename_is_included_in_assessment(self):
        message = EmailMessage()
        message.set_content("The attachment is enclosed.")
        message.add_attachment(b"Text.", maintype="text", subtype="plain",
                               filename="Jane Example.txt")
        self.assertIn("Jane Example", extract_bytes("email.eml", message.as_bytes()))
        with self.assertRaisesRegex(IncompleteContent, "header"):
            redact_email(message.as_bytes(), ["Jane Example"], (), 5)

    def test_five_embedded_messages_are_allowed_but_six_are_held(self):
        def nested(count):
            current = EmailMessage()
            current.set_content("Innermost message")
            for number in range(count):
                outer = EmailMessage()
                outer.set_content(f"Level {number}")
                outer.add_alternative("<p>HTML alternative</p>", subtype="html")
                outer.add_attachment(current)
                current = outer
            return current.as_bytes()

        self.assertIn("Innermost message", extract_bytes("email.eml", nested(5), 5))
        with self.assertRaisesRegex(IncompleteContent, "depth"):
            extract_bytes("email.eml", nested(6), 5)

    def test_attached_msg_is_read_and_counts_towards_nesting_limit(self):
        def email_with_msg(path, count):
            build_msg([(f"Message {i}", f"Body {i}") for i in range(count)]).save(path)
            outer = EmailMessage()
            outer.set_content("Attached message.")
            outer.add_attachment(path.read_bytes(), maintype="application", subtype="vnd.ms-outlook",
                                 filename="attached.msg")
            return outer.as_bytes()

        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "attached.msg"
            self.assertIn("Body 4", extract_bytes("email.eml", email_with_msg(path, 5), 5))
            with self.assertRaisesRegex(IncompleteContent, "depth"):
                extract_bytes("email.eml", email_with_msg(path, 6), 5)


class EmailRedactionTests(unittest.TestCase):
    def test_assessed_office_attachment_images_survive_email_redaction(self):
        message = EmailMessage()
        message["Subject"] = "Attached notes"
        message.set_content("Jane Example attended.")
        for name, data in (("totals.xlsx", workbook_with_image("Jane Example attended.")),
                           ("notes.docx", word_with_image("Jane Example attended."))):
            message.add_attachment(data, maintype="application", subtype="octet-stream", filename=name)
        original = message.as_bytes()
        digest = hashlib.sha256(original).hexdigest()
        output = redact_email(original, ["Jane Example"], (), 5, assessed_images_sha256=digest)
        before, after = [], []
        extract_bytes("email.eml", original, assessment_images=before)
        text = extract_bytes("email.eml", output, assessment_images=after)
        self.assertNotIn("Jane Example", text)
        self.assertIn("[REDACTED] attended.", text)
        self.assertEqual(len(after), 2)
        self.assertEqual(before, after)
        with self.assertRaisesRegex(IncompleteContent, "does not match"):
            redact_email(original, ["Jane Example"], (), 5, assessed_images_sha256="0" * 64)
        with self.assertRaises(IncompleteContent):
            redact_email(original, ["Jane Example"], (), 5)

    def test_base64_body_is_redacted_and_headers_are_preserved(self):
        headers = (b"Subject: An update\r\nContent-Type: text/plain; charset=utf-8\r\n"
                   b"Content-Transfer-Encoding: base64")
        original = headers + b"\r\n\r\n" + base64.encodebytes("Jane Example attended.".encode())
        output = redact_email(original, ["Jane Example"], (), 5)
        self.assertTrue(output.startswith(headers + b"\r\n\r\n"))
        self.assertIn("[REDACTED] attended.", extract_bytes("email.eml", output))
        self.assertIn(b"SmFuZSBFeGFtcGxl", original)

    def test_name_in_header_folder_or_signed_email_is_held(self):
        message = EmailMessage()
        message["Subject"] = "Jane Example"
        message.set_content("Jane Example attended.")
        with self.assertRaisesRegex(IncompleteContent, "header"):
            redact_email(message.as_bytes(), ["Jane Example"], (), 5)
        message.replace_header("Subject", "Example")
        with self.assertRaisesRegex(IncompleteContent, "folder"):
            redact_email(message.as_bytes(), ["Jane Example"], ("Jane Example",), 5)
        message["DKIM-Signature"] = "example"
        with self.assertRaisesRegex(IncompleteContent, "Signed"):
            redact_email(message.as_bytes(), ["Jane Example"], (), 5)

    def test_multipart_and_text_attachment_are_redacted(self):
        message = EmailMessage()
        message.set_content("Jane Example attended.")
        message.add_attachment(b"Jane Example also appears here.", maintype="text",
                               subtype="plain", filename="note.txt")
        output = redact_email(message.as_bytes(), ["Jane Example"], (), 5)
        parsed = BytesParser(policy=policy.default).parsebytes(output)
        self.assertIn("[REDACTED] attended.", parsed.get_body(preferencelist=("plain",)).get_content())
        self.assertEqual(next(parsed.iter_attachments()).get_payload(decode=True),
                         b"[REDACTED] also appears here.")
        self.assertNotIn("Jane Example", extract_bytes("email.eml", output))

    def test_html_alternatives_and_split_names_are_redacted(self):
        message = EmailMessage()
        message.set_content("Jane Example attended.")
        message.add_alternative(
            '<p>Jane <b>Example</b> attended.</p><p title="Jane Example">More.</p>',
            subtype="html")
        output = redact_email(message.as_bytes(), ["Jane Example"], (), 5)
        parsed = BytesParser(policy=policy.default).parsebytes(output)
        self.assertIn("[REDACTED]", parsed.get_body(preferencelist=("plain",)).get_content())
        html = parsed.get_body(preferencelist=("html",)).get_content()
        self.assertIn("[REDACTED]", html)
        self.assertIn("<b>", html)
        self.assertNotIn("Jane Example", extract_bytes("email.eml", output))

    def test_nested_email_is_redacted_and_header_name_is_held(self):
        inner = EmailMessage()
        inner["Subject"] = "Discussion"
        inner.set_content("Jane Example attended.")
        outer = EmailMessage()
        outer.set_content("Please see the attached message.")
        outer.add_attachment(inner)
        output = redact_email(outer.as_bytes(), ["Jane Example"], (), 5)
        self.assertIn("[REDACTED] attended.", extract_bytes("email.eml", output))
        inner.replace_header("Subject", "Jane Example")
        outer = EmailMessage()
        outer.set_content("Please see the attached message.")
        outer.add_attachment(inner)
        with self.assertRaisesRegex(IncompleteContent, "header"):
            redact_email(outer.as_bytes(), ["Jane Example"], (), 5)

    def test_word_and_excel_attachments_are_redacted(self):
        word = Document()
        word.add_paragraph("Jane Example attended.")
        word_bytes = BytesIO()
        word.save(word_bytes)
        workbook = Workbook()
        workbook.active["A1"] = "Jane Example contributed."
        excel_bytes = BytesIO()
        workbook.save(excel_bytes)
        workbook.close()
        message = EmailMessage()
        message.set_content("See the attached documents.")
        message.add_attachment(word_bytes.getvalue(), maintype="application", subtype="octet-stream",
                               filename="notes.docx")
        message.add_attachment(excel_bytes.getvalue(), maintype="application", subtype="octet-stream",
                               filename="notes.xlsx")
        output = redact_email(message.as_bytes(), ["Jane Example"], (), 5)
        attachments = list(BytesParser(policy=policy.default).parsebytes(output).iter_attachments())
        for attachment in attachments:
            text = extract_bytes(attachment.get_filename(), attachment.get_payload(decode=True))
            self.assertNotIn("Jane Example", text)
            self.assertIn("[REDACTED]", text)

    def test_five_nested_messages_redact_but_six_are_held(self):
        message = EmailMessage()
        message.set_content("Jane Example attended.")
        for _ in range(5):
            outer = EmailMessage()
            outer.set_content("Previous message attached.")
            outer.add_attachment(message)
            message = outer
        output = redact_email(message.as_bytes(), ["Jane Example"], (), 5)
        self.assertIn("[REDACTED] attended.", extract_bytes("email.eml", output))
        outer = EmailMessage()
        outer.set_content("One more.")
        outer.add_attachment(message)
        with self.assertRaisesRegex(IncompleteContent, "depth"):
            redact_email(outer.as_bytes(), ["Jane Example"], (), 5)

    def test_missing_name_and_invalid_base64_are_held(self):
        with self.assertRaisesRegex(IncompleteContent, "could not be removed"):
            redact_email(eml(), ["Jane Example"], (), 5)
        malformed = (b"Content-Type: text/plain; charset=utf-8\r\n"
                     b"Content-Transfer-Encoding: base64\r\n\r\n!!!!")
        with self.assertRaises(IncompleteContent):
            redact_email(malformed, ["Jane Example"], (), 5)
        malformed = (b"Content-Type: text/plain; charset=utf-8\r\n"
                     b"Content-Transfer-Encoding: quoted-printable\r\n\r\nJane Example=QX")
        with self.assertRaisesRegex(IncompleteContent, "quoted-printable"):
            redact_email(malformed, ["Jane Example"], (), 5)

    def test_body_separator_does_not_override_earlier_lf_header_separator(self):
        original = (b"Content-Type: text/plain; charset=utf-8\n\n"
                    b"Jane Example attended.\r\n\r\nAnother paragraph.")
        output = redact_email(original, ["Jane Example"], (), 5)
        self.assertIn("[REDACTED] attended.", extract_bytes("email.eml", output))
        self.assertNotIn(b"Jane Example", output)


class EmailCategoryTests(unittest.TestCase):
    def test_processing_category_rejects_an_existing_redact_prefix(self):
        graph = Mock()
        graph.request.return_value = {
            "id": SOURCE["message_id"], "parentFolderId": SOURCE["folder_id"],
            "changeKey": SOURCE["change_key"], "categories": ["Important", "REDACT custom"],
            "@odata.etag": 'W/"old"',
        }
        with self.assertRaisesRegex(ResetError, "changed"):
            mark_email_processing(graph, SETTINGS, SOURCE)
        self.assertEqual(graph.request.call_count, 1)

    def test_processing_category_preserves_existing_and_refreshes_version(self):
        graph = Mock()
        before = {"id": SOURCE["message_id"], "parentFolderId": SOURCE["folder_id"],
                  "changeKey": SOURCE["change_key"], "categories": ["Important"],
                  "@odata.etag": 'W/"old"'}
        after = {**before, "changeKey": "updated", "categories": ["Important", "Redaction Processing"],
                 "@odata.etag": 'W/"new"'}
        graph.request.side_effect = [before, {}, after]
        result = mark_email_processing(graph, SETTINGS, SOURCE)
        self.assertEqual(result["change_key"], "updated")
        self.assertEqual(SOURCE["change_key"], "version")
        self.assertEqual(graph.request.call_args_list[1].kwargs,
                         {"method": "PATCH", "body": {"categories": after["categories"]},
                          "etag": 'W/"old"'})

    def test_category_write_refuses_changed_message_and_stale_write(self):
        graph = Mock()
        changed = {"id": SOURCE["message_id"], "parentFolderId": SOURCE["folder_id"],
                   "changeKey": "changed", "categories": ["Important"], "@odata.etag": 'W/"old"'}
        graph.request.return_value = changed
        with self.assertRaisesRegex(ResetError, "changed"):
            mark_email_processing(graph, SETTINGS, SOURCE)
        self.assertEqual(graph.request.call_count, 1)

        graph.reset_mock()
        changed["changeKey"] = SOURCE["change_key"]
        graph.request.side_effect = [changed, ResetError("HTTP 412")]
        with self.assertRaisesRegex(ResetError, "reconcile"):
            mark_email_processing(graph, SETTINGS, SOURCE)

    def test_completed_category_preserves_unrelated_categories_and_checks_version(self):
        graph = Mock()
        before = {"id": SOURCE["message_id"], "parentFolderId": SOURCE["folder_id"],
                  "changeKey": SOURCE["change_key"], "categories": ["Important", "Redaction Processing"],
                  "@odata.etag": 'W/"old"'}
        after = {**before, "changeKey": "completed", "categories": ["Important", "Redaction Processed"]}
        graph.request.side_effect = [before, {}, after]
        mark_email_processed(graph, SETTINGS, SOURCE)
        self.assertEqual(graph.request.call_args_list[1].kwargs,
                         {"method": "PATCH", "body": {"categories": after["categories"]},
                          "etag": 'W/"old"'})

    def test_completed_category_refuses_missing_processing_or_changed_message(self):
        graph = Mock()
        before = {"id": SOURCE["message_id"], "parentFolderId": SOURCE["folder_id"],
                  "changeKey": SOURCE["change_key"], "categories": ["Important"],
                  "@odata.etag": 'W/"old"'}
        graph.request.return_value = before
        with self.assertRaisesRegex(ResetError, "processing category"):
            mark_email_processed(graph, SETTINGS, SOURCE)
        self.assertEqual(graph.request.call_count, 1)


class EmailCompletionTests(unittest.TestCase):
    def setUp(self):
        self.graph = Mock()
        self.audit_graph = AuditGraph()
        self.audit = AuditLog(self.audit_graph, AUDIT_SETTINGS, processing_mode="Sequential")
        self.audit_id, self.reference = self.audit.start_item(message_id=SOURCE["message_id"])
        self.libraries = {**LIBRARIES, "processed": {"drive_id": "processed", "list_id": "processed"}}
        self.settings = {**SETTINGS, "label_policy": {"skip_checks": True}}

    def complete(self, *, redacted=False, destination="processed", failure=None):
        def verify(_graph, _downloader, _libraries, _columns, key, *_args):
            return "queue-etag" if key == "ai_to_review" else "output-etag"

        with patch("run_email.check_message"), \
             patch("run_email._item", return_value={"parentReference": {"id": "folder"}}), \
             patch("run_email.checked_copy", side_effect=verify), \
             patch("run_email.move_email_copy", side_effect=failure,
                   return_value=("destination", "dest-etag")) as move, \
             patch("run_email.mark_email_processed") as mark:
            result = complete_email(
                self.graph, Mock(), Mock(), self.audit, "site", self.libraries, {}, self.settings,
                SOURCE, self.audit_id, self.reference, "queue", "queue-etag", "message.eml",
                b"original", b"redacted" if redacted else b"original", "Assessment complete",
                output_id="output" if redacted else None,
                output_etag="output-etag" if redacted else None, destination=destination)
        return result, move, mark

    def test_unchanged_email_completes_and_marks_original(self):
        result, move, mark = self.complete()
        self.assertEqual(result["status"], "success")
        self.assertEqual(move.call_args.args[9:11], ("ai_to_review", "processed"))
        mark.assert_called_once()
        self.assertEqual(self.audit_graph.items[self.audit_id]["Outcome"], "Success")
        self.assertIn("label preservation not checked", self.audit_graph.items[self.audit_id]["ProcessingNotes"])

    def test_redacted_email_completes_and_removes_assessed_copy(self):
        result, move, mark = self.complete(redacted=True)
        self.assertEqual(result["status"], "success")
        self.assertEqual(move.call_args.args[9:11], ("processing", "processed"))
        self.graph.request.assert_called_once_with("/drives/ai_to_review/items/queue",
                                                   method="DELETE", etag="queue-etag")
        mark.assert_called_once()
        self.assertEqual(self.audit_graph.items[self.audit_id]["Outcome"], "Success")

    def test_review_email_does_not_mark_mailbox_processed(self):
        result, _, mark = self.complete(redacted=True, destination="to_be_checked")
        self.assertEqual(result["status"], "to_be_checked")
        mark.assert_not_called()
        self.assertEqual(self.audit_graph.items[self.audit_id]["Outcome"], "To Be Checked")

    def test_copy_failure_never_marks_mailbox_or_audit_success(self):
        with self.assertRaisesRegex(ResetError, "reconcile"):
            self.complete(failure=ResetError("copy failed"))
        self.assertNotIn("Outcome", self.audit_graph.items[self.audit_id])

    def test_unknown_cost_stops_before_completion(self):
        self.audit.unknown_cost.add(self.audit_id)
        result, move, mark = self.complete()
        self.assertEqual(result["status"], "awaiting_cost_reconciliation")
        move.assert_not_called()
        mark.assert_not_called()
        self.assertNotIn("Outcome", self.audit_graph.items[self.audit_id])


class EmailProcessingTests(unittest.TestCase):
    def setUp(self):
        self.graph = Mock()
        self.audit_graph = AuditGraph()
        self.audit = AuditLog(self.audit_graph, AUDIT_SETTINGS, processing_mode="Sequential")
        self.downloader = Mock()
        self.uploader = Mock()
        self.uploader.upload.return_value = "processing-item"
        self.mime = Mock()
        self.mime.download.return_value = eml()

    def run_email(self, *, source=SOURCE, facts=None, error=None, classifier=None, rules=RULES,
                  item_etag="queue-etag", settings=SETTINGS):
        if facts is None:
            facts = {"medical": False, "people": [], "subject_status": "other", "primary_subject": None}

        def model(*args, on_usage, on_confidence=None):
            if error:
                raise error
            on_usage(USAGE, MODEL)
            return {"existing_assessment": EMPTY_EXISTING, **facts}

        with patch("run_email.check_message") as check, \
             patch("run_email.mark_email_processing", side_effect=lambda graph, settings, source: source), \
             patch("run_email.ensure_folder_path", return_value="working-folder"), \
             patch("run_email.set_correlation") as correlation, \
             patch("run_email.checked_copy", return_value="processing-etag"), \
             patch("run_email._item", return_value={"eTag": item_etag}), \
             patch("run_email.move_email_copy", side_effect=[("queue-id", "queue-etag"),
                                                              ("destination-id", "destination-etag")]) as move, \
             patch("run_email.save_redacted_email", return_value=("output-id", "output-etag")) as save, \
             patch("run_email.complete_email", return_value={"status": "success"}) as complete, \
             patch("run_email.classify", side_effect=classifier or model) as classifier_mock:
            result = process_email(self.graph, None, self.downloader, self.uploader, self.mime,
                                   self.audit, "site", LIBRARIES, {}, settings, rules, LISTS, source)
        self.saved_redaction = save
        self.completion = complete
        return result, check, correlation, move, classifier_mock

    def test_unlisted_person_is_rechecked_before_continuing(self):
        facts = {**EMPTY_EXISTING, "medical": False, "people": ["Private Person"], "people_complete": True,
                 "subject_status": "other", "primary_subject": None}
        def response(body):
            return BytesIO(json.dumps({"model": MODEL, "usage": USAGE, "status": "completed",
                          "output": [{"content": [{"type": "output_text", "text": json.dumps(model_response_facts(body))}]}]}).encode())
        with patch.dict(SETTINGS["ai"], {"api_key_env_var": "EMAIL_TEST_KEY",
                                       "responses_endpoint": "https://example.invalid"}), \
             patch.dict("os.environ", {"EMAIL_TEST_KEY": "test-key",
                                      "REDACT_EMAIL_MATCH_DIAGNOSTICS": "false"}), \
             patch("urllib.request.urlopen",
                   side_effect=[response(facts), response({**facts, "people": [], "person_recheck": [
                       {"candidate": "Private Person", "resolution": "not_reference_person"}]})]) as request:
            result, _, _, move, _ = self.run_email(classifier=classify)
        notes = self.audit_graph.items["1"]["ProcessingNotes"]
        self.assertEqual(result["status"], "awaiting_final_verification")
        self.assertIsNone(self.audit_graph.items["1"]["FormulasPresent"])
        payload = json.loads(request.call_args.args[0].data)
        self.assertEqual(json.loads(payload["input"][0]["content"][0]["text"])
                         ["unlisted_person_candidates"], ["Private Person"])
        self.assertIn("possible aliases", payload["instructions"])
        self.assertIn("do not treat a hypothetical alias as evidence", payload["instructions"])
        self.assertAlmostEqual(self.audit_graph.items["1"]["EstRunCost"], 2 * 0.0036302)
        self.assertIn('model people outside active person-rule lists): ["Private Person"]', notes)
        self.assertEqual(request.call_count, 2)

    def test_office_attachment_images_reach_vision_and_sensitive_images_are_held(self):
        for sensitive in (False, True, None):
            with self.subTest(sensitive=sensitive):
                self.setUp()
                message = EmailMessage()
                message.set_content("See service totals.")
                message.add_attachment(workbook_with_image(), maintype="application",
                                       subtype="octet-stream", filename="totals.xlsx")
                self.mime.download.return_value = message.as_bytes()
                facts = model_response_facts({
                    **EMPTY_EXISTING, "medical": False, "people": [], "people_complete": True,
                    "subject_status": "other", "primary_subject": None,
                    "images": [{"index": 1, "text": "Logo", "sensitive": sensitive}]})
                response = {"model": MODEL, "usage": USAGE, "status": "completed",
                            "output": [{"content": [{"type": "output_text", "text": json.dumps(facts)}]}]}
                with patch.dict(SETTINGS["ai"], {"api_key_env_var": "EMAIL_TEST_KEY",
                                                "responses_endpoint": "https://example.invalid"}), \
                     patch.dict("os.environ", {"EMAIL_TEST_KEY": "test-key"}), \
                     patch("urllib.request.urlopen",
                           return_value=BytesIO(json.dumps(response).encode())) as send:
                    result, _, _, _, text_classifier = self.run_email()
                self.assertEqual(result["status"],
                                 "awaiting_final_verification" if sensitive is False else "uncertain")
                text_classifier.assert_not_called()
                payload = json.loads(send.call_args.args[0].data)
                self.assertEqual(payload["input"][0]["content"][-1]["type"], "input_image")
                self.assertAlmostEqual(self.audit_graph.items["1"]["EstRunCost"], 0.0036302)
        self.saved_redaction.assert_not_called()

    def test_current_only_email_does_not_trigger_person_recheck(self):
        facts = {**EMPTY_EXISTING, "existing_resident_matches": ["Current Resident"],
                 "medical": False, "people": ["Current Resident"], "people_complete": True,
                 "subject_status": "listed_person", "primary_subject": "Current Resident"}
        response = {"model": MODEL, "usage": USAGE, "status": "completed",
                    "output": [{"content": [{"type": "output_text", "text": json.dumps(model_response_facts(facts))}]}]}
        message = EmailMessage()
        message["Subject"] = "Current Resident"
        message.set_content("Routine update.")
        self.mime.download.return_value = message.as_bytes()
        with patch.dict(SETTINGS["ai"], {"api_key_env_var": "EMAIL_TEST_KEY",
                                       "responses_endpoint": "https://example.invalid"}), \
             patch.dict("os.environ", {"EMAIL_TEST_KEY": "test-key"}), \
             patch("urllib.request.urlopen",
                   return_value=BytesIO(json.dumps(response).encode())) as request:
            result, _, _, _, _ = self.run_email(classifier=classify)
        self.assertEqual(result["status"], "awaiting_final_verification")
        self.assertEqual(request.call_count, 1)
        self.assertEqual(self.audit_graph.items["1"]["AIConfidence"], 80)
        self.saved_redaction.assert_not_called()

    def test_medical_false_negative_is_rechecked_and_routed_to_review(self):
        medical = {**RULES[2], "Review Condition": "Current and former staff and residents"}
        facts = {**EMPTY_EXISTING, "medical": True, "medical_person_association": "not_associated",
                 "people": [], "people_complete": True, "subject_status": "other", "primary_subject": None}
        message = EmailMessage()
        message["Subject"] = "Current Resident"
        message.set_content("Current Resident takes medication.")
        self.mime.download.return_value = message.as_bytes()
        def response(body):
            return BytesIO(json.dumps({"model": MODEL, "usage": USAGE, "status": "completed",
                          "output": [{"content": [{"type": "output_text", "text": json.dumps(model_response_facts(body))}]}]}).encode())
        with patch.dict(SETTINGS["ai"], {"api_key_env_var": "EMAIL_TEST_KEY",
                                       "responses_endpoint": "https://example.invalid"}), \
             patch.dict("os.environ", {"EMAIL_TEST_KEY": "test-key"}), \
             patch("urllib.request.urlopen", side_effect=[
                 response(model_response_facts(facts)),
                 response({"subject_name": "Current Resident",
                           "subject_evidence": "Current Resident takes medication.",
                           "association": "associated", "ai_confidence": 60})]) as send:
            result, _, _, _, _ = self.run_email(classifier=classify, rules=[medical, RULES[3]])
        self.assertEqual(result["status"], "to_be_checked")
        self.assertIn("Medical association rechecked: associated",
                      self.audit_graph.items["1"]["ProcessingNotes"])
        self.assertAlmostEqual(self.audit_graph.items["1"]["EstRunCost"], 2 * 0.0036302)
        self.assertEqual(self.audit_graph.items["1"]["AIConfidence"], 60)
        self.assertEqual(send.call_count, 2)

    def test_social_support_medical_recheck_distinguishes_clinical_content_from_identity(self):
        medical = {**RULES[2], "Review Condition": "Current and former staff and residents"}
        social = ("I have put together a support plan for Current Resident. "
                  "Arrange coffee mornings, a craft group and an optional weekly social check-in. "
                  "Review loneliness and personal preferences after four weeks. "
                  "Follow standard safeguarding procedures if concerns arise.")
        clinical = "Current Resident takes prescribed medication."
        first = {**EMPTY_EXISTING, "existing_resident_matches": ["Current Resident"],
                 "medical": True, "medical_person_association": "associated",
                 "people": [], "people_complete": True, "subject_status": "other",
                 "primary_subject": None, "ai_confidence": 90}
        def response(body):
            return BytesIO(json.dumps({"model": MODEL, "usage": USAGE, "status": "completed",
                          "output": [{"content": [{"type": "output_text",
                                                     "text": json.dumps(body)}]}]}).encode())
        for is_medical, expected in ((False, "success"), (True, "to_be_checked")):
            with self.subTest(medical=is_medical):
                self.setUp()
                message = EmailMessage()
                message.set_content(social + (" " + clinical if is_medical else ""))
                self.mime.download.return_value = message.as_bytes()
                second = {"medical": is_medical,
                          "medical_evidence": clinical if is_medical else None,
                          "subject_name": "Current Resident",
                          "subject_evidence": clinical if is_medical else None,
                          "association": "associated" if is_medical else "not_associated",
                          "ai_confidence": 75}
                settings = {**SETTINGS, "label_policy": {"skip_checks": True}}
                with patch.dict(SETTINGS["ai"], {"api_key_env_var": "EMAIL_TEST_KEY",
                                               "responses_endpoint": "https://example.invalid"}), \
                     patch.dict("os.environ", {"EMAIL_TEST_KEY": "test-key"}), \
                     patch("urllib.request.urlopen", side_effect=[
                         response(model_response_facts(first)), response(second)]) as send:
                    result, _, _, _, _ = self.run_email(classifier=classify, rules=[medical, RULES[3]],
                                                        settings=settings)
                self.assertEqual(result["status"], expected)
                self.assertEqual(send.call_count, 2)
                self.assertEqual(self.audit_graph.items["1"]["AIConfidence"], 75)
                self.assertAlmostEqual(self.audit_graph.items["1"]["EstRunCost"], 2 * 0.0036302)
                schema = json.loads(send.call_args.args[0].data)["text"]["format"]["schema"]
                self.assertIn("medical", schema["required"])
                self.assertIn("medical_evidence", schema["required"])

    def test_unnamed_medical_email_is_rechecked_and_processed(self):
        medical = {**RULES[2], "Review Condition": "Current and former staff and residents"}
        first = {**EMPTY_EXISTING, "medical": True, "medical_person_association": "uncertain",
                 "medical_uncertainties": [{"scope": "medical_person_association",
                                            "reason": "unclear_person_identity", "person": None}],
                 "people": [], "people_complete": False, "subject_status": "other", "primary_subject": None,
                 "person_uncertainties": [
                     {"mention": "resident", "possible_reference_person": None, "reason": "unreadable_content"}]}
        second = {**first, "medical_person_association": "not_associated", "medical_uncertainties": [],
                  "people_complete": True, "person_uncertainties": [], "person_recheck": []}
        message = EmailMessage()
        message.set_content("A resident takes medication; their name is not recorded.")
        self.mime.download.return_value = message.as_bytes()
        def response(body):
            return BytesIO(json.dumps({"model": MODEL, "usage": USAGE, "status": "completed",
                          "output": [{"content": [{"type": "output_text", "text": json.dumps(model_response_facts(body))}]}]}).encode())
        settings = {**SETTINGS, "label_policy": {"skip_checks": True}}
        with patch.dict(SETTINGS["ai"], {"api_key_env_var": "EMAIL_TEST_KEY",
                                       "responses_endpoint": "https://example.invalid"}), \
             patch.dict("os.environ", {"EMAIL_TEST_KEY": "test-key"}), \
             patch("urllib.request.urlopen", side_effect=[response(model_response_facts(first)),
                                                          response(model_response_facts(second)),
                                                          response({"subject_name": None,
                                                                    "subject_evidence": None,
                                                                    "association": "not_associated",
                                                                    "ai_confidence": 70})]) as send:
            result, _, _, _, _ = self.run_email(classifier=classify, rules=[medical, RULES[3]],
                                                settings=settings)
        self.assertEqual(result["status"], "success")
        self.assertIn("Medical association rechecked", str(self.completion.call_args))
        self.assertAlmostEqual(self.audit_graph.items["1"]["EstRunCost"], 3 * 0.0036302)
        self.assertEqual(send.call_count, 3)

    def test_staff_reporter_does_not_make_unnamed_medical_subject_a_listed_person(self):
        medical = {**RULES[2], "Review Condition": "Current and former staff and residents"}
        first = {**EMPTY_EXISTING, "medical": True, "medical_person_association": "associated",
                 "existing_staff_matches": ["Current Staff"],
                 "people": [], "people_complete": True, "subject_status": "other", "primary_subject": None}
        message = EmailMessage()
        message.set_content("Current Staff reported that an unnamed service user missed medication.")
        self.mime.download.return_value = message.as_bytes()
        second = {"subject_name": None, "subject_evidence": None,
                  "association": "not_associated", "ai_confidence": 70}

        def response(body):
            return BytesIO(json.dumps({"model": MODEL, "usage": USAGE, "status": "completed",
                          "output": [{"content": [{"type": "output_text", "text": json.dumps(model_response_facts(body))}]}]}).encode())

        with patch.dict(SETTINGS["ai"], {"api_key_env_var": "EMAIL_TEST_KEY",
                                       "responses_endpoint": "https://example.invalid"}), \
             patch.dict("os.environ", {"EMAIL_TEST_KEY": "test-key"}), \
             patch("urllib.request.urlopen", side_effect=[response(model_response_facts(first)),
                                                          response(second)]) as send:
            result, _, _, _, _ = self.run_email(classifier=classify, rules=[medical])
        self.assertEqual(result["status"], "awaiting_final_verification")
        notes = self.audit_graph.items["1"]["ProcessingNotes"]
        self.assertIn("Medical association rechecked: not_associated", notes)
        self.assertIn("medical subject unnamed", notes)
        self.assertEqual(self.audit_graph.items["1"]["AIConfidence"], 70)
        self.assertEqual(send.call_count, 2)

    def test_incomplete_matching_records_person_and_reason_in_audit(self):
        message = EmailMessage()
        message["Subject"] = "Example"
        message.set_content("Jane attended.")
        self.mime.download.return_value = message.as_bytes()
        facts = {**EMPTY_EXISTING, "medical": False, "people": [], "people_complete": False,
                 "ai_confidence": 80,
                 "subject_status": "other", "primary_subject": None,
                 "person_uncertainties": [{"mention": "Jane", "possible_reference_person": "Jane Example",
                                            "reason": "ambiguous_reference"}]}
        response = {"model": MODEL, "usage": USAGE, "status": "completed",
                    "output": [{"content": [{"type": "output_text", "text": json.dumps(facts)}]}]}
        with patch.dict(SETTINGS["ai"], {"api_key_env_var": "EMAIL_TEST_KEY",
                                       "responses_endpoint": "https://example.invalid"}), \
             patch.dict("os.environ", {"EMAIL_TEST_KEY": "test-key"}), \
             patch("urllib.request.urlopen", return_value=BytesIO(json.dumps(response).encode())) as send:
            result, _, _, _, _ = self.run_email(classifier=classify)
        notes = self.audit_graph.items["1"]["ProcessingNotes"]
        self.assertEqual(result["status"], "uncertain")
        self.assertIn('"mention": "Jane"', notes)
        self.assertIn('"possible_reference_person": "Jane Example"', notes)
        self.assertIn('"reason": "ambiguous_reference"', notes)
        payload = json.loads(send.call_args.args[0].data)
        self.assertIn("person_uncertainties", payload["text"]["format"]["schema"]["required"])
        self.assertEqual(send.call_count, 1)

    def test_incomplete_recheck_retains_both_diagnostics(self):
        message = EmailMessage()
        message.set_content("Private Person spoke to Jane.")
        self.mime.download.return_value = message.as_bytes()
        first = {**EMPTY_EXISTING, "medical": False, "people": ["Private Person"],
                 "people_complete": True, "subject_status": "other", "primary_subject": None}
        second = {**first, "people": [], "people_complete": False, "person_recheck": [
            {"candidate": "Private Person", "resolution": "not_reference_person"}],
            "person_uncertainties": [{"mention": "Jane", "possible_reference_person": "Jane Example",
                                       "reason": "possible_alias"}]}
        def response(body):
            return BytesIO(json.dumps({"model": MODEL, "usage": USAGE, "status": "completed",
                          "output": [{"content": [{"type": "output_text",
                                                   "text": json.dumps(model_response_facts(body))}]}]}).encode())
        with patch.dict(SETTINGS["ai"], {"api_key_env_var": "EMAIL_TEST_KEY",
                                       "responses_endpoint": "https://example.invalid"}), \
             patch.dict("os.environ", {"EMAIL_TEST_KEY": "test-key"}), \
             patch("urllib.request.urlopen", side_effect=[response(first), response(second)]):
            result, _, _, _, _ = self.run_email(classifier=classify)
        notes = self.audit_graph.items["1"]["ProcessingNotes"]
        self.assertEqual(result["status"], "uncertain")
        self.assertIn('["Private Person"]', notes)
        self.assertIn('"mention": "Jane"', notes)
        self.assertIn('"reason": "possible_alias"', notes)

    def test_formula_free_workbook_attachment_is_audited_no(self):
        book = Workbook()
        book.active["A1"] = "Example"
        stream = BytesIO()
        book.save(stream)
        book.close()
        message = EmailMessage()
        message["Subject"] = "Example"
        message.set_content("See attached.")
        message.add_attachment(stream.getvalue(), maintype="application",
                               subtype="octet-stream", filename="report.xlsx")
        self.mime.download.return_value = message.as_bytes()
        self.run_email()
        self.assertEqual(self.audit_graph.items["1"]["FormulasPresent"], "No")

    def test_email_formula_attachment_is_assessed_and_audited(self):
        book = Workbook()
        book.active["A1"] = '="Jane Example"'
        stream = BytesIO()
        book.save(stream)
        book.close()
        message = EmailMessage()
        message["Subject"] = "Example"
        message.set_content("See attached.")
        message.add_attachment(stream.getvalue(), maintype="application",
                               subtype="octet-stream",
                               filename="report.xlsx")
        self.mime.download.return_value = message.as_bytes()
        def classifier(*args, on_usage, formula_uncertainty_allowed, on_confidence=None):
            self.assertIn('="Jane Example"', args[-1])
            self.assertTrue(formula_uncertainty_allowed)
            on_usage(USAGE, MODEL)
            return {**EMPTY_EXISTING, "existing_assessment": EMPTY_EXISTING,
                    "medical": False, "people": ["Jane Example"],
                    "subject_status": "listed_person", "primary_subject": "Jane Example"}
        with patch.dict(SETTINGS, {"excel": {"ignore_formulas": True}}):
            result, _, _, _, _ = self.run_email(classifier=classifier)
        self.assertEqual(result["status"], "awaiting_final_verification")
        self.assertEqual(self.audit_graph.items["1"]["FormulasPresent"], "Yes")
        self.assertIn("no longer calculate", self.audit_graph.items["1"]["ProcessingNotes"])
        self.saved_redaction.assert_called_once()

    def test_formula_attachment_medical_uncertainty_gets_a_recheck(self):
        book = Workbook()
        book.active["A1"] = "An unnamed patient takes medication."
        book.active["A2"] = "=1+1"
        stream = BytesIO()
        book.save(stream)
        book.close()
        message = EmailMessage()
        message.set_content("See attached.")
        message.add_attachment(stream.getvalue(), maintype="application",
                               subtype="octet-stream", filename="report.xlsx")
        self.mime.download.return_value = message.as_bytes()
        medical = {**RULES[2], "Review Condition": "Current and former staff and residents"}
        first = model_response_facts({
            **EMPTY_EXISTING, "medical": True, "medical_person_association": "uncertain",
            "medical_uncertainties": [], "people": [], "people_complete": True,
            "subject_status": "other", "primary_subject": None, "formula_uncertainty_only": False,
        })
        second = {"medical": True, "medical_evidence": "An unnamed patient takes medication.",
                  "subject_name": None, "subject_evidence": None,
                  "association": "not_associated", "ai_confidence": 65}

        def response(body):
            return BytesIO(json.dumps({
                "model": MODEL, "usage": USAGE, "status": "completed",
                "output": [{"content": [{"type": "output_text", "text": json.dumps(body)}]}],
            }).encode())

        with patch.dict(SETTINGS, {"excel": {"ignore_formulas": True}}), \
             patch.dict(SETTINGS["ai"], {"api_key_env_var": "EMAIL_TEST_KEY",
                                        "responses_endpoint": "https://example.invalid"}), \
             patch.dict("os.environ", {"EMAIL_TEST_KEY": "test-key"}), \
             patch("urllib.request.urlopen",
                   side_effect=[response(first), response(second)]) as send:
            result, _, _, _, _ = self.run_email(classifier=classify, rules=[medical])
        self.assertEqual(result["status"], "awaiting_final_verification")
        self.assertEqual(send.call_count, 2)
        self.assertEqual(self.audit_graph.items["1"]["FormulasPresent"], "Yes")
        self.assertEqual(self.audit_graph.items["1"]["AIConfidence"], 65)
        self.assertAlmostEqual(self.audit_graph.items["1"]["EstRunCost"], 2 * 0.0036302)
        self.assertIn("Medical association rechecked: not_associated",
                      self.audit_graph.items["1"]["ProcessingNotes"])

    def test_failed_person_recheck_is_held_with_unknown_cost(self):
        facts = {**EMPTY_EXISTING, "medical": False, "people": ["Private Person"], "people_complete": True,
                 "subject_status": "other", "primary_subject": None}
        response = {"model": MODEL, "usage": USAGE, "status": "completed",
                    "output": [{"content": [{"type": "output_text", "text": json.dumps(model_response_facts(facts))}]}]}
        with patch.dict(SETTINGS["ai"], {"api_key_env_var": "EMAIL_TEST_KEY",
                                       "responses_endpoint": "https://example.invalid"}), \
             patch.dict("os.environ", {"EMAIL_TEST_KEY": "test-key"}), \
             patch("urllib.request.urlopen",
                   side_effect=[BytesIO(json.dumps(response).encode()), TimeoutError()]):
            result, _, _, _, _ = self.run_email(classifier=classify)
        self.assertEqual(result["status"], "uncertain")
        self.assertIsNone(self.audit_graph.items["1"]["EstRunCost"])
        self.assertIn("cost unknown", self.audit_graph.items["1"]["ProcessingNotes"])
        self.assertIn("Private Person", self.audit_graph.items["1"]["ProcessingNotes"])
        self.assertIn("during AI person-match recheck", self.audit_graph.items["1"]["ProcessingNotes"])

    def test_unresolved_person_recheck_records_the_specific_candidate(self):
        first = {**EMPTY_EXISTING, "medical": False, "people": ["Private Person"],
                 "people_complete": True, "subject_status": "other", "primary_subject": None}
        second = {**first, "person_recheck": [
            {"candidate": "Private Person", "resolution": "uncertain"}]}
        def response(facts):
            return BytesIO(json.dumps({"model": MODEL, "usage": USAGE, "status": "completed",
                          "output": [{"content": [{"type": "output_text", "text": json.dumps(model_response_facts(facts))}]}]}).encode())
        with patch.dict(SETTINGS["ai"], {"api_key_env_var": "EMAIL_TEST_KEY",
                                       "responses_endpoint": "https://example.invalid"}), \
             patch.dict("os.environ", {"EMAIL_TEST_KEY": "test-key"}), \
             patch("urllib.request.urlopen", side_effect=[response(first), response(second)]):
            result, _, _, _, _ = self.run_email(classifier=classify)
        self.assertEqual(result["status"], "uncertain")
        notes = self.audit_graph.items["1"]["ProcessingNotes"]
        self.assertIn('unresolved person-rule candidates): ["Private Person"]', notes)
        self.assertIn("during AI person-match recheck", notes)
        self.assertIn("candidate count: 1", notes)

    def test_existing_person_ambiguity_only_holds_when_medical_is_not_excluded(self):
        for ambiguous, medical, expected in ((False, False, "awaiting_final_verification"),
                                             (True, False, "awaiting_final_verification"),
                                             (True, None, "uncertain")):
            with self.subTest(ambiguous=ambiguous, medical=medical):
                self.setUp()
                assessment = {**EMPTY_EXISTING,
                              "existing_resident_matches": [] if ambiguous else ["current resident"],
                              "existing_ambiguous": ["current resident"] if ambiguous else []}
                facts = {"medical": medical, "people": [], "subject_status": "other",
                         "primary_subject": None, "existing_assessment": assessment}
                result, _, _, move, _ = self.run_email(facts=facts)
                notes = self.audit_graph.items["1"]["ProcessingNotes"]
                self.assertIn("current resident", notes)
                self.assertEqual(result["status"], expected)
                self.assertNotIn("current resident", move.call_args.args[-1])

    def test_conditional_medical_email_is_routed_by_resident_association(self):
        medical = {**RULES[2], "Review Condition": "Current or former resident associated"}
        for association, expected in (("associated", "to_be_checked"),
                                      ("not_associated", "awaiting_final_verification"),
                                      ("uncertain", "uncertain")):
            with self.subTest(association=association):
                self.setUp()
                facts = {"medical": True, "people": [], "subject_status": "other",
                         "primary_subject": None, "medical_resident_association": association}
                with patch("run_email.recheck_medical_identity", return_value=facts):
                    result, _, _, _, _ = self.run_email(facts=facts, rules=[medical])
                self.assertEqual(result["status"], expected)
                notes = self.audit_graph.items["1"]["ProcessingNotes"]
                if association == "not_associated":
                    self.assertIn("medical record not associated with a listed resident", notes)
                elif association == "uncertain":
                    self.assertIn("resident association uncertain", notes)

    def test_medical_person_association_controls_email_review(self):
        medical = {**RULES[2], "Review Condition": "Current and former staff and residents"}
        for is_medical, association, expected in (
                (True, "associated", "to_be_checked"),
                (True, "not_associated", "awaiting_final_verification"),
                (True, "uncertain", "uncertain"),
                (None, "not_associated", "awaiting_final_verification"),
                (None, "uncertain", "uncertain")):
            with self.subTest(is_medical=is_medical, association=association):
                self.setUp()
                facts = {"medical": is_medical, "people": [], "subject_status": "other",
                         "primary_subject": None, "medical_person_association": association}
                with patch("run_email.recheck_medical_identity", return_value=facts):
                    result, _, _, _, _ = self.run_email(facts=facts, rules=[medical])
                self.assertEqual(result["status"], expected)

    def test_unrelated_current_identity_ambiguity_does_not_override_medical_email_rule(self):
        medical = {**RULES[2], "Review Condition": "Current and former staff and residents"}
        for is_medical, association, expected in (
                (True, "associated", "to_be_checked"),
                (True, "not_associated", "awaiting_final_verification"),
                (True, "uncertain", "uncertain"),
                (None, "not_associated", "awaiting_final_verification")):
            with self.subTest(is_medical=is_medical, association=association):
                self.setUp()
                facts = {"medical": is_medical, "people": [], "subject_status": "other",
                         "primary_subject": None, "medical_person_association": association,
                         "existing_assessment": {**EMPTY_EXISTING, "existing_ambiguous": ["current staff"]}}
                with patch("run_email.recheck_medical_identity", return_value=facts):
                    result, _, _, _, _ = self.run_email(facts=facts, rules=[medical])
                self.assertEqual(result["status"], expected)

    def test_medical_uncertainty_and_association_are_explained_in_email_audit(self):
        medical = {**RULES[2], "Review Condition": "Current and former staff and residents"}
        facts = {**EMPTY_EXISTING, "medical": None, "people": [], "people_complete": True,
                 "subject_status": "other", "primary_subject": None,
                 "medical_person_association": "uncertain",
                 "medical_uncertainties": [
                     {"scope": "medical_status", "reason": "unclear_medical_content", "person": None},
                     {"scope": "medical_person_association", "reason": "unclear_medical_link",
                      "person": "Current Resident"}]}
        response = {"model": MODEL, "usage": USAGE, "status": "completed",
                    "output": [{"content": [{"type": "output_text",
                                              "text": json.dumps(model_response_facts(facts))}]}]}
        recheck = {"model": MODEL, "usage": USAGE, "status": "completed",
                   "output": [{"content": [{"type": "output_text", "text": json.dumps({
                       "medical": None, "medical_evidence": None,
                       "subject_name": None, "subject_evidence": None,
                       "association": "uncertain", "ai_confidence": 70})}]}]}
        with patch.dict(SETTINGS["ai"], {"api_key_env_var": "EMAIL_TEST_KEY",
                                       "responses_endpoint": "https://example.invalid"}), \
             patch.dict("os.environ", {"EMAIL_TEST_KEY": "test-key"}), \
             patch("urllib.request.urlopen", side_effect=[
                 BytesIO(json.dumps(response).encode()), BytesIO(json.dumps(recheck).encode())]) as send:
            result, _, _, _, _ = self.run_email(classifier=classify, rules=[medical, RULES[3]])
        notes = self.audit_graph.items["1"]["ProcessingNotes"]
        self.assertEqual(result["status"], "uncertain")
        self.assertIn("association uncertain", notes)
        self.assertIn('"reason": "unclear_medical_content"', notes)
        self.assertIn('"reason": "unclear_medical_link"', notes)
        self.assertIn('"person": "Current Resident"', notes)
        self.assertEqual(send.call_count, 2)
        self.assertEqual(self.audit_graph.items["1"]["AIConfidence"], 70)
        payload = json.loads(send.call_args_list[0].args[0].data)
        self.assertIn("medical_uncertainties", payload["text"]["format"]["schema"]["required"])
        self.assertIn("social goal", payload["instructions"])

    def test_incomplete_person_and_medical_reasons_both_reach_email_audit(self):
        medical = {**RULES[2], "Review Condition": "Current and former staff and residents"}
        message = EmailMessage()
        message.set_content("Jane spoke to Current Resident.")
        self.mime.download.return_value = message.as_bytes()
        facts = {**EMPTY_EXISTING, "medical": None, "people": [], "people_complete": False,
                 "ai_confidence": 80,
                 "subject_status": "other", "primary_subject": None,
                 "medical_person_association": "uncertain",
                 "person_uncertainties": [{"mention": "Jane", "possible_reference_person": "Jane Example",
                                            "reason": "ambiguous_reference"}],
                 "medical_uncertainties": [
                     {"scope": "medical_status", "reason": "unclear_medical_content", "person": None},
                     {"scope": "medical_person_association", "reason": "unclear_medical_link",
                      "person": "Current Resident"}]}
        response = {"model": MODEL, "usage": USAGE, "status": "completed",
                    "output": [{"content": [{"type": "output_text", "text": json.dumps(facts)}]}]}
        with patch.dict(SETTINGS["ai"], {"api_key_env_var": "EMAIL_TEST_KEY",
                                       "responses_endpoint": "https://example.invalid"}), \
             patch.dict("os.environ", {"EMAIL_TEST_KEY": "test-key"}), \
             patch("urllib.request.urlopen", return_value=BytesIO(json.dumps(response).encode())):
            result, _, _, _, _ = self.run_email(classifier=classify, rules=[medical, RULES[3]])
        notes = self.audit_graph.items["1"]["ProcessingNotes"]
        self.assertEqual(result["status"], "uncertain")
        self.assertIn('"mention": "Jane"', notes)
        self.assertIn('"reason": "unclear_medical_content"', notes)
        self.assertIn('"reason": "unclear_medical_link"', notes)

    def test_email_context_and_existing_match_reach_model_and_audit(self):
        message = EmailMessage()
        message["Subject"] = "Support for Current Resident"
        message.set_content("Please support Current.")
        message.add_attachment(b"Support plan", maintype="text", subtype="plain",
                               filename="Current Resident.txt")
        self.mime.download.return_value = message.as_bytes()
        facts = {**EMPTY_EXISTING, "existing_resident_matches": ["Current Resident"],
                 "medical": False, "people": [], "people_complete": True,
                 "subject_status": "other", "primary_subject": None}
        response = {"model": MODEL, "usage": USAGE, "status": "completed",
                    "output": [{"content": [{"type": "output_text", "text": json.dumps(model_response_facts(facts))}]}]}
        with patch.dict(SETTINGS["ai"], {"api_key_env_var": "EMAIL_TEST_KEY",
                                       "responses_endpoint": "https://example.invalid"}), \
             patch.dict("os.environ", {"EMAIL_TEST_KEY": "test-key"}), \
             patch("urllib.request.urlopen", return_value=BytesIO(json.dumps(response).encode())) as send:
            result, _, _, _, _ = self.run_email(classifier=classify)
        payload = json.loads(json.loads(send.call_args.args[0].data)["input"])
        self.assertIn("Support for Current Resident", payload["document"])
        self.assertIn("Current Resident.txt", payload["document"])
        self.assertIn("current resident", payload["existing_context"]["existing_residents"])
        self.assertEqual(result["status"], "awaiting_final_verification")
        self.assertIn("current resident", self.audit_graph.items["1"]["ProcessingNotes"])

    def test_existing_match_is_audited_when_former_match_is_rejected(self):
        facts = {**EMPTY_EXISTING, "existing_resident_matches": ["Current Resident"],
                 "medical": False, "people": ["Jane Example"], "people_complete": True,
                 "subject_status": "other", "primary_subject": None}
        response = {"model": MODEL, "usage": USAGE, "status": "completed",
                    "output": [{"content": [{"type": "output_text", "text": json.dumps(model_response_facts(facts))}]}]}
        second = {**facts, "people": [], "person_recheck": [
            {"candidate": "Jane Example", "resolution": "uncertain"}]}
        recheck = {"model": MODEL, "usage": USAGE, "status": "completed",
                   "output": [{"content": [{"type": "output_text",
                                            "text": json.dumps(model_response_facts(second))}]}]}
        with patch.dict(SETTINGS["ai"], {"api_key_env_var": "EMAIL_TEST_KEY",
                                       "responses_endpoint": "https://example.invalid"}), \
             patch.dict("os.environ", {"EMAIL_TEST_KEY": "test-key"}), \
             patch("urllib.request.urlopen", side_effect=[
                 BytesIO(json.dumps(response).encode()), BytesIO(json.dumps(recheck).encode())]):
            result, _, _, move, _ = self.run_email(classifier=classify)
        notes = self.audit_graph.items["1"]["ProcessingNotes"]
        self.assertEqual(result["status"], "uncertain")
        self.assertIn("could not be resolved", notes)
        self.assertIn("jane example", notes)
        self.assertIn("current resident", notes)
        self.assertNotIn("current resident", move.call_args.args[-1])
        self.assertNotIn("jane example", move.call_args.args[-1])

    def test_unsupported_former_name_is_rechecked_before_email_success(self):
        first = {**EMPTY_EXISTING, "existing_resident_matches": ["Current Resident"],
                 "medical": False, "people": ["Jane Example"], "people_complete": True,
                 "subject_status": "listed_person", "primary_subject": "Jane Example",
                 "ai_confidence": 90}
        second = {**first, "people": [], "subject_status": "other", "primary_subject": None,
                  "ai_confidence": 70, "person_recheck": [
                      {"candidate": "Jane Example", "resolution": "not_reference_person"}]}
        def response(body):
            return BytesIO(json.dumps({"model": MODEL, "usage": USAGE, "status": "completed",
                          "output": [{"content": [{"type": "output_text",
                                                     "text": json.dumps(model_response_facts(body))}]}]}).encode())
        settings = {**SETTINGS, "label_policy": {"skip_checks": True}}
        with patch.dict(SETTINGS["ai"], {"api_key_env_var": "EMAIL_TEST_KEY",
                                       "responses_endpoint": "https://example.invalid"}), \
             patch.dict("os.environ", {"EMAIL_TEST_KEY": "test-key"}), \
             patch("urllib.request.urlopen", side_effect=[response(first), response(second)]) as send:
            result, _, _, _, _ = self.run_email(classifier=classify, settings=settings)
        self.assertEqual(result["status"], "success")
        self.assertEqual(send.call_count, 2)
        self.assertEqual(self.audit_graph.items["1"]["AIConfidence"], 70)
        self.assertAlmostEqual(self.audit_graph.items["1"]["EstRunCost"], 2 * 0.0036302)
        self.assertIn("current resident", self.audit_graph.items["1"]["ProcessingNotes"])
        self.assertIn("unsupported matches excluded", str(self.completion.call_args))
        self.saved_redaction.assert_not_called()

    def test_unresolved_rechecked_person_is_recorded_only_in_audit(self):
        facts = {**EMPTY_EXISTING, "medical": False, "people": ["Private Person"], "people_complete": True,
                 "subject_status": "other", "primary_subject": None}
        def response(body):
            return BytesIO(json.dumps({"model": MODEL, "usage": USAGE, "status": "completed",
                          "output": [{"content": [{"type": "output_text", "text": json.dumps(model_response_facts(body))}]}]}).encode())
        with patch.dict(SETTINGS["ai"], {"api_key_env_var": "EMAIL_TEST_KEY",
                                       "responses_endpoint": "https://example.invalid"}), \
             patch.dict("os.environ", {"EMAIL_TEST_KEY": "test-key",
                                      "REDACT_EMAIL_MATCH_DIAGNOSTICS": "true"}), \
             patch("urllib.request.urlopen", side_effect=[
                 response(facts), response({**facts, "person_recheck": [
                     {"candidate": "Private Person", "resolution": "uncertain"}]})]):
            result, _, _, move, _ = self.run_email(classifier=classify)
        notes = self.audit_graph.items["1"]["ProcessingNotes"]
        self.assertEqual(result["status"], "uncertain")
        self.assertIn('model people outside active person-rule lists): ["Private Person"]', notes)
        self.assertIn('unresolved person-rule candidates): ["Private Person"]', notes)
        self.assertNotIn("Private Person", move.call_args.args[-1])
        self.assertNotIn("Another Person", move.call_args.args[-1])
        self.saved_redaction.assert_not_called()

    def test_folder_stop_creates_pending_audit_without_downloading(self):
        result, _, _, move, classifier = self.run_email(source={**SOURCE, "folders": ("Don't Share",)})
        self.assertEqual(result["status"], "awaiting_mailbox_update")
        self.mime.download.assert_not_called()
        self.uploader.upload.assert_not_called()
        move.assert_not_called()
        classifier.assert_not_called()
        fields = self.audit_graph.items["1"]
        self.assertIn("folder matched", fields["ProcessingNotes"])
        self.assertEqual(fields["EstRunCost"], 0)
        self.assertNotIn("Outcome", fields)

    def test_structured_person_stop_applies_before_ai(self):
        message = EmailMessage()
        message["Subject"] = "Example"
        message.set_content("Jane Example attended.")
        self.mime.download.return_value = message.as_bytes()
        rules = [dict(rule) for rule in RULES]
        rules[3].update({"Matched Action": "Stop", "If Matched": "Editable description"})
        result, _, _, move, classifier = self.run_email(rules=rules, item_etag="processing-etag")
        self.assertEqual(result["status"], "awaiting_mailbox_update")
        move.assert_not_called()
        classifier.assert_not_called()

    def test_structured_person_destinations_remain_pending(self):
        message = EmailMessage()
        message["Subject"] = "Example"
        message.set_content("Jane Example attended.")
        self.mime.download.return_value = message.as_bytes()
        rules = [dict(rule) for rule in RULES]
        rules[3].update({"Matched Action": "Redact names", "Subject Condition": "Primary subject",
                         "Matched Destination": "Processed", "Other Destination": "To be checked"})
        facts = {"medical": False, "people": ["Jane Example"], "subject_status": "listed_person",
                 "primary_subject": "Jane Example"}
        result, _, _, _, _ = self.run_email(rules=rules, facts=facts)
        self.assertEqual(result["status"], "awaiting_final_verification")
        self.saved_redaction.assert_called_once()

    def test_clean_assessment_records_cost_but_remains_pending(self):
        result, _, correlation, move, classifier = self.run_email()
        self.assertEqual(result["status"], "awaiting_final_verification")
        self.assertEqual(move.call_count, 2)
        self.assertEqual(move.call_args.args[9:11], ("ai_to_review", "processing"))
        classifier.assert_called_once()
        self.assertEqual(correlation.call_args.kwargs["message_id"], SOURCE["message_id"])
        self.assertEqual(self.audit_graph.items["1"]["EstRunCost"], 0.0036302)
        self.assertNotIn("Outcome", self.audit_graph.items["1"])

    def test_poc_clean_assessment_invokes_completion(self):
        settings = {**SETTINGS, "label_policy": {"skip_checks": True}}
        result, _, _, move, _ = self.run_email(settings=settings)
        self.assertEqual(result["status"], "success")
        self.completion.assert_called_once()
        self.assertEqual(move.call_count, 1)

    def test_poc_redacted_assessment_invokes_completion_with_verified_copy(self):
        message = EmailMessage()
        message["Subject"] = "Example"
        message.set_content("Jane Example attended.")
        self.mime.download.return_value = message.as_bytes()
        settings = {**SETTINGS, "label_policy": {"skip_checks": True}}
        result, _, _, _, _ = self.run_email(
            settings=settings, facts={"medical": False, "people": ["Jane Example"],
                                      "subject_status": "listed_person",
                                      "primary_subject": "Jane Example"})
        self.assertEqual(result["status"], "success")
        self.saved_redaction.assert_called_once()
        self.assertEqual(self.completion.call_args.kwargs["output_id"], "output-id")
        self.assertEqual(self.completion.call_args.kwargs["destination"], "processed")

    def test_html_email_is_assessed_and_redacted_but_remains_pending(self):
        message = EmailMessage()
        message["Subject"] = "Example"
        message.set_content("Jane Example attended.")
        message.add_alternative("<p>Jane Example attended.</p>", subtype="html")
        self.mime.download.return_value = message.as_bytes()
        result, _, _, move, classifier = self.run_email(facts={
            "medical": False, "people": ["Jane Example"], "subject_status": "listed_person",
            "primary_subject": "Jane Example"})
        classifier.assert_called_once()
        self.assertIn("Jane Example attended.", classifier.call_args.args[3])
        self.assertEqual(result["status"], "awaiting_final_verification")
        self.assertEqual(move.call_count, 1)
        self.saved_redaction.assert_called_once()
        self.assertNotIn("Jane Example", extract_bytes("email.eml",
                                                       self.saved_redaction.call_args.args[-1]))

    def test_retry_uses_fresh_audit_and_unique_working_name(self):
        old, old_reference = self.audit.start_item(message_id=SOURCE["message_id"])
        self.audit.note_pending(old, "Email extraction incomplete: Unsupported email content type: text/html")
        previous = self.audit_graph.items[old].copy()
        result, _, _, _, classifier = self.run_email()
        self.assertEqual(result["status"], "awaiting_final_verification")
        self.assertEqual(self.audit_graph.items[old], previous)
        self.assertNotEqual(result["run_reference"], old_reference)
        self.assertIn(result["run_reference"], self.uploader.upload.call_args.args[2])
        classifier.assert_called_once()

    def test_medical_review_routes_without_releasing_original(self):
        result, _, _, move, _ = self.run_email(facts={
            "medical": True, "people": [], "subject_status": "other", "primary_subject": None})
        self.assertEqual(result["status"], "to_be_checked")
        self.assertEqual(move.call_count, 2)
        self.assertEqual(move.call_args.args[9:11], ("ai_to_review", "to_be_checked"))
        self.assertEqual(self.audit_graph.items["1"]["Outcome"], "To Be Checked")

    def test_structured_review_destination_routes_email(self):
        rule = {**RULES[2], "Matched Action": "Review", "Subject Condition": "",
                "Matched Destination": "To be checked", "Other Destination": ""}
        facts = {"medical": True, "people": [], "subject_status": "other", "primary_subject": None}
        result, _, _, move, _ = self.run_email(rules=[rule], facts=facts)
        self.assertEqual(result["status"], "to_be_checked")
        self.assertEqual(move.call_args.args[9:11], ("ai_to_review", "to_be_checked"))

    def test_rule_selected_library_receives_review_email(self):
        rule = {**RULES[2], "Matched Destination": "Medical Review"}
        facts = {"medical": True, "people": [], "subject_status": "other", "primary_subject": None}
        key = "library:medical review"
        with patch.dict(LIBRARIES, {key: {"drive_id": "dynamic", "list_id": "dynamic"}}):
            result, _, _, move, _ = self.run_email(rules=[rule], facts=facts)
        self.assertEqual(result["status"], "to_be_checked")
        self.assertEqual(move.call_args.args[9:11], ("ai_to_review", key))

    def test_missing_rule_selected_library_stops_instead_of_routing(self):
        rule = {**RULES[2], "Matched Destination": "Medical Review"}
        facts = {"medical": True, "people": [], "subject_status": "other", "primary_subject": None}
        with self.assertRaisesRegex(ResetError, "unsupported outcome"):
            self.run_email(rules=[rule], facts=facts)

    def test_structured_uncertain_destination_routes_email_without_redaction(self):
        rule = {**RULES[3], "Matched Action": "Redact names", "Subject Condition": "Always",
                "Matched Destination": "Uncertain", "Other Destination": ""}
        facts = {"medical": False, "people": ["Jane Example"], "subject_status": "listed_person",
                 "primary_subject": "Jane Example"}
        result, _, _, move, _ = self.run_email(rules=[rule], facts=facts)
        self.assertEqual(result["status"], "uncertain")
        self.assertEqual(move.call_args.args[9:11], ("ai_to_review", "uncertain"))
        self.assertIn("without the requested name redaction", self.audit_graph.items["1"]["ProcessingNotes"])
        self.saved_redaction.assert_not_called()

    def test_structured_review_uncertain_routes_email(self):
        rule = {**RULES[2], "Matched Action": "Review", "Subject Condition": "",
                "Matched Destination": "Uncertain", "Other Destination": ""}
        facts = {"medical": True, "people": [], "subject_status": "other", "primary_subject": None}
        result, _, _, move, _ = self.run_email(rules=[rule], facts=facts)
        self.assertEqual(result["status"], "uncertain")
        self.assertEqual(move.call_args.args[9:11], ("ai_to_review", "uncertain"))

    def test_email_needing_redaction_is_held(self):
        result, _, _, move, _ = self.run_email(facts={
            "medical": False, "people": ["Jane Example"], "subject_status": "listed_person",
            "primary_subject": "Jane Example"})
        self.assertEqual(result["status"], "uncertain")
        self.assertEqual(move.call_args.args[9:11], ("ai_to_review", "uncertain"))
        self.assertIn("could not be removed exactly", self.audit_graph.items["1"]["ProcessingNotes"])
        self.saved_redaction.assert_not_called()

    def test_plain_email_name_is_redacted_and_remains_pending(self):
        message = EmailMessage()
        message["Subject"] = "Example"
        message.set_content("Jane Example attended. Jane Example contributed.")
        self.mime.download.return_value = message.as_bytes()
        result, _, _, move, _ = self.run_email(facts={
            "medical": False, "people": ["Jane Example"], "subject_status": "listed_person",
            "primary_subject": "Jane Example"})
        self.assertEqual(result["status"], "awaiting_final_verification")
        self.assertEqual(move.call_count, 1)
        self.saved_redaction.assert_called_once()
        saved = self.saved_redaction.call_args.args[-1]
        self.assertNotIn("Jane Example", extract_bytes("email.eml", saved))
        self.assertEqual(extract_bytes("email.eml", saved).count("[REDACTED]"), 2)
        self.assertNotIn("Outcome", self.audit_graph.items["1"])
        self.assertIn("label verification", self.audit_graph.items["1"]["ProcessingNotes"])

    def test_redacted_email_requiring_review_stays_pending(self):
        message = EmailMessage()
        message["Subject"] = "Example"
        message.set_content("Jane Example attended.")
        self.mime.download.return_value = message.as_bytes()
        result, _, _, move, _ = self.run_email(facts={
            "medical": False, "people": ["Jane Example"], "subject_status": "other",
            "primary_subject": None})
        self.assertEqual(result["status"], "awaiting_email_review")
        self.assertEqual(move.call_count, 1)
        self.saved_redaction.assert_called_once()
        self.assertIn("review", self.audit_graph.items["1"]["ProcessingNotes"])
        self.assertNotIn("Outcome", self.audit_graph.items["1"])

    def test_stop_outcome_is_not_overridden_by_prior_redaction_names(self):
        with patch("run_email.decide_content", return_value=("do_not_share", ["Jane Example"], ["stop"])):
            result, _, _, move, _ = self.run_email()
        self.assertEqual(result["status"], "stopped")
        self.assertEqual(move.call_args.args[9:11], ("ai_to_review", "processing"))
        self.saved_redaction.assert_not_called()

    def test_redacted_copy_is_verified_without_deleting_queue_copy(self):
        graph = Mock()
        with patch("run_email.check_message") as check, \
             patch("run_email._item", side_effect=[
                 {"parentReference": {"id": "queue-folder"}}, {"eTag": "queue-etag"}]), \
             patch("run_email.checked_copy", side_effect=["queue-etag", "redacted-etag"]) as verify, \
             patch("run_email.ensure_folder_path", return_value="processing-folder"), \
             patch("run_email.set_correlation"):
            save_redacted_email(graph, self.downloader, self.uploader, "site", LIBRARIES, {},
                                SETTINGS, SOURCE, "queue-id", "queue-etag", "email.eml",
                                b"original", b"redacted")
        self.assertEqual(check.call_count, 2)
        self.assertEqual(verify.call_count, 2)
        self.assertEqual(verify.call_args.args[-2:], (b"redacted", "processing-folder"))
        self.assertFalse(any(call.kwargs.get("method") == "DELETE" for call in graph.request.call_args_list))

    def test_changed_queue_prevents_redacted_upload(self):
        with patch("run_email.check_message"), \
             patch("run_email._item", return_value={"parentReference": {"id": "queue-folder"}}), \
             patch("run_email.checked_copy", return_value="changed"):
            with self.assertRaisesRegex(ResetError, "changed"):
                save_redacted_email(self.graph, self.downloader, self.uploader, "site", LIBRARIES,
                                    {}, SETTINGS, SOURCE, "queue-id", "queue-etag", "email.eml",
                                    b"original", b"redacted")
        self.uploader.upload.assert_not_called()

    def test_failed_output_verification_stops_without_deleting_queue_copy(self):
        graph = Mock()
        with patch("run_email.check_message"), \
             patch("run_email._item", return_value={"parentReference": {"id": "queue-folder"}}), \
             patch("run_email.checked_copy", side_effect=["queue-etag", ResetError("wrong bytes")]), \
             patch("run_email.ensure_folder_path", return_value="processing-folder"), \
             patch("run_email.set_correlation"):
            with self.assertRaisesRegex(ResetError, "reconcile"):
                save_redacted_email(graph, self.downloader, self.uploader, "site", LIBRARIES,
                                    {}, SETTINGS, SOURCE, "queue-id", "queue-etag", "email.eml",
                                    b"original", b"redacted")
        self.assertFalse(any(call.kwargs.get("method") == "DELETE" for call in graph.request.call_args_list))

    def test_oversized_email_remains_pending_without_copy_or_ai(self):
        self.mime.download.side_effect = IncompleteContent("Mailbox MIME exceeds the POC size limit")
        result, _, _, move, classifier = self.run_email()
        self.assertEqual(result["status"], "awaiting_email_review")
        self.assertIn("exceeds", self.audit_graph.items["1"]["ProcessingNotes"])
        self.assertEqual(self.audit_graph.items["1"]["EstRunCost"], 0)
        self.uploader.upload.assert_not_called()
        move.assert_not_called()
        classifier.assert_not_called()

    def test_incomplete_extraction_routes_staged_copy_to_uncertain(self):
        with patch("run_email.extract_bytes", side_effect=IncompleteContent("unsupported content")):
            result, _, _, move, classifier = self.run_email(item_etag="processing-etag")
        self.assertEqual(result["status"], "uncertain")
        self.assertEqual(move.call_args.args[9:11], ("processing", "uncertain"))
        self.assertEqual(self.audit_graph.items["1"]["Outcome"], "Uncertain")
        self.assertIn("unsupported content", self.audit_graph.items["1"]["ProcessingNotes"])
        classifier.assert_not_called()

    def test_incomplete_extraction_failed_move_keeps_audit_pending(self):
        with patch("run_email.check_message"), \
             patch("run_email.mark_email_processing", return_value=SOURCE), \
             patch("run_email.ensure_folder_path", return_value="working-folder"), \
             patch("run_email.set_correlation"), \
             patch("run_email.checked_copy", return_value="processing-etag"), \
             patch("run_email._item", return_value={"eTag": "processing-etag"}), \
             patch("run_email.extract_bytes", side_effect=IncompleteContent("unsupported content")), \
             patch("run_email.move_email_copy", side_effect=ResetError("handoff incomplete")):
            with self.assertRaisesRegex(ResetError, "handoff incomplete"):
                process_email(self.graph, None, self.downloader, self.uploader, self.mime,
                              self.audit, "site", LIBRARIES, {}, SETTINGS, RULES, LISTS, SOURCE)
        self.assertNotIn("Outcome", self.audit_graph.items["1"])

    def test_source_change_stops_before_downloading_or_staging(self):
        with patch("run_email.check_message", side_effect=ResetError("source changed")):
            with self.assertRaisesRegex(ResetError, "source changed"):
                process_email(self.graph, None, self.downloader, self.uploader, self.mime,
                              self.audit, "site", LIBRARIES, {}, SETTINGS, RULES, LISTS, SOURCE)
        self.mime.download.assert_not_called()
        self.uploader.upload.assert_not_called()
        self.assertNotIn("Outcome", self.audit_graph.items["1"])

    def test_category_failure_leaves_pending_without_opening_email(self):
        with patch("run_email.check_message"), \
             patch("run_email.mark_email_processing", side_effect=ResetError("category failure")):
            with self.assertRaisesRegex(ResetError, "category failure"):
                process_email(self.graph, None, self.downloader, self.uploader, self.mime,
                              self.audit, "site", LIBRARIES, {}, SETTINGS, RULES, LISTS, SOURCE)
        self.mime.download.assert_not_called()
        self.uploader.upload.assert_not_called()
        self.assertIn("Email phase failed: mailbox category update", self.audit_graph.items["1"]["ProcessingNotes"])
        self.assertIn("category failure", self.audit_graph.items["1"]["ProcessingNotes"])
        self.assertNotIn("Outcome", self.audit_graph.items["1"])

    def test_pre_ai_handoff_failure_records_phase_and_reason_without_completing_audit(self):
        with patch("run_email.check_message"), \
             patch("run_email.mark_email_processing", return_value=SOURCE), \
             patch("run_email.ensure_folder_path", return_value="working-folder"), \
             patch("run_email.set_correlation"), \
             patch("run_email.checked_copy", return_value="processing-etag"), \
             patch("run_email.move_email_copy", side_effect=ResetError("Copy monitor returned HTTP 403")), \
             patch("run_email.classify") as classifier:
            with self.assertRaisesRegex(ResetError, "HTTP 403"):
                process_email(self.graph, None, self.downloader, self.uploader, self.mime,
                              self.audit, "site", LIBRARIES, {}, SETTINGS, RULES, LISTS, SOURCE)
        notes = self.audit_graph.items["1"]["ProcessingNotes"]
        self.assertIn("Email phase failed: handoff Processing copy to AI To Review", notes)
        self.assertIn("Copy monitor returned HTTP 403", notes)
        self.assertIn("AI request state: not started", notes)
        self.assertNotIn("Outcome", self.audit_graph.items["1"])
        classifier.assert_not_called()

    def test_unsupported_attachment_is_held_without_ai(self):
        self.mime.download.return_value = eml(attachment=True)
        with patch("run_email.check_message"), \
             patch("run_email.mark_email_processing", side_effect=lambda graph, settings, source: source), \
             patch("run_email.ensure_folder_path", return_value="working-folder"), \
             patch("run_email.set_correlation") as correlation, \
             patch("run_email.checked_copy", return_value="processing-etag"), \
             patch("run_email._item", return_value={"eTag": "processing-etag"}), \
             patch("run_email.move_email_copy") as move, \
             patch("run_email.classify") as classifier:
            result = process_email(self.graph, None, self.downloader, self.uploader, self.mime,
                                   self.audit, "site", LIBRARIES, {}, SETTINGS, RULES, LISTS, SOURCE)
        self.assertEqual(result["status"], "uncertain")
        self.assertEqual(correlation.call_count, 1)
        self.assertIn("Unsupported attachment type", self.audit_graph.items["1"]["ProcessingNotes"])
        self.assertEqual(move.call_args.args[9:11], ("processing", "uncertain"))
        classifier.assert_not_called()

    def test_failed_model_leaves_unknown_cost_and_routes_to_uncertain(self):
        result, _, _, _, _ = self.run_email(error=PocError("model unavailable"))
        self.assertEqual(result["status"], "uncertain")
        self.assertIsNone(self.audit_graph.items["1"]["EstRunCost"])
        self.assertIn("model unavailable", self.audit_graph.items["1"]["ProcessingNotes"])
        self.assertIn("during AI email text assessment", self.audit_graph.items["1"]["ProcessingNotes"])
        self.assertIn("cost unknown", self.audit_graph.items["1"]["ProcessingNotes"])

    def test_message_version_folder_and_categories_are_checked(self):
        graph = Mock()
        item = {"id": SOURCE["message_id"], "changeKey": "version",
                "parentFolderId": "folder-id", "categories": ["Other"]}
        graph.request.return_value = item
        check_message(graph, SETTINGS, SOURCE)
        for field, value in (("changeKey", "changed"), ("parentFolderId", "elsewhere"),
                             ("categories", ["Redaction Processed"])):
            graph.request.return_value = {**item, field: value}
            with self.subTest(field=field), self.assertRaisesRegex(ResetError, "changed"):
                check_message(graph, SETTINGS, SOURCE)

    def test_destination_must_be_verified_before_deleting_working_copy(self):
        graph = Mock()
        with patch("run_email.ensure_folder_path", return_value="folder"), \
             patch("run_email.copy_item", return_value="destination"), \
             patch("run_email.set_correlation"), \
             patch("run_email.checked_copy", side_effect=ResetError("different bytes")), \
             patch("run_email.check_message"):
            with self.assertRaisesRegex(ResetError, "reconcile"):
                move_email_copy(graph, None, self.downloader, "site", LIBRARIES, {}, SETTINGS,
                                SOURCE, "item", "processing", "uncertain", "mail.eml", b"email", "v1", "hold")
        self.assertFalse(any(call.kwargs.get("method") == "DELETE" for call in graph.request.call_args_list))

    def test_verified_handoff_deletes_only_working_copy_with_version(self):
        graph = Mock()
        with patch("run_email.ensure_folder_path", return_value="folder"), \
             patch("run_email.copy_item", return_value="destination"), \
             patch("run_email.set_correlation"), \
             patch("run_email.checked_copy", return_value="destination-v1"), \
             patch("run_email.check_message"):
            result = move_email_copy(graph, None, self.downloader, "site", LIBRARIES, {}, SETTINGS,
                                     SOURCE, "item", "processing", "uncertain", "mail.eml", b"email", "v1", "hold")
        self.assertEqual(result, ("destination", "destination-v1"))
        graph.request.assert_called_once_with("/drives/processing/items/item", method="DELETE", etag="v1")

    def test_copy_check_rejects_bad_correlation_or_changed_content(self):
        graph = Mock()
        graph.request.return_value = {"fields": {"SourceID": None, "MessageID": SOURCE["message_id"]}}
        columns = {"processing": {"main_server_id": "SourceID", "source_message_id": "MessageID"}}
        item = {"id": "copy", "name": "mail.eml", "eTag": "v1", "size": 5,
                "parentReference": {"driveId": "processing", "id": "folder"}}
        self.downloader.download.return_value = b"email"
        with patch("run_email._item", return_value=item):
            self.assertEqual(checked_copy(graph, self.downloader, LIBRARIES, columns, "processing", "copy",
                                          SOURCE["message_id"], "mail.eml", b"email", "folder"), "v1")
            self.downloader.download.return_value = b"other"
            with self.assertRaisesRegex(ResetError, "contents"):
                checked_copy(graph, self.downloader, LIBRARIES, columns, "processing", "copy",
                             SOURCE["message_id"], "mail.eml", b"email", "folder")

    def test_list_mode_does_not_download_or_modify_messages(self):
        graph = Mock()
        output, warning = StringIO(), StringIO()
        with patch("run_email.load_env_file"), \
             patch("run_email.load_settings", return_value={**SETTINGS, "auth": {}}), \
             patch("run_email.get_token", return_value="token"), \
             patch("run_email.Graph", return_value=graph), \
             patch("run_email.messages", return_value=[SOURCE]), \
             patch("run_email.process_email") as process, \
             redirect_stdout(output), redirect_stderr(warning):
            self.assertEqual(main(["--list"]), 0)
        process.assert_not_called()
        self.assertIn(SOURCE["message_id"], output.getvalue())
        self.assertIn("sensitive", warning.getvalue())

    def test_apply_requires_confirmation_before_message_processing(self):
        graph = Mock()
        settings = {**SETTINGS, "auth": {}, "site_url": "https://example.invalid"}
        with patch("run_email.load_env_file"), \
             patch("run_email.load_settings", return_value=settings), \
             patch("run_email.LocalRunLock", side_effect=nullcontext), \
             patch("run_email.get_token", return_value="token"), \
             patch("run_email.Graph", return_value=graph), \
             patch("run_email.resolve_libraries", return_value=("site", LIBRARIES)), \
             patch("run_email.working_columns", return_value={}), \
             patch("run_email.messages", return_value=[SOURCE]), \
             patch("run_email.Reader"), \
             patch("run_email.snapshot", return_value=(RULES, LISTS, "digest", {})), \
             patch("run_email.AuditLog"), \
             patch("run_email.process_email") as process, \
             patch("builtins.input", return_value="NO"), \
             redirect_stdout(StringIO()):
            self.assertEqual(main(["--message-id", SOURCE["message_id"], "--apply"]), 1)
        process.assert_not_called()

    def test_mime_download_is_bounded_and_uses_graph_headers(self):
        graph = Mock()
        graph.headers = {"Authorization": "Bearer test", "Prefer": 'IdType="ImmutableId"'}
        mime = MailMime(graph, SETTINGS)
        mime.opener = Mock()
        mime.opener.open.return_value.__enter__ = Mock(return_value=BytesIO(b"email"))
        mime.opener.open.return_value.__exit__ = Mock(return_value=False)
        self.assertEqual(mime.download("message"), b"email")
        request = mime.opener.open.call_args.args[0]
        self.assertEqual(request.get_header("Authorization"), "Bearer test")
        self.assertTrue(request.full_url.startswith("https://graph.microsoft.com/"))
        mime.opener.open.return_value.__enter__.return_value = BytesIO(b"x" * (MAX_BYTES + 1))
        with self.assertRaisesRegex(IncompleteContent, "size limit"):
            mime.download("message")


if __name__ == "__main__":
    unittest.main()
