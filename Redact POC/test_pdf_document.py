import base64
import io
import json
import os
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from types import ModuleType
import unittest
from unittest.mock import Mock, patch

from pypdf import PdfReader
from reportlab.pdfgen import canvas

import pdf_document
from extract_content import IncompleteContent
from run_poc import (PersonMatchError, PocError, decide_content, recheck_medical_identity,
                     recheck_person_matches, recheck_reference_people)
from sharepoint_reader import load_env_file
from test_estimate_ai_cost import MODEL, SETTINGS as AI_SETTINGS, USAGE
from test_run_poc import EMPTY_EXISTING, LISTS, RULES, model_response_facts


SETTINGS = {**AI_SETTINGS, "ai": {**AI_SETTINGS["ai"], "api_key_env_var": "PDF_TEST_KEY",
                                  "responses_endpoint": "https://example.invalid"}}


def response(pages, people=(), medical=False, complete=True, subject="other", primary=None):
    body = {**EMPTY_EXISTING, "pages": pages, "medical": medical, "people": list(people),
            "people_complete": complete, "subject_status": subject, "primary_subject": primary}
    return {"model": MODEL, "usage": USAGE, "status": "completed",
            "output": [{"content": [{"type": "output_text", "text": json.dumps(model_response_facts(body))}]}]}


def extracted_text(pdf_bytes):
    return "\n".join(page.extract_text() or "" for page in PdfReader(io.BytesIO(pdf_bytes)).pages)


class ParallelPdfTests(unittest.TestCase):
    def test_pdf_sdk_redactions_do_not_overlap(self):
        state = {"active": 0, "peak": 0}
        mutex = threading.Lock()
        barrier = threading.Barrier(4)

        def redaction(data, names):
            with mutex:
                state["active"] += 1
                state["peak"] = max(state["peak"], state["active"])
            time.sleep(0.01)
            with mutex:
                state["active"] -= 1
            return data

        def run(number):
            barrier.wait(timeout=5)
            return pdf_document.redact_pdf(bytes([number]), ["example"])

        with patch("pdf_document._redact_pdf", side_effect=redaction), \
             ThreadPoolExecutor(max_workers=4) as executor:
            results = list(executor.map(run, range(1, 5)))
        self.assertEqual(results, [b"\x01", b"\x02", b"\x03", b"\x04"])
        self.assertEqual(state["peak"], 1)


class ClassifyPdfTests(unittest.TestCase):
    def classify(self, result, data=b"%PDF-data", rules=RULES):
        self.usages = []
        self.confidences = []
        with patch.dict("os.environ", {"PDF_TEST_KEY": "key"}), \
             patch("urllib.request.urlopen",
                   return_value=io.BytesIO(json.dumps(result).encode())) as send:
            facts, text = pdf_document.classify_pdf(
                SETTINGS, rules, LISTS, data,
                on_usage=lambda usage, model: self.usages.append((usage, model)),
                on_confidence=self.confidences.append)
        self.send = send
        return facts, text

    def test_sends_pdf_inline_without_storage_and_returns_ordered_transcription(self):
        pages = [{"page": 2, "text": "More notes."}, {"page": 1, "text": "Jane Example attended."}]
        facts, text = self.classify(response(pages, people=["jane example"]))
        self.assertEqual(text, "Jane Example attended.\nMore notes.")
        self.assertEqual(facts["people"], ["jane example"])
        self.assertEqual(self.usages, [(USAGE, MODEL)])
        self.assertEqual(self.confidences, [80])
        payload = json.loads(self.send.call_args.args[0].data)
        self.assertIn("ai_confidence", payload["text"]["format"]["schema"]["required"])
        self.assertFalse(payload["store"])
        item = payload["input"][0]["content"][0]
        self.assertEqual(item["type"], "input_file")
        self.assertEqual(base64.b64decode(item["file_data"].split(",", 1)[1]), b"%PDF-data")
        supplied = json.loads(payload["input"][0]["content"][1]["text"])
        self.assertEqual(supplied["reference_people"], ["jane example"])
        self.assertEqual(supplied["existing_context"], {
            "existing_staff": ["current staff"], "existing_residents": ["current resident"],
            "existing_services": ["current service"]})

    def test_accepts_json_split_across_output_text_parts(self):
        result = response([{"page": 1, "text": "No listed people here."}])
        text = result["output"][0]["content"][0]["text"]
        result["output"] = [
            {"content": [{"type": "output_text", "text": text[:len(text) // 2]}]},
            {"content": [{"type": "output_text", "text": text[len(text) // 2:]}]},
        ]
        facts, transcription = self.classify(result)
        self.assertEqual(transcription, "No listed people here.")
        self.assertEqual(facts["people"], [])

    def test_rejects_multiple_complete_json_results(self):
        result = response([{"page": 1, "text": "No listed people here."}])
        text = result["output"][0]["content"][0]["text"]
        result["output"] = [
            {"content": [{"type": "output_text", "text": text}]},
            {"content": [{"type": "output_text", "text": text}]},
        ]
        with self.assertRaises(PocError):
            self.classify(result)

    def test_exact_match_disagreements_are_held(self):
        pages = [{"page": 1, "text": "Jane Example attended."}]
        with self.assertRaisesRegex(PocError, "omitted an exact"):
            self.classify(response(pages))
        pages = [{"page": 1, "text": "No listed people here."}]
        with self.assertRaisesRegex(PocError, "without an exact transcription match") as caught:
            self.classify(response(pages, people=["jane example"]))
        self.assertEqual(caught.exception.people, ["jane example"])

    def test_pdf_reports_existing_person_matches(self):
        result = response([{"page": 1, "text": "Current Resident attended. Current spoke."}])
        body = json.loads(result["output"][0]["content"][0]["text"])
        body["existing_resident_matches"] = ["Current Resident"]
        result["output"][0]["content"][0]["text"] = json.dumps(model_response_facts(body))
        facts, _ = self.classify(result)
        self.assertEqual(facts["existing_assessment"]["existing_resident_matches"], ["current resident"])

    def test_unlinked_su_does_not_override_identified_medical_association(self):
        medical = {**RULES[2], "Review Condition": "Current and former staff and residents"}
        result = response([{"page": 1, "text": "Current Staff takes medication. The SU was present."}],
                          medical=True, complete=False)
        body = json.loads(result["output"][0]["content"][0]["text"])
        body["existing_staff_matches"] = ["Current Staff"]
        body["medical_person_association"] = "associated"
        body["person_uncertainties"] = [{
            "mention": "SU", "possible_reference_person": None, "reason": "ambiguous_reference"}]
        result["output"][0]["content"][0]["text"] = json.dumps(model_response_facts(body))
        resolution = {"people_complete": True, "person_uncertainties": [],
                      "person_recheck": {"SU": "not_reference_person"}, "ai_confidence": 80}
        encoded = lambda value: io.BytesIO(json.dumps(value).encode())
        recheck = {"status": "completed", "output": [{"content": [{
            "type": "output_text", "text": json.dumps(resolution)}]}]}
        with patch.dict("os.environ", {"PDF_TEST_KEY": "key"}), \
             patch("urllib.request.urlopen", side_effect=[encoded(result), encoded(recheck)]):
            facts, _ = recheck_person_matches(
                lambda candidates: pdf_document.classify_pdf(
                    SETTINGS, [medical, RULES[3]], LISTS, b"%PDF-data", recheck_people=candidates),
                lambda: None)
        self.assertIn("rechecked against document context", facts["person_recheck_note"])
        self.assertEqual(decide_content([medical, RULES[3]], LISTS, facts)[0], "to_be_checked")

    def test_pdf_current_only_match_keeps_medical_review_association(self):
        medical = {**RULES[2], "Review Condition": "Current and former staff and residents"}
        result = response([{"page": 1, "text": "Current Resident medical record."}],
                          people=["Current Resident"], medical=True,
                          subject="listed_person", primary="Current Resident")
        body = json.loads(result["output"][0]["content"][0]["text"])
        body["existing_resident_matches"] = ["Current Resident"]
        body["medical_person_association"] = "associated"
        result["output"][0]["content"][0]["text"] = json.dumps(model_response_facts(body))
        facts, _ = self.classify(result, rules=[medical, RULES[3]])
        self.assertEqual(facts["people"], [])
        self.assertEqual(facts["medical_person_association"], "associated")
        self.assertEqual(facts["subject_status"], "other")
        self.assertEqual(self.send.call_count, 1)

    def test_pdf_guards_listed_person_when_model_says_no_medical_association(self):
        medical = {**RULES[2], "Review Condition": "Current and former staff and residents"}
        result = response([{"page": 1, "text": "Current Resident takes medication."}], medical=True)
        body = json.loads(result["output"][0]["content"][0]["text"])
        body["medical_person_association"] = "not_associated"
        result["output"][0]["content"][0]["text"] = json.dumps(model_response_facts(body))
        facts, _ = self.classify(result, rules=[medical, RULES[3]])
        self.assertEqual(facts["medical_person_association"], "uncertain")
        self.assertEqual(facts["medical_uncertainties"][0]["reason"], "exact_listed_person_in_text")

    def test_pdf_contradictory_medical_diagnostic_is_kept_for_recheck(self):
        medical = {**RULES[2], "Review Condition": "Current and former staff and residents"}
        result = response([{"page": 1, "text": "A patient missed medication."}], medical=True)
        body = json.loads(result["output"][0]["content"][0]["text"])
        body["medical_person_association"] = "not_associated"
        body["medical_uncertainties"] = [{
            "scope": "medical_person_association", "reason": "unclear_person_identity", "person": None}]
        result["output"][0]["content"][0]["text"] = json.dumps(body)
        facts, _ = self.classify(result, rules=[medical])
        self.assertEqual(facts["medical_person_association"], "uncertain")
        self.assertEqual(facts["medical_uncertainties"], body["medical_uncertainties"])

        body["medical_person_association"] = "associated"
        result["output"][0]["content"][0]["text"] = json.dumps(body)
        with self.assertRaisesRegex(PocError, "medical uncertainty diagnostic is invalid"):
            self.classify(result, rules=[medical])
        body["medical_person_association"] = "not_associated"
        body["medical_uncertainties"][0]["person"] = "Unlisted Person"
        result["output"][0]["content"][0]["text"] = json.dumps(body)
        with self.assertRaisesRegex(PocError, "outside the review scope"):
            self.classify(result, rules=[medical])

    def test_pdf_medical_diagnostic_requires_an_independent_resolution(self):
        medical = {**RULES[2], "Review Condition": "Current and former staff and residents"}
        first = response([{"page": 1, "text": "A patient missed medication."}], medical=True)
        body = json.loads(first["output"][0]["content"][0]["text"])
        body["medical_person_association"] = "not_associated"
        body["medical_uncertainties"] = [{
            "scope": "medical_person_association", "reason": "unclear_person_identity", "person": None}]
        first["output"][0]["content"][0]["text"] = json.dumps(body)
        for association, expected in (("not_associated", "ready"), ("uncertain", "uncertain")):
            second = {"medical": True, "medical_evidence": "missed medication",
                      "subject_name": None, "subject_evidence": None,
                      "association": association, "ai_confidence": 70}
            result = {"model": MODEL, "usage": USAGE, "status": "completed",
                      "output": [{"content": [{"type": "output_text", "text": json.dumps(second)}]}]}
            costs, retries = [], []
            with self.subTest(association=association), \
                 patch.dict("os.environ", {"PDF_TEST_KEY": "key"}), \
                 patch("urllib.request.urlopen", side_effect=[
                     io.BytesIO(json.dumps(first).encode()), io.BytesIO(json.dumps(result).encode())]) as send:
                facts, text = pdf_document.classify_pdf(
                    SETTINGS, [medical], LISTS, b"%PDF-data",
                    on_usage=lambda usage, model: costs.append((usage, model)))
                self.assertEqual(decide_content([medical], LISTS, facts)[0], "uncertain")
                facts = recheck_medical_identity(
                    SETTINGS, [medical], LISTS, text, facts, pdf_data=b"%PDF-data",
                    on_retry=lambda: retries.append(True),
                    on_usage=lambda usage, model: costs.append((usage, model)))
                self.assertEqual(decide_content([medical], LISTS, facts)[0], expected)
                self.assertEqual(send.call_count, 2)
                self.assertEqual(len(retries), 1)
                self.assertEqual(costs, [(USAGE, MODEL), (USAGE, MODEL)])

    def test_pdf_incomplete_person_diagnostic_uses_transcription(self):
        result = response([{"page": 1, "text": "Jane attended."}], complete=False)
        body = json.loads(result["output"][0]["content"][0]["text"])
        body["person_uncertainties"] = [{"mention": "Jane", "possible_reference_person": "Jane Example",
                                          "reason": "ambiguous_reference"}]
        result["output"][0]["content"][0]["text"] = json.dumps(model_response_facts(body))
        with self.assertRaises(PocError) as caught:
            self.classify(result)
        self.assertEqual(caught.exception.person_uncertainties[0]["mention"], "Jane")

    def test_pdf_rechecks_unnamed_person_without_assuming_a_list_match(self):
        medical = {**RULES[2], "Review Condition": "Current and former staff and residents"}
        pages = [{"page": 1, "text": "A resident was prescribed medication; their name is not recorded."}]
        first = response(pages, medical=True, complete=False)
        body = json.loads(first["output"][0]["content"][0]["text"])
        body["medical_person_association"] = "uncertain"
        body["medical_uncertainties"] = [{"scope": "medical_person_association",
                                          "reason": "unclear_person_identity", "person": None}]
        body["person_uncertainties"] = [
            {"mention": "resident", "possible_reference_person": None, "reason": "unreadable_content"}]
        first["output"][0]["content"][0]["text"] = json.dumps(model_response_facts(body))
        second = response(pages, medical=True)
        body = json.loads(second["output"][0]["content"][0]["text"])
        body["medical_person_association"] = "not_associated"
        body["person_recheck"] = []
        second["output"][0]["content"][0]["text"] = json.dumps(model_response_facts(body))
        with patch.dict("os.environ", {"PDF_TEST_KEY": "key"}), \
             patch("urllib.request.urlopen", side_effect=[
                 io.BytesIO(json.dumps(first).encode()), io.BytesIO(json.dumps(second).encode())]):
            facts, _ = recheck_person_matches(
                lambda candidates: pdf_document.classify_pdf(
                    SETTINGS, [medical, RULES[3]], LISTS, b"%PDF-data", recheck_people=candidates),
                lambda: None)
        self.assertEqual(facts["medical_person_association"], "uncertain")

    def test_pdf_recheck_supplies_candidate_for_reassessment(self):
        result = response([{"page": 1, "text": "Other Person attended."}], people=["Other Person"])
        body = json.loads(result["output"][0]["content"][0]["text"])
        body["person_recheck"] = [{"candidate": "Other Person", "resolution": "not_reference_person"}]
        result["output"][0]["content"][0]["text"] = json.dumps(model_response_facts(body))
        with patch.dict("os.environ", {"PDF_TEST_KEY": "key"}), \
             patch("urllib.request.urlopen", return_value=io.BytesIO(json.dumps(result).encode())) as send:
            facts = pdf_document.recheck_reference_people(
                SETTINGS, LISTS, ["jane example"], "Other Person attended.", ["Other Person"])
        self.assertEqual(facts["person_recheck"], {"Other Person": "not_reference_person"})
        payload = json.loads(send.call_args.args[0].data)
        context = json.loads(payload["input"][0]["content"][0]["text"])
        self.assertEqual(context["unlisted_person_candidates"], ["Other Person"])

    def test_pdf_rechecks_unlisted_and_incomplete_mentions_together(self):
        pages = [{"page": 1, "text": "Taylor Sample and Robin Other spoke."}]
        first = response(pages, people=["Taylor Sample"], complete=False)
        body = json.loads(first["output"][0]["content"][0]["text"])
        body["person_uncertainties"] = [{
            "mention": "Robin Other", "possible_reference_person": None,
            "reason": "unreadable_content"}]
        first["output"][0]["content"][0]["text"] = json.dumps(body)

        def encoded(body):
            return io.BytesIO(json.dumps({"model": MODEL, "usage": USAGE, "status": "completed",
                                         "output": [{"content": [{
                                             "type": "output_text", "text": json.dumps(body)}]}]}).encode())

        cases = [
            (True, "not_reference_person", "ready"),
            (True, "uncertain", "could not be resolved"),
            (False, "not_reference_person", "could not determine"),
        ]
        for complete, resolution, expected in cases:
            with self.subTest(complete=complete, resolution=resolution):
                usages, confidences = [], []
                second = {
                    "people_complete": complete,
                    "person_uncertainties": [] if complete else [{
                        "mention": None, "possible_reference_person": None,
                        "reason": "unreadable_content"}],
                    "person_recheck": {
                        "Taylor Sample": "not_reference_person", "Robin Other": resolution},
                    "ai_confidence": 80,
                }
                with patch.dict("os.environ", {"PDF_TEST_KEY": "key"}), \
                     patch("urllib.request.urlopen", side_effect=[
                         io.BytesIO(json.dumps(first).encode()), encoded(second)]) as send:
                    invoke = lambda: recheck_person_matches(
                        lambda candidates: pdf_document.classify_pdf(
                            SETTINGS, RULES, LISTS, b"%PDF-data", recheck_people=candidates,
                            on_usage=lambda usage, model: usages.append((usage, model)),
                            on_confidence=confidences.append),
                        lambda: None)
                    if expected == "ready":
                        facts, text = invoke()
                        self.assertTrue(facts["people_complete"])
                        self.assertEqual(facts["people"], [])
                        self.assertEqual(text, pages[0]["text"])
                    else:
                        with self.assertRaisesRegex(PocError, expected):
                            invoke()
                self.assertEqual(send.call_count, 2)
                payload = json.loads(send.call_args_list[1].args[0].data)
                self.assertFalse(payload["store"])
                self.assertEqual(send.call_args_list[1].kwargs["timeout"], 300)
                self.assertEqual(usages, [(USAGE, MODEL), (USAGE, MODEL)])
                self.assertEqual(confidences, [80, 80])
                content = payload["input"][0]["content"]
                request = json.loads(content[0]["text"])
                self.assertCountEqual(request["unlisted_person_candidates"],
                                      ["Taylor Sample", "Robin Other"])
                attachment = next(part for part in content if part["type"] == "input_file")
                self.assertEqual(base64.b64decode(attachment["file_data"].split(",", 1)[1]),
                                 b"%PDF-data")

    def test_pdf_rechecks_untranscribed_person_reference_against_original(self):
        first = response([{"page": 1, "text": "A report was received."}], complete=False)
        body = json.loads(first["output"][0]["content"][0]["text"])
        body["person_uncertainties"] = [{
            "mention": "Robin Other", "possible_reference_person": None,
            "reason": "ambiguous_reference"}]
        first["output"][0]["content"][0]["text"] = json.dumps(body)

        for complete, resolution in ((True, "not_reference_person"), (False, "uncertain")):
            second = {"people_complete": complete,
                      "person_uncertainties": [] if complete else [{
                          "mention": None, "possible_reference_person": None,
                          "reason": "unreadable_content"}],
                      "person_recheck": {"Robin Other": resolution}, "ai_confidence": 80}
            result = {"model": MODEL, "usage": USAGE, "status": "completed",
                      "output": [{"content": [{"type": "output_text", "text": json.dumps(second)}]}]}
            with self.subTest(complete=complete), \
                 patch.dict("os.environ", {"PDF_TEST_KEY": "key"}), \
                 patch("urllib.request.urlopen", side_effect=[
                     io.BytesIO(json.dumps(first).encode()), io.BytesIO(json.dumps(result).encode())]) as send:
                invoke = lambda: recheck_person_matches(
                    lambda candidates: pdf_document.classify_pdf(
                        SETTINGS, RULES, LISTS, b"%PDF-data", recheck_people=candidates),
                    lambda: None)
                if complete:
                    facts, text = invoke()
                    self.assertTrue(facts["people_complete"])
                    self.assertEqual(text, "A report was received.")
                else:
                    with self.assertRaises(PocError):
                        invoke()
                self.assertEqual(send.call_count, 2)
                content = json.loads(send.call_args_list[1].args[0].data)["input"][0]["content"]
                self.assertEqual(base64.b64decode(content[1]["file_data"].split(",", 1)[1]), b"%PDF-data")
                self.assertEqual(json.loads(content[0]["text"])["unlisted_person_candidates"], ["Robin Other"])
                instructions = json.loads(send.call_args_list[1].args[0].data)["instructions"]
                self.assertIn("candidate appears in the PDF but is missing from the transcription", instructions)

    def test_pdf_does_not_clear_untranscribed_specific_listed_person_uncertainty(self):
        first = response([{"page": 1, "text": "A report was received."}], complete=False)
        body = json.loads(first["output"][0]["content"][0]["text"])
        body["person_uncertainties"] = [{
            "mention": "Jane", "possible_reference_person": "Jane Example",
            "reason": "ambiguous_reference"}]
        first["output"][0]["content"][0]["text"] = json.dumps(body)
        with patch.dict("os.environ", {"PDF_TEST_KEY": "key"}), \
             patch("urllib.request.urlopen", return_value=io.BytesIO(json.dumps(first).encode())) as send, \
             self.assertRaises(PocError):
            recheck_person_matches(
                lambda candidates: pdf_document.classify_pdf(
                    SETTINGS, RULES, LISTS, b"%PDF-data", recheck_people=candidates),
                lambda: None)
        self.assertEqual(send.call_count, 1)

    def test_pdf_rechecks_unsupported_alias_claim_against_original(self):
        first = response([{"page": 1, "text": "The SU requested support."}], complete=False)
        body = json.loads(first["output"][0]["content"][0]["text"])
        body["person_uncertainties"] = [{
            "mention": None, "possible_reference_person": "Jane Example", "reason": "possible_alias"}]
        first["output"][0]["content"][0]["text"] = json.dumps(body)

        for answer, complete, expected in (
                ("no_supported_link", True, "ready"),
                ("uncertain", True, "held"),
                ("no_supported_link", False, "held"),
                (None, True, "held")):
            retry = {"people_complete": complete,
                     "person_uncertainties": [] if complete else [{
                         "mention": None, "possible_reference_person": None,
                         "reason": "unreadable_content"}],
                     "person_recheck": {}, "ai_confidence": 80}
            if answer is not None:
                retry["unidentified_reference_checks"] = {"Jane Example": answer}
            result = {"model": MODEL, "usage": USAGE, "status": "completed",
                      "output": [{"content": [{"type": "output_text", "text": json.dumps(retry)}]}]}
            costs = []
            with self.subTest(answer=answer, complete=complete), \
                 patch.dict("os.environ", {"PDF_TEST_KEY": "key"}), \
                 patch("urllib.request.urlopen", side_effect=[
                     io.BytesIO(json.dumps(first).encode()), io.BytesIO(json.dumps(result).encode())]) as send:
                invoke = lambda: recheck_person_matches(
                    lambda candidates: pdf_document.classify_pdf(
                        SETTINGS, RULES, LISTS, b"%PDF-data", recheck_people=candidates,
                        on_usage=lambda usage, model: costs.append((usage, model))),
                    lambda: None)
                if expected == "ready":
                    facts, _ = invoke()
                    self.assertEqual(decide_content(RULES, LISTS, facts)[0], "ready")
                    self.assertIn("rechecked", facts["person_recheck_note"])
                else:
                    with self.assertRaises(PocError):
                        invoke()
                self.assertEqual(send.call_count, 2)
                self.assertEqual(costs, [(USAGE, MODEL), (USAGE, MODEL)])
                payload = json.loads(send.call_args_list[1].args[0].data)
                content = payload["input"][0]["content"]
                self.assertEqual(json.loads(content[0]["text"])["unidentified_reference_people"],
                                 ["Jane Example"])
                self.assertEqual(base64.b64decode(content[1]["file_data"].split(",", 1)[1]), b"%PDF-data")

    def test_pdf_alias_recheck_preserves_exact_listed_person(self):
        first = response([{"page": 1, "text": "Jane Example attended and the SU requested support."}],
                         people=["Jane Example"], complete=False,
                         subject="listed_person", primary="Jane Example")
        body = json.loads(first["output"][0]["content"][0]["text"])
        body["person_uncertainties"] = [{
            "mention": None, "possible_reference_person": "Jane Example", "reason": "possible_alias"}]
        first["output"][0]["content"][0]["text"] = json.dumps(body)
        retry = {"people_complete": True, "person_uncertainties": [], "person_recheck": {},
                 "unidentified_reference_checks": {"Jane Example": "no_supported_link"},
                 "ai_confidence": 80}
        result = {"status": "completed", "output": [{"content": [{
            "type": "output_text", "text": json.dumps(retry)}]}]}
        with patch.dict("os.environ", {"PDF_TEST_KEY": "key"}), \
             patch("urllib.request.urlopen", side_effect=[
                 io.BytesIO(json.dumps(first).encode()), io.BytesIO(json.dumps(result).encode())]):
            facts, _ = recheck_person_matches(
                lambda candidates: pdf_document.classify_pdf(
                    SETTINGS, RULES, LISTS, b"%PDF-data", recheck_people=candidates),
                lambda: None)
        self.assertEqual(decide_content(RULES, LISTS, facts)[:2],
                         ("ready_after_redaction", ["jane example"]))

    def test_pdf_rechecks_untranscribed_generic_reference_and_rejects_malformed_reference(self):
        first = response([{"page": 1, "text": "A report was received."}], complete=False)
        body = json.loads(first["output"][0]["content"][0]["text"])
        body["person_uncertainties"] = [{
            "mention": "staff", "possible_reference_person": None, "reason": "ambiguous_reference"}]
        first["output"][0]["content"][0]["text"] = json.dumps(body)
        second = {"people_complete": True, "person_uncertainties": [],
                  "person_recheck": {"staff": "not_reference_person"}, "ai_confidence": 80}
        result = {"status": "completed", "output": [{"content": [{
            "type": "output_text", "text": json.dumps(second)}]}]}
        with patch.dict("os.environ", {"PDF_TEST_KEY": "key"}), \
             patch("urllib.request.urlopen", side_effect=[
                 io.BytesIO(json.dumps(first).encode()), io.BytesIO(json.dumps(result).encode())]) as send:
            recheck_person_matches(
                lambda candidates: pdf_document.classify_pdf(
                    SETTINGS, RULES, LISTS, b"%PDF-data", recheck_people=candidates),
                lambda: None)
        self.assertEqual(json.loads(json.loads(send.call_args_list[1].args[0].data)
                                    ["input"][0]["content"][0]["text"])
                         ["unlisted_person_candidates"], ["staff"])
        body["person_uncertainties"][0]["mention"] = "x" * 101
        first["output"][0]["content"][0]["text"] = json.dumps(body)
        with patch.dict("os.environ", {"PDF_TEST_KEY": "key"}), \
             patch("urllib.request.urlopen", return_value=io.BytesIO(json.dumps(first).encode())) as send, \
             self.assertRaises(PocError):
            recheck_person_matches(
                lambda candidates: pdf_document.classify_pdf(
                    SETTINGS, RULES, LISTS, b"%PDF-data", recheck_people=candidates),
                lambda: None)
        self.assertEqual(send.call_count, 1)

    def test_pdf_mixed_retry_does_not_clear_specific_listed_person_uncertainty(self):
        pages = [{"page": 1, "text": "Taylor Sample and Jane spoke."}]
        first = response(pages, people=["Taylor Sample"], complete=False)
        body = json.loads(first["output"][0]["content"][0]["text"])
        body["person_uncertainties"] = [{
            "mention": "Jane", "possible_reference_person": "Jane Example",
            "reason": "ambiguous_reference"}]
        first["output"][0]["content"][0]["text"] = json.dumps(body)
        second = {"people_complete": True, "person_uncertainties": [],
                  "person_recheck": {"Taylor Sample": "not_reference_person"},
                  "ai_confidence": 80}
        result = {"status": "completed", "output": [{"content": [{
            "type": "output_text", "text": json.dumps(second)}]}]}
        with patch.dict("os.environ", {"PDF_TEST_KEY": "key"}), \
             patch("urllib.request.urlopen", side_effect=[
                 io.BytesIO(json.dumps(first).encode()), io.BytesIO(json.dumps(result).encode())]), \
             self.assertRaisesRegex(PocError, "initial person matching incomplete"):
            recheck_person_matches(
                lambda candidates: pdf_document.classify_pdf(
                    SETTINGS, RULES, LISTS, b"%PDF-data", recheck_people=candidates),
                lambda: None)

    def test_pdf_person_recheck_reports_a_mention_missing_from_transcription(self):
        body = {"people_complete": False, "person_uncertainties": [{
            "mention": "Robin Other", "possible_reference_person": None,
            "reason": "unreadable_content"}],
            "person_recheck": {"Robin Other": "not_reference_person"}, "ai_confidence": 70}
        result = {"status": "completed", "output": [{"content": [{
            "type": "output_text", "text": json.dumps(body)}]}]}
        with patch.dict("os.environ", {"PDF_TEST_KEY": "key"}), \
             patch("urllib.request.urlopen", return_value=io.BytesIO(json.dumps(result).encode())), \
             self.assertRaises(PersonMatchError) as caught:
            recheck_reference_people(SETTINGS, LISTS, ["jane example"], "Transcribed text.",
                                     ["Robin Other"], pdf_data=b"%PDF-data")
        self.assertIn("could not determine", str(caught.exception))
        self.assertEqual(caught.exception.person_uncertainties[0]["reason"], "unreadable_content")

    def test_pdf_person_follow_up_keeps_original_pdf_and_transcription(self):
        pages = [{"page": 1, "text": "Other Person attended."}]
        first = response(pages, people=["Other Person"])
        uncertain = {"people_complete": False, "person_uncertainties": [{
            "mention": "Other Person", "possible_reference_person": None, "reason": "ambiguous_reference"}],
            "person_recheck": {"Other Person": "uncertain"}, "ai_confidence": 70}
        resolved = {"people_complete": True, "person_uncertainties": [],
                    "person_recheck": {"Other Person": "not_reference_person"}, "ai_confidence": 80}
        def encoded(body):
            return io.BytesIO(json.dumps({"status": "completed", "output": [{"content": [{
                "type": "output_text", "text": json.dumps(body)}]}]}).encode())
        with patch.dict("os.environ", {"PDF_TEST_KEY": "key"}), \
             patch("urllib.request.urlopen", side_effect=[
                 io.BytesIO(json.dumps(first).encode()), encoded(uncertain), encoded(resolved)]) as send:
            facts, text = recheck_person_matches(
                lambda candidates: pdf_document.classify_pdf(
                    SETTINGS, RULES, LISTS, b"%PDF-data", recheck_people=candidates),
                lambda: None)
        self.assertEqual(text, pages[0]["text"])
        self.assertIn("targeted recheck", facts["person_recheck_note"])
        payload = json.loads(send.call_args.args[0].data)
        self.assertTrue(any(part["type"] == "input_file" for part in payload["input"][0]["content"]))

    def test_pdf_follow_up_rechecks_incomplete_initials_without_clearing_other_uncertainty(self):
        pages = [{"page": 1, "text": "T.S. approved cover. Signed Taylor Sample."}]
        first = response(pages, people=["Taylor Sample"], complete=False)
        body = json.loads(first["output"][0]["content"][0]["text"])
        body["person_uncertainties"] = [{
            "mention": "T.S.", "possible_reference_person": None, "reason": "ambiguous_reference"}]
        first["output"][0]["content"][0]["text"] = json.dumps(body)
        def encoded(body):
            return io.BytesIO(json.dumps({"model": MODEL, "usage": USAGE, "status": "completed",
                                         "output": [{"content": [{
                                             "type": "output_text", "text": json.dumps(body)}]}]}).encode())
        def resolution(mention, reason="ambiguous_reference", reference=None):
            return {"people_complete": False, "person_uncertainties": [{
                "mention": mention, "possible_reference_person": reference, "reason": reason}],
                "person_recheck": {"Taylor Sample": "not_reference_person", "T.S.": "not_reference_person"},
                "ai_confidence": 70}
        resolved = {"people_complete": True, "person_uncertainties": [],
                    "person_recheck": {"Taylor Sample": "not_reference_person", "T.S.": "not_reference_person"},
                    "ai_confidence": 80}
        for mention, reason, reference, expected_calls in (
                ("T.S.", "ambiguous_reference", None, 3),
                ("T.S.", "unreadable_content", None, 2),
                ("T.S.", "ambiguous_reference", "jane example", 2),
                ("Taylor", "ambiguous_reference", None, 2),
                (None, "ambiguous_reference", None, 2)):
            replies = [io.BytesIO(json.dumps(first).encode()), encoded(resolution(mention, reason, reference))]
            if expected_calls == 3:
                replies.append(encoded(resolved))
            retries = []
            with self.subTest(mention=mention, reason=reason, reference=reference), \
                 patch.dict("os.environ", {"PDF_TEST_KEY": "key"}), \
                 patch("urllib.request.urlopen", side_effect=replies) as send:
                invoke = lambda: recheck_person_matches(
                    lambda candidates: pdf_document.classify_pdf(
                        SETTINGS, RULES, LISTS, b"%PDF-data", recheck_people=candidates),
                    lambda: retries.append(True))
                if expected_calls == 3:
                    facts, text = invoke()
                    self.assertTrue(facts["people_complete"])
                    self.assertEqual(text, pages[0]["text"])
                    self.assertIn("targeted recheck", facts["person_recheck_note"])
                else:
                    with self.assertRaises(PersonMatchError):
                        invoke()
                self.assertEqual(send.call_count, expected_calls)
                self.assertEqual(len(retries), expected_calls - 1)
        with patch.dict("os.environ", {"PDF_TEST_KEY": "key"}), \
             patch("urllib.request.urlopen", side_effect=[
                 io.BytesIO(json.dumps(first).encode()), encoded(resolution("T.S.")),
                 encoded(resolution("T.S."))]) as send, \
             self.assertRaises(PersonMatchError):
            recheck_person_matches(
                lambda candidates: pdf_document.classify_pdf(
                    SETTINGS, RULES, LISTS, b"%PDF-data", recheck_people=candidates),
                lambda: None)
        self.assertEqual(send.call_count, 3)

    def test_pdf_identity_retry_keeps_existing_assessment_and_consistent_medical_guard(self):
        medical = {**RULES[2], "Review Condition": "Current and former staff and residents"}
        first = {**EMPTY_EXISTING, "existing_staff_matches": ["Current Staff"],
                 "pages": [{"page": 1, "text": "Current Staff reported that Taylor Sample "
                                               "called about an unnamed patient's medication."}],
                 "medical": True, "medical_person_association": "not_associated",
                 "people": [], "people_complete": False, "subject_status": "other",
                 "primary_subject": None, "person_uncertainties": [
                     {"mention": "Taylor Sample", "possible_reference_person": None,
                      "reason": "ambiguous_reference"}]}
        second = {**first, "people_complete": True, "person_uncertainties": [],
                  "person_recheck": [{"candidate": "Taylor Sample", "resolution": "not_reference_person"}]}
        def encoded(body):
            return io.BytesIO(json.dumps({"status": "completed", "output": [{"content": [{
                "type": "output_text", "text": json.dumps(model_response_facts(body))}]}]}).encode())
        with patch.dict("os.environ", {"PDF_TEST_KEY": "key"}), \
             patch("urllib.request.urlopen", side_effect=[encoded(first), encoded(second)]) as send:
            facts, _ = recheck_person_matches(
                lambda candidates: pdf_document.classify_pdf(
                    SETTINGS, [medical, RULES[3]], LISTS, b"%PDF-data", recheck_people=candidates),
                lambda: None)
        self.assertEqual(facts["existing_assessment"]["existing_staff_matches"], ["current staff"])
        self.assertEqual(facts["medical_person_association"], "uncertain")
        self.assertEqual(facts["medical_uncertainties"][0]["reason"], "exact_listed_person_in_text")
        schema = json.loads(send.call_args_list[1].args[0].data)["text"]["format"]["schema"]
        self.assertTrue(set(EMPTY_EXISTING).isdisjoint(schema["properties"]))

    def test_pdf_recheck_cannot_drop_initial_listed_person_claim(self):
        pages = [{"page": 1, "text": "Other Person spoke to Jane."}]
        first = response(pages, people=["Other Person", "Jane Example"])
        second = response(pages)
        body = json.loads(second["output"][0]["content"][0]["text"])
        body["person_recheck"] = [{"candidate": "Other Person", "resolution": "not_reference_person"}]
        second["output"][0]["content"][0]["text"] = json.dumps(model_response_facts(body))
        with patch.dict("os.environ", {"PDF_TEST_KEY": "key"}), \
             patch("urllib.request.urlopen", side_effect=[
                 io.BytesIO(json.dumps(first).encode()), io.BytesIO(json.dumps(second).encode())]), \
             self.assertRaisesRegex(PocError, "unsupported initial person-rule matches"):
            recheck_person_matches(
                lambda candidates: pdf_document.classify_pdf(
                    SETTINGS, RULES, LISTS, b"%PDF-data", recheck_people=candidates),
                lambda: None)

    def test_pdf_condition_uses_both_resident_lists(self):
        medical = {**RULES[2], "Review Condition": "Current or former resident associated"}
        result = response([{"page": 1, "text": "Medical guidance."}], medical=True)
        body = json.loads(result["output"][0]["content"][0]["text"])
        body["medical_resident_association"] = "uncertain"
        result["output"][0]["content"][0]["text"] = json.dumps(model_response_facts(body))
        facts, _ = self.classify(result, rules=[medical])
        payload = json.loads(self.send.call_args.args[0].data)
        request = json.loads(payload["input"][0]["content"][1]["text"])
        self.assertEqual(request["resident_reference_people"], ["alex example", "current resident"])
        self.assertEqual(facts["medical_resident_association"], "uncertain")

    def test_pdf_medical_person_condition_uses_all_four_lists(self):
        medical = {**RULES[2], "Review Condition": "Current and former staff and residents"}
        result = response([{"page": 1, "text": "Medical report for current staff."}], medical=True)
        body = json.loads(result["output"][0]["content"][0]["text"])
        body["medical_person_association"] = "associated"
        result["output"][0]["content"][0]["text"] = json.dumps(model_response_facts(body))
        facts, _ = self.classify(result, rules=[medical])
        payload = json.loads(self.send.call_args.args[0].data)
        request = json.loads(payload["input"][0]["content"][1]["text"])
        self.assertEqual(request["medical_reference_people"],
                         ["alex example", "current resident", "current staff", "jane example"])
        self.assertEqual(facts["medical_person_association"], "associated")

    def test_pdf_preserves_medical_uncertainty_details(self):
        medical = {**RULES[2], "Review Condition": "Current and former staff and residents"}
        result = response([{"page": 1, "text": "Ambiguous material."}], medical=None)
        body = json.loads(result["output"][0]["content"][0]["text"])
        body["medical_person_association"] = "not_associated"
        body["medical_uncertainties"] = [
            {"scope": "medical_status", "reason": "unclear_medical_content", "person": None}]
        result["output"][0]["content"][0]["text"] = json.dumps(body)
        facts, _ = self.classify(result, rules=[medical])
        self.assertEqual(facts["medical_uncertainties"], body["medical_uncertainties"])

    def test_structured_rule_descriptions_are_not_sent_to_pdf_model(self):
        rule = {**RULES[3], "Matched Action": "Stop", "Description": "private description"}
        self.classify(response([{"page": 1, "text": "No listed people here."}]), rules=[rule])
        payload = json.loads(self.send.call_args.args[0].data)
        context = json.loads(payload["input"][0]["content"][1]["text"])["rules"]
        self.assertEqual(context, [{"Check Type": "Person-list lookup",
                                    "Check Value or Source": "Former Staff List"}])

    def test_incomplete_duplicate_or_empty_transcriptions_are_held(self):
        with self.assertRaisesRegex(PocError, "person matches"):
            self.classify(response([{"page": 1, "text": "content"}], complete=False))
        with self.assertRaisesRegex(PocError, "duplicate page"):
            self.classify(response([{"page": 1, "text": "a"}, {"page": 1, "text": "b"}]))
        with self.assertRaisesRegex(PocError, "transcription is empty"):
            self.classify(response([{"page": 1, "text": "   "}]))
        with self.assertRaisesRegex(PocError, "incomplete or refused.*reason: max_output_tokens"):
            self.classify({**response([{"page": 1, "text": "a"}]), "status": "incomplete",
                           "incomplete_details": {"reason": "max_output_tokens"}})


class ApryseRedactionTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        load_env_file()
        if not (os.environ.get("APRYSE_LICENSE_KEY")
                or os.environ.get("apryse_license_key")):
            raise unittest.SkipTest("Apryse trial key is not configured")

    def test_redacts_original_pdf_and_preserves_unrelated_content_and_page_size(self):
        source = io.BytesIO()
        pdf = canvas.Canvas(source, pagesize=(612, 792))
        pdf.drawString(72, 720, "JANE   EXAMPLE attended the review meeting.")
        pdf.drawString(72, 690, "This unrelated service note should remain visible.")
        pdf.save()
        original = source.getvalue()

        output = pdf_document.redact_pdf(original, ["jane example"])
        original_reader = PdfReader(io.BytesIO(original))
        output_reader = PdfReader(io.BytesIO(output))
        extracted = extracted_text(output)

        self.assertEqual(len(output_reader.pages), len(original_reader.pages))
        self.assertEqual(output_reader.pages[0].mediabox, original_reader.pages[0].mediabox)
        self.assertNotIn("JANE", extracted.upper())
        self.assertIn("This unrelated service note should remain visible.", extracted)
        self.assertIn("JANE", extracted_text(original).upper())

    def test_invalid_input_fails_before_sdk_initialization(self):
        with self.assertRaisesRegex(IncompleteContent, "content is required"):
            pdf_document.redact_pdf(b"", ["Jane Example"])
        with self.assertRaisesRegex(IncompleteContent, "No redaction names"):
            pdf_document.redact_pdf(b"%PDF", [])

    def test_missing_license_holds_pdf_without_initializing_sdk(self):
        sdk = ModuleType("apryse_sdk")
        sdk.PDFNet = Mock()
        with patch.object(pdf_document, "_APRYSE_SDK", None), \
             patch.dict(os.environ, {}, clear=True), \
             patch.dict(sys.modules, {"apryse_sdk": sdk}):
            with self.assertRaisesRegex(IncompleteContent, "APRYSE_LICENSE_KEY"):
                pdf_document._apryse()
        sdk.PDFNet.Initialize.assert_not_called()

    def test_expired_license_initialization_holds_pdf_without_leaking_sdk_message(self):
        sdk = ModuleType("apryse_sdk")
        sdk.PDFNet = Mock()
        sdk.PDFNet.Initialize.side_effect = Exception("evaluation expired")
        with patch.object(pdf_document, "_APRYSE_SDK", None), \
             patch.dict(os.environ, {"APRYSE_LICENSE_KEY": "test-key"}, clear=True), \
             patch.dict(sys.modules, {"apryse_sdk": sdk}):
            with self.assertRaisesRegex(IncompleteContent, "initialization failed") as raised:
                pdf_document._apryse()
        self.assertNotIn("evaluation expired", str(raised.exception))

    def test_sdk_redaction_failure_is_held_without_releasing_output(self):
        sdk = Mock()
        sdk.PDFDoc.side_effect = RuntimeError("evaluation expired")
        with patch("pdf_document._apryse", return_value=sdk):
            with self.assertRaisesRegex(IncompleteContent, "no redacted output was released"):
                pdf_document.redact_pdf(b"%PDF", ["Jane Example"])


if __name__ == "__main__":
    unittest.main()
