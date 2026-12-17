"""Rules engine: decides what happens to a file from the SharePoint rules.

Pure logic, no network and no file reads. Fails closed: anything unrecognised
becomes UNCERTAIN, and only READY / READY_AFTER_REDACTION may be shared.

Stage 1 (folder rules, 'Redaction Process Applies' = No) runs first in priority
order and stops at the first match. Stage 2 (file/content rules) runs on content
facts supplied by a later step (AI or deterministic): ContentFacts.
"""
from dataclasses import dataclass, field
from typing import Optional

DO_NOT_SHARE = "do_not_share"
UNCERTAIN = "uncertain"
TO_BE_CHECKED = "to_be_checked"
READY_AFTER_REDACTION = "ready_after_redaction"
READY = "ready"

_SEVERITY = {DO_NOT_SHARE: 4, UNCERTAIN: 3, TO_BE_CHECKED: 2, READY_AFTER_REDACTION: 1, READY: 0}


def _norm(text):
    return " ".join(str(text or "").replace("\u2019", "'").replace("\u2018", "'").lower().split())


@dataclass
class ContentFacts:
    """Judgements about a file's content. None means 'not determined'."""
    is_medical_record: Optional[bool] = None
    people_mentioned: Optional[list] = None
    primary_subject: Optional[str] = None


@dataclass
class Decision:
    outcome: str
    redact_names: list = field(default_factory=list)
    trail: list = field(default_factory=list)


def _split_values(value):
    return [_norm(v) for v in str(value or "").split(" or ") if v.strip()]


def _folder_rule_matches(rule, folders, lists):
    """Return True/False, or None if the rule cannot be evaluated."""
    check = _norm(rule["Check Type"])
    if check == "exact folder-name match":
        names = set(_split_values(rule["Check Value or Source"]))
        return any(_norm(f) in names for f in folders)
    if check == "service-list lookup":
        closed = lists.get(_norm(rule["Check Value or Source"]))
        if closed is None:
            return None
        return any(_norm(f) in closed for f in folders)
    return None


def evaluate(rules, folders, facts, lists):
    """rules: rows from the Redaction Rules list.
    folders: every folder name in the file's path (all ancestors count).
    facts: ContentFacts, or None if content has not been analysed.
    lists: {normalised list name: set of normalised names}, e.g. 'closed services list'.
    """
    active = [r for r in rules if _norm(r.get("Active")) == "yes"]
    active.sort(key=lambda r: (r.get("Priority") is None, r.get("Priority")))
    trail = []

    # Stage 1: folder-level stop rules
    for rule in active:
        if _norm(rule["Redaction Process Applies"]) != "no":
            continue
        matched = _folder_rule_matches(rule, folders, lists)
        if matched is None:
            trail.append(f"{rule['Rule Name']}: cannot evaluate -> uncertain")
            return Decision(UNCERTAIN, trail=trail)
        trail.append(f"{rule['Rule Name']}: {'matched' if matched else 'no match'}")
        if matched:
            return Decision(DO_NOT_SHARE, trail=trail)

    # Stage 2: content rules
    outcome, redact = READY, []
    for rule in active:
        if _norm(rule["Redaction Process Applies"]) != "yes":
            continue
        check = _norm(rule["Check Type"])
        name = rule["Rule Name"]
        if check == "medical-record check":
            if facts is None or facts.is_medical_record is None:
                trail.append(f"{name}: not determined -> uncertain")
                outcome = _worse(outcome, UNCERTAIN)
            elif facts.is_medical_record:
                trail.append(f"{name}: medical record -> to be checked")
                outcome = _worse(outcome, TO_BE_CHECKED)
            else:
                trail.append(f"{name}: not a medical record")
        elif check == "person-list lookup":
            people = lists.get(_norm(rule["Check Value or Source"]))
            if people is None or facts is None or facts.people_mentioned is None:
                trail.append(f"{name}: not determined -> uncertain")
                outcome = _worse(outcome, UNCERTAIN)
                continue
            hits = sorted({_norm(p) for p in facts.people_mentioned} & people)
            if not hits:
                trail.append(f"{name}: no listed person mentioned")
                continue
            redact.extend(hits)
            only_about_them = (
                facts.primary_subject is not None
                and _norm(facts.primary_subject) in hits
                and len(hits) == 1
            )
            if facts.primary_subject is None:
                trail.append(f"{name}: {len(hits)} listed person(s); subject unknown -> uncertain")
                outcome = _worse(outcome, UNCERTAIN)
            elif only_about_them:
                trail.append(f"{name}: primarily about listed person -> redact name")
                outcome = _worse(outcome, READY_AFTER_REDACTION)
            else:
                trail.append(f"{name}: redact name, not primarily about them -> to be checked")
                outcome = _worse(outcome, TO_BE_CHECKED)
        else:
            trail.append(f"{name}: unknown check type -> uncertain")
            outcome = _worse(outcome, UNCERTAIN)
    return Decision(outcome, sorted(set(redact)), trail)


def _worse(current, new):
    return new if _SEVERITY[new] > _SEVERITY[current] else current


def build_lists(reader):
    """Load the reference lists from SharePoint into the shape evaluate() expects."""
    def names(key, column):
        return {_norm(r[column]) for r in reader.read_list(key) if r.get(column)}
    return {
        "closed services list": names("closed_services", "Service"),
        "former residents list": names("former_residents", "Fullname"),
        "former staff list": names("former_staff", "Full Name"),
    }
