import unittest

from rules_engine import (DO_NOT_SHARE, READY, READY_AFTER_REDACTION, TO_BE_CHECKED,
                          UNCERTAIN, ContentFacts, evaluate)


def rule(name, prio, applies, check, source, active="Yes"):
    return {"Rule Name": name, "Priority": prio, "Redaction Process Applies": applies,
            "Check Type": check, "Check Value or Source": source, "Active": active}


RULES = [
    rule("Former Staff", 5, "Yes", "Person-list lookup", "Former Staff List"),
    rule("Medical", 3, "Yes", "Medical-record check", "Medical records"),
    rule("Closed", 2, "No", "Service-list lookup", "Closed Services List"),
    rule("Dont Share", 1, "No", "Exact folder-name match", "Don't Share or Do Not Share"),
    rule("Former Residents", 4, "Yes", "Person-list lookup", "Former Residents List"),
]
LISTS = {"closed services list": {"old house"},
         "former residents list": {"ann example"},
         "former staff list": {"bob example"}}
CLEAN = ContentFacts(is_medical_record=False, people_mentioned=[], primary_subject=None)


class RulesEngineTests(unittest.TestCase):
    def test_dont_share_in_any_ancestor_stops(self):
        d = evaluate(RULES, ["Services", "DON'T SHARE", "Sub"], CLEAN, LISTS)
        self.assertEqual(d.outcome, DO_NOT_SHARE)
        self.assertEqual(len(d.trail), 1)

    def test_closed_service_stops_without_content_facts(self):
        d = evaluate(RULES, ["Old House", "Notes"], None, LISTS)
        self.assertEqual(d.outcome, DO_NOT_SHARE)

    def test_no_facts_is_uncertain_not_ready(self):
        self.assertEqual(evaluate(RULES, ["Open"], None, LISTS).outcome, UNCERTAIN)

    def test_clean_file_ready(self):
        self.assertEqual(evaluate(RULES, ["Open"], CLEAN, LISTS).outcome, READY)

    def test_medical_goes_to_be_checked(self):
        facts = ContentFacts(True, [], None)
        self.assertEqual(evaluate(RULES, ["Open"], facts, LISTS).outcome, TO_BE_CHECKED)

    def test_former_person_primary_subject_redacted(self):
        facts = ContentFacts(False, ["Ann Example"], "Ann Example")
        d = evaluate(RULES, ["Open"], facts, LISTS)
        self.assertEqual((d.outcome, d.redact_names), (READY_AFTER_REDACTION, ["ann example"]))

    def test_former_person_not_primary_to_be_checked(self):
        facts = ContentFacts(False, ["Bob Example"], "Someone Else")
        d = evaluate(RULES, ["Open"], facts, LISTS)
        self.assertEqual((d.outcome, d.redact_names), (TO_BE_CHECKED, ["bob example"]))

    def test_unknown_check_type_fails_closed(self):
        rules = RULES + [rule("New", 6, "Yes", "Something new", "x")]
        self.assertEqual(evaluate(rules, ["Open"], CLEAN, LISTS).outcome, UNCERTAIN)

    def test_inactive_rule_ignored(self):
        rules = [rule("Dont Share", 1, "No", "Exact folder-name match", "Don't Share", active="No")]
        self.assertEqual(evaluate(rules, ["Don't Share"], CLEAN, LISTS).outcome, READY)


if __name__ == "__main__":
    unittest.main()
