import io
import hashlib
import json
import unittest
from unittest.mock import Mock, patch
from urllib.error import HTTPError

from docx import Document
from openpyxl import Workbook

from evaluate_staged_document import WorkingDownload, evaluate_staged_document
from audit_log import AuditLog
from reset_poc import ResetError
from run_poc import PocError
from test_estimate_ai_cost import MODEL, SETTINGS as AI_SETTINGS, USAGE
from test_audit_log import FakeGraph as AuditGraph, SETTINGS as AUDIT_SETTINGS
from test_run_poc import EMPTY_EXISTING, LISTS, RULES, model_response_facts
from test_stage_documents import COLUMNS, LIBRARIES as BASE_LIBRARIES, SOURCE, FakeAudit, FakeGraph
from test_word_image_assessment import word_with_emf, word_with_image, word_with_text_shape
from test_word_cid_image import word_with_cid_link
from test_word_name_context import word_with_names
from test_excel_image_assessment import workbook_with_image
from test_excel_link_assessment import workbook_with_external_link
from test_powerpoint_document import powerpoint_fixture


LIBRARIES = {**BASE_LIBRARIES, "ai_to_review": {"drive_id": "queue-drive", "list_id": "queue-list"}}
WORKING_COLUMNS = {"ai_to_review": {"main_server_id": "SourceID",
                                     "source_message_id": "MessageID"}}
SETTINGS = {**AI_SETTINGS, "email": {"max_embedded_depth": 5}}
STAGED = {"status": "queued_for_ai", "drive_item_id": "copy", "audit_item_id": "audit-id"}


class EvaluationTests(unittest.TestCase):
    def setUp(self):
        self.graph = FakeGraph(SOURCE)
        self.audit = FakeAudit()
        self.audit.pending = {"audit-id": 42}
        self.downloader = Mock()
        self.downloader.download.return_value = b"hello"
        self.original = {"id": "file", "name": SOURCE["name"], "eTag": "file-version",
                         "size": 5, "file": {"hashes": {"quickXorHash": "hash"}}}
        self.working = {"id": "copy", "name": SOURCE["name"], "eTag": "work-version",
                        "size": 5, "file": {"hashes": {"quickXorHash": "hash"}},
                        "parentReference": {"driveId": "queue-drive"}}

    def evaluate(self, source=SOURCE, staged=STAGED):
        def item(*args):
            drive = args[1]
            return self.original.copy() if drive == "source-drive" else self.working.copy()

        real_request = self.graph.request

        def request(path, **kwargs):
            if "/listItem?" in path:
                return {"fields": {"SourceID": 42, "MessageID": None}}
            return real_request(path, **kwargs)

        with patch("evaluate_staged_document._item", side_effect=item), \
             patch.object(self.graph, "request", side_effect=request):
            return evaluate_staged_document(
                self.graph, self.downloader, self.audit, "site", LIBRARIES, COLUMNS,
                WORKING_COLUMNS, SETTINGS, RULES, LISTS, source, staged)

    def test_supported_copy_is_evaluated_without_writes_or_audit_completion(self):
        source = {**SOURCE, "name": "example.txt"}
        self.graph.source = source
        self.original["name"] = self.working["name"] = source["name"]
        facts = {"existing_assessment": EMPTY_EXISTING, "medical": False, "people": ["Jane Example"],
                 "subject_status": "listed_person", "primary_subject": "Jane Example"}
        def classify(*args, on_usage, on_confidence=None):
            on_usage(USAGE, MODEL)
            return facts

        with patch("evaluate_staged_document.classify", side_effect=classify) as classifier:
            result = self.evaluate(source)
        self.assertEqual(result["outcome"], "ready_after_redaction")
        self.assertEqual(result["names_to_redact"], ["jane example"])
        self.assertEqual(result["drive_item_id"], "copy")
        self.assertEqual(result["working_etag"], "work-version")
        self.assertEqual(classifier.call_args.args[-1], "hello")
        self.assertEqual(self.audit.finished, [])
        self.assertAlmostEqual(self.audit.costs["audit-id"], 0.0036302)
        self.assertFalse(any(call[1] != "GET" for call in self.graph.calls))

    def test_person_follow_up_records_all_requests_and_keeps_diagnostic(self):
        source = {**SOURCE, "name": "example.txt"}
        self.graph.source = source
        data = b"Other Person attended."
        self.downloader.download.return_value = data
        for item in (self.original, self.working):
            item["name"] = source["name"]
            item["size"] = len(data)
        first = model_response_facts({**EMPTY_EXISTING, "medical": False, "people": ["Other Person"],
                                      "people_complete": True, "subject_status": "other",
                                      "primary_subject": None})
        uncertain = {"people_complete": False, "person_uncertainties": [{
            "mention": "Other Person", "possible_reference_person": None, "reason": "ambiguous_reference"}],
            "person_recheck": {"Other Person": "uncertain"}, "ai_confidence": 70}
        resolved = {"people_complete": True, "person_uncertainties": [],
                    "person_recheck": {"Other Person": "not_reference_person"}, "ai_confidence": 80}
        def encoded(body):
            return io.BytesIO(json.dumps({"model": MODEL, "usage": USAGE, "status": "completed",
                          "output": [{"content": [{"type": "output_text", "text": json.dumps(body)}]}]}).encode())
        audit_graph = AuditGraph()
        self.audit = AuditLog(audit_graph, AUDIT_SETTINGS, processing_mode="Sequential")
        audit_id, _ = self.audit.start_item(filename=source["name"], source_item_id=42)
        staged = {**STAGED, "audit_item_id": audit_id}
        with patch("test_evaluate_staged_document.RULES", [RULES[3]]), \
             patch.dict(SETTINGS["ai"], {"api_key_env_var": "DOC_TEST_KEY",
                                       "responses_endpoint": "https://example.invalid"}), \
             patch.dict("os.environ", {"DOC_TEST_KEY": "test"}), \
             patch("urllib.request.urlopen", side_effect=[encoded(first), encoded(uncertain), encoded(resolved)]):
            result = self.evaluate(source, staged)
        self.assertEqual(result["outcome"], "ready")
        self.assertIn("targeted recheck", result["reason"])
        self.assertAlmostEqual(audit_graph.items[audit_id]["EstRunCost"], 3 * 0.0036302)
        self.assertIn("unresolved person-rule candidates", audit_graph.items[audit_id]["ProcessingNotes"])

    def test_single_bitmap_emf_is_sent_to_image_assessment(self):
        source = {**SOURCE, "name": "example.docx"}
        self.graph.source = source
        data = word_with_emf()
        self.downloader.download.return_value = data
        for item in (self.original, self.working):
            item["name"] = source["name"]
            item["size"] = len(data)
        facts = {"existing_assessment": EMPTY_EXISTING, "medical": False, "people": [],
                 "subject_status": "other", "primary_subject": None}

        def classify(settings, rules, lists, text, images, *, on_usage, on_confidence=None):
            self.assertEqual(images[0][0], "image/png")
            on_usage(USAGE, MODEL)
            return facts, True

        with patch("evaluate_staged_document.classify_word_images", side_effect=classify):
            result = self.evaluate(source)
        self.assertEqual(result["outcome"], "ready")
        self.assertEqual(result["assessed_word_sha256"], hashlib.sha256(data).hexdigest())

    def test_powerpoint_images_and_sanitization_are_assessed_against_original(self):
        source = {**SOURCE, "name": "example.pptx"}
        self.graph.source = source
        data = powerpoint_fixture(image=True, private_parts=True)
        self.downloader.download.return_value = data
        for item in (self.original, self.working):
            item["name"] = source["name"]
            item["size"] = len(data)
        facts = {"existing_assessment": EMPTY_EXISTING, "medical": False, "people": [],
                 "subject_status": "other", "primary_subject": None}

        def classify(settings, rules, lists, text, images, *, on_usage, on_confidence=None):
            self.assertIn("Jane Example attended.", text)
            self.assertEqual(len(images), 1)
            on_usage(USAGE, MODEL)
            return facts, True

        with patch("evaluate_staged_document.classify_word_images", side_effect=classify):
            result = self.evaluate(source)
        self.assertEqual(result["outcome"], "ready")
        self.assertTrue(result["sanitize_powerpoint"])
        self.assertEqual(result["assessed_powerpoint_sha256"], hashlib.sha256(data).hexdigest())
        self.assertEqual(result["assessed_images_sha256"], hashlib.sha256(data).hexdigest())

    def test_oversized_shape_text_is_held_before_any_model_call(self):
        from extract_content import MAX_TEXT

        source = {**SOURCE, "name": "example.docx"}
        self.graph.source = source
        data = word_with_text_shape(primary=("x" * (MAX_TEXT + 1),))
        self.downloader.download.return_value = data
        for item in (self.original, self.working):
            item["name"] = source["name"]
            item["size"] = len(data)
        with patch("evaluate_staged_document.classify") as text_model, \
             patch("evaluate_staged_document.classify_word_images") as image_model:
            result = self.evaluate(source)
        self.assertEqual(result["outcome"], "uncertain")
        self.assertIn("text exceeds", result["reason"])
        self.assertIn("during Word shape, image and text extraction", result["reason"])
        self.assertIn(f"maximum {MAX_TEXT}", result["reason"])
        text_model.assert_not_called()
        image_model.assert_not_called()

    def test_invalid_person_diagnostic_reports_stage_and_source_validation_failure(self):
        source = {**SOURCE, "name": "example.txt"}
        self.graph.source = source
        self.original["name"] = self.working["name"] = source["name"]
        body = model_response_facts({
            **EMPTY_EXISTING, "medical": False, "people": [], "people_complete": False,
            "subject_status": "other", "primary_subject": None, "person_uncertainties": [{
                "mention": "Private Person", "possible_reference_person": None, "reason": "other"}]})
        response = {"model": MODEL, "usage": USAGE, "status": "completed", "output": [{
            "content": [{"type": "output_text", "text": json.dumps(body)}]}]}
        with patch.dict(SETTINGS["ai"], {"api_key_env_var": "DOC_TEST_KEY",
                                       "responses_endpoint": "https://example.invalid"}), \
             patch.dict("os.environ", {"DOC_TEST_KEY": "test"}), \
             patch("urllib.request.urlopen", return_value=io.BytesIO(json.dumps(response).encode())):
            result = self.evaluate(source)
        self.assertEqual(result["outcome"], "uncertain")
        self.assertIn("during AI text assessment", result["reason"])
        self.assertIn("absent from assessed text in diagnostic 1", result["reason"])
        self.assertIn("could not be source-verified", result["reason"])
        self.assertNotIn("Private Person", result["reason"])
        self.assertNotIn("hello", result["reason"])

    def test_ambiguous_existing_match_does_not_hold_nonmedical_document(self):
        source = {**SOURCE, "name": "example.txt"}
        self.graph.source = source
        self.original["name"] = self.working["name"] = source["name"]
        assessment = {**EMPTY_EXISTING, "existing_ambiguous": ["current resident"]}
        facts = {"medical": False, "people": [], "subject_status": "other",
                 "primary_subject": None, "existing_assessment": assessment}
        def classifier(*args, on_usage, on_confidence=None):
            on_usage(USAGE, MODEL)
            return facts
        with patch("evaluate_staged_document.classify", side_effect=classifier):
            result = self.evaluate(source)
        self.assertEqual(result["outcome"], "ready")
        self.assertEqual(result["existing_assessment"], assessment)
        self.assertNotIn("current resident", result["reason"])

    def test_word_current_person_continues_without_recheck(self):
        data = word_with_names(["Current Resident attended."])
        self.downloader.download.return_value = data
        self.original["size"] = self.working["size"] = len(data)
        audit_graph = AuditGraph()
        self.audit = AuditLog(audit_graph, AUDIT_SETTINGS, processing_mode="Sequential")
        audit_id, _ = self.audit.start_item(filename=SOURCE["name"], source_item_id=42)
        staged = {**STAGED, "audit_item_id": audit_id}
        first = {**EMPTY_EXISTING, "existing_resident_matches": ["Current Resident"],
                 "medical": False, "people": ["Current Resident"], "people_complete": True,
                 "subject_status": "listed_person", "primary_subject": "Current Resident"}
        def response(facts):
            return io.BytesIO(json.dumps({"model": MODEL, "usage": USAGE, "status": "completed",
                          "output": [{"content": [{"type": "output_text", "text": json.dumps(model_response_facts(facts))}]}]}).encode())
        with patch.dict(SETTINGS["ai"], {"api_key_env_var": "TEST_RECHECK_KEY",
                                       "responses_endpoint": "https://example.invalid"}), \
             patch.dict("os.environ", {"TEST_RECHECK_KEY": "test"}), \
             patch("urllib.request.urlopen", return_value=response(first)) as request:
            result = self.evaluate(staged=staged)
        self.assertEqual(result["outcome"], "ready")
        self.assertEqual(result["existing_assessment"]["existing_resident_matches"], ["current resident"])
        self.assertEqual(request.call_count, 1)
        self.assertAlmostEqual(audit_graph.items[audit_id]["EstRunCost"], 0.0036302)
        self.assertNotIn("Current Resident", result["reason"])

    def test_conditional_medical_document_preserves_review_and_uncertainty(self):
        source = {**SOURCE, "name": "example.txt"}
        self.graph.source = source
        self.original["name"] = self.working["name"] = source["name"]
        rule = {**RULES[2], "Review Condition": "Current or former resident associated"}
        for association, expected in (("associated", "to_be_checked"),
                                      ("not_associated", "ready"),
                                      ("uncertain", "uncertain")):
            with self.subTest(association=association):
                facts = {"medical": True, "people": [], "subject_status": "other",
                         "primary_subject": None, "existing_assessment": EMPTY_EXISTING,
                         "medical_resident_association": association}
                def classifier(*args, on_usage, on_confidence=None):
                    on_usage(USAGE, MODEL)
                    return facts
                with patch("evaluate_staged_document.classify", side_effect=classifier), \
                     patch("evaluate_staged_document.recheck_medical_identity", return_value=facts), \
                     patch("test_evaluate_staged_document.RULES", [rule]):
                    result = self.evaluate(source)
                self.assertEqual(result["outcome"], expected)

    def test_medical_person_association_controls_document_review(self):
        source = {**SOURCE, "name": "example.txt"}
        self.graph.source = source
        self.original["name"] = self.working["name"] = source["name"]
        rule = {**RULES[2], "Review Condition": "Current and former staff and residents"}
        for association, expected in (("associated", "to_be_checked"),
                                      ("not_associated", "ready"),
                                      ("uncertain", "uncertain")):
            with self.subTest(association=association):
                facts = {"medical": True, "people": [], "subject_status": "other",
                         "primary_subject": None, "existing_assessment": EMPTY_EXISTING,
                         "medical_person_association": association}
                def classifier(*args, on_usage, on_confidence=None):
                    on_usage(USAGE, MODEL)
                    return facts
                with patch("evaluate_staged_document.classify", side_effect=classifier), \
                     patch("evaluate_staged_document.recheck_medical_identity", return_value=facts), \
                     patch("test_evaluate_staged_document.RULES", [rule]):
                    result = self.evaluate(source)
                self.assertEqual(result["outcome"], expected)

    def test_medical_false_negative_is_rechecked_before_document_routing(self):
        source = {**SOURCE, "name": "example.txt"}
        self.graph.source = source
        self.original["name"] = self.working["name"] = source["name"]
        data = b"Current Resident takes medication."
        self.downloader.download.return_value = data
        self.original["size"] = self.working["size"] = len(data)
        rule = {**RULES[2], "Review Condition": "Current and former staff and residents"}
        first = {**EMPTY_EXISTING, "medical": True, "medical_person_association": "not_associated",
                 "people": [], "people_complete": True, "subject_status": "other", "primary_subject": None}
        def response(body):
            return io.BytesIO(json.dumps({"model": MODEL, "usage": USAGE, "status": "completed",
                          "output": [{"content": [{"type": "output_text", "text": json.dumps(model_response_facts(body))}]}]}).encode())
        audit_graph = AuditGraph()
        self.audit = AuditLog(audit_graph, AUDIT_SETTINGS, processing_mode="Sequential")
        audit_id, _ = self.audit.start_item(filename=source["name"], source_item_id=42)
        staged = {**STAGED, "audit_item_id": audit_id}
        with patch.dict(SETTINGS["ai"], {"api_key_env_var": "DOC_TEST_KEY",
                                       "responses_endpoint": "https://example.invalid"}), \
             patch.dict("os.environ", {"DOC_TEST_KEY": "test"}), \
             patch("test_evaluate_staged_document.RULES", [rule]), \
             patch("urllib.request.urlopen", side_effect=[
                 response(model_response_facts(first)),
                 response({"subject_name": "Current Resident",
                           "subject_evidence": "Current Resident takes medication.",
                           "association": "associated", "ai_confidence": 60})]) as send:
            result = self.evaluate(source, staged)
        self.assertEqual(result["outcome"], "to_be_checked")
        self.assertIn("Medical association rechecked: associated", result["reason"])
        self.assertAlmostEqual(audit_graph.items[audit_id]["EstRunCost"], 2 * 0.0036302)
        self.assertEqual(send.call_count, 2)

    def test_long_grounded_medical_subject_quote_routes_word_to_review(self):
        source = {**SOURCE, "name": "example.docx"}
        self.graph.source = source
        document = Document()
        document.add_paragraph("Current Resident's support review.")
        document.add_paragraph("Routine notes. " * 35)
        document.add_paragraph("They felt dizzy.")
        output = io.BytesIO()
        document.save(output)
        data = output.getvalue()
        self.downloader.download.return_value = data
        for item in (self.original, self.working):
            item["name"] = source["name"]
            item["size"] = len(data)
        text = "Current Resident's support review.\n" + "Routine notes. " * 35 + "\nThey felt dizzy."
        rule = {**RULES[2], "Review Condition": "Current and former staff and residents"}
        facts = {"medical": True, "medical_person_association": "associated",
                 "people": [], "subject_status": "other", "primary_subject": None,
                 "existing_assessment": EMPTY_EXISTING, "medical_uncertainties": []}
        body = {"medical": True, "medical_evidence": "They felt dizzy.",
                "subject_name": "Current Resident", "subject_evidence": text,
                "association": "associated", "ai_confidence": 80}
        response = {"model": MODEL, "usage": USAGE, "status": "completed", "output": [{
            "content": [{"type": "output_text", "text": json.dumps(body)}]}]}

        def classifier(*args, on_usage, on_confidence=None):
            on_usage(USAGE, MODEL)
            return facts

        for quotation, note in ((text, "subject quotation shortened"),
                                ("invented subject quotation", "association unverified")):
            audit_graph = AuditGraph()
            self.audit = AuditLog(audit_graph, AUDIT_SETTINGS, processing_mode="Sequential")
            audit_id, _ = self.audit.start_item(filename=source["name"], source_item_id=42)
            staged = {**STAGED, "audit_item_id": audit_id}
            response["output"][0]["content"][0]["text"] = json.dumps({**body, "subject_evidence": quotation})
            with self.subTest(quotation=note), \
                 patch("evaluate_staged_document.classify", side_effect=classifier), \
                 patch("test_evaluate_staged_document.RULES", [rule]), \
                 patch.dict(SETTINGS["ai"], {"api_key_env_var": "DOC_TEST_KEY",
                                           "responses_endpoint": "https://example.invalid"}), \
                 patch.dict("os.environ", {"DOC_TEST_KEY": "test"}), \
                 patch("urllib.request.urlopen", return_value=io.BytesIO(json.dumps(response).encode())):
                result = self.evaluate(source, staged)
                self.assertEqual(result["outcome"], "to_be_checked")
                self.assertIn(note, result["reason"])

    def test_word_image_medical_recheck_uses_images_and_preserves_safety(self):
        source = {**SOURCE, "name": "example.docx"}
        self.graph.source = source
        data = word_with_image("Current Staff reported that an unnamed service user missed medication.")
        self.downloader.download.return_value = data
        for item in (self.original, self.working):
            item["name"] = source["name"]
            item["size"] = len(data)
        rule = {**RULES[2], "Review Condition": "Current and former staff and residents"}

        def response(body):
            return io.BytesIO(json.dumps({"model": MODEL, "usage": USAGE, "status": "completed",
                          "output": [{"content": [{"type": "output_text", "text": json.dumps(model_response_facts(body))}]}]}).encode())

        cases = [
            ("not_associated", False, {"subject_name": None, "subject_evidence": "an unnamed service user missed medication",
                     "association": "not_associated", "ai_confidence": 60}, "ready", 2),
            ("not_associated", False, {"subject_name": "Current Staff", "subject_evidence": "Current Staff takes medication.",
                     "association": "associated", "ai_confidence": 60}, "to_be_checked", 2),
            ("associated", False, {"subject_name": None,
                     "subject_evidence": "an unnamed service user missed medication",
                     "association": "not_associated", "ai_confidence": 60}, "ready", 2),
            ("associated", False, {"subject_name": None, "subject_evidence": None,
                     "association": "not_associated", "ai_confidence": 60}, "ready", 2),
            ("uncertain", False, {"subject_name": None, "subject_evidence": None,
                     "association": "not_associated", "ai_confidence": 60}, "ready", 2),
            ("not_associated", False, {"subject_name": None,
                     "subject_evidence": "Current Staff reported that an unnamed service user missed medication.",
                     "association": "not_associated", "ai_confidence": 60}, "ready", 2),
            ("associated", False, {"subject_name": "Current Staff", "subject_evidence": "Current Staff takes medication.",
                     "association": "associated", "ai_confidence": 60}, "to_be_checked", 2),
            ("associated", False, {"subject_name": None, "subject_evidence": None,
                     "association": "uncertain", "ai_confidence": 60}, "to_be_checked", 2),
            ("not_associated", True, {"subject_name": None, "subject_evidence": None,
                     "association": "not_associated", "ai_confidence": 60}, "uncertain", 2),
            ("associated", True, {"subject_name": None, "subject_evidence": None,
                     "association": "not_associated", "ai_confidence": 60}, "uncertain", 2),
            ("associated", False, {"subject_name": "Current Staff", "subject_evidence": "invented",
                     "medical_evidence": "Current Staff takes medication.",
                     "association": "associated", "ai_confidence": 60}, "to_be_checked", 2),
            ("associated", True, {"subject_name": "Current Staff", "subject_evidence": "invented",
                     "medical_evidence": "Current Staff takes medication.",
                     "association": "associated", "ai_confidence": 60}, "uncertain", 2),
        ]
        for association, sensitive, second, expected, calls in cases:
            with self.subTest(association=association, sensitive=sensitive, expected=expected):
                if expected == "to_be_checked" or second.get("association") == "associated":
                    data = word_with_image("Current Staff takes medication.")
                else:
                    data = word_with_image("Current Staff reported that an unnamed service user missed medication.")
                self.downloader.download.return_value = data
                self.original["size"] = self.working["size"] = len(data)
                first = {**EMPTY_EXISTING, "existing_staff_matches": ["Current Staff"],
                         "medical": True, "medical_person_association": association,
                         "people": [], "people_complete": True, "subject_status": "other",
                         "primary_subject": None,
                         "images": [{"index": 1, "text": "", "sensitive": sensitive}]}
                responses = [response(model_response_facts(first))]
                if second is not None:
                    responses.append(response(second))
                audit_graph = AuditGraph()
                self.audit = AuditLog(audit_graph, AUDIT_SETTINGS, processing_mode="Sequential")
                audit_id, _ = self.audit.start_item(filename=source["name"], source_item_id=42)
                staged = {**STAGED, "audit_item_id": audit_id}
                with patch.dict(SETTINGS["ai"], {"api_key_env_var": "DOC_TEST_KEY",
                                               "responses_endpoint": "https://example.invalid"}), \
                     patch.dict("os.environ", {"DOC_TEST_KEY": "test"}), \
                     patch("test_evaluate_staged_document.RULES", [rule]), \
                     patch("urllib.request.urlopen", side_effect=responses) as send:
                    result = self.evaluate(source, staged)
                self.assertEqual(result["outcome"], expected)
                self.assertEqual(send.call_count, calls)
                if calls == 2:
                    payload = json.loads(send.call_args_list[1].args[0].data)
                    self.assertTrue(any(part["type"] == "input_image"
                                        for part in payload["input"][0]["content"]))
                    self.assertAlmostEqual(audit_graph.items[audit_id]["EstRunCost"], 2 * 0.0036302)
                    self.assertEqual(audit_graph.items[audit_id]["AIConfidence"], 60)
                if second and second["association"] == "associated":
                    self.assertIn("Current Staff takes medication.", result["reason"])
                if sensitive:
                    self.assertIn("image content is sensitive or could not be verified", result["reason"])

    def test_word_person_retry_retains_current_assessment_and_reaches_medical_recheck(self):
        source = {**SOURCE, "name": "example.docx"}
        self.graph.source = source
        data = word_with_image(
            "Current Staff reported that Taylor Sample called about an unnamed service user "
            "who missed medication.")
        self.downloader.download.return_value = data
        for item in (self.original, self.working):
            item["name"] = source["name"]
            item["size"] = len(data)
        rule = {**RULES[2], "Review Condition": "Current and former staff and residents"}

        def response(body):
            return io.BytesIO(json.dumps({"model": MODEL, "usage": USAGE, "status": "completed",
                          "output": [{"content": [{"type": "output_text", "text": json.dumps(model_response_facts(body))}]}]}).encode())

        cases = [(association, "not_reference_person", False)
                 for association in ("associated", "not_associated", "uncertain")]
        cases.extend([("associated", "uncertain", False), ("associated", "not_reference_person", True)])
        for association, resolution, sensitive in cases:
            with self.subTest(association=association, resolution=resolution, sensitive=sensitive):
                first = {**EMPTY_EXISTING, "existing_staff_matches": ["Current Staff"],
                         "medical": True, "medical_person_association": association,
                         "people": [], "people_complete": False, "subject_status": "other",
                         "primary_subject": None,
                         "person_uncertainties": [{"mention": "Taylor Sample",
                                                  "possible_reference_person": None,
                                                  "reason": "ambiguous_reference"}],
                         "images": [{"index": 1, "text": "", "sensitive": sensitive}]}
                second = {**first, "people_complete": True, "person_uncertainties": [],
                          "ai_confidence": 70, "person_recheck": [
                              {"candidate": "Taylor Sample", "resolution": resolution}]}
                audit_graph = AuditGraph()
                self.audit = AuditLog(audit_graph, AUDIT_SETTINGS, processing_mode="Sequential")
                audit_id, _ = self.audit.start_item(filename=source["name"], source_item_id=42)
                staged = {**STAGED, "audit_item_id": audit_id}
                with patch.dict(SETTINGS["ai"], {"api_key_env_var": "DOC_TEST_KEY",
                                               "responses_endpoint": "https://example.invalid"}), \
                     patch.dict("os.environ", {"DOC_TEST_KEY": "test"}), \
                     patch("test_evaluate_staged_document.RULES", [rule, RULES[3]]), \
                     patch("urllib.request.urlopen", side_effect=[
                         response(model_response_facts(first)), response(model_response_facts(second)),
                         response({"subject_name": None, "subject_evidence": None,
                                   "association": "not_associated", "ai_confidence": 60})]) as send:
                    result = self.evaluate(source, staged)
                expected = "ready" if resolution == "not_reference_person" and not sensitive else "uncertain"
                calls = 3 if resolution == "not_reference_person" else 2
                self.assertEqual(result["outcome"], expected, result["reason"])
                self.assertEqual(send.call_count, calls)
                self.assertEqual(result["existing_assessment"]["existing_staff_matches"], ["current staff"])
                schema = json.loads(send.call_args_list[1].args[0].data)["text"]["format"]["schema"]
                self.assertEqual(set(schema["properties"]),
                                 {"people_complete", "person_recheck", "person_uncertainties", "ai_confidence"})
                self.assertAlmostEqual(audit_graph.items[audit_id]["EstRunCost"], calls * 0.0036302)
                self.assertEqual(audit_graph.items[audit_id]["AIConfidence"],
                                 None if resolution == "uncertain" else 60)

    def test_unrelated_current_identity_ambiguity_does_not_override_medical_rule(self):
        source = {**SOURCE, "name": "example.txt"}
        self.graph.source = source
        self.original["name"] = self.working["name"] = source["name"]
        rule = {**RULES[2], "Review Condition": "Current and former staff and residents"}
        assessment = {**EMPTY_EXISTING, "existing_ambiguous": ["current staff"]}
        for medical, association, expected in (
                (True, "associated", "to_be_checked"),
                (True, "not_associated", "ready"),
                (True, "uncertain", "uncertain"),
                (None, "not_associated", "ready")):
            with self.subTest(medical=medical, association=association):
                facts = {"medical": medical, "people": [], "subject_status": "other",
                         "primary_subject": None, "existing_assessment": assessment,
                         "medical_person_association": association}
                def classifier(*args, on_usage, on_confidence=None):
                    on_usage(USAGE, MODEL)
                    return facts
                with patch("evaluate_staged_document.classify", side_effect=classifier), \
                     patch("evaluate_staged_document.recheck_medical_identity", return_value=facts), \
                     patch("test_evaluate_staged_document.RULES", [rule]):
                    result = self.evaluate(source)
                self.assertEqual(result["outcome"], expected)

    def test_unsupported_content_is_held_without_calling_model(self):
        with patch("evaluate_staged_document.classify") as classifier:
            result = self.evaluate()
        self.assertEqual(result["outcome"], "uncertain")
        self.assertIn("Invalid document format", result["reason"])
        classifier.assert_not_called()

    def test_model_failure_is_explicitly_held(self):
        source = {**SOURCE, "name": "example.txt"}
        self.graph.source = source
        self.original["name"] = self.working["name"] = source["name"]
        with patch("evaluate_staged_document.classify", side_effect=PocError("model unavailable")):
            result = self.evaluate(source)
        self.assertEqual(result["outcome"], "uncertain")
        self.assertIn("model unavailable", result["reason"])
        self.assertIn("cost unknown", result["reason"])
        self.assertTrue(self.audit.is_ai_cost_unknown("audit-id"))

    def test_invalid_model_confidence_is_held_and_not_recorded(self):
        source = {**SOURCE, "name": "example.txt"}
        self.graph.source = source
        self.original["name"] = self.working["name"] = source["name"]
        audit_graph = AuditGraph()
        self.audit = AuditLog(audit_graph, AUDIT_SETTINGS, processing_mode="Sequential")
        audit_id, _ = self.audit.start_item(filename=source["name"], source_item_id=42)
        staged = {**STAGED, "audit_item_id": audit_id}
        facts = {**EMPTY_EXISTING, "medical": False, "people": [], "people_complete": True,
                 "subject_status": "other", "primary_subject": None, "ai_confidence": 101}
        response = {"model": MODEL, "usage": USAGE, "status": "completed",
                    "output": [{"content": [{"type": "output_text",
                                             "text": json.dumps(model_response_facts(facts))}]}]}
        with patch.dict(SETTINGS["ai"], {"api_key_env_var": "DOC_TEST_KEY",
                                       "responses_endpoint": "https://example.invalid"}), \
             patch.dict("os.environ", {"DOC_TEST_KEY": "test"}), \
             patch("urllib.request.urlopen", return_value=io.BytesIO(json.dumps(response).encode())):
            result = self.evaluate(source, staged)
        self.assertEqual(result["outcome"], "uncertain")
        self.assertIn("confidence", result["reason"])
        self.assertIsNone(audit_graph.items[audit_id]["AIConfidence"])
        self.assertAlmostEqual(audit_graph.items[audit_id]["EstRunCost"], 0.0036302)

    def test_word_first_names_use_context_and_uncertain_cases_are_held(self):
        source = {**SOURCE, "name": "example.docx"}
        self.graph.source = source
        data = word_with_names(["Jane Example attended."], ["Ja", "ne spoke."])
        self.downloader.download.return_value = data
        for item in (self.original, self.working):
            item["name"] = source["name"]
            item["size"] = len(data)
        facts = {"existing_assessment": EMPTY_EXISTING, "medical": False, "people": ["Jane Example"], "people_complete": True,
                 "subject_status": "listed_person", "primary_subject": "Jane Example"}

        def classifier(*args, on_usage, word_name_context, on_confidence=None):
            self.assertIn("Jane spoke.", word_name_context["paragraphs"])
            on_usage(USAGE, MODEL)
            return facts, [{"first_name": "jane", "assessment": classification}]

        with patch("evaluate_staged_document.classify", side_effect=classifier):
            classification = "all_target"
            result = self.evaluate(source)
            self.assertEqual(result["names_to_redact"], ["jane", "jane example"])
            classification = "all_other"
            result = self.evaluate(source)
            self.assertEqual(result["names_to_redact"], ["jane example"])
            classification = "uncertain"
            result = self.evaluate(source)
            self.assertEqual(result["outcome"], "uncertain")
            self.assertIn("first-name references could not be resolved", result["reason"])

    def test_word_first_name_context_also_gets_medical_recheck(self):
        source = {**SOURCE, "name": "example.docx"}
        self.graph.source = source
        data = word_with_names(
            ["Jane Example reported an unnamed service user missed medication."],
            ["Jane reported the incident."])
        self.downloader.download.return_value = data
        for item in (self.original, self.working):
            item["name"] = source["name"]
            item["size"] = len(data)
        rule = {**RULES[2], "Review Condition": "Current and former staff and residents"}
        facts = {"existing_assessment": EMPTY_EXISTING, "medical": True,
                 "medical_person_association": "uncertain",
                 "medical_uncertainties": [{"scope": "medical_person_association",
                                             "reason": "exact_listed_person_in_text",
                                             "person": "jane example"}],
                 "people": ["Jane Example"], "people_complete": True,
                 "subject_status": "listed_person", "primary_subject": "Jane Example"}
        body = {"medical": True, "medical_evidence": "missed medication",
                "subject_name": None, "subject_evidence": None,
                "association": "not_associated", "ai_confidence": 70}
        response = {"model": MODEL, "usage": USAGE, "status": "completed",
                    "output": [{"content": [{"type": "output_text", "text": json.dumps(body)}]}]}

        def classifier(*args, on_usage, word_name_context, on_confidence=None):
            on_usage(USAGE, MODEL)
            return facts, [{"first_name": "jane", "assessment": classification}]

        for classification, outcome in (("all_target", "ready_after_redaction"),
                                        ("uncertain", "uncertain")):
            with self.subTest(classification=classification):
                audit_graph = AuditGraph()
                self.audit = AuditLog(audit_graph, AUDIT_SETTINGS, processing_mode="Sequential")
                audit_id, _ = self.audit.start_item(filename=source["name"], source_item_id=42)
                with patch.dict(SETTINGS["ai"], {"api_key_env_var": "DOC_TEST_KEY",
                                                "responses_endpoint": "https://example.invalid"}), \
                     patch.dict("os.environ", {"DOC_TEST_KEY": "test"}), \
                     patch("test_evaluate_staged_document.RULES", [rule, RULES[3]]), \
                     patch("evaluate_staged_document.classify", side_effect=classifier), \
                     patch("urllib.request.urlopen",
                           return_value=io.BytesIO(json.dumps(response).encode())) as send:
                    result = self.evaluate(source, {**STAGED, "audit_item_id": audit_id})
                self.assertEqual(result["outcome"], outcome, result["reason"])
                self.assertEqual(send.call_count, 1)
                self.assertAlmostEqual(audit_graph.items[audit_id]["EstRunCost"], 2 * 0.0036302)
                if classification == "all_target":
                    self.assertEqual(result["names_to_redact"], ["jane", "jane example"])
                else:
                    self.assertIn("first-name references could not be resolved", result["reason"])

    def test_service_group_reporter_does_not_make_medical_subject_a_listed_person(self):
        source = {**SOURCE, "name": "example.docx"}
        self.graph.source = source
        text = ("A member of staff at a service reported that service user XY missed medication. "
                "Current Staff received the report.")
        data = word_with_names([text])
        self.downloader.download.return_value = data
        for item in (self.original, self.working):
            item["name"] = source["name"]
            item["size"] = len(data)
        rule = {**RULES[2], "Review Condition": "Current and former staff and residents"}
        first = {**EMPTY_EXISTING, "existing_staff_matches": ["Current Staff"],
                 "medical": True, "medical_person_association": "uncertain",
                 "medical_uncertainties": [{"scope": "medical_person_association",
                                             "reason": "other", "person": None}],
                 "people": [], "people_complete": True, "subject_status": "other", "primary_subject": None}
        second = {"medical": True, "medical_evidence": "missed medication",
                  "subject_name": None, "subject_evidence": None,
                  "association": "not_associated", "ai_confidence": 70}

        def response(body):
            return io.BytesIO(json.dumps({
                "model": MODEL, "usage": USAGE, "status": "completed",
                "output": [{"content": [{"type": "output_text", "text": json.dumps(body)}]}],
            }).encode())

        audit_graph = AuditGraph()
        self.audit = AuditLog(audit_graph, AUDIT_SETTINGS, processing_mode="Sequential")
        audit_id, _ = self.audit.start_item(filename=source["name"], source_item_id=42)
        with patch.dict(SETTINGS["ai"], {"api_key_env_var": "DOC_TEST_KEY",
                                        "responses_endpoint": "https://example.invalid"}), \
             patch.dict("os.environ", {"DOC_TEST_KEY": "test"}), \
             patch("test_evaluate_staged_document.RULES", [rule]), \
             patch("urllib.request.urlopen", side_effect=[
                 response(model_response_facts(first)), response(second)]):
            result = self.evaluate(source, {**STAGED, "audit_item_id": audit_id})
        self.assertEqual(result["outcome"], "ready", result["reason"])

    def test_word_image_clearance_is_bound_to_assessed_bytes_and_uncertain_is_held(self):
        source = {**SOURCE, "name": "example.docx"}
        self.graph.source = source
        data = word_with_image()
        self.downloader.download.return_value = data
        for item in (self.original, self.working):
            item["name"] = source["name"]
            item["size"] = len(data)

        def classifier(*args, on_usage, on_confidence=None):
            on_usage(USAGE, MODEL)
            return ({"existing_assessment": EMPTY_EXISTING, "medical": False, "people": [], "people_complete": True,
                     "subject_status": "other", "primary_subject": None}, True)

        with patch("evaluate_staged_document.classify_word_images", side_effect=classifier):
            result = self.evaluate(source)
        self.assertEqual(result["assessed_word_sha256"], hashlib.sha256(data).hexdigest())
        self.assertNotEqual(result["outcome"], "uncertain")
        self.audit.costs.clear()
        with patch("evaluate_staged_document.classify_word_images",
                   side_effect=lambda *args, on_usage, on_confidence: (
                       classifier(*args, on_usage=on_usage)[0], False)):
            result = self.evaluate(source)
        self.assertEqual(result["outcome"], "uncertain")
        self.assertNotIn("assessed_word_sha256", result)

    def test_cid_link_is_removed_only_after_image_is_cleared(self):
        source = {**SOURCE, "name": "example.docx"}
        self.graph.source = source
        data = word_with_cid_link()
        self.downloader.download.return_value = data
        for item in (self.original, self.working):
            item["name"] = source["name"]
            item["size"] = len(data)
        facts = {"existing_assessment": EMPTY_EXISTING, "medical": False, "people": [],
                 "people_complete": True, "subject_status": "other", "primary_subject": None}
        def classifier(*args, on_usage, on_confidence=None):
            self.assertEqual(len(args[4]), 1)
            on_usage(USAGE, MODEL)
            return facts, True
        with patch("evaluate_staged_document.classify_word_images", side_effect=classifier):
            result = self.evaluate(source)
        self.assertEqual(result["outcome"], "ready")
        self.assertTrue(result["remove_word_cid_links"])
        self.assertEqual(result["assessed_word_sha256"], hashlib.sha256(data).hexdigest())
        with patch("evaluate_staged_document.classify_word_images",
                   return_value=(facts, False)):
            result = self.evaluate(source)
        self.assertEqual(result["outcome"], "uncertain")
        self.assertNotIn("remove_word_cid_links", result)

    def test_external_link_cache_reaches_classifier_and_limitation_is_recorded(self):
        source = {**SOURCE, "name": "example.xlsx"}
        self.graph.source = source
        data = workbook_with_external_link()
        self.downloader.download.return_value = data
        for item in (self.original, self.working):
            item["name"] = source["name"]
            item["size"] = len(data)
        facts = {"existing_assessment": EMPTY_EXISTING, "medical": False, "people": [],
                 "people_complete": True, "subject_status": "other", "primary_subject": None}
        def classifier(settings, rules, lists, text, *, on_usage, on_confidence=None, **kwargs):
            self.assertIn("Cached person text", text)
            on_usage(USAGE, MODEL)
            return facts
        with patch.dict(SETTINGS, {"excel": {"ignore_formulas": True, "ignore_external_links": True}}), \
             patch("evaluate_staged_document.classify", side_effect=classifier):
            result = self.evaluate(source)
        self.assertEqual(result["outcome"], "ready")
        self.assertIn("cached linked data was included in content assessment", result["reason"])
        self.assertIn("future linked changes were not assessed", result["reason"])

    def test_excel_vision_assessment_clears_logos_but_not_sensitive_or_unreadable_images(self):
        source = {**SOURCE, "name": "example.xlsx"}
        self.graph.source = source
        data = workbook_with_image()
        self.downloader.download.return_value = data
        for item in (self.original, self.working):
            item["name"] = source["name"]
            item["size"] = len(data)
        for sensitive in (False, True, None):
            with self.subTest(sensitive=sensitive):
                facts = model_response_facts({
                    **EMPTY_EXISTING, "medical": False, "people": [], "people_complete": True,
                    "subject_status": "other", "primary_subject": None,
                    "images": [{"index": 1, "text": "Organisation logo", "sensitive": sensitive}]})
                response = {"model": MODEL, "usage": USAGE, "status": "completed",
                            "output": [{"content": [{"type": "output_text", "text": json.dumps(facts)}]}]}
                with patch.dict(SETTINGS["ai"], {"api_key_env_var": "DOC_TEST_KEY",
                                                "responses_endpoint": "https://example.invalid"}), \
                     patch.dict("os.environ", {"DOC_TEST_KEY": "test"}), \
                     patch("urllib.request.urlopen",
                           return_value=io.BytesIO(json.dumps(response).encode())) as send:
                    result = self.evaluate(source)
                self.assertEqual(result["outcome"], "ready" if sensitive is False else "uncertain")
                if sensitive is False:
                    self.assertEqual(result["assessed_images_sha256"], hashlib.sha256(data).hexdigest())
                else:
                    self.assertNotIn("assessed_images_sha256", result)
                payload = json.loads(send.call_args.args[0].data)
                content = payload["input"][0]["content"]
                self.assertEqual(sum(part["type"] == "input_image" for part in content), 1)
                self.assertIn("Routine service totals.", content[0]["text"])
                self.assertIn("ordinary organisational logo", payload["instructions"])

    def test_excel_logo_clearance_does_not_override_medical_rule(self):
        source = {**SOURCE, "name": "example.xlsx"}
        self.graph.source = source
        data = workbook_with_image("Clinical assessment of Jane Example.")
        self.downloader.download.return_value = data
        for item in (self.original, self.working):
            item["name"] = source["name"]
            item["size"] = len(data)

        def classifier(*args, on_usage, on_confidence=None):
            on_usage(USAGE, MODEL)
            return ({"existing_assessment": EMPTY_EXISTING, "medical": True,
                     "people": ["Jane Example"], "people_complete": True,
                     "subject_status": "listed_person", "primary_subject": "Jane Example"}, True)

        with patch("evaluate_staged_document.classify_word_images", side_effect=classifier):
            result = self.evaluate(source)
        self.assertEqual(result["outcome"], "to_be_checked")
        self.assertEqual(result["names_to_redact"], ["jane example"])

    def test_excel_images_and_formulas_are_assessed_together(self):
        source = {**SOURCE, "name": "example.xlsx"}
        self.graph.source = source
        data = workbook_with_image(formula=True)
        self.downloader.download.return_value = data
        for item in (self.original, self.working):
            item["name"] = source["name"]
            item["size"] = len(data)
        facts = model_response_facts({
            **EMPTY_EXISTING, "medical": False, "people": ["Jane Example"], "people_complete": True,
            "subject_status": "listed_person", "primary_subject": "Jane Example",
            "formula_uncertainty_only": False,
            "images": [{"index": 1, "text": "", "sensitive": False}]})
        response = {"model": MODEL, "usage": USAGE, "status": "completed",
                    "output": [{"content": [{"type": "output_text", "text": json.dumps(facts)}]}]}
        with patch.dict(SETTINGS, {"excel": {"ignore_formulas": True}}), \
             patch.dict(SETTINGS["ai"], {"api_key_env_var": "DOC_TEST_KEY",
                                        "responses_endpoint": "https://example.invalid"}), \
             patch.dict("os.environ", {"DOC_TEST_KEY": "test"}), \
             patch("urllib.request.urlopen",
                   return_value=io.BytesIO(json.dumps(response).encode())) as send:
            result = self.evaluate(source)
        self.assertEqual(result["outcome"], "ready_after_redaction", result["reason"])
        payload = json.loads(send.call_args.args[0].data)
        self.assertIn("formula_uncertainty_only", payload["text"]["format"]["schema"]["required"])
        self.assertIn("Saved result", payload["input"][0]["content"][0]["text"])

    def test_formula_workbooks_get_medical_recheck_without_clearing_other_holds(self):
        source = {**SOURCE, "name": "example.xlsx"}
        medical = {**RULES[2], "Review Condition": "Current and former staff and residents"}

        def response(body):
            return io.BytesIO(json.dumps({
                "model": MODEL, "usage": USAGE, "status": "completed",
                "output": [{"content": [{"type": "output_text", "text": json.dumps(body)}]}],
            }).encode())

        cases = (
            ("not_associated", True, None, "ready"),
            ("associated", True, None, "to_be_checked"),
            ("uncertain", True, None, "uncertain"),
            ("not_associated", True, True, "uncertain"),
            ("not_associated", False, None, "uncertain"),
        )
        for association, ignore_formulas, sensitive_image, expected in cases:
            with self.subTest(association=association, ignore_formulas=ignore_formulas,
                              sensitive_image=sensitive_image):
                self.setUp()
                self.graph.source = source
                text = ("Current Resident takes medication." if association == "associated"
                        else "An unnamed patient takes medication.")
                if sensitive_image is not None:
                    data = workbook_with_image(text, formula=True)
                else:
                    book = Workbook()
                    book.active["A1"] = text
                    book.active["A2"] = "=1+1"
                    stream = io.BytesIO()
                    book.save(stream)
                    book.close()
                    data = stream.getvalue()
                self.downloader.download.return_value = data
                for item in (self.original, self.working):
                    item["name"] = source["name"]
                    item["size"] = len(data)
                audit_graph = AuditGraph()
                self.audit = AuditLog(audit_graph, AUDIT_SETTINGS, processing_mode="Sequential")
                audit_id, _ = self.audit.start_item(filename=source["name"], source_item_id=42)
                first = model_response_facts({
                    **EMPTY_EXISTING, "medical": True, "medical_person_association": "uncertain",
                    "medical_uncertainties": [], "people": [], "people_complete": True,
                    "subject_status": "other", "primary_subject": None,
                })
                if ignore_formulas:
                    first["formula_uncertainty_only"] = False
                if sensitive_image is not None:
                    first["images"] = [{"index": 1, "text": "", "sensitive": sensitive_image,
                                        "signature_only": False}]
                second = {
                    "medical": True, "medical_evidence": text,
                    "subject_name": "Current Resident" if association == "associated" else None,
                    "subject_evidence": text if association == "associated" else None,
                    "association": association, "ai_confidence": 65,
                }
                with patch.dict(SETTINGS, {"excel": {"ignore_formulas": ignore_formulas}}), \
                     patch.dict(SETTINGS["ai"], {"api_key_env_var": "DOC_TEST_KEY",
                                                "responses_endpoint": "https://example.invalid"}), \
                     patch.dict("os.environ", {"DOC_TEST_KEY": "test"}), \
                     patch("test_evaluate_staged_document.RULES", [medical]), \
                     patch("urllib.request.urlopen",
                           side_effect=[response(first), response(second)]) as send:
                    result = self.evaluate(source, {**STAGED, "audit_item_id": audit_id})
                self.assertEqual(result["outcome"], expected, result["reason"])
                self.assertEqual(send.call_count, 2)
                self.assertAlmostEqual(audit_graph.items[audit_id]["EstRunCost"], 2 * 0.0036302)
                self.assertEqual(audit_graph.items[audit_id]["AIConfidence"], 65)
                self.assertEqual(audit_graph.items[audit_id]["FormulasPresent"], "Yes")
                if sensitive_image is not None:
                    payload = json.loads(send.call_args.args[0].data)
                    self.assertEqual(payload["input"][0]["content"][-1]["type"], "input_image")
                    self.assertIn("image content is sensitive", result["reason"])
                if not ignore_formulas:
                    self.assertIn("formula results could not be verified", result["reason"])
                else:
                    self.assertIn("may remain unredacted, stale or missing", result["reason"])

    def test_word_image_uncertainty_does_not_override_stop(self):
        source = {**SOURCE, "name": "example.docx"}
        self.graph.source = source
        data = word_with_image()
        self.downloader.download.return_value = data
        for item in (self.original, self.working):
            item["name"] = source["name"]
            item["size"] = len(data)
        rules = [dict(rule) for rule in RULES]
        rules[2]["Matched Action"] = "Stop"

        def classifier(*args, on_usage, on_confidence=None):
            on_usage(USAGE, MODEL)
            return ({"existing_assessment": EMPTY_EXISTING, "medical": True, "people": [], "people_complete": True,
                     "subject_status": "other", "primary_subject": None}, False)

        with patch("evaluate_staged_document.classify_word_images", side_effect=classifier), \
             patch("test_evaluate_staged_document.RULES", rules):
            result = self.evaluate(source)
        self.assertEqual(result["outcome"], "do_not_share")

    def test_unverified_formula_analyses_readable_text_but_holds_result(self):
        source = {**SOURCE, "name": "example.xlsx"}
        self.graph.source = source
        book = Workbook()
        book.active["A1"] = "Jane Example attended"
        book.active["A2"] = '=CONCAT("private formula text",A1)'
        hidden = book.create_sheet("Hidden")
        hidden.sheet_state = "hidden"
        hidden["A1"] = "Additional context"
        stream = io.BytesIO()
        book.save(stream)
        book.close()
        data = stream.getvalue()
        self.downloader.download.return_value = data
        for item in (self.original, self.working):
            item["name"] = source["name"]
            item["size"] = len(data)
        facts = {"existing_assessment": EMPTY_EXISTING, "medical": False, "people": ["Jane Example"],
                 "subject_status": "listed_person", "primary_subject": "Jane Example"}

        def classify(*args, on_usage, on_confidence=None):
            self.assertIn("Jane Example attended", args[-1])
            self.assertIn("Additional context", args[-1])
            self.assertNotIn("private formula text", args[-1])
            on_usage(USAGE, MODEL)
            return facts

        with patch("evaluate_staged_document.classify", side_effect=classify):
            result = self.evaluate(source)
        self.assertEqual(result["outcome"], "uncertain")
        self.assertEqual(result["names_to_redact"], ["jane example"])
        self.assertIn("formula results could not be verified", result["reason"])
        self.assertAlmostEqual(self.audit.costs["audit-id"], 0.0036302)

    def test_formulas_are_sent_for_assessment_without_holding_workbook(self):
        source = {**SOURCE, "name": "example.xlsx"}
        self.graph.source = source
        book = Workbook()
        book.active["A1"] = "Jane Example attended"
        book.active["A2"] = '="private formula text"'
        stream = io.BytesIO()
        book.save(stream)
        book.close()
        data = stream.getvalue()
        self.downloader.download.return_value = data
        for item in (self.original, self.working):
            item["name"] = source["name"]
            item["size"] = len(data)

        def classifier(*args, on_usage, formula_uncertainty_allowed, on_confidence=None):
            self.assertIn("Jane Example attended", args[-1])
            self.assertIn('="private formula text"', args[-1])
            self.assertIn("Saved result (may be stale): [unavailable]", args[-1])
            self.assertTrue(formula_uncertainty_allowed)
            on_usage(USAGE, MODEL)
            return {"existing_assessment": EMPTY_EXISTING, "medical": False, "people": ["Jane Example"], "people_complete": True,
                    "subject_status": "listed_person", "primary_subject": "Jane Example"}

        settings = {**SETTINGS, "excel": {"ignore_formulas": True}}
        with patch("evaluate_staged_document.classify", side_effect=classifier), \
             patch("test_evaluate_staged_document.SETTINGS", settings):
            result = self.evaluate(source)
        self.assertEqual(result["outcome"], "ready_after_redaction")
        self.assertIn("may remain unredacted, stale or missing", result["reason"])
        self.assertTrue(self.audit.formulas["audit-id"])
        self.assertEqual(result["names_to_redact"], ["jane example"])

    def test_unverified_formulas_do_not_hold_unrelated_undetermined_medical_status(self):
        source = {**SOURCE, "name": "example.xlsx"}
        self.graph.source = source
        book = Workbook()
        book.active["A1"] = "Jane Example attended"
        book.active["A2"] = '="private formula text"'
        stream = io.BytesIO()
        book.save(stream)
        book.close()
        data = stream.getvalue()
        self.downloader.download.return_value = data
        for item in (self.original, self.working):
            item["name"] = source["name"]
            item["size"] = len(data)
        medical = {**RULES[2], "Review Condition": "Current and former staff and residents"}
        facts = {"existing_assessment": EMPTY_EXISTING, "medical": None,
                 "medical_person_association": "not_associated",
                 "people": ["Jane Example"], "subject_status": "listed_person",
                 "primary_subject": "Jane Example"}
        def classifier(*args, on_usage, formula_uncertainty_allowed, on_confidence=None):
            on_usage(USAGE, MODEL)
            return facts
        with patch("evaluate_staged_document.classify", side_effect=classifier), \
             patch("test_evaluate_staged_document.RULES", [medical, RULES[3]]), \
             patch("test_evaluate_staged_document.SETTINGS", {**SETTINGS, "excel": {"ignore_formulas": True}}):
            result = self.evaluate(source)
        self.assertEqual(result["outcome"], "ready_after_redaction")
        self.assertEqual(result["names_to_redact"], ["jane example"])
        self.assertIn("may remain unredacted, stale or missing", result["reason"])

    def test_unverified_formula_does_not_override_a_stop(self):
        source = {**SOURCE, "name": "example.xlsx"}
        self.graph.source = source
        book = Workbook()
        book.active["A1"] = "Review"
        book.active["A2"] = "=1+1"
        stream = io.BytesIO()
        book.save(stream)
        book.close()
        data = stream.getvalue()
        self.downloader.download.return_value = data
        for item in (self.original, self.working):
            item["name"] = source["name"]
            item["size"] = len(data)
        rules = [dict(rule) for rule in RULES]
        rules[2]["Matched Action"] = "Stop"

        def classify(*args, on_usage, on_confidence=None):
            on_usage(USAGE, MODEL)
            return {"existing_assessment": EMPTY_EXISTING, "medical": True, "people": [], "subject_status": "other", "primary_subject": None}

        with patch("evaluate_staged_document.classify", side_effect=classify), \
             patch("test_evaluate_staged_document.RULES", rules):
            result = self.evaluate(source)
        self.assertEqual(result["outcome"], "do_not_share")
        self.assertIn("formula results could not be verified", result["reason"])

    def test_ignored_formula_does_not_override_a_stop(self):
        source = {**SOURCE, "name": "example.xlsx"}
        self.graph.source = source
        book = Workbook()
        book.active["A1"] = "Review"
        book.active["A2"] = "=1+1"
        stream = io.BytesIO()
        book.save(stream)
        book.close()
        data = stream.getvalue()
        self.downloader.download.return_value = data
        for item in (self.original, self.working):
            item["name"] = source["name"]
            item["size"] = len(data)
        rules = [dict(rule) for rule in RULES]
        rules[2]["Matched Action"] = "Stop"

        def classifier(*args, on_usage, formula_uncertainty_allowed, on_confidence=None):
            on_usage(USAGE, MODEL)
            return {"existing_assessment": EMPTY_EXISTING, "medical": True, "people": [], "people_complete": True,
                    "subject_status": "other", "primary_subject": None}

        with patch("evaluate_staged_document.classify", side_effect=classifier), \
             patch("test_evaluate_staged_document.RULES", rules), \
             patch("test_evaluate_staged_document.SETTINGS", {**SETTINGS, "excel": {"ignore_formulas": True}}):
            result = self.evaluate(source)
        self.assertEqual(result["outcome"], "do_not_share")
        self.assertIn("may remain unredacted, stale or missing", result["reason"])

    def test_content_stop_is_reported_without_finalising_audit(self):
        source = {**SOURCE, "name": "example.txt"}
        self.graph.source = source
        self.original["name"] = self.working["name"] = source["name"]
        rules = [dict(rule) for rule in RULES]
        rules[2]["Matched Action"] = "Stop"
        facts = {"existing_assessment": EMPTY_EXISTING, "medical": True, "people": [], "subject_status": "other",
                 "primary_subject": None}
        def classify(*args, on_usage, on_confidence=None):
            on_usage(USAGE, MODEL)
            return facts
        with patch("evaluate_staged_document.classify", side_effect=classify), \
             patch("test_evaluate_staged_document.RULES", rules):
            result = self.evaluate(source)
        self.assertEqual(result["outcome"], "do_not_share")
        self.assertIn("Medical: matched, stop", result["reason"])
        self.assertEqual(self.audit.finished, [])

    def test_mismatched_hash_prevents_download(self):
        self.working["file"] = {"hashes": {"quickXorHash": "other"}}
        with self.assertRaisesRegex(ResetError, "does not match"):
            self.evaluate()
        self.downloader.download.assert_not_called()

    def test_changed_working_copy_invalidates_model_result(self):
        source = {**SOURCE, "name": "example.txt"}
        self.graph.source = source
        self.original["name"] = self.working["name"] = source["name"]

        def classify_and_change(*_, on_usage, on_confidence=None):
            on_usage(USAGE, MODEL)
            self.working["eTag"] = "changed"
            return {"existing_assessment": EMPTY_EXISTING, "medical": False, "people": [], "subject_status": "other",
                    "primary_subject": None}

        with patch("evaluate_staged_document.classify", side_effect=classify_and_change):
            with self.assertRaisesRegex(ResetError, "changed during evaluation"):
                self.evaluate(source)
        self.assertEqual(self.audit.finished, [])

    def test_usage_missing_makes_cost_unknown_and_result_uncertain(self):
        source = {**SOURCE, "name": "example.txt"}
        self.graph.source = source
        self.original["name"] = self.working["name"] = source["name"]
        with patch("evaluate_staged_document.classify",
                   side_effect=lambda *args, on_usage, on_confidence: on_usage(None, MODEL)):
            result = self.evaluate(source)
        self.assertEqual(result["outcome"], "uncertain")
        self.assertIn("cost unknown", result["reason"])
        self.assertTrue(self.audit.is_ai_cost_unknown("audit-id"))

    def test_model_usage_is_persisted_even_if_classification_output_is_invalid(self):
        source = {**SOURCE, "name": "example.txt"}
        self.graph.source = source
        self.original["name"] = self.working["name"] = source["name"]
        audit_graph = AuditGraph()
        self.audit = AuditLog(audit_graph, AUDIT_SETTINGS, processing_mode="Sequential")
        audit_id, _ = self.audit.start_item(filename=source["name"], source_item_id=42)
        response = {"model": MODEL, "usage": USAGE, "status": "incomplete", "output": []}
        settings = {**SETTINGS, "ai": {**SETTINGS["ai"], "api_key_env_var": "POC_TEST_KEY",
                                       "responses_endpoint": "https://example.invalid"}}
        with patch("test_evaluate_staged_document.SETTINGS", settings), \
             patch.dict("os.environ", {"POC_TEST_KEY": "test"}), \
             patch("urllib.request.urlopen", return_value=io.BytesIO(json.dumps(response).encode())):
            result = self.evaluate(source, {**STAGED, "audit_item_id": audit_id})
        self.assertEqual(result["outcome"], "uncertain")
        self.assertIn("incomplete or refused", result["reason"])
        self.assertAlmostEqual(audit_graph.items[audit_id]["EstRunCost"], 0.0036302)
        self.assertFalse(self.audit.is_ai_cost_unknown(audit_id))

    def test_targeted_validation_errors_get_one_costed_retry(self):
        source = {**SOURCE, "name": "example.txt"}
        self.graph.source = source
        self.original["name"] = self.working["name"] = source["name"]
        facts = {"existing_assessment": EMPTY_EXISTING, "medical": False, "people": [],
                 "people_complete": True, "subject_status": "other", "primary_subject": None}
        errors = (
            ("Model reported both complete and unresolved person matching",
             "contradictory person-match diagnostics"),
            ("Model medical uncertainty diagnostic is invalid: unexpected scope medical_status",
             "unexpected medical-status uncertainty scope"),
            ("Model primary subject is missing for a listed person",
             "listed primary subject missing from model assessment"),
        )

        for error, label in errors:
            with self.subTest(error=error):
                audit_graph = AuditGraph()
                self.audit = AuditLog(audit_graph, AUDIT_SETTINGS, processing_mode="Sequential")
                audit_id, _ = self.audit.start_item(filename=source["name"], source_item_id=42)
                calls = []

                def classify(*args, on_usage, on_confidence=None):
                    calls.append(True)
                    on_usage(USAGE, MODEL)
                    if len(calls) == 1:
                        raise PocError(error)
                    on_confidence(70)
                    return facts

                with patch("evaluate_staged_document.classify", side_effect=classify):
                    result = self.evaluate(source, {**STAGED, "audit_item_id": audit_id})

                self.assertEqual(len(calls), 2)
                self.assertEqual(result["outcome"], "ready")
                self.assertIn("one bounded AI validation retry attempted", result["reason"])
                self.assertIn(label, result["reason"])
                self.assertAlmostEqual(audit_graph.items[audit_id]["EstRunCost"], 2 * 0.0036302)
                self.assertIsNone(audit_graph.items[audit_id]["AIConfidence"])

    def test_pdf_retries_missing_primary_then_applies_medical_association_and_su_rules(self):
        source = {**SOURCE, "name": "example.pdf"}
        self.graph.source = source
        self.original["name"] = self.working["name"] = source["name"]
        medical = {**RULES[2], "Review Condition": "Current and former staff and residents"}
        base = {**EMPTY_EXISTING, "existing_staff_matches": ["Current Staff"],
                "medical": True, "medical_person_association": "not_associated",
                "people": [], "people_complete": False, "subject_status": "listed_person",
                "primary_subject": None, "pages": [{
                    "page": 1, "text": "Current Staff received a report that the unnamed SU was prescribed medication."}],
                "person_uncertainties": [{"mention": "SU", "possible_reference_person": None,
                                          "reason": "ambiguous_reference"}]}
        corrected = {**base, "subject_status": "other"}
        person_recheck = {"people_complete": True, "person_uncertainties": [],
                          "person_recheck": {"SU": "not_reference_person"}, "ai_confidence": 80}
        medical_recheck = {"medical": True, "medical_evidence": "was prescribed medication",
                           "subject_name": None, "subject_evidence": None,
                           "association": "not_associated", "ai_confidence": 80}

        def encoded(body):
            return io.BytesIO(json.dumps({"model": MODEL, "usage": USAGE, "status": "completed",
                          "output": [{"content": [{"type": "output_text", "text": json.dumps(body)}]}]}).encode())

        audit_graph = AuditGraph()
        self.audit = AuditLog(audit_graph, AUDIT_SETTINGS, processing_mode="Sequential")
        audit_id, _ = self.audit.start_item(filename=source["name"], source_item_id=42)
        with patch("test_evaluate_staged_document.RULES", [medical, RULES[3]]), \
             patch.dict(SETTINGS["ai"], {"api_key_env_var": "DOC_TEST_KEY",
                                       "responses_endpoint": "https://example.invalid"}), \
             patch.dict("os.environ", {"DOC_TEST_KEY": "test"}), \
             patch("urllib.request.urlopen", side_effect=[
                 encoded(model_response_facts(base)),
                 encoded(model_response_facts(corrected)),
                 encoded(person_recheck),
                 encoded(medical_recheck)]) as send:
            result = self.evaluate(source, {**STAGED, "audit_item_id": audit_id})
        self.assertEqual(result["outcome"], "ready")
        self.assertIn("rechecked against document context", result["reason"])
        self.assertIn("medical subject unnamed", result["reason"])
        self.assertIn("listed primary subject missing", result["reason"])
        self.assertEqual(send.call_count, 4)
        self.assertAlmostEqual(audit_graph.items[audit_id]["EstRunCost"], 4 * 0.0036302)

    def test_pdf_unidentified_alias_recheck_preserves_medical_review_and_cost(self):
        source = {**SOURCE, "name": "example.pdf"}
        self.graph.source = source
        self.original["name"] = self.working["name"] = source["name"]
        medical = {**RULES[2], "Review Condition": "Current and former staff and residents"}
        initial = {**EMPTY_EXISTING, "existing_staff_matches": ["Current Staff"],
                   "medical": True, "medical_person_association": "associated",
                   "people": [], "people_complete": False, "subject_status": "other",
                   "primary_subject": None,
                   "pages": [{"page": 1, "text": "Current Staff takes medication. The SU was present."}],
                   "person_uncertainties": [{"mention": None, "possible_reference_person": "Jane Example",
                                             "reason": "possible_alias"}]}
        person_recheck = {"people_complete": True, "person_uncertainties": [], "person_recheck": {},
                          "unidentified_reference_checks": {"Jane Example": "no_supported_link"},
                          "ai_confidence": 80}
        medical_recheck = {"medical": True, "medical_evidence": "takes medication",
                           "subject_name": "Current Staff", "subject_evidence": "Current Staff",
                           "association": "associated", "ai_confidence": 80}

        def encoded(body):
            return io.BytesIO(json.dumps({"model": MODEL, "usage": USAGE, "status": "completed",
                          "output": [{"content": [{"type": "output_text", "text": json.dumps(body)}]}]}).encode())

        audit_graph = AuditGraph()
        self.audit = AuditLog(audit_graph, AUDIT_SETTINGS, processing_mode="Sequential")
        audit_id, _ = self.audit.start_item(filename=source["name"], source_item_id=42)
        with patch("test_evaluate_staged_document.RULES", [medical, RULES[3]]), \
             patch.dict(SETTINGS["ai"], {"api_key_env_var": "DOC_TEST_KEY",
                                       "responses_endpoint": "https://example.invalid"}), \
             patch.dict("os.environ", {"DOC_TEST_KEY": "test"}), \
             patch("urllib.request.urlopen", side_effect=[
                 encoded(model_response_facts(initial)), encoded(person_recheck),
                 encoded(medical_recheck)]) as send:
            result = self.evaluate(source, {**STAGED, "audit_item_id": audit_id})
        self.assertEqual(result["outcome"], "to_be_checked")
        self.assertIn("rechecked against document context", result["reason"])
        self.assertIn("associated", result["reason"])
        self.assertEqual(send.call_count, 3)
        self.assertAlmostEqual(audit_graph.items[audit_id]["EstRunCost"], 3 * 0.0036302)

    def test_second_targeted_validation_failure_stays_uncertain(self):
        source = {**SOURCE, "name": "example.txt"}
        self.graph.source = source
        self.original["name"] = self.working["name"] = source["name"]
        audit_graph = AuditGraph()
        self.audit = AuditLog(audit_graph, AUDIT_SETTINGS, processing_mode="Sequential")
        audit_id, _ = self.audit.start_item(filename=source["name"], source_item_id=42)
        calls = []

        def classify(*args, on_usage, on_confidence=None):
            calls.append(True)
            on_usage(USAGE, MODEL)
            raise PocError("Model reported both complete and unresolved person matching")

        with patch("evaluate_staged_document.classify", side_effect=classify):
            result = self.evaluate(source, {**STAGED, "audit_item_id": audit_id})

        self.assertEqual(len(calls), 2)
        self.assertEqual(result["outcome"], "uncertain")
        self.assertIn("one bounded AI validation retry attempted", result["reason"])
        self.assertAlmostEqual(audit_graph.items[audit_id]["EstRunCost"], 2 * 0.0036302)

    def test_pdf_repeated_missing_primary_is_held(self):
        source = {**SOURCE, "name": "example.pdf"}
        self.graph.source = source
        self.original["name"] = self.working["name"] = source["name"]
        audit_graph = AuditGraph()
        self.audit = AuditLog(audit_graph, AUDIT_SETTINGS, processing_mode="Sequential")
        audit_id, _ = self.audit.start_item(filename=source["name"], source_item_id=42)
        calls = []

        def classify(*args, on_usage, on_confidence=None):
            calls.append(True)
            on_usage(USAGE, MODEL)
            raise PocError("Model primary subject is missing for a listed person")

        with patch("evaluate_staged_document.classify_pdf", side_effect=classify):
            result = self.evaluate(source, {**STAGED, "audit_item_id": audit_id})
        self.assertEqual(len(calls), 2)
        self.assertEqual(result["outcome"], "uncertain")
        self.assertIn("one bounded AI validation retry attempted", result["reason"])
        self.assertAlmostEqual(audit_graph.items[audit_id]["EstRunCost"], 2 * 0.0036302)

    def test_pdf_missing_primary_retry_preserves_a_confirmed_former_person(self):
        source = {**SOURCE, "name": "example.pdf"}
        self.graph.source = source
        self.original["name"] = self.working["name"] = source["name"]
        audit_graph = AuditGraph()
        self.audit = AuditLog(audit_graph, AUDIT_SETTINGS, processing_mode="Sequential")
        audit_id, _ = self.audit.start_item(filename=source["name"], source_item_id=42)
        calls = []

        def classify(*args, on_usage, on_confidence=None):
            calls.append(True)
            on_usage(USAGE, MODEL)
            if len(calls) == 1:
                raise PocError("Model primary subject is missing for a listed person")
            return ({"existing_assessment": EMPTY_EXISTING, "medical": False,
                     "people": ["Jane Example"], "people_complete": True,
                     "subject_status": "listed_person", "primary_subject": "Jane Example"},
                    "Jane Example attended.")

        with patch("evaluate_staged_document.classify_pdf", side_effect=classify):
            result = self.evaluate(source, {**STAGED, "audit_item_id": audit_id})
        self.assertEqual(result["outcome"], "ready_after_redaction")
        self.assertEqual(result["names_to_redact"], ["jane example"])
        self.assertEqual(len(calls), 2)

    def test_semantic_person_uncertainty_is_not_retried(self):
        source = {**SOURCE, "name": "example.txt"}
        self.graph.source = source
        self.original["name"] = self.working["name"] = source["name"]
        calls = []

        def classify(*args, on_usage, on_confidence=None):
            calls.append(True)
            on_usage(USAGE, MODEL)
            raise PocError("Model could not determine all person matches")

        with patch("evaluate_staged_document.classify", side_effect=classify):
            result = self.evaluate(source)

        self.assertEqual(len(calls), 1)
        self.assertEqual(result["outcome"], "uncertain")
        self.assertNotIn("bounded AI validation retry", result["reason"])
        self.assertAlmostEqual(self.audit.costs["audit-id"], 0.0036302)

    def test_real_model_response_usage_reaches_audit(self):
        source = {**SOURCE, "name": "example.txt"}
        self.graph.source = source
        self.original["name"] = self.working["name"] = source["name"]
        audit_graph = AuditGraph()
        self.audit = AuditLog(audit_graph, AUDIT_SETTINGS, processing_mode="Sequential")
        audit_id, _ = self.audit.start_item(filename=source["name"], source_item_id=42)
        facts = {**EMPTY_EXISTING, "medical": False, "people": [], "people_complete": True,
                 "subject_status": "other", "primary_subject": None}
        response = {"model": MODEL, "usage": USAGE, "status": "completed",
                    "output": [{"content": [{"type": "output_text", "text": json.dumps(model_response_facts(facts))}]}]}
        settings = {**SETTINGS, "ai": {**SETTINGS["ai"], "api_key_env_var": "POC_TEST_KEY",
                                       "responses_endpoint": "https://example.invalid"}}
        with patch("test_evaluate_staged_document.SETTINGS", settings), \
             patch.dict("os.environ", {"POC_TEST_KEY": "test"}), \
             patch("urllib.request.urlopen", return_value=io.BytesIO(json.dumps(response).encode())):
            result = self.evaluate(source, {**STAGED, "audit_item_id": audit_id})
        self.assertEqual(result["outcome"], "ready")
        self.assertAlmostEqual(audit_graph.items[audit_id]["EstRunCost"], 0.0036302)

    def test_pdf_is_classified_from_transcription_and_carries_it(self):
        source = {**SOURCE, "name": "example.pdf"}
        self.graph.source = source
        self.original["name"] = self.working["name"] = source["name"]
        facts = {"existing_assessment": EMPTY_EXISTING, "medical": False, "people": ["jane example"],
                 "subject_status": "listed_person", "primary_subject": "jane example"}

        def classify_pdf(settings, rules, lists, data, *, on_usage, on_confidence=None):
            self.assertEqual(data, b"hello")
            on_usage(USAGE, MODEL)
            return facts, "Jane Example attended."

        with patch("evaluate_staged_document.classify_pdf", side_effect=classify_pdf), \
             patch("evaluate_staged_document.extract_document_for_assessment") as extract:
            result = self.evaluate(source)
        extract.assert_not_called()
        self.assertEqual(result["outcome"], "ready_after_redaction")
        self.assertEqual(result["names_to_redact"], ["jane example"])
        self.assertEqual(result["pdf_transcription"], "Jane Example attended.")
        self.assertAlmostEqual(self.audit.costs["audit-id"], 0.0036302)
        self.assertEqual(self.audit.finished, [])

    def test_pdf_medical_recheck_uses_original_and_preserves_safe_routing(self):
        source = {**SOURCE, "name": "example.pdf"}
        self.graph.source = source
        self.original["name"] = self.working["name"] = source["name"]
        rule = {**RULES[2], "Review Condition": "Current and former staff and residents"}
        cases = [
            ("not_associated", [], "not_associated", None, "ready", 2),
            ("uncertain", [], "not_associated", None, "ready", 2),
            ("associated", [], "not_associated", "Taylor Sample", "ready", 2),
            ("not_associated", [], "associated", "Current Staff", "to_be_checked", 2),
            ("uncertain", [], "uncertain", None, "uncertain", 2),
            ("uncertain", [{"scope": "medical_person_association",
                            "reason": "unreadable_content", "person": None}],
             None, None, "uncertain", 1),
            ("not_associated", [], "associated", "Invented Person", "uncertain", 3),
        ]
        for initial, uncertainties, association, subject, expected, calls in cases:
            with self.subTest(initial=initial, association=association, subject=subject):
                if subject == "Taylor Sample":
                    text = "Current Staff reported that Taylor Sample missed medication."
                elif association == "associated":
                    text = "Current Staff takes medication."
                else:
                    text = "Current Staff reported that an unnamed service user missed medication."
                first = {**EMPTY_EXISTING, "existing_staff_matches": ["Current Staff"],
                         "pages": [{"page": 1, "text": text}], "medical": True,
                         "medical_person_association": initial, "medical_uncertainties": uncertainties,
                         "people": [], "people_complete": True,
                         "subject_status": "other", "primary_subject": None}
                responses = [model_response_facts(first)]
                if association:
                    responses.append({"medical": True, "medical_evidence": text,
                                      "subject_name": subject,
                                      "subject_evidence": text if association == "associated" else None,
                                      "association": association, "ai_confidence": 60})
                if calls == 3:
                    responses.append(responses[-1])

                def response(body):
                    return io.BytesIO(json.dumps({
                        "model": MODEL, "usage": USAGE, "status": "completed",
                        "output": [{"content": [{"type": "output_text", "text": json.dumps(body)}]}],
                    }).encode())

                audit_graph = AuditGraph()
                self.audit = AuditLog(audit_graph, AUDIT_SETTINGS, processing_mode="Sequential")
                audit_id, _ = self.audit.start_item(filename=source["name"], source_item_id=42)
                staged = {**STAGED, "audit_item_id": audit_id}
                with patch.dict(SETTINGS["ai"], {"api_key_env_var": "DOC_TEST_KEY",
                                                "responses_endpoint": "https://example.invalid"}), \
                     patch.dict("os.environ", {"DOC_TEST_KEY": "test"}), \
                     patch("test_evaluate_staged_document.RULES", [rule]), \
                     patch("urllib.request.urlopen", side_effect=[response(body) for body in responses]) as send:
                    result = self.evaluate(source, staged)
                self.assertEqual(result["outcome"], expected, result["reason"])
                self.assertEqual(send.call_count, calls)
                self.assertAlmostEqual(audit_graph.items[audit_id]["EstRunCost"], calls * 0.0036302)
                if calls == 2:
                    payload = json.loads(send.call_args_list[1].args[0].data)
                    content = payload["input"][0]["content"]
                    pdf = next(part for part in content if part["type"] == "input_file")
                    self.assertEqual(pdf["file_data"], "data:application/pdf;base64,aGVsbG8=")
                    self.assertFalse(payload["store"])

    def test_pdf_untranscribed_person_retry_still_runs_medical_review(self):
        source = {**SOURCE, "name": "example.pdf"}
        self.graph.source = source
        self.original["name"] = self.working["name"] = source["name"]
        rule = {**RULES[2], "Review Condition": "Current and former staff and residents"}
        for association, expected in (("not_associated", "ready"), ("associated", "to_be_checked")):
            with self.subTest(association=association):
                text = ("Current Staff reported that an unnamed service user missed medication."
                        if association == "not_associated" else "Current Staff takes medication.")
                first = {**EMPTY_EXISTING, "existing_staff_matches": ["Current Staff"],
                         "pages": [{"page": 1, "text": text}], "medical": True,
                         "medical_person_association": "uncertain", "medical_uncertainties": [],
                         "people": [], "people_complete": False, "subject_status": "other",
                         "primary_subject": None, "person_uncertainties": [{
                             "mention": "Robin Other", "possible_reference_person": None,
                             "reason": "ambiguous_reference"}]}
                second = {"people_complete": True, "person_uncertainties": [],
                          "person_recheck": {"Robin Other": "not_reference_person"}, "ai_confidence": 70}
                third = {"medical": True, "medical_evidence": text,
                         "subject_name": "Current Staff" if association == "associated" else None,
                         "subject_evidence": text if association == "associated" else None,
                         "association": association, "ai_confidence": 60}

                def response(body):
                    return io.BytesIO(json.dumps({
                        "model": MODEL, "usage": USAGE, "status": "completed",
                        "output": [{"content": [{"type": "output_text", "text": json.dumps(body)}]}],
                    }).encode())

                audit_graph = AuditGraph()
                self.audit = AuditLog(audit_graph, AUDIT_SETTINGS, processing_mode="Sequential")
                audit_id, _ = self.audit.start_item(filename=source["name"], source_item_id=42)
                staged = {**STAGED, "audit_item_id": audit_id}
                with patch.dict(SETTINGS["ai"], {"api_key_env_var": "DOC_TEST_KEY",
                                                "responses_endpoint": "https://example.invalid"}), \
                     patch.dict("os.environ", {"DOC_TEST_KEY": "test"}), \
                     patch("test_evaluate_staged_document.RULES", [rule, RULES[3]]), \
                     patch("urllib.request.urlopen", side_effect=[
                         response(model_response_facts(first)), response(second), response(third)]) as send:
                    result = self.evaluate(source, staged)
                self.assertEqual(result["outcome"], expected, result["reason"])
                self.assertEqual(send.call_count, 3)
                self.assertAlmostEqual(audit_graph.items[audit_id]["EstRunCost"], 3 * 0.0036302)

    def test_pdf_transcription_failure_is_held_without_a_transcription(self):
        source = {**SOURCE, "name": "example.pdf"}
        self.graph.source = source
        self.original["name"] = self.working["name"] = source["name"]
        with patch("evaluate_staged_document.classify_pdf", side_effect=PocError("refused")):
            result = self.evaluate(source)
        self.assertEqual(result["outcome"], "uncertain")
        self.assertIn("refused", result["reason"])
        self.assertNotIn("pdf_transcription", result)

    def test_pdf_medical_recheck_can_resolve_initial_unreadable_status(self):
        source = {**SOURCE, "name": "example.pdf"}
        self.graph.source = source
        self.original["name"] = self.working["name"] = source["name"]
        rule = {**RULES[2], "Review Condition": "Current and former staff and residents"}
        text = "Current Staff reported that an unnamed service user missed medication."
        first = {**EMPTY_EXISTING, "existing_staff_matches": ["Current Staff"],
                 "pages": [{"page": 1, "text": text}], "medical": None,
                 "medical_person_association": "uncertain", "medical_uncertainties": [
                     {"scope": "medical_status", "reason": "unreadable_content", "person": None}],
                 "people": [], "people_complete": True, "subject_status": "other", "primary_subject": None}
        cases = [
            ({"medical": True, "medical_evidence": text, "subject_name": None,
              "subject_evidence": None, "association": "not_associated", "source_readable": True},
             "ready"),
            ({"medical": False, "medical_evidence": None, "subject_name": None,
              "subject_evidence": None, "association": "not_associated", "source_readable": True},
             "ready"),
            ({"medical": True, "medical_evidence": text, "subject_name": None,
              "subject_evidence": None, "association": "not_associated", "source_readable": False},
             "uncertain"),
            ({"medical": None, "medical_evidence": None, "subject_name": None,
              "subject_evidence": None, "association": "uncertain", "source_readable": False},
             "uncertain"),
            ({"medical": True, "medical_evidence": text, "subject_name": None,
              "subject_evidence": None, "association": "not_associated"},
             "uncertain"),
        ]
        def response(body):
            return io.BytesIO(json.dumps({
                "model": MODEL, "usage": USAGE, "status": "completed",
                "output": [{"content": [{"type": "output_text", "text": json.dumps(body)}]}],
            }).encode())

        for second, expected in cases:
            with self.subTest(second=second):
                audit_graph = AuditGraph()
                self.audit = AuditLog(audit_graph, AUDIT_SETTINGS, processing_mode="Sequential")
                audit_id, _ = self.audit.start_item(filename=source["name"], source_item_id=42)
                staged = {**STAGED, "audit_item_id": audit_id}
                with patch.dict(SETTINGS["ai"], {"api_key_env_var": "DOC_TEST_KEY",
                                                "responses_endpoint": "https://example.invalid"}), \
                     patch.dict("os.environ", {"DOC_TEST_KEY": "test"}), \
                     patch("test_evaluate_staged_document.RULES", [rule]), \
                     patch("urllib.request.urlopen", side_effect=[
                         response(model_response_facts(first)),
                         response({**second, "ai_confidence": 60})]) as send:
                    result = self.evaluate(source, staged)
                self.assertEqual(result["outcome"], expected, result["reason"])
                self.assertEqual(send.call_count, 2)
                self.assertAlmostEqual(audit_graph.items[audit_id]["EstRunCost"], 2 * 0.0036302)
                payload = json.loads(send.call_args_list[1].args[0].data)
                self.assertFalse(payload["store"])
                self.assertIn("source_readable", payload["text"]["format"]["schema"]["required"])
                self.assertTrue(any(part["type"] == "input_file"
                                    and part["file_data"] == "data:application/pdf;base64,aGVsbG8="
                                    for part in payload["input"][0]["content"]))

    def test_pdf_unreadable_recheck_keeps_confirmed_listed_medical_subject_in_review(self):
        source = {**SOURCE, "name": "example.pdf"}
        self.graph.source = source
        self.original["name"] = self.working["name"] = source["name"]
        rule = {**RULES[2], "Review Condition": "Current and former staff and residents"}
        text = "Current Staff takes medication."
        first = {**EMPTY_EXISTING, "existing_staff_matches": ["Current Staff"],
                 "pages": [{"page": 1, "text": text}], "medical": None,
                 "medical_person_association": "uncertain", "medical_uncertainties": [
                     {"scope": "medical_status", "reason": "unreadable_content", "person": None}],
                 "people": [], "people_complete": True, "subject_status": "other", "primary_subject": None}
        second = {"medical": True, "medical_evidence": text, "subject_name": "Current Staff",
                  "subject_evidence": text, "association": "associated",
                  "source_readable": True, "ai_confidence": 70}
        audit_graph = AuditGraph()
        self.audit = AuditLog(audit_graph, AUDIT_SETTINGS, processing_mode="Sequential")
        audit_id, _ = self.audit.start_item(filename=source["name"], source_item_id=42)
        staged = {**STAGED, "audit_item_id": audit_id}

        def response(body):
            return io.BytesIO(json.dumps({
                "model": MODEL, "usage": USAGE, "status": "completed",
                "output": [{"content": [{"type": "output_text", "text": json.dumps(body)}]}],
            }).encode())

        with patch.dict(SETTINGS["ai"], {"api_key_env_var": "DOC_TEST_KEY",
                                        "responses_endpoint": "https://example.invalid"}), \
             patch.dict("os.environ", {"DOC_TEST_KEY": "test"}), \
             patch("test_evaluate_staged_document.RULES", [rule]), \
             patch("urllib.request.urlopen", side_effect=[
                 response(model_response_facts(first)), response(second)]):
            result = self.evaluate(source, staged)
        self.assertEqual(result["outcome"], "to_be_checked")

    def test_folder_stop_prevents_download(self):
        source = {**SOURCE, "folders": ("Don't Share",)}
        self.graph.source = source
        self.graph.folder = source["folders"]
        with self.assertRaisesRegex(ResetError, "Folder rules"):
            self.evaluate(source)
        self.downloader.download.assert_not_called()

    def test_processing_copy_cannot_bypass_ai_queue(self):
        with patch("evaluate_staged_document.classify") as classifier:
            with self.assertRaisesRegex(ResetError, "AI-queued"):
                self.evaluate(staged={**STAGED, "status": "staged"})
        classifier.assert_not_called()
        self.downloader.download.assert_not_called()


class DownloadTests(unittest.TestCase):
    def test_refuses_untrusted_url_and_does_not_send_graph_token(self):
        graph = Mock()
        graph.request.return_value = {"id": "copy",
                                      "@microsoft.graph.downloadUrl": "https://evil.invalid/file"}
        downloader = WorkingDownload(graph, "https://tenant.sharepoint.com/sites/test")
        downloader.opener = Mock()
        with self.assertRaisesRegex(ResetError, "untrusted"):
            downloader.download("drive", "copy", 5)
        downloader.opener.open.assert_not_called()
        graph.request.return_value["@microsoft.graph.downloadUrl"] = "https://tenant.sharepoint.com/file?token=x"
        downloader.opener.open.return_value.__enter__ = Mock(return_value=io.BytesIO(b"hello"))
        downloader.opener.open.return_value.__exit__ = Mock(return_value=False)
        self.assertEqual(downloader.download("drive", "copy", 5), b"hello")
        self.assertEqual(downloader.opener.open.call_args.args, ("https://tenant.sharepoint.com/file?token=x",))
        self.assertNotIn("headers", downloader.opener.open.call_args.kwargs)

    def test_download_errors_do_not_report_success(self):
        graph = Mock()
        graph.request.return_value = {"id": "copy",
                                      "@microsoft.graph.downloadUrl": "https://tenant.sharepoint.com/file"}
        downloader = WorkingDownload(graph, "https://tenant.sharepoint.com/sites/test")
        downloader.opener = Mock()
        downloader.opener.open.side_effect = HTTPError("", 403, "", {}, None)
        with self.assertRaisesRegex(ResetError, "HTTP 403"):
            downloader.download("drive", "copy", 5)

    def test_download_size_mismatch_is_rejected(self):
        graph = Mock()
        graph.request.return_value = {"id": "copy",
                                      "@microsoft.graph.downloadUrl": "https://tenant.sharepoint.com/file"}
        downloader = WorkingDownload(graph, "https://tenant.sharepoint.com/sites/test")
        downloader.opener = Mock()
        downloader.opener.open.return_value.__enter__ = Mock(return_value=io.BytesIO(b"short"))
        downloader.opener.open.return_value.__exit__ = Mock(return_value=False)
        with self.assertRaisesRegex(ResetError, "size could not be verified"):
            downloader.download("drive", "copy", 6)


if __name__ == "__main__":
    unittest.main()
