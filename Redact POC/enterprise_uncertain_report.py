"""Grouped Uncertain summary for rule-refinement review between batches.

Pure local logic over injected audit records. A record is either a flat dict or
{"id": n, "fields": {...}} (Graph shape) using the audit list's display names:
"Outcome", "Processing Notes", "Filename", "Message ID", "Run Reference", plus
optional caller-supplied "Folder" and "Rule" (e.g. from the job manifest).

Privacy: the output contains only audit ids, counts and codes. Processing
Notes are never copied; they are only matched against a fixed phrase table to
derive a reason code. Filenames contribute a whitelisted file-type extension
only. Folders are reported as a short hash unless the caller passes
folder_labels (an allow-list of folder names the caller has confirmed are safe).
Rule values are reported only when they look like an identifier.
"""
import csv
import hashlib
import io
import json
import re

# (reason code, category, pattern) - first match wins; matched case-insensitively.
REASON_PATTERNS = (
    ("office_lock_file", "source_file", r"owner file|lock file|~\$"),
    ("size_limit", "source_file", r"size limit|too large|above the (poc )?size"),
    ("unsupported_drawing", "unsupported_content", r"drawing|unsupported (content|structure|alias)"),
    ("linked_content", "unsupported_content", r"external (workbook )?link|linked (workbook|formula)"),
    ("pdf_extraction", "extraction", r"pdf extraction|extract(ion)? (is )?(not|un)"),
    ("response_shape", "model_response", r"response shape|malformed|schema|unparseable|not valid json"),
    ("diagnostic_validation", "model_response", r"diagnostic|assessment validation|contradict|inconsistent"),
    ("medical_association", "person_matching", r"medical"),
    ("person_unresolved", "person_matching", r"person|primary.subject|recheck|former|listed"),
    ("ai_error", "model_response", r"ai request|model error|timeout|throttl"),
)
EXPLICIT_REASON = re.compile(r"Reason code:\s*([a-z][a-z0-9_]{0,39})\b")
SAFE_ID = re.compile(r"[A-Za-z0-9_.\-]{1,40}")
SAFE_EXTENSIONS = frozenset({
    "pdf", "doc", "docx", "xls", "xlsx", "xlsm", "ppt", "pptx", "txt", "csv", "msg", "eml",
    "rtf", "odt", "ods", "odp", "png", "jpg", "jpeg", "tif", "tiff"})
UNCERTAIN = "Uncertain"
DIMENSIONS = ("reason", "category", "folder", "file_type", "rule")


def _fields(record):
    fields = record.get("fields")
    return fields if isinstance(fields, dict) else record


def _classify(notes):
    if not isinstance(notes, str):
        return "unclassified", "unclassified"
    explicit = EXPLICIT_REASON.search(notes)
    if explicit:
        code = explicit.group(1)
        for known, category, _ in REASON_PATTERNS:
            if known == code:
                return code, category
        return code, "unclassified"
    for code, category, pattern in REASON_PATTERNS:
        if re.search(pattern, notes, re.IGNORECASE):
            return code, category
    return "unclassified", "unclassified"


def _file_type(fields):
    if fields.get("Message ID") not in (None, ""):
        return "email"
    name = fields.get("Filename")
    if isinstance(name, str) and "." in name:
        ext = name.rsplit(".", 1)[1].lower()
        return ext if ext in SAFE_EXTENSIONS else "other"
    return "unknown"


def _folder(fields, labels):
    folder = fields.get("Folder")
    if not isinstance(folder, str) or not folder.strip():
        return "unspecified"
    if labels and folder in labels:
        return folder
    return "folder-" + hashlib.sha256(folder.encode("utf-8")).hexdigest()[:8]


def _rule(fields):
    rule = fields.get("Rule")
    if isinstance(rule, str) and SAFE_ID.fullmatch(rule):
        return rule
    return "unspecified" if rule in (None, "") else "unsafe_value"


def _audit_id(record):
    value = record.get("id", _fields(record).get("id"))
    return str(value) if isinstance(value, (int, str)) and not isinstance(value, bool) \
        and SAFE_ID.fullmatch(str(value)) else None


def summarise(records, *, run_reference=None, folder_labels=(), example_limit=5, top_n=5):
    """Group Uncertain records; rates are over all records in scope."""
    labels = frozenset(folder_labels or ())
    total = 0
    skipped = 0
    groups = {dim: {} for dim in DIMENSIONS}
    ids = {}
    uncertain = 0
    for record in records:
        if not isinstance(record, dict):
            skipped += 1
            continue
        fields = _fields(record)
        if run_reference is not None and fields.get("Run Reference") != run_reference:
            continue
        total += 1
        if fields.get("Outcome") != UNCERTAIN:
            continue
        uncertain += 1
        reason, category = _classify(fields.get("Processing Notes"))
        keys = {"reason": reason, "category": category, "folder": _folder(fields, labels),
                "file_type": _file_type(fields), "rule": _rule(fields)}
        audit_id = _audit_id(record)
        for dim, key in keys.items():
            groups[dim][key] = groups[dim].get(key, 0) + 1
        if audit_id is not None:
            bucket = ids.setdefault(reason, [])
            if len(bucket) < example_limit:
                bucket.append(audit_id)
    ordered = {dim: dict(sorted(g.items(), key=lambda kv: (-kv[1], kv[0])))
               for dim, g in groups.items()}
    top = [{"reason": r, "count": c, "share": c / uncertain if uncertain else 0.0,
            "example_ids": ids.get(r, [])}
           for r, c in list(ordered["reason"].items())[:top_n]]
    return {"records_in_scope": total, "uncertain": uncertain,
            "uncertain_rate": (uncertain / total) if total else None,
            "skipped_non_dict": skipped, "groups": ordered, "top_reasons": top,
            "example_ids_by_reason": ids,
            "note": "Ids and codes only. Counts every Uncertain audit record in scope, "
                    "including earlier attempts of a retried file."}


def compare(previous, current):
    """Change between two summaries (e.g. last batch vs this batch), per group key."""
    changes = {}
    for dim in DIMENSIONS:
        keys = set(previous["groups"][dim]) | set(current["groups"][dim])
        rows = []
        for key in keys:
            before = previous["groups"][dim].get(key, 0)
            after = current["groups"][dim].get(key, 0)
            rows.append({"key": key, "previous": before, "current": after, "change": after - before})
        changes[dim] = sorted(rows, key=lambda r: (-abs(r["change"]), r["key"]))
    prev_rate, cur_rate = previous["uncertain_rate"], current["uncertain_rate"]
    return {"previous_uncertain": previous["uncertain"], "current_uncertain": current["uncertain"],
            "previous_rate": prev_rate, "current_rate": cur_rate,
            "rate_change": (cur_rate - prev_rate) if None not in (prev_rate, cur_rate) else None,
            "changes": changes}


def render_text(summary, comparison=None):
    lines = [f"Uncertain: {summary['uncertain']} of {summary['records_in_scope']} records"
             + ("" if summary["uncertain_rate"] is None else f" ({summary['uncertain_rate']:.1%})"),
             "Top reasons:"]
    for item in summary["top_reasons"]:
        lines.append(f"  {item['reason']}: {item['count']} ({item['share']:.0%}) "
                     f"e.g. ids {', '.join(item['example_ids']) or 'none'}")
    for dim in DIMENSIONS:
        lines.append(f"By {dim}:")
        for key, count in summary["groups"][dim].items():
            lines.append(f"  {key}: {count}")
    if comparison:
        rate = comparison["rate_change"]
        lines.append(f"Change vs previous batch: {comparison['previous_uncertain']} -> "
                     f"{comparison['current_uncertain']}"
                     + ("" if rate is None else f", rate {rate:+.1%}"))
        for dim in DIMENSIONS:
            for row in comparison["changes"][dim]:
                if row["change"]:
                    lines.append(f"  {dim} {row['key']}: {row['previous']} -> {row['current']} "
                                 f"({row['change']:+d})")
    lines.append(summary["note"])
    return "\n".join(lines) + "\n"


def render_json(summary, comparison=None):
    payload = dict(summary)
    if comparison:
        payload["comparison"] = comparison
    return json.dumps(payload, indent=2, sort_keys=True) + "\n"


def render_csv(summary, comparison=None):
    out = io.StringIO()
    writer = csv.writer(out, lineterminator="\n")
    writer.writerow(["dimension", "key", "count", "previous", "change"])
    prior = {}
    if comparison:
        for dim, rows in comparison["changes"].items():
            for row in rows:
                prior[(dim, row["key"])] = row["previous"]
    for dim in DIMENSIONS:
        for key, count in summary["groups"][dim].items():
            has_prior = (dim, key) in prior or comparison is not None
            previous = prior.get((dim, key), 0) if has_prior else ""
            writer.writerow([dim, key, count, previous, count - previous if has_prior else ""])
    return out.getvalue()


def render(summary, fmt="text", comparison=None):
    renderers = {"text": render_text, "json": render_json, "csv": render_csv}
    if fmt not in renderers:
        raise ValueError("format must be text, json or csv")
    return renderers[fmt](summary, comparison)
