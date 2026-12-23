import io
import json
import tempfile
import unittest
import urllib.error
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from extract_content import IncompleteContent, _msg, extract
from make_email_scenarios import SCENARIOS, build_eml
from openpyxl import Workbook
import run_poc


def rule(name, priority, process, applies, check, source, action, condition="", destination="", other=""):
    return {"Rule Name": name, "Priority": priority, "Redaction Process Applies": process,
            "Applies to": applies, "Check Type": check, "Check Value or Source": source,
            "Matched Action": action, "Subject Condition": condition,
            "Review Condition": "", "Matched Destination": destination,
            "Other Destination": other, "Active": "Yes"}


RULES = [
    rule("Private", 1, "No", "Folder", "Exact folder-name match", "Don't Share", "Stop"),
    rule("Closed", 2, "No", "Folder", "Service-list lookup", "Closed Services List", "Stop"),
    rule("Medical", 3, "Yes", "File or content", "Medical-record check", "Medical records",
         "Review", "", "To be checked"),
    rule("Staff", 4, "Yes", "File or content", "Person-list lookup", "Former Staff List",
         "Redact names", "Primary subject", "Processed", "To be checked"),
]
LISTS = {"closed services list": {"old service"}, "former staff list": {"jane example"},
         "former residents list": {"alex example"},
         "existing staff list": {"current staff"}, "existing residents list": {"current resident"},
         "existing services list": {"current service"}}
EMPTY_EXISTING = {"existing_staff_matches": [], "existing_resident_matches": [],
                  "existing_ambiguous": []}


def model_response_facts(facts):
    if "subject_name" in facts:
        return {"medical": True, "medical_evidence": facts.get("subject_evidence"), **facts}
    uncertainty = [] if facts["people_complete"] else [{
        "mention": None, "possible_reference_person": None, "reason": "other"}]
    result = {"person_uncertainties": uncertainty, "ai_confidence": 80, **facts}
    if "images" in result:
        result["images"] = [{"signature_only": False, **item} for item in result["images"]]
    associations = [field for field in ("medical_resident_association", "medical_person_association")
                    if field in facts]
    if associations and "medical_uncertainties" not in result:
        scopes = ["medical_status"] if facts["medical"] is None else []
        if facts["medical"] is not False:
            scopes.extend(field for field in associations if facts[field] == "uncertain")
        result["medical_uncertainties"] = [
            {"scope": scope, "reason": "other", "person": None} for scope in scopes]
    if "person_recheck" in result:
        for key in run_poc.EXISTING_KEYS:
            result.pop(key, None)
        if isinstance(result["person_recheck"], list):
            result["person_recheck"] = {
                item["candidate"]: item["resolution"] for item in result["person_recheck"]}
        result = {key: result[key] for key in (
            "person_recheck", "people_complete", "person_uncertainties", "ai_confidence")}
    return result


class FakeReader:
    settings = {
        "closed_services": {"column_display_names": {"service": "Custom Service"}},
        "former_staff": {"column_display_names": {"full_name": "Staff Name"}},
        "former_residents": {"column_display_names": {"full_name": "Resident Name"}},
        "existing_services": {"column_display_names": {"service": "Service Name"}},
        "existing_staff": {"column_display_names": {"full_name": "Fullname"}},
        "existing_residents": {"column_display_names": {"full_name": "Fullname"}},
    }

    def __init__(self):
        self.rules = [dict(r) for r in RULES]

    def read_list(self, name):
        return {
            "redaction_rules": self.rules,
            "closed_services": [{"Custom Service": "Old Service"}],
            "former_staff": [{"Staff Name": "Jane Example"}],
            "former_residents": [{"Resident Name": "Alex Example"}],
            "existing_services": [{"Service Name": "Current Service"}],
            "existing_staff": [{"Fullname": "Current Staff"}],
            "existing_residents": [{"Fullname": "Current Resident"}],
        }[name]


class PocTests(unittest.TestCase):
    def test_model_retries_rejected_throttle_and_records_successful_usage_once(self):
        settings = {"ai": {"api_key_env_var": "POC_TEST_KEY", "deployment": "test",
                           "responses_endpoint": "https://example.invalid"}}
        facts = model_response_facts({**EMPTY_EXISTING, "medical": False, "people": [],
                                      "people_complete": True, "subject_status": "other",
                                      "primary_subject": None})
        usage = {"input_tokens": 10, "output_tokens": 5}
        response = io.BytesIO(json.dumps({"status": "completed", "model": "test", "usage": usage,
                                         "output": [{"content": [{"type": "output_text",
                                                                   "text": json.dumps(facts)}]}]}).encode())
        error = urllib.error.HTTPError("https://example.invalid", 429, "throttled", {}, None)
        recorded = []
        with patch.dict("os.environ", {"POC_TEST_KEY": "test"}), \
             patch("http_retry.time.sleep"), patch("http_retry.random.uniform", return_value=0), \
             patch("urllib.request.urlopen", side_effect=[error, response]) as send:
            run_poc.classify(settings, [RULES[2]], LISTS, "A routine note.",
                             on_usage=lambda *args: recorded.append(args))
        self.assertEqual(send.call_count, 2)
        self.assertEqual(recorded, [(usage, "test")])

    def test_exhausted_model_throttling_reports_error_without_inventing_usage(self):
        settings = {"ai": {"api_key_env_var": "POC_TEST_KEY", "deployment": "test",
                           "responses_endpoint": "https://example.invalid"}}
        errors = [urllib.error.HTTPError("https://example.invalid", 429, "throttled", {}, io.BytesIO())
                  for _ in range(3)]
        recorded = []
        with patch.dict("os.environ", {"POC_TEST_KEY": "test"}), \
             patch("http_retry.time.sleep"), patch("http_retry.random.uniform", return_value=0), \
             patch("urllib.request.urlopen", side_effect=errors) as send, \
             self.assertRaisesRegex(run_poc.PocError, "HTTP 429"):
            run_poc.classify(settings, [RULES[2]], LISTS, "A routine note.",
                             on_usage=lambda *args: recorded.append(args))
        self.assertEqual(send.call_count, 3)
        self.assertEqual(recorded, [])

    def test_person_recheck_retries_non_specific_ambiguity_but_not_unreadable_content(self):
        settings = {"ai": {"api_key_env_var": "POC_TEST_KEY", "deployment": "test",
                           "responses_endpoint": "https://example.invalid"}}
        text = "Taylor Sample attended."
        first = {**EMPTY_EXISTING, "medical": False, "people": ["Taylor Sample"],
                 "people_complete": True, "subject_status": "other", "primary_subject": None}
        def encoded(body):
            return io.BytesIO(json.dumps({"status": "completed", "output": [{"content": [{
                "type": "output_text", "text": json.dumps(body)}]}]}).encode())
        def resolution(reason, reference=None):
            return {"people_complete": False, "person_uncertainties": [{
                "mention": "Taylor Sample", "possible_reference_person": reference, "reason": reason}],
                "person_recheck": {"Taylor Sample": "uncertain"}, "ai_confidence": 70}
        resolved = {"people_complete": True, "person_uncertainties": [],
                    "person_recheck": {"Taylor Sample": "not_reference_person"}, "ai_confidence": 80}
        for reason, reference, expected_calls in (
                ("ambiguous_reference", None, 3),
                ("unreadable_content", None, 2),
                ("ambiguous_reference", "jane example", 2)):
            responses = [encoded(model_response_facts(first)), encoded(resolution(reason, reference))]
            if expected_calls == 3:
                responses.append(encoded(resolved))
            retries = []
            with self.subTest(reason=reason, reference=reference), \
                 patch.dict("os.environ", {"POC_TEST_KEY": "test"}), \
                 patch("urllib.request.urlopen", side_effect=responses) as send:
                invoke = lambda: run_poc.recheck_person_matches(
                    lambda candidates: run_poc.classify(
                        settings, [RULES[3]], LISTS, text, recheck_people=candidates),
                    lambda: retries.append(True))
                if expected_calls == 3:
                    result = invoke()
                    self.assertEqual(run_poc.decide_content([RULES[3]], LISTS, result)[0], "ready")
                    self.assertIn("targeted recheck", result["person_recheck_note"])
                    self.assertIn("earlier", json.loads(send.call_args.args[0].data)["instructions"].lower())
                else:
                    with self.assertRaises(run_poc.PersonMatchError):
                        invoke()
                self.assertEqual(send.call_count, expected_calls)
                self.assertEqual(len(retries), expected_calls - 1)
        with patch.dict("os.environ", {"POC_TEST_KEY": "test"}), \
             patch("urllib.request.urlopen", side_effect=[
                 encoded(model_response_facts(first)),
                 encoded(resolution("ambiguous_reference")),
                 encoded(resolution("ambiguous_reference"))]) as send, \
             self.assertRaises(run_poc.PersonMatchError):
            run_poc.recheck_person_matches(
                lambda candidates: run_poc.classify(
                    settings, [RULES[3]], LISTS, text, recheck_people=candidates),
                lambda: None)
        self.assertEqual(send.call_count, 3)

    def test_person_recheck_does_not_override_unreadable_su(self):
        settings = {"ai": {"api_key_env_var": "POC_TEST_KEY", "deployment": "test",
                           "responses_endpoint": "https://example.invalid"}}
        first = {**EMPTY_EXISTING, "medical": False, "people": [], "people_complete": False,
                 "subject_status": "other", "primary_subject": None,
                 "person_uncertainties": [
                     {"mention": "SU", "possible_reference_person": None, "reason": "ambiguous_reference"},
                     {"mention": "Other Person", "possible_reference_person": None, "reason": "possible_alias"}]}
        unresolved = {"people_complete": False, "person_uncertainties": [{
            "mention": "SU", "possible_reference_person": None, "reason": "unreadable_content"}],
            "person_recheck": {"SU": "uncertain", "Other Person": "not_reference_person"},
            "ai_confidence": 70}
        def encoded(body):
            return io.BytesIO(json.dumps({"status": "completed", "output": [{"content": [{
                "type": "output_text", "text": json.dumps(body)}]}]}).encode())

        with patch.dict("os.environ", {"POC_TEST_KEY": "test"}), \
             patch("urllib.request.urlopen", side_effect=[
                 encoded(model_response_facts(first)), encoded(unresolved)]) as send, \
             self.assertRaises(run_poc.PersonMatchError):
            run_poc.recheck_person_matches(
                lambda candidates: run_poc.classify(
                    settings, [RULES[3]], LISTS, "The SU and Other Person attended.",
                    recheck_people=candidates), lambda: None)
        self.assertEqual(send.call_count, 2)

    def test_identity_retry_preserves_existing_assessment_without_reclassifying_it(self):
        settings = {"ai": {"api_key_env_var": "POC_TEST_KEY", "deployment": "test",
                           "responses_endpoint": "https://example.invalid"}}
        medical = {**RULES[2], "Review Condition": "Current and former staff and residents"}
        first = {**EMPTY_EXISTING, "existing_staff_matches": ["Current Staff"],
                 "medical": True, "medical_person_association": "not_associated",
                 "people": [], "people_complete": False,
                 "subject_status": "other", "primary_subject": None,
                 "person_uncertainties": [{"mention": "Taylor Sample",
                                          "possible_reference_person": None,
                                          "reason": "ambiguous_reference"}]}
        second = model_response_facts({
            **first, "people_complete": True, "person_uncertainties": [],
            "person_recheck": [{"candidate": "Taylor Sample", "resolution": "not_reference_person"}]})
        def response(body):
            return io.BytesIO(json.dumps({"status": "completed", "output": [{"content": [{
                "type": "output_text", "text": json.dumps(body)}]}]}).encode())
        with patch.dict("os.environ", {"POC_TEST_KEY": "test"}), \
             patch("urllib.request.urlopen", side_effect=[
                 response(model_response_facts(first)), response(second)]) as send:
            result = run_poc.recheck_person_matches(
                lambda candidates: run_poc.classify(
                    settings, [medical, RULES[3]], LISTS, "Current Staff met Taylor Sample.",
                    recheck_people=candidates), lambda: None)
        self.assertEqual(result["existing_assessment"]["existing_staff_matches"], ["current staff"])
        self.assertEqual(result["medical_person_association"], "uncertain")
        initial_schema = json.loads(send.call_args_list[0].args[0].data)["text"]["format"]["schema"]
        retry_schema = json.loads(send.call_args_list[1].args[0].data)["text"]["format"]["schema"]
        self.assertEqual(initial_schema["properties"]["existing_staff_matches"]["items"]["enum"],
                         ["current staff"])
        self.assertTrue(run_poc.EXISTING_KEYS.isdisjoint(retry_schema["properties"]))
        self.assertTrue(run_poc.EXISTING_KEYS.isdisjoint(retry_schema["required"]))
        self.assertEqual(retry_schema["properties"]["person_recheck"]["required"], ["Taylor Sample"])
        self.assertEqual(initial_schema["properties"]["person_uncertainties"]["items"]["properties"]
                         ["possible_reference_person"]["enum"], ["jane example", None])

    def test_existing_name_schema_follows_snapshot_without_leaking_names(self):
        first = run_poc.existing_schema(LISTS)
        empty_lists = {key: set() for key in LISTS}
        empty = run_poc.existing_schema(empty_lists)
        replacement = run_poc.existing_schema({
            **LISTS, "existing staff list": {"replacement staff"},
            "existing residents list": {"replacement resident"}})
        self.assertEqual(first["existing_staff_matches"]["items"]["enum"], ["current staff"])
        self.assertEqual(replacement["existing_staff_matches"]["items"]["enum"], ["replacement staff"])
        self.assertEqual(replacement["existing_resident_matches"]["items"]["enum"], ["replacement resident"])
        self.assertEqual(replacement["existing_ambiguous"]["items"]["enum"],
                         ["replacement resident", "replacement staff"])
        self.assertTrue(all("enum" not in field["items"] for field in empty.values()))
        self.assertEqual(run_poc.existing_assessment(dict(EMPTY_EXISTING), empty_lists), EMPTY_EXISTING)
        with self.assertRaisesRegex(run_poc.PocError, "invalid names in existing_staff_matches"):
            run_poc.existing_assessment(
                {**EMPTY_EXISTING, "existing_staff_matches": ["Current Staff"]}, empty_lists)

    def test_model_confidence_is_validated_before_recording(self):
        settings = {"ai": {"api_key_env_var": "POC_TEST_KEY", "deployment": "test",
                           "responses_endpoint": "https://example.invalid"}}
        facts = {**EMPTY_EXISTING, "medical": False, "people": [], "people_complete": True,
                 "subject_status": "other", "primary_subject": None}
        for value in (0, 100, -1, 101, True, None, "90"):
            body = model_response_facts({**facts, "ai_confidence": value})
            response = {"status": "completed", "output": [{"content": [{
                "type": "output_text", "text": json.dumps(body)}]}]}
            recorded = []
            with self.subTest(value=value), patch.dict("os.environ", {"POC_TEST_KEY": "test"}), \
                 patch("urllib.request.urlopen", return_value=io.BytesIO(json.dumps(response).encode())):
                if value is None:
                    run_poc.classify(settings, [RULES[2]], LISTS, "A routine note.",
                                     on_confidence=recorded.append)
                    self.assertEqual(recorded, [])
                elif type(value) is int and 0 <= value <= 100:
                    run_poc.classify(settings, [RULES[2]], LISTS, "A routine note.",
                                     on_confidence=recorded.append)
                    self.assertEqual(recorded, [value])
                else:
                    with self.assertRaisesRegex(run_poc.PocError, "confidence"):
                        run_poc.classify(settings, [RULES[2]], LISTS, "A routine note.",
                                         on_confidence=recorded.append)
                    self.assertEqual(recorded, [])

    def test_medical_uncertainties_require_relevant_scopes_and_valid_names(self):
        condition = run_poc.PERSON_REVIEW
        associations = {"medical_person_association": "uncertain"}
        valid = [{"scope": "medical_status", "reason": "unclear_medical_content", "person": None},
                 {"scope": "medical_person_association", "reason": "unclear_medical_link",
                  "person": "Current Resident"}]
        parsed = {"medical": None, "medical_uncertainties": valid}
        self.assertEqual(run_poc.take_medical_uncertainties(
            dict(parsed), {condition}, associations, LISTS), valid)
        missing = run_poc.take_medical_uncertainties(
            {"medical": None, "medical_uncertainties": []}, {condition}, associations, LISTS)
        self.assertEqual({item["scope"] for item in missing},
                         {"medical_status", "medical_person_association"})
        self.assertTrue(all(item["reason"] == "model_did_not_explain" for item in missing))
        for details in (
                [valid[0], {**valid[1], "person": "Not on the lists"}],
                [valid[0], {**valid[1], "reason": "invented"}],
                [valid[0], {**valid[1], "scope": "medical_resident_association"}],
                [valid[0], {**valid[1], "detail": "private text"}]):
            with self.subTest(details=details), self.assertRaises(run_poc.PocError):
                run_poc.take_medical_uncertainties(
                    {"medical": None, "medical_uncertainties": details},
                    {condition}, associations, LISTS)

    def test_person_uncertainties_require_specific_valid_model_fields(self):
        entry = {"mention": "Jane", "possible_reference_person": "Jane Example",
                 "reason": "ambiguous_reference"}
        invalid = (
            {"people_complete": False, "person_uncertainties": []},
            {"people_complete": True, "person_uncertainties": [entry]},
            {"people_complete": False, "person_uncertainties": [{**entry, "mention": "Not present"}]},
            {"people_complete": False, "person_uncertainties": [{**entry, "possible_reference_person": "Other"}]},
            {"people_complete": False, "person_uncertainties": [{**entry, "reason": "invalid"}]},
            {"people_complete": False, "person_uncertainties": [{**entry, "detail": "private text"}]},
        )
        for parsed in invalid:
            with self.subTest(parsed=parsed), self.assertRaises(run_poc.PocError):
                run_poc.take_person_uncertainties(dict(parsed), "Jane spoke.", {"jane example"})
        unknown = {"people_complete": False, "person_uncertainties": [
            {"mention": None, "possible_reference_person": None, "reason": "unreadable_content"}]}
        self.assertEqual(run_poc.take_person_uncertainties(unknown, "Text", {"jane example"})[0]["reason"],
                         "unreadable_content")

    def test_unlinked_person_references_receive_contextual_recheck(self):
        settings = {"ai": {"api_key_env_var": "POC_TEST_KEY", "deployment": "test",
                           "responses_endpoint": "https://example.invalid"}}
        facts = {**EMPTY_EXISTING, "medical": False, "people": [], "people_complete": False,
                 "subject_status": "other", "primary_subject": None,
                 "person_uncertainties": [{"mention": "SU", "possible_reference_person": None,
                                           "reason": "ambiguous_reference"}]}

        def encoded(body):
            return io.BytesIO(json.dumps({"status": "completed", "output": [{"content": [{
                "type": "output_text", "text": json.dumps(model_response_facts(body))}]}]}).encode())

        for mention in ("SU", "TU", "the user", "Other Person"):
            initial = {**facts, "person_uncertainties": [{
                "mention": mention, "possible_reference_person": None, "reason": "ambiguous_reference"}]}
            candidates = [] if mention == "the user" else [mention]
            resolution = {"people_complete": True, "person_uncertainties": [],
                          "person_recheck": {name: "not_reference_person" for name in candidates},
                          "ai_confidence": 80}
            with self.subTest(mention=mention), patch.dict("os.environ", {"POC_TEST_KEY": "test"}), \
                 patch("urllib.request.urlopen", side_effect=[encoded(initial), encoded(resolution)]) as send:
                result = run_poc.recheck_person_matches(
                    lambda names: run_poc.classify(settings, [RULES[3]], LISTS,
                                                   f"{mention} requested assistance.", recheck_people=names),
                    lambda: None)
                self.assertEqual(run_poc.decide_content([RULES[3]], LISTS, result)[0], "ready")
                self.assertIn("rechecked against document context", result["person_recheck_note"])
                self.assertEqual(send.call_count, 2)

        for detail, text, lists in (
                ({**facts["person_uncertainties"][0], "possible_reference_person": "jane example"},
                 "The SU requested assistance.", LISTS),
                ({**facts["person_uncertainties"][0], "reason": "unreadable_content"},
                 "The SU requested assistance.", LISTS),
                ({**facts["person_uncertainties"][0], "reason": "conflicting_context"},
                 "The SU requested assistance.", LISTS),
                (facts["person_uncertainties"][0], "A different person requested assistance.", LISTS),
                (facts["person_uncertainties"][0], "SU requested assistance.",
                 {**LISTS, "former staff list": {"su"}})):
            with self.subTest(detail=detail, text=text), \
                 patch.dict("os.environ", {"POC_TEST_KEY": "test"}), \
                 patch("urllib.request.urlopen", return_value=encoded(
                     {**facts, "person_uncertainties": [detail]})), \
                 self.assertRaises(run_poc.PocError):
                run_poc.classify(settings, [RULES[3]], lists, text)

    def test_text_rechecks_unidentified_possible_alias(self):
        settings = {"ai": {"api_key_env_var": "POC_TEST_KEY", "deployment": "test",
                           "responses_endpoint": "https://example.invalid"}}
        initial = {**EMPTY_EXISTING, "medical": False, "people": [], "people_complete": False,
                   "subject_status": "other", "primary_subject": None,
                   "person_uncertainties": [{"mention": None, "possible_reference_person": "Jane Example",
                                             "reason": "possible_alias"}]}
        retry = {"people_complete": True, "person_uncertainties": [], "person_recheck": {},
                 "unidentified_reference_checks": {"Jane Example": "no_supported_link"},
                 "ai_confidence": 80}
        def encoded(body):
            return io.BytesIO(json.dumps({"status": "completed", "output": [{"content": [{
                "type": "output_text", "text": json.dumps(body)}]}]}).encode())
        with patch.dict("os.environ", {"POC_TEST_KEY": "test"}), \
             patch("urllib.request.urlopen", side_effect=[encoded(model_response_facts(initial)),
                                                         encoded(retry)]) as send:
            facts = run_poc.recheck_person_matches(
                lambda candidates: run_poc.classify(settings, [RULES[3]], LISTS,
                                                     "A user requested support.",
                                                     recheck_people=candidates), lambda: None)
        self.assertEqual(run_poc.decide_content([RULES[3]], LISTS, facts)[0], "ready")
        self.assertEqual(send.call_count, 2)

    def test_unlinked_su_recheck_preserves_an_explicit_listed_person_match(self):
        settings = {"ai": {"api_key_env_var": "POC_TEST_KEY", "deployment": "test",
                           "responses_endpoint": "https://example.invalid"}}
        facts = {**EMPTY_EXISTING, "medical": False, "people": ["Jane Example"],
                 "people_complete": False, "subject_status": "other", "primary_subject": None,
                 "person_uncertainties": [{"mention": "SU", "possible_reference_person": None,
                                           "reason": "possible_alias"}]}
        resolution = {"people_complete": True, "person_uncertainties": [],
                      "person_recheck": {"SU": "not_reference_person"}, "ai_confidence": 80}
        def encoded(body):
            return io.BytesIO(json.dumps({"status": "completed", "output": [{"content": [{
                "type": "output_text", "text": json.dumps(body)}]}]}).encode())
        with patch.dict("os.environ", {"POC_TEST_KEY": "test"}), \
             patch("urllib.request.urlopen", side_effect=[encoded(model_response_facts(facts)),
                                                         encoded(resolution)]):
            result = run_poc.recheck_person_matches(
                lambda names: run_poc.classify(settings, [RULES[3]], LISTS,
                                               "Jane Example assisted the SU.", recheck_people=names),
                lambda: None)
        self.assertEqual(run_poc.decide_content([RULES[3]], LISTS, result)[:2],
                         ("to_be_checked", ["jane example"]))

    def test_invalid_facts_report_specific_safe_reasons(self):
        valid = {"medical": False, "people": ["Jane Example"], "people_complete": True,
                 "subject_status": "listed_person", "primary_subject": "Jane Example"}
        cases = [
            ({**valid, "people": ["Private Person"]}, "outside the active person-rule lists"),
            ({**valid, "primary_subject": "Private Person"}, "primary subject is outside"),
            ({**valid, "primary_subject": None}, "primary subject is missing"),
            ({**valid, "people": [], "primary_subject": "Jane Example"},
             "primary subject is not among the reported people"),
            ({**valid, "subject_status": "other"}, "unexpected primary subject"),
            ({**valid, "medical": "yes"}, "medical field"),
            ({**valid, "people_complete": None}, "people completeness field"),
            ({**valid, "subject_status": "invalid"}, "subject status"),
            ({**valid, "people": [None]}, "people field"),
            ({**valid, "primary_subject": 7}, "primary subject field"),
            ({**valid, "extra": "private text"}, "missing or unexpected fields"),
        ]
        for facts, reason in cases:
            with self.subTest(reason=reason):
                with self.assertRaisesRegex(run_poc.PocError, reason) as error:
                    run_poc.validate_facts(facts, {"jane example"})
                self.assertNotIn("Private Person", str(error.exception))
                self.assertNotIn("private text", str(error.exception))
        run_poc.validate_facts(valid, {"jane example"})

    def test_primary_subject_mismatch_exposes_candidate_only_as_structured_diagnostic(self):
        facts = {"medical": False, "people": [], "people_complete": True,
                 "subject_status": "listed_person", "primary_subject": "Private Person"}
        with self.assertRaises(run_poc.PersonMatchError) as caught:
            run_poc.validate_facts(facts, {"jane example"})
        self.assertEqual(caught.exception.field, "model primary subject outside reference lists")
        self.assertEqual(caught.exception.people, ["Private Person"])
        self.assertNotIn("Private Person", str(caught.exception))

    def test_outside_primary_and_people_are_both_rechecked(self):
        facts = {"medical": False, "people": ["Other Person"], "people_complete": True,
                 "subject_status": "listed_person", "primary_subject": "Current Resident"}
        with self.assertRaises(run_poc.PersonMatchError) as caught:
            run_poc.validate_facts(facts, {"jane example"})
        self.assertEqual(caught.exception.people, ["Other Person", "Current Resident"])

    def test_snapshot_changes_and_uses_configured_columns(self):
        reader = FakeReader()
        rules, lists, first, saved = run_poc.snapshot(reader)
        self.assertIn("jane example", lists["former staff list"])
        self.assertIn("jane example", saved["lists"]["former staff list"])
        self.assertEqual(lists["existing staff list"], {"current staff"})
        reader.rules[3].update({"Matched Action": "Stop", "Subject Condition": "",
                                "Matched Destination": "", "Other Destination": ""})
        changed, _, second, _ = run_poc.snapshot(reader)
        self.assertNotEqual(first, second)
        facts = {"medical": False, "people": ["Jane Example"],
                 "subject_status": "listed_person", "primary_subject": "Jane Example"}
        self.assertEqual(run_poc.decide_content(rules, lists, facts)[0], "ready_after_redaction")
        self.assertEqual(run_poc.decide_content(changed, lists, facts)[0], "do_not_share")

    def test_frozen_snapshot_restores_rules_and_lists_without_rereading_sources(self):
        reader = FakeReader()
        rules, lists, _, saved = run_poc.snapshot(reader)
        serialised = json.loads(json.dumps(saved))
        reader.rules.clear()
        restored_rules, restored_lists = run_poc.restore_snapshot(serialised)
        self.assertEqual(restored_rules, rules)
        self.assertEqual(restored_lists, lists)
        serialised["rules"][0]["Rule Name"] = "changed"
        self.assertEqual(restored_rules, rules)

    def test_frozen_snapshot_rejects_missing_or_invalid_rules_and_lists(self):
        _, _, _, saved = run_poc.snapshot(FakeReader())
        invalid = [
            {},
            {"rules": saved["rules"], "lists": {}},
            {**saved, "rules": ["not a rule"]},
            {**saved, "lists": {**saved["lists"], "former staff list": ["Jane Example"]}},
            {**saved, "lists": {**saved["lists"], "former staff list": ["jane example", "jane example"]}},
            {**saved, "rules": [{**saved["rules"][0], "Matched Action": "share everything"}]},
        ]
        for value in invalid:
            with self.subTest(value=value), self.assertRaises(run_poc.PocError):
                run_poc.restore_snapshot(value)

    def test_existing_context_is_not_an_allowed_rule_match_or_exemption(self):
        context_only = {"medical": False, "people": ["Current Staff"], "people_complete": True,
                        "subject_status": "other", "primary_subject": None}
        with self.assertRaisesRegex(run_poc.PocError, "outside the active person-rule lists"):
            run_poc.validate_facts(context_only, LISTS["former staff list"])
        overlapping = {**LISTS, "existing staff list": {"jane example"}}
        facts = {"medical": False, "people": ["Jane Example"], "people_complete": True,
                 "subject_status": "listed_person", "primary_subject": "Jane Example"}
        run_poc.validate_facts(facts, overlapping["former staff list"])
        self.assertEqual(run_poc.decide_content(RULES, overlapping, facts)[0], "ready_after_redaction")

    def test_unknown_action_does_not_silently_run(self):
        rules = [dict(row) for row in RULES]
        rules[2]["Matched Action"] = "Share everything"
        with self.assertRaises(run_poc.PocError):
            run_poc.validate_rules(rules, LISTS)

    def test_structured_rules_use_choices_not_description_and_changes_take_effect(self):
        reader = FakeReader()
        reader.rules = [
            {**row, "Matched Action": action, "Subject Condition": condition,
             "Matched Destination": destination, "Other Destination": other}
            for row, action, condition, destination, other in (
                (RULES[0], "Stop", "", "", ""),
                (RULES[1], "Stop", "", "", ""),
                (RULES[2], "Review", "", "To be checked", ""),
                (RULES[3], "Redact names", "Primary subject", "Processed", "To be checked"),
            )
        ]
        reader.rules[3]["If Matched"] = "Free text may be changed, including typos"
        rules, lists, first, _ = run_poc.snapshot(reader)
        facts = {"medical": False, "people": ["Jane Example"], "subject_status": "listed_person",
                 "primary_subject": "Jane Example"}
        self.assertEqual(run_poc.decide_content(rules, lists, facts)[:2],
                         ("ready_after_redaction", ["jane example"]))
        self.assertEqual(run_poc.decide_content(rules, lists,
                         {**facts, "subject_status": "other", "primary_subject": None})[0],
                         "to_be_checked")
        self.assertEqual(run_poc.decide_content(rules, lists,
                         {**facts, "subject_status": "unknown", "primary_subject": None})[0],
                         "uncertain")
        reader.rules[3]["Matched Destination"] = "To be checked"
        changed, _, second, _ = run_poc.snapshot(reader)
        self.assertNotEqual(first, second)
        self.assertEqual(run_poc.decide_content(changed, lists, facts)[0], "to_be_checked")
        reader.rules[3].update({"Subject Condition": "Always", "Matched Destination": "Processed",
                                "Other Destination": ""})
        changed, _, _, _ = run_poc.snapshot(reader)
        self.assertEqual(run_poc.decide_content(changed, lists,
                         {**facts, "subject_status": "other", "primary_subject": None})[0],
                         "ready_after_redaction")

    def test_invalid_or_partial_structured_choices_fail_closed(self):
        row = {**RULES[3], "Matched Action": "Redact names", "Subject Condition": "Primary subject",
               "Matched Destination": "Processed", "Other Destination": "To be checked"}
        cases = [
            {**row, "Matched Action": ""},
            {**row, "Matched Action": "Share everything"},
            {**row, "Matched Destination": "Not/a/library"},
            {**row, "Other Destination": ""},
            {**row, "Subject Condition": "Always"},
            {**row, "Matched Action": "Stop"},
        ]
        for invalid in cases:
            with self.subTest(invalid=invalid):
                with self.assertRaises(run_poc.PocError):
                    run_poc.validate_rules([invalid], LISTS)
        with self.assertRaisesRegex(run_poc.PocError, "columns are missing"):
            run_poc.validate_rules([row, {k: v for k, v in RULES[2].items()
                                         if k != "Matched Action"}], LISTS)

    def test_removed_legacy_columns_and_uncertain_override(self):
        rule = {**RULES[2], "If Matched": "Stop",
                "If uncertain": "Move to To be Checked folder"}
        facts = {"medical": None, "people": [], "subject_status": "other", "primary_subject": None}
        rules = run_poc.validate_rules([rule], LISTS)
        self.assertEqual(run_poc.decide_content(rules, LISTS, facts)[0], "uncertain")
        for key in ("If Matched", "If uncertain"):
            del rule[key]
        rules = run_poc.validate_rules([rule], LISTS)
        self.assertEqual(run_poc.decide_content(rules, LISTS, facts)[0], "uncertain")
        self.assertEqual(run_poc.decide_content(rules, LISTS, {**facts, "medical": True})[0],
                         "to_be_checked")

    def test_review_destination_is_configured_and_rejects_processed(self):
        row = {**RULES[2], "Matched Action": "Review", "Subject Condition": "",
               "Matched Destination": "To be checked", "Other Destination": ""}
        facts = {"medical": True, "people": [], "subject_status": "other", "primary_subject": None}
        rules = run_poc.validate_rules([row], LISTS)
        self.assertEqual(run_poc.decide_content(rules, LISTS, facts)[0], "to_be_checked")
        row["Matched Destination"] = "Uncertain"
        rules = run_poc.validate_rules([row], LISTS)
        self.assertEqual(run_poc.decide_content(rules, LISTS, facts)[0], "configured_uncertain")
        for destination in ("", "Processed", "Main Server", "Invalid/path"):
            with self.subTest(destination=destination):
                with self.assertRaisesRegex(run_poc.PocError, "invalid review choices"):
                    run_poc.validate_rules([{**row, "Matched Destination": destination}], LISTS)

    def test_medical_resident_review_condition_and_independent_rules(self):
        medical = {**RULES[2], "Review Condition": "Current or former resident associated"}
        rules = run_poc.validate_rules([medical, RULES[3]], LISTS)
        facts = {"medical": True, "people": [], "subject_status": "other", "primary_subject": None}
        for association, expected in (("associated", "to_be_checked"),
                                      ("not_associated", "ready"),
                                      ("uncertain", "uncertain")):
            with self.subTest(association=association):
                result, _, trail = run_poc.decide_content(
                    rules, LISTS, {**facts, "medical_resident_association": association})
                self.assertEqual(result, expected)
                self.assertTrue(any("Medical:" in item for item in trail))
        self.assertEqual(run_poc.decide_content(rules, LISTS, facts)[0], "uncertain")
        self.assertEqual(run_poc.decide_content(rules, LISTS, {**facts, "medical": None,
                         "medical_resident_association": "not_associated"})[0], "ready")
        self.assertEqual(run_poc.decide_content(rules, LISTS, {**facts, "medical": False,
                         "medical_resident_association": "associated"})[0], "ready")
        former_staff = {**facts, "people": ["Jane Example"], "subject_status": "listed_person",
                        "primary_subject": "Jane Example", "medical_resident_association": "not_associated"}
        self.assertEqual(run_poc.decide_content(rules, LISTS, former_staff)[:2],
                         ("ready_after_redaction", ["jane example"]))
        self.assertEqual(run_poc.decide_content(
            rules, LISTS, {**former_staff, "medical_resident_association": "associated"})[:2],
            ("to_be_checked", ["jane example"]))
        for condition in ("", "Always"):
            always = {**medical, "Review Condition": condition}
            self.assertEqual(run_poc.decide_content(run_poc.validate_rules([always], LISTS),
                                                   LISTS, facts)[0], "to_be_checked")

    def test_undetermined_medical_status_can_continue_only_with_clear_association(self):
        facts = {"medical": None, "people": ["Jane Example"], "subject_status": "listed_person",
                 "primary_subject": "Jane Example"}
        cases = (
            ("Current or former resident associated", "medical_resident_association"),
            ("Current and former staff and residents", "medical_person_association"),
        )
        for condition, field in cases:
            medical = {**RULES[2], "Review Condition": condition}
            rules = [medical, RULES[3]]
            with self.subTest(condition=condition):
                result, names, trail = run_poc.decide_content(
                    rules, LISTS, {**facts, field: "not_associated"})
                self.assertEqual((result, names), ("ready_after_redaction", ["jane example"]))
                self.assertIn("medical status undetermined", trail[0])
                for association in ("associated", "uncertain", "invalid", None):
                    self.assertEqual(run_poc.decide_content(
                        rules, LISTS, {**facts, field: association})[0], "uncertain")
                self.assertEqual(run_poc.decide_content(
                    rules, LISTS, {**facts, field: "not_associated"},
                    medical_assessment_incomplete=True)[0], "uncertain")
        for condition in ("", "Always"):
            medical = {**RULES[2], "Review Condition": condition}
            self.assertEqual(run_poc.decide_content(
                [medical], LISTS, {**facts, "medical_person_association": "not_associated"})[0],
                "uncertain")

    def test_review_condition_validation_fails_closed(self):
        medical = RULES[2]
        for invalid in (
            {**medical, "Review Condition": "Unknown choice"},
            {**medical, "Review Condition": ["Always"]},
            {**RULES[3], "Review Condition": "Current or former resident associated"},
            {**RULES[3], "Matched Action": "Review", "Subject Condition": "",
             "Matched Destination": "To be checked", "Other Destination": "",
             "Review Condition": "Current or former resident associated"},
        ):
            with self.subTest(invalid=invalid), self.assertRaisesRegex(run_poc.PocError, "invalid review choices"):
                run_poc.validate_rules([invalid], LISTS)
        with self.assertRaisesRegex(run_poc.PocError, "columns are missing"):
            run_poc.validate_rules([{k: v for k, v in medical.items() if k != "Review Condition"}], LISTS)

    def test_conditional_medical_assessment_receives_both_resident_lists(self):
        settings = {"ai": {"api_key_env_var": "POC_TEST_KEY", "deployment": "test",
                           "responses_endpoint": "https://example.invalid"}}
        medical = {**RULES[2], "Review Condition": "Current or former resident associated"}
        facts = {**EMPTY_EXISTING, "medical": True, "people": [], "people_complete": True,
                 "subject_status": "other", "primary_subject": None,
                 "medical_resident_association": "not_associated"}
        def response(body):
            return {"status": "completed", "output": [{"content": [{
                "type": "output_text", "text": json.dumps(model_response_facts(body))}]}]}
        with patch.dict("os.environ", {"POC_TEST_KEY": "test"}):
            with patch("urllib.request.urlopen",
                       return_value=io.BytesIO(json.dumps(response(facts)).encode())) as send:
                result = run_poc.classify(settings, [medical], LISTS, "A generic medical policy.")
            payload = json.loads(send.call_args.args[0].data)
            self.assertEqual(json.loads(payload["input"])["resident_reference_people"],
                             ["alex example", "current resident"])
            self.assertIn("medical_resident_association", payload["text"]["format"]["schema"]["required"])
            self.assertEqual(run_poc.decide_content([medical], LISTS, result)[0], "ready")
            for invalid in ({**facts, "medical_resident_association": "invalid"},
                            {k: v for k, v in facts.items() if k != "medical_resident_association"}):
                with patch("urllib.request.urlopen",
                           return_value=io.BytesIO(json.dumps(response(invalid)).encode())), \
                     self.assertRaises(run_poc.PocError):
                    run_poc.classify(settings, [medical], LISTS, "A generic medical policy.")

    def test_medical_person_review_assesses_all_four_lists(self):
        settings = {"ai": {"api_key_env_var": "POC_TEST_KEY", "deployment": "test",
                           "responses_endpoint": "https://example.invalid"}}
        medical = {**RULES[2], "Review Condition": "Current and former staff and residents"}
        rules = run_poc.validate_rules([medical], LISTS)
        facts = {**EMPTY_EXISTING, "medical": True, "people": [], "people_complete": True,
                 "subject_status": "other", "primary_subject": None}
        def response(association):
            body = {**facts, "medical_person_association": association}
            return io.BytesIO(json.dumps({"status": "completed", "output": [{"content": [{
                "type": "output_text", "text": json.dumps(model_response_facts(body))}]}]}).encode())
        cases = [
            ("current resident", "associated", "to_be_checked"),
            ("alex example", "associated", "to_be_checked"),
            ("current staff", "associated", "to_be_checked"),
            ("jane example", "associated", "to_be_checked"),
            ("unrelated third party", "not_associated", "ready"),
            ("unidentified person", "uncertain", "uncertain"),
        ]
        for person, association, outcome in cases:
            with self.subTest(person=person), \
                 patch.dict("os.environ", {"POC_TEST_KEY": "test"}), \
                 patch("urllib.request.urlopen", return_value=response(association)) as send:
                result = run_poc.classify(settings, rules, LISTS, f"Medical record: {person}")
                payload = json.loads(send.call_args.args[0].data)
                self.assertEqual(json.loads(payload["input"])["medical_reference_people"],
                                 ["alex example", "current resident", "current staff", "jane example"])
                self.assertIn("medical_person_association",
                              payload["text"]["format"]["schema"]["required"])
                self.assertEqual(run_poc.decide_content(rules, LISTS, result)[0], outcome)
        self.assertEqual(run_poc.decide_content(rules, LISTS, {**facts, "medical": True})[0],
                         "uncertain")
        self.assertEqual(run_poc.decide_content(
            rules, LISTS, {**facts, "medical": False, "medical_person_association": "associated"})[0],
            "ready")
        former = {**facts, "people": ["Jane Example"], "subject_status": "listed_person",
                  "primary_subject": "Jane Example", "medical_person_association": "associated"}
        self.assertEqual(run_poc.decide_content([medical, RULES[3]], LISTS, former)[:2],
                         ("to_be_checked", ["jane example"]))
        for invalid in (
            {**medical, "Matched Action": "Stop", "Matched Destination": ""},
            {**RULES[3], "Matched Action": "Review", "Subject Condition": "",
             "Matched Destination": "To be checked", "Other Destination": "",
             "Review Condition": medical["Review Condition"]},
        ):
            with self.subTest(invalid=invalid), self.assertRaises(run_poc.PocError):
                run_poc.validate_rules([invalid], LISTS)

    def test_missing_medical_explanation_is_auditable_without_changing_routing(self):
        settings = {"ai": {"api_key_env_var": "POC_TEST_KEY", "deployment": "test",
                           "responses_endpoint": "https://example.invalid"}}
        medical = {**RULES[2], "Review Condition": "Current and former staff and residents"}
        cases = [(None, "uncertain", "uncertain", 2),
                 (True, "not_associated", "ready", 0)]
        for status, association, outcome, missing_count in cases:
            facts = {**EMPTY_EXISTING, "medical": status, "people": [], "people_complete": True,
                     "subject_status": "other", "primary_subject": None,
                     "medical_person_association": association, "medical_uncertainties": []}
            response = {"status": "completed", "output": [{"content": [{
                "type": "output_text", "text": json.dumps(model_response_facts(facts))}]}]}
            with self.subTest(status=status, association=association), \
                 patch.dict("os.environ", {"POC_TEST_KEY": "test"}), \
                 patch("urllib.request.urlopen",
                       return_value=io.BytesIO(json.dumps(response).encode())):
                result = run_poc.classify(settings, [medical], LISTS, "A readable document.")
                self.assertEqual(run_poc.decide_content([medical], LISTS, result)[0], outcome)
                self.assertEqual(len(result["medical_uncertainties"]), missing_count)
                self.assertEqual("model_did_not_explain" in run_poc.medical_uncertainty_notes(result),
                                 bool(missing_count))

    def test_incomplete_person_matching_without_explanation_is_reported_and_held(self):
        parsed = {"people_complete": False, "person_uncertainties": []}
        with self.assertRaisesRegex(run_poc.PocError, "could not complete.*no explanation"):
            run_poc.take_person_uncertainties(parsed, "Readable document.", set())

    def test_medical_identity_recheck_requires_grounded_subject_and_preserves_uncertainty(self):
        settings = {"ai": {"api_key_env_var": "POC_TEST_KEY", "deployment": "test",
                           "responses_endpoint": "https://example.invalid"}}
        medical = {**RULES[2], "Review Condition": "Current and former staff and residents"}
        facts = {"medical": True, "medical_person_association": "uncertain", "people": [],
                 "existing_assessment": {"existing_staff_matches": [], "existing_resident_matches": [],
                                         "existing_ambiguous": []},
                 "medical_uncertainties": [{"scope": "medical_person_association",
                                            "reason": "unclear_person_identity", "person": None}]}
        def response(subject, association):
            body = {"subject_name": subject, "subject_evidence": text if association == "associated" else None,
                    "association": association,
                    "ai_confidence": 80}
            return io.BytesIO(json.dumps({"status": "completed", "output": [{"content": [{
                "type": "output_text", "text": json.dumps(model_response_facts(body))}]}]}).encode())
        text = "Taylor Sample takes medicine."
        cases = [("Taylor Sample", "not_associated", "ready", None),
                 (None, "not_associated", "ready", None),
                 (None, "uncertain", "uncertain", None),
                 ("Invented Person", "not_associated", None, "subject name"),
                 ("Taylor", "not_associated", "ready", None),
                 ("Invented", "not_associated", None, "subject name")]
        for subject, association, outcome, error in cases:
            with self.subTest(subject=subject, association=association), \
                 patch.dict("os.environ", {"POC_TEST_KEY": "test"}), \
                 patch("urllib.request.urlopen", side_effect=lambda *a, **k: response(subject, association)):
                retry = []
                invoke = lambda: run_poc.recheck_medical_identity(
                    settings, [medical], LISTS, text, facts, on_retry=lambda: retry.append(True))
                if error:
                    with self.assertRaisesRegex(run_poc.PocError, error):
                        invoke()
                else:
                    result = invoke()
                    decision, _, trail = run_poc.decide_content([medical], LISTS, result)
                    self.assertEqual(decision, outcome)
                    self.assertTrue(any("recheck" in entry for entry in trail))
                self.assertEqual(retry, [True, True] if error else [True])
        for subject in ("resident", "member of staff", "the user", "SU", "TU"):
            role_text = f"{subject} takes medicine."
            with self.subTest(generic_subject=subject), \
                 patch.dict("os.environ", {"POC_TEST_KEY": "test"}), \
                 patch("urllib.request.urlopen", return_value=response(subject, "not_associated")):
                result = run_poc.recheck_medical_identity(
                    settings, [medical], LISTS, role_text, facts, on_retry=lambda: None)
                self.assertEqual(run_poc.decide_content([medical], LISTS, result)[0], "ready")
        with patch.dict("os.environ", {"POC_TEST_KEY": "test"}), \
             patch("urllib.request.urlopen", return_value=response("user", "not_associated")), \
             self.assertRaisesRegex(run_poc.PocError, "exactly matches a listed person"):
            run_poc.recheck_medical_identity(
                settings, [medical], {**LISTS, "existing staff list": {"user"}},
                "user takes medicine.", facts, on_retry=lambda: None)
        with patch.dict("os.environ", {"POC_TEST_KEY": "test"}), \
             patch("urllib.request.urlopen",
                   side_effect=lambda *a, **k: response("resident", "not_associated")), \
             self.assertRaisesRegex(run_poc.PocError, "subject name"):
            run_poc.recheck_medical_identity(
                settings, [medical], LISTS, "A different person takes medicine.", facts, on_retry=lambda: None)
        with patch.dict("os.environ", {"POC_TEST_KEY": "test"}), \
             patch("urllib.request.urlopen", return_value=response("Jane", "not_associated")):
            result = run_poc.recheck_medical_identity(
                settings, [medical], LISTS, "Jane takes medicine.", facts, on_retry=lambda: None)
            self.assertEqual(run_poc.decide_content([medical], LISTS, result)[0], "ready")
        unreadable_association = {**facts, "medical_uncertainties": [{
            "scope": "medical_person_association", "reason": "unreadable_content", "person": None}]}
        with patch("urllib.request.urlopen") as send:
            self.assertIs(run_poc.recheck_medical_identity(
                settings, [medical], LISTS, "Taylor Sample takes medicine.", unreadable_association,
                on_retry=lambda: self.fail("unexpected retry")), unreadable_association)
            send.assert_not_called()
        named_uncertainty = {**facts, "medical_uncertainties": [{
            "scope": "medical_person_association", "reason": "unclear_person_identity",
            "person": "jane example"}]}
        retry = []
        with patch.dict("os.environ", {"POC_TEST_KEY": "test"}), \
             patch("urllib.request.urlopen", return_value=response(None, "uncertain")):
            result = run_poc.recheck_medical_identity(
                settings, [medical], LISTS, "Jane takes medicine.", named_uncertainty,
                on_retry=lambda: retry.append(True))
            self.assertEqual(run_poc.decide_content([medical], LISTS, result)[0], "uncertain")
            self.assertEqual(retry, [True])
        unknown = {**facts, "medical": None, "medical_uncertainties": [
            {"scope": "medical_status", "reason": "unclear_medical_content", "person": None},
            {"scope": "medical_person_association", "reason": "model_did_not_explain", "person": None}]}
        with patch.dict("os.environ", {"POC_TEST_KEY": "test"}), \
             patch("urllib.request.urlopen", return_value=response(None, "not_associated")):
            result = run_poc.recheck_medical_identity(
                settings, [medical], LISTS, "A prescription is recorded.", unknown, on_retry=lambda: None)
            self.assertEqual(run_poc.decide_content([medical], LISTS, result)[0], "ready")
        unreadable = {**unknown, "medical_uncertainties": [
            {"scope": "medical_status", "reason": "unreadable_content", "person": None},
            unknown["medical_uncertainties"][1]]}
        with patch("urllib.request.urlopen") as send:
            self.assertIs(run_poc.recheck_medical_identity(
                settings, [medical], LISTS, "Unreadable.", unreadable,
                on_retry=lambda: self.fail("unexpected retry")), unreadable)
            send.assert_not_called()

    def test_medical_recheck_retries_contradictory_subject_without_assuming_no_association(self):
        settings = {"ai": {"api_key_env_var": "POC_TEST_KEY", "deployment": "test",
                           "responses_endpoint": "https://example.invalid"}}
        medical = {**RULES[2], "Review Condition": "Current and former staff and residents"}
        facts = {"medical": True, "medical_person_association": "associated", "people": [],
                 "existing_assessment": EMPTY_EXISTING, "medical_uncertainties": []}
        text = "Taylor Sample takes medicine. Current Staff sent the report."
        invalid = {"medical": True, "medical_evidence": "takes medicine",
                   "subject_name": "Taylor Sample", "subject_evidence": "Taylor Sample",
                   "association": "associated", "ai_confidence": 80}
        corrected = {**invalid, "association": "not_associated", "subject_evidence": None}
        def response(body):
            return io.BytesIO(json.dumps({"status": "completed", "output": [{"content": [{
                "type": "output_text", "text": json.dumps(body)}]}]}).encode())
        retries = []
        with patch.dict("os.environ", {"POC_TEST_KEY": "test"}), \
             patch("urllib.request.urlopen", side_effect=[response(invalid), response(corrected)]) as send:
            result = run_poc.recheck_medical_identity(
                settings, [medical], LISTS, text, facts, on_retry=lambda: retries.append(True))
        self.assertEqual(run_poc.decide_content([medical], LISTS, result)[0], "ready")
        self.assertEqual(retries, [True, True])
        self.assertIn("previous", json.loads(send.call_args.args[0].data)["instructions"].lower())
        self.assertIn("targeted retry", result["medical_recheck_note"])
        with patch.dict("os.environ", {"POC_TEST_KEY": "test"}), \
             patch("urllib.request.urlopen", side_effect=[response(invalid), response(invalid)]), \
             self.assertRaisesRegex(run_poc.PocError, "listed medical subject"):
            run_poc.recheck_medical_identity(settings, [medical], LISTS, text, facts, on_retry=lambda: None)

    def test_exact_listed_person_guards_medical_no_association_and_recheck(self):
        settings = {"ai": {"api_key_env_var": "POC_TEST_KEY", "deployment": "test",
                           "responses_endpoint": "https://example.invalid"}}
        medical = {**RULES[2], "Review Condition": "Current and former staff and residents"}
        conditions = run_poc.medical_review_conditions([medical])
        facts = {"medical": True, "medical_person_association": "not_associated", "people": [],
                 "existing_assessment": {"existing_staff_matches": [], "existing_resident_matches": [],
                                         "existing_ambiguous": []}, "medical_uncertainties": []}
        text = "Current Resident takes medicine."
        guarded = run_poc.guard_medical_associations(facts, conditions, LISTS, text)
        self.assertEqual(run_poc.decide_content([medical], LISTS, guarded)[0], "uncertain")
        self.assertEqual(guarded["medical_uncertainties"][0]["reason"], "exact_listed_person_in_text")
        for association, subject, expected in (
                ("associated", "Current Resident", "to_be_checked"),
                ("uncertain", None, "uncertain"),
                ("not_associated", "Current Resident", None)):
            body = {"subject_name": subject, "subject_evidence": text if association == "associated" else None,
                    "association": association,
                    "ai_confidence": 80}
            response = {"status": "completed", "output": [{"content": [{
                "type": "output_text", "text": json.dumps(model_response_facts(body))}]}]}
            with self.subTest(association=association), \
                 patch.dict("os.environ", {"POC_TEST_KEY": "test"}), \
                 patch("urllib.request.urlopen", return_value=io.BytesIO(json.dumps(response).encode())):
                if expected is None:
                    with self.assertRaisesRegex(run_poc.PocError, "exactly matches a listed person"):
                        run_poc.recheck_medical_identity(settings, [medical], LISTS, text, guarded,
                                                         on_retry=lambda: None)
                else:
                    result = run_poc.recheck_medical_identity(
                        settings, [medical], LISTS, text, guarded, on_retry=lambda: None)
                    self.assertEqual(run_poc.decide_content([medical], LISTS, result)[0], expected)
        self.assertEqual(run_poc.guard_medical_associations(
            {**facts, "medical": False}, conditions, LISTS, text)["medical_person_association"],
            "not_associated")
        text = "Taylor Sample takes medicine. Current Resident sent the report."
        guarded = run_poc.guard_medical_associations(facts, conditions, LISTS, text)
        body = {"subject_name": "Taylor Sample", "subject_evidence": None,
                "association": "not_associated", "ai_confidence": 80}
        response = {"status": "completed", "output": [{"content": [{
            "type": "output_text", "text": json.dumps(model_response_facts(body))}]}]}
        with patch.dict("os.environ", {"POC_TEST_KEY": "test"}), \
             patch("urllib.request.urlopen", return_value=io.BytesIO(json.dumps(response).encode())):
            result = run_poc.recheck_medical_identity(
                settings, [medical], LISTS, text, guarded, on_retry=lambda: None)
            self.assertEqual(run_poc.decide_content([medical], LISTS, result)[0], "ready")

    def test_partial_medical_name_requires_document_context_to_match_listed_person(self):
        settings = {"ai": {"api_key_env_var": "POC_TEST_KEY", "deployment": "test",
                           "responses_endpoint": "https://example.invalid"}}
        medical = {**RULES[2], "Review Condition": "Current and former staff and residents"}
        lists = {key: set(value) for key, value in LISTS.items()}
        lists["former staff list"].add("james joe")
        facts = {"medical": True, "medical_person_association": "uncertain", "people": [],
                 "existing_assessment": EMPTY_EXISTING, "medical_uncertainties": [{
                     "scope": "medical_person_association", "reason": "unclear_person_identity",
                     "person": None}]}

        def response(subject, association):
            body = {"subject_name": subject, "subject_evidence": subject if association == "associated" else None,
                    "medical_evidence": "takes medicine" if association == "associated" else None,
                    "association": association, "ai_confidence": 80}
            return io.BytesIO(json.dumps({"status": "completed", "output": [{"content": [{
                "type": "output_text", "text": json.dumps(model_response_facts(body))}]}]}).encode())

        partial_text = "James takes medicine."
        with patch.dict("os.environ", {"POC_TEST_KEY": "test"}), \
             patch("urllib.request.urlopen",
                   return_value=response("James", "not_associated")) as send:
            result = run_poc.recheck_medical_identity(
                settings, [medical], lists, partial_text, facts, on_retry=lambda: None)
        self.assertEqual(run_poc.decide_content([medical], lists, result)[0], "ready")
        instruction = json.loads(send.call_args.args[0].data)["instructions"]
        self.assertIn("A shared first name", instruction)
        self.assertIn("Initials alone are not a match", instruction)

        contextual_text = "James Joe takes medicine. James was reviewed by the clinician."
        with patch.dict("os.environ", {"POC_TEST_KEY": "test"}), \
             patch("urllib.request.urlopen",
                   return_value=response("James Joe", "associated")):
            result = run_poc.recheck_medical_identity(
                settings, [medical], lists, contextual_text, facts, on_retry=lambda: None)
        self.assertEqual(run_poc.decide_content([medical], lists, result)[0], "to_be_checked")

    def test_unnamed_resident_without_specific_link_is_not_guarded(self):
        medical = {**RULES[2], "Review Condition": "Current and former staff and residents"}
        conditions = run_poc.medical_review_conditions([medical])
        facts = {"medical": True, "medical_person_association": "not_associated", "people": [],
                 "existing_assessment": {"existing_staff_matches": [], "existing_resident_matches": [],
                                         "existing_ambiguous": []}, "medical_uncertainties": []}
        text = "A resident was prescribed medication, but their name was not recorded."
        result = run_poc.guard_medical_associations(facts, conditions, LISTS, text)
        self.assertEqual(run_poc.decide_content([medical], LISTS, result)[0], "ready")

    def test_unnamed_medical_recheck_does_not_require_a_name_free_quotation(self):
        settings = {"ai": {"api_key_env_var": "POC_TEST_KEY", "deployment": "test",
                           "responses_endpoint": "https://example.invalid"}}
        medical = {**RULES[2], "Review Condition": "Current and former staff and residents"}
        conditions = run_poc.medical_review_conditions([medical])
        facts = {"medical": True, "medical_person_association": "not_associated", "people": [],
                 "existing_assessment": {"existing_staff_matches": ["current staff"],
                                         "existing_resident_matches": [], "existing_ambiguous": []},
                 "medical_uncertainties": []}
        text = "Current Staff reported that an unnamed service user missed medication."
        guarded = run_poc.guard_medical_associations(facts, conditions, LISTS, text)
        generic_uncertainty = {
            **facts, "medical_person_association": "uncertain", "medical_uncertainties": [{
                "scope": "medical_person_association", "reason": "unclear_person_identity",
                "person": None}]}
        for initial in (guarded, {**facts, "medical_person_association": "associated"},
                        generic_uncertainty, {**generic_uncertainty, "medical_uncertainties": [{
                            "scope": "medical_person_association", "reason": "unclear_medical_link",
                            "person": "current staff"}]}):
            for evidence in ("an unnamed service user missed medication", text,
                             "The unnamed patient missed their medicine.", "x" * 401, "", None):
                body = {"subject_name": None, "association": "not_associated",
                        "subject_evidence": evidence, "ai_confidence": 80}
                response = {"status": "completed", "output": [{"content": [{
                    "type": "output_text", "text": json.dumps(model_response_facts(body))}]}]}
                confidence = []
                with self.subTest(initial=initial["medical_person_association"], evidence=evidence), \
                     patch.dict("os.environ", {"POC_TEST_KEY": "test"}), \
                     patch("urllib.request.urlopen", return_value=io.BytesIO(json.dumps(response).encode())):
                    result = run_poc.recheck_medical_identity(
                        settings, [medical], LISTS, text, initial, on_retry=lambda: None,
                        on_confidence=confidence.append)
                self.assertEqual(run_poc.decide_content([medical], LISTS, result)[0], "ready")
                self.assertEqual(confidence, [80])
                self.assertIn("no specific listed-person connection", result["medical_recheck_note"])
                self.assertNotIn("evidence", result["medical_recheck_note"])

    def test_positive_medical_link_is_rechecked_against_subject_evidence(self):
        settings = {"ai": {"api_key_env_var": "POC_TEST_KEY", "deployment": "test",
                           "responses_endpoint": "https://example.invalid"}}
        medical = {**RULES[2], "Review Condition": "Current and former staff and residents"}
        facts = {"medical": True, "medical_person_association": "associated", "people": [],
                 "existing_assessment": {**EMPTY_EXISTING, "existing_staff_matches": ["current staff"]},
                 "medical_uncertainties": []}
        text = "Current Staff reported that an unnamed service user missed medication."
        body = {"subject_name": None, "subject_evidence": "an unnamed service user missed medication",
                "association": "not_associated", "ai_confidence": 70}
        response = {"status": "completed", "output": [{"content": [{
            "type": "output_text", "text": json.dumps(model_response_facts(body))}]}]}
        retry = []
        with patch.dict("os.environ", {"POC_TEST_KEY": "test"}), \
             patch("urllib.request.urlopen", return_value=io.BytesIO(json.dumps(response).encode())):
            result = run_poc.recheck_medical_identity(
                settings, [medical], LISTS, text, facts, on_retry=lambda: retry.append(True))
        self.assertEqual(run_poc.decide_content([medical], LISTS, result)[0], "ready")
        self.assertEqual(retry, [True])
        self.assertIn("unnamed", result["medical_recheck_note"])

    def test_medical_recheck_rejects_ungrounded_clinical_evidence_and_contradictions(self):
        settings = {"ai": {"api_key_env_var": "POC_TEST_KEY", "deployment": "test",
                           "responses_endpoint": "https://example.invalid"}}
        medical = {**RULES[2], "Review Condition": "Current and former staff and residents"}
        text = "Current Resident takes medication. " + "The prescribed dose is recorded. " * 12
        facts = {"medical": True, "medical_person_association": "associated", "people": [],
                 "existing_assessment": EMPTY_EXISTING, "medical_uncertainties": []}
        valid = {"medical": True, "medical_evidence": "takes medication",
                 "subject_name": "Current Resident", "subject_evidence": "Current Resident takes medication.",
                 "association": "associated", "ai_confidence": 70}
        cases = [
            ({}, True),
            ({"medical_evidence": text[:400]}, True),
            ({"medical_evidence": text[:401]}, False),
            ({"medical_evidence": None}, False),
            ({"medical_evidence": "invented clinical information"}, False),
            ({"medical_evidence": 1}, False),
            ({"medical": "false"}, False),
            ({"medical": False}, False),
            ({"medical": False, "association": "not_associated", "subject_evidence": None}, False),
            ({"medical": None, "association": "not_associated", "medical_evidence": None}, False),
        ]
        for update, accepted in cases:
            body = {**valid, **update}
            response = {"status": "completed", "output": [{"content": [{
                "type": "output_text", "text": json.dumps(body)}]}]}
            with self.subTest(update=update), patch.dict("os.environ", {"POC_TEST_KEY": "test"}), \
                 patch("urllib.request.urlopen", return_value=io.BytesIO(json.dumps(response).encode())):
                if accepted:
                    result = run_poc.recheck_medical_identity(
                        settings, [medical], LISTS, text, facts, on_retry=lambda: None)
                    self.assertEqual(run_poc.decide_content([medical], LISTS, result)[0], "to_be_checked")
                    self.assertIn("clinical evidence " + json.dumps(body["medical_evidence"]),
                                  result["medical_recheck_note"])
                else:
                    with self.assertRaises(run_poc.PocError) as error:
                        run_poc.recheck_medical_identity(
                            settings, [medical], LISTS, text, facts, on_retry=lambda: None)
                    if update.get("medical_evidence") == text[:401]:
                        self.assertIn("quotation exceeds 400 characters", str(error.exception))
                    if update.get("medical_evidence") == "invented clinical information":
                        self.assertIn("quotation is not in the assessed text", str(error.exception))
        del valid["medical"]
        response["output"][0]["content"][0]["text"] = json.dumps(valid)
        with patch.dict("os.environ", {"POC_TEST_KEY": "test"}), \
             patch("urllib.request.urlopen", return_value=io.BytesIO(json.dumps(response).encode())), \
             self.assertRaisesRegex(run_poc.PocError, "invalid fields"):
            run_poc.recheck_medical_identity(
                settings, [medical], LISTS, text, facts, on_retry=lambda: None)

    def test_nonmedical_recheck_preserves_other_redaction_and_image_findings(self):
        settings = {"ai": {"api_key_env_var": "POC_TEST_KEY", "deployment": "test",
                           "responses_endpoint": "https://example.invalid"}}
        medical = {**RULES[2], "Review Condition": "Current and former staff and residents"}
        facts = {"medical": True, "medical_person_association": "associated",
                 "people": ["jane example"], "people_complete": True,
                 "subject_status": "listed_person", "primary_subject": "jane example",
                 "existing_assessment": EMPTY_EXISTING, "medical_uncertainties": [],
                 "sensitive": True, "person_uncertainties": [], "images_clear": False}
        body = {"medical": False, "medical_evidence": None, "subject_name": None,
                "subject_evidence": None, "association": "not_associated", "ai_confidence": 70}
        response = {"status": "completed", "output": [{"content": [{
            "type": "output_text", "text": json.dumps(body)}]}]}
        with patch.dict("os.environ", {"POC_TEST_KEY": "test"}), \
             patch("urllib.request.urlopen", return_value=io.BytesIO(json.dumps(response).encode())):
            result = run_poc.recheck_medical_identity(
                settings, [medical, RULES[3]], LISTS, "Jane Example attends a social club.", facts,
                on_retry=lambda: None)
        for key in facts.keys() - {"medical", "medical_person_association", "medical_uncertainties"}:
            self.assertEqual(result[key], facts[key])
        self.assertEqual(run_poc.decide_content([medical, RULES[3]], LISTS, result)[:2],
                         ("ready_after_redaction", ["jane example"]))

    def test_named_medical_recheck_requires_evidence_and_preserves_unreadability(self):
        settings = {"ai": {"api_key_env_var": "POC_TEST_KEY", "deployment": "test",
                           "responses_endpoint": "https://example.invalid"}}
        medical = {**RULES[2], "Review Condition": "Current and former staff and residents"}
        facts = {"medical": True, "medical_person_association": "associated", "people": [],
                 "existing_assessment": EMPTY_EXISTING, "medical_uncertainties": []}
        text = "Current Resident takes medication."
        for subject, evidence, association in (
                ("Current Resident", "invented medical evidence", "associated"),
                ("Current Resident", None, "associated")):
            body = {"subject_name": subject, "subject_evidence": evidence,
                    "association": association, "ai_confidence": 70}
            response = {"status": "completed", "output": [{"content": [{
                "type": "output_text", "text": json.dumps(model_response_facts(body))}]}]}
            with self.subTest(subject=subject, evidence=evidence), \
                 patch.dict("os.environ", {"POC_TEST_KEY": "test"}), \
                 patch("urllib.request.urlopen", return_value=io.BytesIO(json.dumps(response).encode())), \
                 self.assertRaises(run_poc.PocError):
                run_poc.recheck_medical_identity(
                    settings, [medical], LISTS, text, facts, on_retry=lambda: None)
        unreadable = {**facts, "medical_uncertainties": [
            {"scope": "medical_status", "reason": "unreadable_content", "person": None}]}
        with patch("urllib.request.urlopen") as send:
            self.assertIs(run_poc.recheck_medical_identity(
                settings, [medical], LISTS, text, unreadable,
                on_retry=lambda: self.fail("unexpected retry")), unreadable)
            send.assert_not_called()

    def test_named_medical_subject_accepts_quote_delimiters_but_not_invented_evidence(self):
        settings = {"ai": {"api_key_env_var": "POC_TEST_KEY", "deployment": "test",
                           "responses_endpoint": "https://example.invalid"}}
        medical = {**RULES[2], "Review Condition": "Current and former staff and residents"}
        facts = {"medical": True, "medical_person_association": "associated", "people": [],
                 "existing_assessment": EMPTY_EXISTING, "medical_uncertainties": []}
        text = "Current Resident takes medication."
        for evidence, valid in (
                (text, True), (' "' + text + '" ', True), ("'" + text + "'", True),
                ("\u201c" + text + "\u201d", True), ("\u2018" + text + "\u2019", True),
                ('"Current Resident does not take medication."', False),
                ('"Current Resident takes medication.\'', False),
                ('"takes medication."', False)):
            body = {"subject_name": "Current Resident", "subject_evidence": evidence,
                    "association": "associated", "ai_confidence": 90}
            response = {"status": "completed", "output": [{"content": [{
                "type": "output_text", "text": json.dumps(model_response_facts(body))}]}]}
            with self.subTest(evidence=evidence), \
                 patch.dict("os.environ", {"POC_TEST_KEY": "test"}), \
                 patch("urllib.request.urlopen", return_value=io.BytesIO(json.dumps(response).encode())):
                if valid:
                    result = run_poc.recheck_medical_identity(
                        settings, [medical], LISTS, text, facts, on_retry=lambda: None)
                    self.assertEqual(run_poc.decide_content([medical], LISTS, result)[0], "to_be_checked")
                    self.assertIn(json.dumps(text), result["medical_recheck_note"])
                else:
                    with self.assertRaisesRegex(run_poc.PocError, "did not evidence"):
                        run_poc.recheck_medical_identity(
                            settings, [medical], LISTS, text, facts, on_retry=lambda: None)

    def test_long_grounded_subject_quote_can_be_shortened_without_inventing_evidence(self):
        settings = {"ai": {"api_key_env_var": "POC_TEST_KEY", "deployment": "test",
                           "responses_endpoint": "https://example.invalid"}}
        medical = {**RULES[2], "Review Condition": "Current and former staff and residents"}
        facts = {"medical": True, "medical_person_association": "associated", "people": [],
                 "existing_assessment": EMPTY_EXISTING, "medical_uncertainties": []}
        text = "Current Resident's support review. " + ("Routine notes. " * 35) + "They felt dizzy."
        body = {"medical": True, "medical_evidence": "They felt dizzy.",
                "subject_name": "Current Resident", "subject_evidence": text,
                "association": "associated", "ai_confidence": 90}
        def response(value):
            return io.BytesIO(json.dumps({"status": "completed", "output": [{"content": [{
                "type": "output_text", "text": json.dumps(value)}]}]}).encode())
        with patch.dict("os.environ", {"POC_TEST_KEY": "test"}), \
             patch("urllib.request.urlopen", return_value=response(body)):
            result = run_poc.recheck_medical_identity(
                settings, [medical], LISTS, text, facts, on_retry=lambda: None)
        self.assertEqual(run_poc.decide_content([medical], LISTS, result)[0], "to_be_checked")
        self.assertIn('evidence "Current Resident"', result["medical_recheck_note"])
        self.assertIn('clinical evidence "They felt dizzy."', result["medical_recheck_note"])
        for invalid in (text + " invented", "Invented account of Current Resident"):
            with self.subTest(invalid=invalid[:30]), patch.dict("os.environ", {"POC_TEST_KEY": "test"}), \
                 patch("urllib.request.urlopen", return_value=response({**body, "subject_evidence": invalid})):
                result = run_poc.recheck_medical_identity(
                    settings, [medical], LISTS, text, facts, on_retry=lambda: None)
                self.assertEqual(run_poc.decide_content([medical], LISTS, result)[0], "to_be_checked")
                self.assertIn("association unverified", result["medical_recheck_note"])
                self.assertNotIn(invalid, result["medical_recheck_note"])

    def test_unverified_subject_quote_fallback_respects_other_safeguards(self):
        settings = {"ai": {"api_key_env_var": "POC_TEST_KEY", "deployment": "test",
                           "responses_endpoint": "https://example.invalid"}}
        medical = {**RULES[2], "Review Condition": "Current and former staff and residents"}
        text = "Current Resident's review. Other Person visited. They felt dizzy."
        facts = {"medical": True, "medical_person_association": "associated", "people": [],
                 "existing_assessment": EMPTY_EXISTING, "medical_uncertainties": []}
        body = {"medical": True, "medical_evidence": "They felt dizzy.",
                "subject_name": "Current Resident", "subject_evidence": "invented quotation",
                "association": "associated", "ai_confidence": 90}
        def recheck(changes=None, initial=None):
            response = {"status": "completed", "output": [{"content": [{
                "type": "output_text", "text": json.dumps({**body, **(changes or {})})}]}]}
            with patch.dict("os.environ", {"POC_TEST_KEY": "test"}), \
                 patch("urllib.request.urlopen",
                       side_effect=lambda *a, **k: io.BytesIO(json.dumps(response).encode())):
                return run_poc.recheck_medical_identity(
                    settings, [medical], LISTS, text, initial or facts, on_retry=lambda: None)

        result = recheck()
        self.assertEqual(run_poc.decide_content([medical], LISTS, result)[0], "to_be_checked")
        self.assertEqual(run_poc.decide_content(
            [medical], LISTS, result, medical_assessment_incomplete=True)[0], "uncertain")
        configured = {**medical, "Matched Destination": "Uncertain"}
        self.assertEqual(run_poc.decide_content([configured], LISTS, result)[0], "configured_uncertain")
        stop = {**medical, "Rule Name": "Stop", "Matched Action": "Stop", "Review Condition": ""}
        self.assertEqual(run_poc.decide_content([medical, stop], LISTS, result)[0], "do_not_share")
        for changes in ({"medical_evidence": "invented clinical content"},
                        {"medical_evidence": None},
                        {"medical_evidence": '""'},
                        {"subject_name": "Other Person"},
                        {"subject_evidence": None}):
            with self.subTest(changes=changes), self.assertRaises(run_poc.PocError):
                recheck(changes)
        for reason in ("unreadable_content", "unclear_medical_link"):
            unrelated = {**facts, "medical_uncertainties": [{
                "scope": "medical_person_association", "reason": reason, "person": None}]}
            with self.subTest(reason=reason), self.assertRaises(run_poc.PocError):
                recheck(initial=unrelated)
        uncertain = {**facts, "medical_person_association": "uncertain", "medical_uncertainties": [{
            "scope": "medical_person_association", "reason": "unclear_medical_link", "person": None}]}
        with self.assertRaises(run_poc.PocError):
            recheck(initial=uncertain)

    def test_resident_and_person_medical_rules_have_separate_assessments(self):
        resident = {**RULES[2], "Review Condition": "Current or former resident associated"}
        person = {**RULES[2], "Rule Name": "All people",
                  "Review Condition": "Current and former staff and residents"}
        conditions = run_poc.medical_review_conditions([resident, person])
        parsed = {"medical_resident_association": "not_associated",
                  "medical_person_association": "associated"}
        associations = run_poc.take_medical_associations(dict(parsed), conditions)
        facts = {"medical": True, "people": [], **associations}
        self.assertEqual(run_poc.decide_content([resident, person], LISTS, facts)[0], "to_be_checked")
        for values in (
            {"medical_resident_association": "associated", "medical_person_association": "not_associated"},
            {"medical_resident_association": "uncertain", "medical_person_association": "not_associated"},
        ):
            with self.subTest(values=values), self.assertRaisesRegex(run_poc.PocError, "contradictory"):
                run_poc.take_medical_associations(values, conditions)

    def test_formula_only_uncertainty_proceeds_without_clearing_known_medical_match(self):
        settings = {"ai": {"api_key_env_var": "POC_TEST_KEY", "deployment": "test",
                           "responses_endpoint": "https://example.invalid"}}
        medical = {**RULES[2], "Review Condition": "Current and former staff and residents"}
        facts = {**EMPTY_EXISTING, "medical": None, "medical_person_association": "uncertain",
                 "people": [], "people_complete": False, "subject_status": "other",
                 "primary_subject": None, "formula_uncertainty_only": True}
        def response(body):
            return io.BytesIO(json.dumps({"status": "completed", "output": [{"content": [{
                "type": "output_text", "text": json.dumps(model_response_facts(body))}]}]}).encode())
        with patch.dict("os.environ", {"POC_TEST_KEY": "test"}), \
             patch("urllib.request.urlopen", return_value=response(facts)) as send:
            result = run_poc.classify(settings, [medical, RULES[3]], LISTS, "=A1",
                                      formula_uncertainty_allowed=True)
        payload = json.loads(send.call_args.args[0].data)
        self.assertIn("formula_uncertainty_only", payload["text"]["format"]["schema"]["required"])
        outcome, _, trail = run_poc.decide_content([medical, RULES[3]], LISTS, result)
        self.assertEqual(outcome, "ready")
        self.assertIn("accepted formula risk", trail[0])
        known = {**result, "medical": True, "medical_person_association": "associated"}
        self.assertEqual(run_poc.decide_content([medical], LISTS, known)[0], "to_be_checked")
        with patch.dict("os.environ", {"POC_TEST_KEY": "test"}), \
             patch("urllib.request.urlopen", return_value=response({**facts, "formula_uncertainty_only": False})), \
             self.assertRaisesRegex(run_poc.PocError, "could not determine"):
            run_poc.classify(settings, [medical, RULES[3]], LISTS, "=A1",
                             formula_uncertainty_allowed=True)
        for invalid in ({key: value for key, value in facts.items() if key != "formula_uncertainty_only"},
                        {**facts, "formula_uncertainty_only": "yes"}):
            with self.subTest(invalid=invalid), patch.dict("os.environ", {"POC_TEST_KEY": "test"}), \
                 patch("urllib.request.urlopen", return_value=response(invalid)), \
                 self.assertRaises(run_poc.PocError):
                run_poc.classify(settings, [medical, RULES[3]], LISTS, "=A1",
                                 formula_uncertainty_allowed=True)

    def test_person_recheck_cannot_drop_medical_person_association(self):
        settings = {"ai": {"api_key_env_var": "POC_TEST_KEY", "deployment": "test",
                           "responses_endpoint": "https://example.invalid"}}
        medical = {**RULES[2], "Review Condition": "Current and former staff and residents"}
        first = {**EMPTY_EXISTING, "medical": True, "medical_person_association": "associated",
                 "people": ["Other Person"], "people_complete": True,
                 "subject_status": "other", "primary_subject": None}
        second = {**first, "people": [], "medical_person_association": "not_associated",
                  "person_recheck": [{"candidate": "Other Person", "resolution": "not_reference_person"}]}
        def response(facts):
            return io.BytesIO(json.dumps({"status": "completed", "output": [{"content": [{
                "type": "output_text", "text": json.dumps(model_response_facts(facts))}]}]}).encode())
        with patch.dict("os.environ", {"POC_TEST_KEY": "test"}), \
             patch("urllib.request.urlopen", side_effect=[response(first), response(second)]):
            result = run_poc.recheck_person_matches(
                lambda candidates: run_poc.classify(
                    settings, [medical, RULES[3]], LISTS, "Other Person.", recheck_people=candidates),
                lambda: None)
        self.assertEqual(result["medical_person_association"], "associated")

    def test_rule_can_name_a_review_library_and_conflicts_are_uncertain(self):
        first = {**RULES[2], "Matched Destination": "Medical Review"}
        facts = {"medical": True, "people": [], "subject_status": "other", "primary_subject": None}
        rules = run_poc.validate_rules([first], LISTS)
        self.assertEqual(run_poc.decide_content(rules, LISTS, facts)[0], "library:medical review")
        conflicting = {**first, "Rule Name": "Second", "Priority": 4,
                       "Matched Destination": "Another Review"}
        rules = run_poc.validate_rules([first, conflicting], LISTS)
        self.assertEqual(run_poc.decide_content(rules, LISTS, facts)[0], "uncertain")

    def test_unknown_subject_takes_precedence_over_configured_destination(self):
        review = {**RULES[2], "Matched Action": "Review", "Subject Condition": "",
                  "Matched Destination": "Uncertain", "Other Destination": ""}
        redact = {**RULES[3], "Matched Action": "Redact names", "Subject Condition": "Primary subject",
                  "Matched Destination": "Processed", "Other Destination": "To be checked"}
        facts = {"medical": True, "people": ["Jane Example"], "subject_status": "unknown",
                 "primary_subject": None}
        rules = run_poc.validate_rules([review, redact], LISTS)
        self.assertEqual(run_poc.decide_content(rules, LISTS, facts)[0], "uncertain")

    def test_structured_descriptions_are_not_sent_to_the_model(self):
        settings = {"ai": {"api_key_env_var": "POC_TEST_KEY", "deployment": "test",
                           "responses_endpoint": "https://example.invalid"}}
        response = {"status": "completed", "output": [{"content": [{
            "type": "output_text", "text": json.dumps({
                **EMPTY_EXISTING, "medical": False, "people": [], "people_complete": True,
                "person_uncertainties": [], "ai_confidence": 80,
                "subject_status": "other", "primary_subject": None,
            }),
        }]}]}
        rule = {**RULES[3], "Matched Action": "Stop", "Description": "private description"}
        with patch.dict("os.environ", {"POC_TEST_KEY": "test"}), \
             patch("urllib.request.urlopen", return_value=io.BytesIO(json.dumps(response).encode())) as send:
            run_poc.classify(settings, [rule], LISTS, "plain")
        payload = json.loads(send.call_args.args[0].data)
        context = json.loads(payload["input"])["rules"]
        self.assertEqual(context, [{"Check Type": "Person-list lookup",
                                    "Check Value or Source": "Former Staff List"}])

    def test_incompatible_list_and_medical_source_are_rejected(self):
        rules = [dict(row) for row in RULES]
        rules[3]["Check Value or Source"] = "Closed Services List"
        with self.assertRaises(run_poc.PocError):
            run_poc.validate_rules(rules, LISTS)
        rules = [dict(row) for row in RULES]
        rules[2]["Check Value or Source"] = "Other content"
        with self.assertRaises(run_poc.PocError):
            run_poc.validate_rules(rules, LISTS)

    def test_disabled_person_rules_do_not_require_person_completeness(self):
        response = {"status": "completed", "output": [{"content": [{
            "type": "output_text", "text": json.dumps({
                **EMPTY_EXISTING, "medical": False, "people": [], "people_complete": False,
                "ai_confidence": 80,
                "person_uncertainties": [{"mention": None, "possible_reference_person": None,
                                          "reason": "other"}],
                "subject_status": "unknown", "primary_subject": None,
            }),
        }]}]}
        settings = {"ai": {"api_key_env_var": "POC_TEST_KEY", "deployment": "test",
                           "responses_endpoint": "https://example.invalid"}}
        with patch.dict("os.environ", {"POC_TEST_KEY": "test"}), \
             patch("urllib.request.urlopen",
                   return_value=io.BytesIO(json.dumps(response).encode())) as request:
            facts = run_poc.classify(settings, [RULES[2]], LISTS, "plain")
        self.assertFalse(facts["people_complete"])
        payload = json.loads(request.call_args.args[0].data)
        self.assertEqual(json.loads(payload["input"])["reference_people"], [])

    def test_exact_name_matches_are_supplied_and_model_disagreement_is_held(self):
        settings = {"ai": {"api_key_env_var": "POC_TEST_KEY", "deployment": "test",
                           "responses_endpoint": "https://example.invalid"}}
        def response(people):
            return {"status": "completed", "output": [{"content": [{
                "type": "output_text", "text": json.dumps({
                    **EMPTY_EXISTING, "medical": False, "people": people, "people_complete": True,
                    "person_uncertainties": [], "ai_confidence": 80,
                    "subject_status": "other", "primary_subject": None,
                }),
            }]}]}
        with patch.dict("os.environ", {"POC_TEST_KEY": "test"}):
            with patch("urllib.request.urlopen",
                       return_value=io.BytesIO(json.dumps(response(["Jane Example"])).encode())) as request:
                facts = run_poc.classify(settings, RULES, LISTS, "Jane Example attended.")
            self.assertEqual(facts["people"], ["Jane Example"])
            payload = json.loads(request.call_args.args[0].data)
            self.assertEqual(json.loads(payload["input"])["exact_reference_matches"], ["jane example"])
            self.assertEqual(json.loads(payload["input"])["existing_context"], {
                "existing_staff": ["current staff"], "existing_residents": ["current resident"],
                "existing_services": ["current service"]})
            with patch("urllib.request.urlopen", return_value=io.BytesIO(json.dumps(response([])).encode())):
                with self.assertRaisesRegex(run_poc.PocError, "omitted an exact"):
                    run_poc.classify(settings, RULES, LISTS, "Jane Example attended.")
            with patch("urllib.request.urlopen",
                       return_value=io.BytesIO(json.dumps(response(["Jane Example"])).encode())):
                with self.assertRaisesRegex(run_poc.PocError, "without an exact text match"):
                    run_poc.classify(settings, RULES, LISTS, "A meeting took place.")

    def test_unlisted_person_recheck_preserves_matching_safeguards(self):
        settings = {"ai": {"api_key_env_var": "POC_TEST_KEY", "deployment": "test",
                           "responses_endpoint": "https://example.invalid"}}
        base = {**EMPTY_EXISTING, "medical": False, "people": ["Other Person"],
                "people_complete": True, "subject_status": "other", "primary_subject": None}
        def response(facts):
            return io.BytesIO(json.dumps({"status": "completed", "output": [{"content": [{
                "type": "output_text", "text": json.dumps(model_response_facts(facts))}]}]}).encode())
        cases = [
            ("Other Person attended.", {**base, "people": []}, None),
            ("Other Person attended.", {**base, "people": [], "people_complete": False},
             "could not determine"),
            ("Other Person attended.", base, None),
            ("Jane Example and Other Person attended.", {**base, "people": ["Jane Example"]}, None),
        ]
        for text, second, error in cases:
            with self.subTest(text=text, second=second), \
                 patch.dict("os.environ", {"POC_TEST_KEY": "test"}), \
                 patch("urllib.request.urlopen", side_effect=[
                     response(base), response({**second, "person_recheck": [
                         {"candidate": "Other Person", "resolution": "not_reference_person"}]})]):
                retries = []
                def invoke(candidates):
                    return run_poc.classify(settings, RULES, LISTS, text, recheck_people=candidates)
                if error:
                    with self.assertRaisesRegex(run_poc.PocError, error):
                        run_poc.recheck_person_matches(invoke, lambda: retries.append(True))
                else:
                    result = run_poc.recheck_person_matches(invoke, lambda: retries.append(True))
                    self.assertEqual({name.casefold() for name in result["people"]},
                                     {name.casefold() for name in second["people"] if name != "Other Person"})
                self.assertEqual(retries, [True])

    def test_reference_names_without_content_matches_are_rechecked_safely(self):
        settings = {"ai": {"api_key_env_var": "POC_TEST_KEY", "deployment": "test",
                           "responses_endpoint": "https://example.invalid"}}
        lists = {**LISTS, "former staff list": {"jane example", "pat sample"}}
        base = {**EMPTY_EXISTING, "medical": False, "people_complete": True,
                "people": ["Jane Example"], "subject_status": "listed_person",
                "primary_subject": "Jane Example"}
        cases = [
            ("A routine meeting.", False, [], False, "not_reference_person", None),
            ("Pat Sample attended.", True, ["Pat Sample"], False, "not_reference_person", None),
            ("J. Example attended.", False, [], False, "uncertain", "could not be resolved"),
        ]
        def response(facts):
            return io.BytesIO(json.dumps({"status": "completed", "output": [{"content": [{
                "type": "output_text", "text": json.dumps(model_response_facts(facts))}]}]}).encode())
        for text, literal, remaining, medical, resolution, error in cases:
            first = {**base, "people": ["Jane Example", "Pat Sample"] if literal else ["Jane Example"]}
            second = {**base, "medical": medical, "people": remaining, "subject_status": "other",
                      "primary_subject": None, "person_recheck": [
                          {"candidate": "Jane Example", "resolution": resolution}]}
            retries = []
            with self.subTest(text=text, remaining=remaining, resolution=resolution, medical=medical), \
                 patch.dict("os.environ", {"POC_TEST_KEY": "test"}), \
                 patch("urllib.request.urlopen", side_effect=[response(first), response(second)]):
                invoke = lambda candidates: run_poc.classify(
                    settings, RULES, lists, text, recheck_people=candidates)
                if error:
                    with self.assertRaisesRegex(run_poc.PocError, error):
                        run_poc.recheck_person_matches(invoke, lambda: retries.append(True))
                else:
                    result = run_poc.recheck_person_matches(invoke, lambda: retries.append(True))
                    self.assertEqual(result["people"], remaining)
                    self.assertIsNone(result["primary_subject"])
                    _, _, trail = run_poc.decide_content(RULES, lists, result)
                    self.assertIn("unsupported matches excluded", "; ".join(trail))
                self.assertEqual(retries, [True])

    def test_incomplete_unlisted_mention_can_be_rechecked_without_losing_safeguards(self):
        settings = {"ai": {"api_key_env_var": "POC_TEST_KEY", "deployment": "test",
                           "responses_endpoint": "https://example.invalid"}}
        medical = {**RULES[2], "Review Condition": "Current and former staff and residents"}
        first = {**EMPTY_EXISTING, "medical": True, "medical_person_association": "not_associated",
                 "people": [], "people_complete": False, "subject_status": "other",
                 "primary_subject": None, "person_uncertainties": [
                     {"mention": "Taylor Sample", "possible_reference_person": None,
                      "reason": "possible_alias"}]}
        second = {**first, "people_complete": True, "person_uncertainties": [],
                  "person_recheck": [{"candidate": "Taylor Sample",
                                      "resolution": "not_reference_person"}]}
        def response(facts):
            return io.BytesIO(json.dumps({"status": "completed", "output": [{"content": [{
                "type": "output_text", "text": json.dumps(model_response_facts(facts))}]}]}).encode())
        rules = [medical, RULES[3]]
        cases = [
            (first, second, "ready", None),
            ({**first, "medical_person_association": "uncertain"},
             {**second, "medical_person_association": "uncertain"}, "uncertain", None),
            (first, {**second, "person_recheck": [{"candidate": "Taylor Sample",
                                                    "resolution": "uncertain"}]},
             None, "could not be resolved"),
            ({**first, "person_uncertainties": [{**first["person_uncertainties"][0],
                                                  "reason": "unreadable_content"}]},
             second, "ready", None),
            ({**first, "person_uncertainties": [{**first["person_uncertainties"][0],
                                                  "possible_reference_person": "Jane Example"}]},
             second, None, "could not determine"),
        ]
        for original, retry, outcome, error in cases:
            with self.subTest(outcome=outcome, error=error), \
                 patch.dict("os.environ", {"POC_TEST_KEY": "test"}), \
                 patch("urllib.request.urlopen", side_effect=[response(original), response(retry)]):
                def invoke(candidates):
                    return run_poc.classify(settings, rules, LISTS, "Taylor Sample takes medicine.",
                                            recheck_people=candidates)
                if error:
                    with self.assertRaisesRegex(run_poc.PocError, error):
                        run_poc.recheck_person_matches(invoke, lambda: None)
                else:
                    result = run_poc.recheck_person_matches(invoke, lambda: None)
                    self.assertEqual(run_poc.decide_content(rules, LISTS, result)[0], outcome)

    def test_mixed_person_retry_preserves_listed_match_and_checks_all_mentions(self):
        settings = {"ai": {"api_key_env_var": "POC_TEST_KEY", "deployment": "test",
                           "responses_endpoint": "https://example.invalid"}}
        text = "Jane Example and Taylor Sample spoke to Robin Other."
        first = {**EMPTY_EXISTING, "medical": False, "people": ["Jane Example", "Taylor Sample"],
                 "people_complete": False, "subject_status": "listed_person",
                 "primary_subject": "Jane Example", "person_uncertainties": [{
                     "mention": "Robin Other", "possible_reference_person": None,
                     "reason": "ambiguous_reference"}]}
        second = {"people_complete": True, "person_uncertainties": [],
                  "person_recheck": {"Taylor Sample": "not_reference_person",
                                     "Robin Other": "not_reference_person"},
                  "ai_confidence": 70}

        def response(body):
            return io.BytesIO(json.dumps({"status": "completed", "output": [{"content": [{
                "type": "output_text", "text": json.dumps(body)}]}]}).encode())

        with patch.dict("os.environ", {"POC_TEST_KEY": "test"}), \
             patch("urllib.request.urlopen", side_effect=[
                 response(model_response_facts(first)), response(second)]) as send:
            facts = run_poc.recheck_person_matches(
                lambda candidates: run_poc.classify(
                    settings, [RULES[3]], LISTS, text, recheck_people=candidates),
                lambda: None)
        self.assertEqual(run_poc.decide_content([RULES[3]], LISTS, facts)[:2],
                         ("ready_after_redaction", ["jane example"]))
        payload = json.loads(send.call_args_list[1].args[0].data)
        context = json.loads(payload["input"][0]["content"][0]["text"])
        self.assertCountEqual(context["unlisted_person_candidates"], ["Taylor Sample", "Robin Other"])

    def test_unnamed_unreadable_report_is_rechecked_without_assuming_identity(self):
        settings = {"ai": {"api_key_env_var": "POC_TEST_KEY", "deployment": "test",
                           "responses_endpoint": "https://example.invalid"}}
        medical = {**RULES[2], "Review Condition": "Current and former staff and residents"}
        first = {**EMPTY_EXISTING, "medical": True, "medical_person_association": "uncertain",
                 "medical_uncertainties": [{"scope": "medical_person_association",
                                            "reason": "unclear_person_identity", "person": None}],
                 "people": [], "people_complete": False, "subject_status": "other",
                 "primary_subject": None, "person_uncertainties": [
                     {"mention": None, "possible_reference_person": None, "reason": "unreadable_content"}]}
        second = {**first, "medical_person_association": "not_associated", "medical_uncertainties": [],
                  "people_complete": True, "person_uncertainties": [], "person_recheck": []}
        def response(facts):
            return io.BytesIO(json.dumps({"status": "completed", "output": [{"content": [{
                "type": "output_text", "text": json.dumps(model_response_facts(facts))}]}]}).encode())
        text = "A resident was prescribed medication, but their name was not recorded."
        rules = [medical, RULES[3]]
        generic = {**first, "person_uncertainties": [
            {"mention": "resident", "possible_reference_person": None, "reason": "unreadable_content"}]}
        cases = ((first, second, "ready"), (generic, second, "ready"),
                 (first, {**first, "person_recheck": []}, "uncertain"))
        for original, retry, expected in cases:
            with self.subTest(expected=expected, original=original), \
                 patch.dict("os.environ", {"POC_TEST_KEY": "test"}), \
                 patch("urllib.request.urlopen", side_effect=[response(original), response(retry)]):
                def invoke(candidates):
                    return run_poc.classify(settings, rules, LISTS, text, recheck_people=candidates)
                if expected == "uncertain":
                    with self.assertRaisesRegex(run_poc.PocError, "could not determine"):
                        run_poc.recheck_person_matches(invoke, lambda: None)
                else:
                    result = run_poc.recheck_person_matches(invoke, lambda: None)
                    self.assertTrue(result["people_complete"])
                    self.assertEqual(result["medical_person_association"], "uncertain")

    def test_recheck_does_not_discard_initial_listed_person_claim(self):
        settings = {"ai": {"api_key_env_var": "POC_TEST_KEY", "deployment": "test",
                           "responses_endpoint": "https://example.invalid"}}
        base = {**EMPTY_EXISTING, "medical": False, "people": ["Jane Example", "Other Person"],
                "people_complete": True, "subject_status": "other", "primary_subject": None}
        def response(facts):
            return io.BytesIO(json.dumps({"status": "completed", "output": [{"content": [{
                "type": "output_text", "text": json.dumps(model_response_facts(facts))}]}]}).encode())
        with patch.dict("os.environ", {"POC_TEST_KEY": "test"}), \
             patch("urllib.request.urlopen", side_effect=[
                 response(base), response({**base, "people": [], "person_recheck": [
                     {"candidate": "Other Person", "resolution": "not_reference_person"}]})]), \
             self.assertRaisesRegex(run_poc.PocError, "unsupported initial person-rule matches"):
            run_poc.recheck_person_matches(
                lambda candidates: run_poc.classify(settings, RULES, LISTS, "Jane spoke to Other Person.",
                                                    recheck_people=candidates),
                lambda: None)

    def test_unlisted_primary_subject_is_rechecked(self):
        settings = {"ai": {"api_key_env_var": "POC_TEST_KEY", "deployment": "test",
                           "responses_endpoint": "https://example.invalid"}}
        base = {**EMPTY_EXISTING, "medical": False, "people": [], "people_complete": True,
                "subject_status": "listed_person", "primary_subject": "Other Person"}
        def response(facts):
            return io.BytesIO(json.dumps({"status": "completed", "output": [{"content": [{
                "type": "output_text", "text": json.dumps(model_response_facts(facts))}]}]}).encode())
        second = {**base, "subject_status": "other", "primary_subject": None,
                  "person_recheck": [{"candidate": "Other Person", "resolution": "not_reference_person"}]}
        with patch.dict("os.environ", {"POC_TEST_KEY": "test"}), \
             patch("urllib.request.urlopen", side_effect=[response(base), response(second)]):
            result = run_poc.recheck_person_matches(
                lambda candidates: run_poc.classify(settings, RULES, LISTS, "Other Person attended.",
                                                    recheck_people=candidates),
                lambda: None)
        self.assertEqual(result["subject_status"], "other")

    def test_recheck_keeps_only_former_person_matches(self):
        settings = {"ai": {"api_key_env_var": "POC_TEST_KEY", "deployment": "test",
                           "responses_endpoint": "https://example.invalid"}}
        first = {**EMPTY_EXISTING, "existing_resident_matches": ["Current Resident"],
                 "medical": False, "people": ["Jane Example", "Current Resident", "Other Person"],
                 "people_complete": True, "subject_status": "listed_person",
                 "primary_subject": "Jane Example"}
        second = {**first, "person_recheck": [
            {"candidate": "Other Person", "resolution": "not_reference_person"}]}
        def response(facts):
            return io.BytesIO(json.dumps({"status": "completed", "output": [{"content": [{
                "type": "output_text", "text": json.dumps(model_response_facts(facts))}]}]}).encode())
        with patch.dict("os.environ", {"POC_TEST_KEY": "test"}), \
             patch("urllib.request.urlopen", side_effect=[response(first), response(second)]):
            result = run_poc.recheck_person_matches(
                lambda candidates: run_poc.classify(
                    settings, RULES, LISTS, "Jane Example met Current Resident and Other Person.",
                    recheck_people=candidates), lambda: None)
        self.assertEqual(result["people"], ["Jane Example"])
        self.assertEqual(run_poc.decide_content(RULES, LISTS, result)[:2],
                         ("ready_after_redaction", ["jane example"]))
        self.assertEqual(result["existing_assessment"]["existing_resident_matches"], ["current resident"])
        medical = {**RULES[2], "Review Condition": "Current or former resident associated"}
        medical_facts = {**result, "medical": True, "medical_resident_association": "associated"}
        self.assertEqual(run_poc.decide_content([medical, RULES[3]], LISTS, medical_facts)[0],
                         "to_be_checked")

    def test_exact_current_only_people_do_not_trigger_recheck(self):
        settings = {"ai": {"api_key_env_var": "POC_TEST_KEY", "deployment": "test",
                           "responses_endpoint": "https://example.invalid"}}
        facts = {**EMPTY_EXISTING, "existing_staff_matches": ["Current Staff"],
                 "existing_resident_matches": ["Current Resident"], "medical": False,
                 "people": ["Current Staff", "Current Resident"], "people_complete": True,
                 "subject_status": "listed_person", "primary_subject": "Current Resident"}
        response = {"status": "completed", "output": [{"content": [{
            "type": "output_text", "text": json.dumps(model_response_facts(facts))}]}]}
        with patch.dict("os.environ", {"POC_TEST_KEY": "test"}), \
             patch("urllib.request.urlopen", return_value=io.BytesIO(json.dumps(response).encode())) as send:
            result = run_poc.recheck_person_matches(
                lambda candidates: run_poc.classify(
                    settings, RULES, LISTS, "Current Staff met Current Resident.",
                    recheck_people=candidates), lambda: self.fail("unexpected recheck"))
        self.assertEqual(result["people"], [])
        self.assertEqual((result["subject_status"], result["primary_subject"]), ("other", None))
        self.assertEqual(result["existing_assessment"]["existing_resident_matches"], ["current resident"])
        self.assertEqual(run_poc.decide_content(RULES, LISTS, result)[0], "ready")
        self.assertEqual(send.call_count, 1)

    def test_current_only_filter_preserves_former_and_other_rule_matches(self):
        settings = {"ai": {"api_key_env_var": "POC_TEST_KEY", "deployment": "test",
                           "responses_endpoint": "https://example.invalid"}}
        facts = {**EMPTY_EXISTING, "medical": False, "people_complete": True,
                 "people": ["Current Staff", "Jane Example"], "subject_status": "listed_person",
                 "primary_subject": "Jane Example"}
        lists = {**LISTS, "existing staff list": {"current staff", "jane example"}}
        response = {"status": "completed", "output": [{"content": [{
            "type": "output_text", "text": json.dumps(model_response_facts(facts))}]}]}
        with patch.dict("os.environ", {"POC_TEST_KEY": "test"}), \
             patch("urllib.request.urlopen", return_value=io.BytesIO(json.dumps(response).encode())):
            result = run_poc.classify(settings, RULES, lists, "Jane Example met Current Staff.")
        self.assertEqual(result["people"], ["Jane Example"])
        self.assertEqual(result["primary_subject"], "Jane Example")
        outcome, redact, _ = run_poc.decide_content(RULES, lists, result)
        self.assertEqual((outcome, redact), ("ready_after_redaction", ["jane example"]))

    def test_current_only_match_keeps_medical_review_association(self):
        settings = {"ai": {"api_key_env_var": "POC_TEST_KEY", "deployment": "test",
                           "responses_endpoint": "https://example.invalid"}}
        medical = {**RULES[2], "Review Condition": "Current and former staff and residents"}
        facts = {**EMPTY_EXISTING, "existing_staff_matches": ["Current Staff"], "medical": True,
                 "medical_person_association": "associated", "people": ["Current Staff"],
                 "people_complete": True, "subject_status": "listed_person",
                 "primary_subject": "Current Staff"}
        response = {"status": "completed", "output": [{"content": [{
            "type": "output_text", "text": json.dumps(model_response_facts(facts))}]}]}
        with patch.dict("os.environ", {"POC_TEST_KEY": "test"}), \
             patch("urllib.request.urlopen", return_value=io.BytesIO(json.dumps(response).encode())):
            result = run_poc.classify(settings, [medical, RULES[3]], LISTS, "Current Staff medical record.")
        self.assertEqual(result["people"], [])
        self.assertEqual(result["medical_person_association"], "associated")
        self.assertEqual(run_poc.decide_content([medical, RULES[3]], LISTS, result)[0], "to_be_checked")

    def test_recheck_only_current_person_difference_can_continue_when_nonmedical(self):
        settings = {"ai": {"api_key_env_var": "POC_TEST_KEY", "deployment": "test",
                           "responses_endpoint": "https://example.invalid"}}
        medical = {**RULES[2], "Review Condition": "Current and former staff and residents"}
        rules = [medical, RULES[3]]
        first = {**EMPTY_EXISTING, "medical": False, "medical_person_association": "not_associated",
                 "people": ["Other Person"],
                 "people_complete": True, "subject_status": "other", "primary_subject": None}
        second = {**first, "people": [], "existing_staff_matches": ["Current Staff"],
                  "medical_person_association": "uncertain",
                  "person_recheck": [{"candidate": "Other Person", "resolution": "not_reference_person"}]}
        def response(facts):
            return io.BytesIO(json.dumps({"status": "completed", "output": [{"content": [{
                "type": "output_text", "text": json.dumps(model_response_facts(facts))}]}]}).encode())
        with patch.dict("os.environ", {"POC_TEST_KEY": "test"}), \
             patch("urllib.request.urlopen", side_effect=[response(first), response(second)]):
            result = run_poc.recheck_person_matches(
                lambda candidates: run_poc.classify(
                    settings, rules, LISTS, "Current Staff met Other Person.",
                    recheck_people=candidates), lambda: None)
        self.assertEqual(run_poc.decide_content(rules, LISTS, result)[0], "ready")

    def test_focused_recheck_rejects_unrequested_safety_assessments(self):
        settings = {"ai": {"api_key_env_var": "POC_TEST_KEY", "deployment": "test",
                           "responses_endpoint": "https://example.invalid"}}
        first = {**EMPTY_EXISTING, "medical": False, "people": ["Other Person"],
                 "people_complete": True, "subject_status": "other", "primary_subject": None}
        second = {**first, "medical": True, "people": [], "person_recheck": [
            {"candidate": "Other Person", "resolution": "not_reference_person"}]}
        def response(facts):
            body = model_response_facts(facts)
            if "person_recheck" in facts:
                body["medical"] = facts["medical"]
            return io.BytesIO(json.dumps({"status": "completed", "output": [{"content": [{
                "type": "output_text", "text": json.dumps(body)}]}]}).encode())
        with patch.dict("os.environ", {"POC_TEST_KEY": "test"}), \
             patch("urllib.request.urlopen", side_effect=[response(first), response(second)]), \
             self.assertRaisesRegex(run_poc.PocError, "person recheck has invalid fields"):
            run_poc.recheck_person_matches(
                lambda candidates: run_poc.classify(settings, RULES, LISTS, "Other Person.",
                                                    recheck_people=candidates), lambda: None)

    def test_person_recheck_requires_complete_unambiguous_assessments(self):
        facts = {"people": ["Other Person"]}
        invalid = [
            [],
            {},
            {"Other Person": "not_reference_person"},
            {"Other Person": "uncertain", "Second Person": "not_reference_person"},
            {"Other Person": [], "Second Person": "not_reference_person"},
            {"Different Person": "not_reference_person", "Second Person": "not_reference_person"},
        ]
        for assessments in invalid:
            with self.subTest(assessments=assessments), self.assertRaises(run_poc.PocError):
                run_poc.resolve_person_recheck(
                    {**facts, "person_recheck": assessments}, ["Other Person", "Second Person"])

    def test_recheck_non_former_primary_does_not_make_it_a_former_person(self):
        facts = {"people": ["Current Resident"], "subject_status": "listed_person",
                 "primary_subject": "Current Resident",
                 "person_recheck": {"Current Resident": "not_reference_person"}}
        run_poc.resolve_person_recheck(facts, ["Current Resident"])
        self.assertEqual((facts["people"], facts["subject_status"], facts["primary_subject"]),
                         ([], "other", None))

    def test_existing_matches_are_list_checked_and_do_not_override_former_validation(self):
        assessment = {**EMPTY_EXISTING, "existing_resident_matches": ["Current Resident"]}
        self.assertEqual(run_poc.existing_assessment(dict(assessment), LISTS)["existing_resident_matches"],
                         ["current resident"])
        for invalid in (
            {**assessment, "existing_resident_matches": ["not on list"]},
            {**assessment, "existing_staff_matches": "current staff"},
        ):
            with self.subTest(invalid=invalid), self.assertRaises(run_poc.PocError):
                run_poc.existing_assessment(dict(invalid), LISTS)

        contradictory = run_poc.existing_assessment(
            {**assessment, "existing_ambiguous": ["Current Resident"]}, LISTS)
        self.assertEqual(contradictory["existing_resident_matches"], [])
        self.assertEqual(contradictory["existing_ambiguous"], ["current resident"])
        self.assertIn("contradictory", run_poc.existing_notes(contradictory))

        settings = {"ai": {"api_key_env_var": "POC_TEST_KEY", "deployment": "test",
                           "responses_endpoint": "https://example.invalid"}}
        facts = {**assessment, "medical": False, "people": ["Jane Example"], "people_complete": True,
                 "subject_status": "other", "primary_subject": None}
        response = {"status": "completed", "output": [{"content": [{
            "type": "output_text", "text": json.dumps(model_response_facts(facts))}]}]}
        with patch.dict("os.environ", {"POC_TEST_KEY": "test"}), \
             patch("urllib.request.urlopen", return_value=io.BytesIO(json.dumps(response).encode())), \
             self.assertRaises(run_poc.PersonMatchError) as caught:
            run_poc.classify(settings, RULES, LISTS, "Current Resident attended.")
        self.assertEqual(caught.exception.existing_assessment["existing_resident_matches"],
                         ["current resident"])

    def test_word_name_context_is_requested_in_the_same_model_call(self):
        settings = {"ai": {"api_key_env_var": "POC_TEST_KEY", "deployment": "test",
                           "responses_endpoint": "https://example.invalid"}}
        facts = {**EMPTY_EXISTING, "medical": False, "people": ["Jane Example"], "people_complete": True,
                 "subject_status": "listed_person", "primary_subject": "Jane Example",
                 "first_name_assessments": [{"first_name": "jane", "assessment": "all_target"}]}
        response = {"status": "completed", "output": [{"content": [{
            "type": "output_text", "text": json.dumps(model_response_facts(facts))}]}]}
        context = {"candidates": [{"first_name": "jane", "reference_people": ["jane example"]}],
                   "paragraphs": "Jane Example attended.\nJane spoke."}
        with patch.dict("os.environ", {"POC_TEST_KEY": "test"}), \
             patch("urllib.request.urlopen", return_value=io.BytesIO(json.dumps(response).encode())) as send:
            result, assessments = run_poc.classify(settings, RULES, LISTS, "Jane Example attended.",
                                                    word_name_context=context)
        payload = json.loads(send.call_args.args[0].data)
        self.assertEqual(json.loads(payload["input"])["first_name_candidates"], context["candidates"])
        self.assertIn("first_name_assessments", payload["text"]["format"]["schema"]["required"])
        self.assertEqual(result["people"], ["Jane Example"])
        self.assertEqual(assessments, facts["first_name_assessments"])

    def test_folder_stop_does_not_open_or_call_ai(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            private = root / "Don't Share"
            private.mkdir()
            (private / "excluded.txt").write_text("private", encoding="utf-8")
            (root / "open.txt").write_text("plain", encoding="utf-8")
            settings = {"email": {"max_embedded_depth": 5}, "ai": {"deployment": "test"}}
            with patch.object(run_poc, "ROOT", root), \
                 patch.object(run_poc, "extract", return_value="plain") as extract_mock, \
                 patch.object(run_poc, "classify", return_value={
                     "medical": False, "people": [], "subject_status": "other",
                     "primary_subject": None,
                 }) as classify_mock:
                report = run_poc.run(settings, FakeReader())
            self.assertEqual(report["summary"], {"do_not_share": 1, "ready": 1})
            self.assertEqual(extract_mock.call_count, 1)
            self.assertEqual(classify_mock.call_count, 1)
            self.assertEqual(extract_mock.call_args.args[0].name, "open.txt")

    def test_wider_subject_is_review_not_unknown(self):
        facts = {"medical": False, "people": ["Jane Example"],
                 "subject_status": "other", "primary_subject": None}
        self.assertEqual(run_poc.decide_content(RULES, LISTS, facts)[0], "to_be_checked")

    def test_msg_html_and_plain_body_are_both_examined(self):
        message = SimpleNamespace(subject="Subject", sender="sender", to="recipient",
                                  cc=None, bcc=None, body="plain", htmlBody=b"<p>other</p>",
                                  attachments=[])
        text = _msg(message, 0, 5)
        self.assertIn("plain", text)
        self.assertIn("other", text)

    def test_msg_attachment_filename_is_assessed(self):
        attachment = SimpleNamespace(data=b"plain attachment", longFilename="Current Resident.txt",
                                     shortFilename=None)
        message = SimpleNamespace(subject="Subject", sender="sender", to="recipient",
                                  cc=None, bcc=None, body="plain", htmlBody=None,
                                  attachments=[attachment])
        self.assertIn("Attachment filename: Current Resident.txt", _msg(message, 0, 5))

    def test_depth_and_formula_content_are_held(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "nested.eml"
            path.write_bytes(bytes(build_eml(SCENARIOS["05 - Beyond the nesting limit"])))
            with self.assertRaisesRegex(IncompleteContent, "depth"):
                extract(path)
            workbook_path = Path(tmp) / "formula.xlsx"
            book = Workbook()
            book.active["A1"] = "=1+1"
            book.save(workbook_path)
            book.close()
            with self.assertRaisesRegex(IncompleteContent, "formula"):
                extract(workbook_path)


if __name__ == "__main__":
    unittest.main()
