"""Audit, check and stage eligible documents; content evaluation is separate."""
import urllib.parse
import re
from dataclasses import dataclass
from datetime import datetime

from audit_log import AuditError, LONDON
from copy_working_item import copy_item, ensure_folder_path
from reset_poc import ResetError, quote
from run_poc import folder_decision
from working_metadata import document_source_filepath, set_correlation


@dataclass(frozen=True)
class _RetryPermit:
    source_id: int
    content_etag: str
    list_etag: str
    old_copy_id: str
    old_copy_etag: str
    run_id: str


def _source_status(source):
    status = source.get("expected_status", "not yet")
    permit = source.get("_retry_permit")
    if status == "not yet" and permit is None:
        return status
    if (status != "No" or not isinstance(permit, _RetryPermit)
            or type(permit.source_id) is not int or permit.source_id < 1
            or permit.source_id != source.get("list_item_id")
            or not isinstance(permit.content_etag, str) or not permit.content_etag
            or not isinstance(permit.list_etag, str) or not permit.list_etag
            or permit.content_etag != source.get("content_etag")
            or permit.list_etag != source.get("list_etag")
            or not isinstance(permit.old_copy_id, str) or not permit.old_copy_id
            or not isinstance(permit.old_copy_etag, str) or not permit.old_copy_etag
            or permit.old_copy_etag == "*"
            or not isinstance(permit.run_id, str)
            or re.fullmatch(r"[0-9a-f]{32}", permit.run_id) is None):
        raise ResetError("Document retry processing is not enabled; reconcile before processing")
    return status


def _check_source(graph, site_id, libraries, columns, source):
    expected_status = _source_status(source)
    drive = quote(libraries["main_server"]["drive_id"])
    item = graph.request(f"/drives/{drive}/items/{quote(source['drive_item_id'])}"
                         "?$select=id,name,eTag,parentReference")
    parent = item.get("parentReference")
    if not isinstance(parent, dict) or parent.get("driveId") != libraries["main_server"]["drive_id"]:
        raise ResetError("Source parent could not be verified")
    path = parent.get("path")
    if not isinstance(path, str) or "/root:" not in path:
        raise ResetError("Source folder path could not be verified")
    relative = urllib.parse.unquote(path.partition("/root:")[2]).strip("/")
    folders = tuple(relative.split("/")) if relative else ()
    if (item.get("id") != source["drive_item_id"] or item.get("name") != source["name"]
            or item.get("eTag") != source["content_etag"] or folders != source["folders"]):
        raise ResetError("Source content, name or folder changed; do not process this version")
    list_path = (f"/sites/{site_id}/lists/{quote(libraries['main_server']['list_id'])}"
                 f"/items/{quote(source['list_item_id'])}")
    entry = graph.request(list_path + "?$expand=fields")
    fields = entry.get("fields")
    if (str(entry.get("id")) != str(source["list_item_id"])
            or entry.get("eTag") != source["list_etag"] or not isinstance(fields, dict)
            or fields.get(columns["redaction_processed"]) != expected_status):
        raise ResetError("Source list metadata changed; do not process this version")
    return list_path


def _validate_attempt(reference, outcome):
    if (not isinstance(reference, str) or not reference or reference != reference.strip()
            or not reference.isprintable()):
        raise ResetError("A valid audit run reference is required for source notes")
    if outcome not in ("Success", "Stopped", "Uncertain", "To Be Checked"):
        raise ResetError("A valid audit outcome is required for source notes")


def _mark_source(graph, list_path, columns, source, reason, status, *, reference, outcome):
    expected_status = _source_status(source)
    _validate_attempt(reference, outcome)
    if (status == "Yes") != (outcome == "Success") or status not in ("Yes", "No"):
        raise ResetError("Source status and audit outcome do not match")
    etag = source.get("list_etag")
    if not isinstance(etag, str) or not etag or etag == "*":
        raise ResetError("Source list version is missing or invalid")
    if not isinstance(reason, str) or not reason.strip():
        raise ResetError("Source processing notes must be non-empty text")
    entry = graph.request(list_path + "?$expand=fields")
    fields = entry.get("fields")
    if (str(entry.get("id")) != str(source["list_item_id"])
            or entry.get("eTag") != etag or not isinstance(fields, dict)
            or fields.get(columns["redaction_processed"]) != expected_status):
        raise ResetError("Source list metadata changed; do not process this version")
    previous = fields.get(columns["redaction_notes"])
    if previous is not None and not isinstance(previous, str):
        raise ResetError("Source processing notes are not text")
    now = datetime.now(LONDON)
    note = (f"Run reference: {reference}\nOutcome: {outcome}\n"
            f"Recorded: {now.isoformat(timespec='seconds')}\n{reason}")
    notes = note + ("\n\n" + previous if previous and expected_status == "No" else "")

    column_path = list_path.rsplit("/items/", 1)[0] + "/columns"
    matches = [column for column in graph.pages(column_path)
               if column.get("name") == columns["redaction_notes"]]
    if len(matches) != 1 or not isinstance(matches[0].get("text"), dict):
        raise ResetError("Source processing notes column is missing, ambiguous or not text")
    text = matches[0]["text"]
    if text.get("appendChangesToExistingText"):
        raise ResetError("Source processing notes column uses append-only history")
    limit = text.get("maxLength")
    if limit is not None and (isinstance(limit, bool) or not isinstance(limit, int) or limit < 0):
        raise ResetError("Source processing notes column has an invalid length limit")
    try:
        note_length = len(notes.encode("utf-16-le")) // 2
    except UnicodeEncodeError as error:
        raise ResetError("Source processing notes contain invalid text") from error
    if limit and note_length > limit:
        raise ResetError("Source processing notes exceed the column length limit")

    date = now.date().isoformat()
    values = {columns["redaction_processed"]: status,
              columns["redaction_notes"]: notes,
              columns["redaction_date"]: date + "T00:00:00Z"}
    path = list_path + "/fields"
    graph.request(path, method="PATCH", body=values, etag=etag)
    actual = graph.request(path)
    actual_date = actual.get(columns["redaction_date"])
    if (actual.get(columns["redaction_processed"]) != status
            or actual.get(columns["redaction_notes"]) != notes
            or not isinstance(actual_date, str) or actual_date[:10] != date):
        raise ResetError("Source processing metadata could not be verified")


def _mark_stopped(graph, list_path, columns, source, reason, *, reference, outcome):
    _mark_source(graph, list_path, columns, source, reason, "No", reference=reference, outcome=outcome)


def _mark_processed(graph, list_path, columns, source, reason, *, reference):
    _mark_source(graph, list_path, columns, source, reason, "Yes", reference=reference, outcome="Success")


def stage_document(graph, copy_api, audit, site_id, libraries, source_columns,
                   working_columns, rules, lists, source, existing_documents):
    expected_status = _source_status(source)
    if expected_status == "No":
        permit = source["_retry_permit"]
        old = existing_documents.get(source["list_item_id"])
        if (not isinstance(old, dict) or old.get("library") != "uncertain"
                or old.get("drive_item_id") != permit.old_copy_id
                or old.get("etag") != permit.old_copy_etag):
            raise ResetError("Retry working copy is not authorized; reconcile before processing")
    kwargs = {"filename": source["name"], "source_item_id": source["list_item_id"]}
    if expected_status == "No":
        kwargs["retry_document"] = True
    audit_id, reference = audit.start_item(**kwargs)
    outcome = None
    try:
        list_path = _check_source(graph, site_id, libraries, source_columns, source)
        decision, reason = folder_decision(rules, source["folders"], lists)
        if decision:
            outcome = "Stopped" if decision == "do_not_share" else "Uncertain"
            _mark_stopped(graph, list_path, source_columns, source, reason,
                          reference=reference, outcome=outcome)
            result = {"status": "stopped", "reason": reason}
        elif expected_status == "not yet" and source["list_item_id"] in existing_documents:
            reason = "An existing working copy requires reconciliation; no new copy was created."
            outcome = "Uncertain"
            result = {"status": "existing", "reason": reason}
        else:
            destination_drive = libraries["processing"]["drive_id"]
            parent = ensure_folder_path(graph, destination_drive, source["folders"])
            destination_id = copy_item(graph, copy_api, libraries["main_server"]["drive_id"],
                                       source["drive_item_id"], source["content_etag"],
                                       destination_drive, parent, source["name"])
            set_correlation(graph, site_id, libraries, working_columns, "processing", destination_id,
                            main_server_id=source["list_item_id"],
                            source_filepath=document_source_filepath(source),
                            notes="Working copy staged; content evaluation and label verification pending.")
            _check_source(graph, site_id, libraries, source_columns, source)
            result = {"status": "staged", "drive_item_id": destination_id}
    except ResetError as error:
        try:
            audit.finish_item(audit_id, "Fail", f"Staging failed: {error}")
        except (AuditError, ResetError) as audit_error:
            raise ResetError(f"Staging failed and the audit could not be finalised: {audit_error}") from error
        raise
    if outcome is not None:
        audit.finish_item(audit_id, outcome, reason)
    return {**result, "audit_item_id": audit_id, "run_reference": reference}
