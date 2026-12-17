"""Identify Word first-name references that need contextual assessment."""
import io
from xml.etree import ElementTree
from zipfile import ZipFile

from extract_content import IncompleteContent, MAX_TEXT, _check_zip
from redact_working_copy import _patterns
from rules_engine import _norm
from word_shapes import word_text_blocks


_PARTS = ("word/header", "word/footer", "word/footnotes", "word/endnotes", "word/comments")
_TITLES = {"mr", "mrs", "ms", "miss", "dr", "prof", "rev", "sir", "lady"}
NAME_SCHEMA = {"type": "array", "items": {"type": "object", "additionalProperties": False,
               "properties": {"first_name": {"type": "string"},
                              "assessment": {"type": "string",
                                             "enum": ["all_target", "all_other", "uncertain"]}},
               "required": ["first_name", "assessment"]}}
NAME_INSTRUCTIONS = (
    "For every first_name_candidates entry, assess each occurrence of that first name "
    "outside complete occurrences of its reference_people, using word_paragraphs and the "
    "whole document as context. Return all_target only if every such occurrence refers "
    "to one of those reference_people, all_other only if every occurrence refers to "
    "something or someone else, and uncertain for mixed or ambiguous uses. A month, "
    "different person, or other ordinary word is not a reference to the listed person. "
    "Return exactly one first_name_assessments entry for each candidate."
)


def word_name_candidates(data, rules, lists):
    names = set()
    for rule in rules:
        if (_norm(rule["Applies to"]) == "file or content"
                and _norm(rule["Check Type"]) == "person-list lookup"
                and _norm(rule["Matched Action"]) == "redact names"):
            names.update(lists[_norm(rule["Check Value or Source"])])
    if not names:
        return [], ""
    paragraphs = []
    with ZipFile(io.BytesIO(data)) as archive:
        for part in sorted(_check_zip(data)):
            if (part.startswith("word/") and part.endswith(".xml")
                    and (part == "word/document.xml" or part.startswith(_PARTS))):
                root = ElementTree.fromstring(archive.read(part))
                paragraphs.extend("".join(node.text or "" for node in block)
                                  for block in word_text_blocks(root))
    text = "\n".join(paragraphs)
    if len(text) > MAX_TEXT:
        raise IncompleteContent("Word paragraph text exceeds the POC limit "
                                f"({len(text)} characters; maximum {MAX_TEXT})")
    patterns = dict(zip(sorted(names), _patterns(names)))
    matched = [name for name in sorted(names) if patterns[name].search(text)]
    groups = {}
    for name in matched:
        parts = _norm(name).split()
        if len(parts) < 2:
            continue
        first = parts[0]
        if (len(first) < 2 or not first.isalpha() or first.rstrip(".") in _TITLES):
            raise IncompleteContent("A first name cannot be safely determined for contextual assessment")
        groups.setdefault(first, []).append(name)
    result = []
    for first, people in sorted(groups.items()):
        pattern = _patterns([first])[0]
        full = [patterns[name] for name in people]
        for paragraph in paragraphs:
            full_spans = [match.span() for p in full for match in p.finditer(paragraph)]
            if any(not any(start <= match.start() and match.end() <= end for start, end in full_spans)
                   for match in pattern.finditer(paragraph)):
                result.append({"first_name": first, "reference_people": people})
                break
    if len(result) > 20:
        raise IncompleteContent("Too many Word first names require contextual assessment")
    return result, text


def validate_word_name_context(candidates, result, redact_names):
    if not isinstance(result, list) or len(result) != len(candidates):
        raise IncompleteContent("Word first-name assessment is incomplete")
    assessments = {}
    for entry in result:
        if (not isinstance(entry, dict) or set(entry) != {"first_name", "assessment"}
                or not isinstance(entry["first_name"], str)
                or entry["first_name"] in assessments
                or not isinstance(entry["assessment"], str)
                or entry["assessment"] not in {"all_target", "all_other", "uncertain"}):
            raise IncompleteContent("Word first-name assessment is invalid")
        assessments[entry["first_name"]] = entry["assessment"]
    if set(assessments) != {item["first_name"] for item in candidates}:
        raise IncompleteContent("Word first-name assessment is incomplete")
    redact_names = set(redact_names)
    aliases = []
    for candidate in candidates:
        if not redact_names.intersection(candidate["reference_people"]):
            continue
        assessment = assessments[candidate["first_name"]]
        if assessment == "uncertain":
            raise IncompleteContent("Word first-name references could not be resolved")
        if assessment == "all_target":
            aliases.append(candidate["first_name"])
    return aliases
