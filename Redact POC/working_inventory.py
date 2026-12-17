"""Verify source correlation for existing development working copies."""
import math

from reset_poc import WORKING_LIBRARIES, ResetError, files_in_drive, quote
from working_metadata import AI_QUEUE_NOTE, REDACTED_COPY_NOTE, TRANSFORMED_COPY_NOTE


def working_columns(graph, site_id, libraries, settings):
    result = {}
    for key in working_keys(libraries):
        library = libraries[key]
        path = f"/sites/{site_id}/lists/{quote(library['list_id'])}/columns"
        columns = list(graph.pages(path))
        names = {}
        for field in ("main_server_id", "source_message_id", "processing_notes", "source_filepath"):
            config = settings["to_be_checked"] if key.startswith("library:") else settings[key]
            display = config["column_display_names"][field]
            matches = [column for column in columns
                       if column.get("displayName") == display and not column.get("readOnly")]
            if len(matches) != 1:
                raise ResetError(f"{key}: column {display!r} is missing, ambiguous or read-only")
            column = matches[0]
            if field == "main_server_id" and "number" not in column:
                raise ResetError(f"{key}: Main Server ID must be numeric")
            if field != "main_server_id" and "text" not in column:
                raise ResetError(f"{key}: column {display!r} must be text")
            if field == "source_message_id" and not column["text"].get("allowMultipleLines"):
                raise ResetError(f"{key}: Source Message ID must allow multiple lines")
            names[field] = column["name"]
        result[key] = names
    return result


def _working_records(graph, libraries):
    for key in working_keys(libraries):
        drive = quote(libraries[key]["drive_id"])
        for item in files_in_drive(graph, libraries[key]["drive_id"]):
            entry = graph.request(f"/drives/{drive}/items/{quote(item['id'])}/listItem?$expand=fields")
            fields = entry.get("fields")
            if not isinstance(fields, dict) or not entry.get("id") or not entry.get("eTag"):
                raise ResetError(f"{key}: a working copy has incomplete list metadata")
            copy = {"library": key, "drive_item_id": item["id"],
                    "list_item_id": entry["id"], "etag": item["eTag"],
                    "list_etag": entry["eTag"]}
            yield key, copy, fields


def working_keys(libraries):
    dynamic = [key for key in libraries if key.startswith("library:")]
    if any(key not in libraries for key in WORKING_LIBRARIES):
        raise ResetError("A required working library is missing")
    return (*WORKING_LIBRARIES, *sorted(dynamic))


def _source_identity(key, fields, columns):
    source_id = fields.get(columns[key]["main_server_id"])
    message_id = fields.get(columns[key]["source_message_id"])
    has_document = source_id is not None
    has_message = message_id not in (None, "")
    if has_document == has_message:
        raise ResetError(f"{key}: a file has missing or ambiguous source correlation; inspect before processing")
    if has_document:
        if (isinstance(source_id, bool) or not isinstance(source_id, (int, float))
                or source_id < 1 or source_id > 2 ** 53
                or (isinstance(source_id, float) and not math.isfinite(source_id))
                or source_id != int(source_id)):
            raise ResetError(f"{key}: a file has an invalid Main Server ID")
        return "document", int(source_id)
    if not isinstance(message_id, str) or not message_id.strip() or message_id != message_id.strip():
        raise ResetError(f"{key}: a file has an invalid Source Message ID")
    return "email", message_id


def existing_copies(graph, libraries, columns):
    documents = {}
    messages = {}
    for key, copy, fields in _working_records(graph, libraries):
        kind, identity = _source_identity(key, fields, columns)
        if kind == "document":
            if identity in documents:
                raise ResetError(f"Main Server ID {identity} has multiple working copies; reconcile them")
            documents[identity] = {k: v for k, v in copy.items() if k != "list_etag"}
        else:
            # Separate email attempts can retain multiple correlated copies.
            messages.setdefault(identity, {k: v for k, v in copy.items() if k != "list_etag"})
    return documents, messages


def reconciliation_report(graph, libraries, columns):
    """Report correlation problems without changing or approving any item."""
    groups = {}
    issues = []
    for key, copy, fields in _working_records(graph, libraries):
        try:
            kind, identity = _source_identity(key, fields, columns)
        except ResetError as error:
            issues.append({"kind": "invalid_correlation", "reason": str(error), "copies": [copy]})
            continue
        note = fields.get(columns[key]["processing_notes"])
        groups.setdefault((kind, identity), []).append((copy, note))
    for (kind, identity), entries in groups.items():
        if len(entries) < 2:
            continue
        issue = {"kind": "duplicate_" + kind, "copies": [copy for copy, _ in entries]}
        if kind == "document":
            issue["main_server_id"] = identity
            markers = {(copy["library"], note) for copy, note in entries
                       if isinstance(note, str)}
            if (len(entries) == 2 and markers in (
                    {("processing", REDACTED_COPY_NOTE), ("ai_to_review", AI_QUEUE_NOTE)},
                    {("processing", TRANSFORMED_COPY_NOTE), ("ai_to_review", AI_QUEUE_NOTE)})):
                issue["kind"] = "possible_pending_redaction"
        issues.append(issue)
    return issues
