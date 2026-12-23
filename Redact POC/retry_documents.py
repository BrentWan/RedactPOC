"""Discover Uncertain documents and develop a guarded retry handoff."""
import re
import urllib.error
import urllib.parse

from audit_log import AuditLog
from connected_sources import documents
from copy_working_item import _item, _quick_xor, ensure_folder_path
from reset_poc import ResetError, quote
from run_document import process_document_chain
from stage_documents import _RetryPermit, _check_source
from working_inventory import _source_identity
from working_metadata import document_source_filepath


_AUDIT_SOURCE = re.compile(r"^Main Server list item ID: ([1-9][0-9]{0,15})\n")


def discover_uncertain_documents(graph, library, source_columns, existing_documents, audit):
    retry_ids = {source_id for source_id, copy in existing_documents.items()
                 if copy.get("library") == "uncertain"}
    if not retry_ids:
        return []

    sources = list(documents(graph, library, source_columns, retry_ids=retry_ids))
    found = {source["list_item_id"] for source in sources}
    if len(found) != len(sources) or found != retry_ids:
        raise ResetError("Uncertain working copies do not match unique Main Server documents "
                         "marked No; reconcile before retrying")

    latest = {}
    seen_items = set()
    for item in audit.graph.pages(audit.base + "/items?$expand=fields&$top=200"):
        if not isinstance(item, dict) or not isinstance(item.get("fields"), dict):
            raise ResetError("An audit entry is incomplete; reconcile before retrying")
        fields = item["fields"]
        notes = fields.get(audit.columns["processing_notes"])
        match = _AUDIT_SOURCE.match(notes) if isinstance(notes, str) else None
        if (match is None and isinstance(notes, str)
                and notes.startswith("Main Server list item ID:")):
            raise ResetError("A document audit identity is malformed; reconcile before retrying")
        if match is None or int(match.group(1)) not in retry_ids:
            continue
        identity = int(match.group(1))
        item_id = item.get("id")
        if (not isinstance(item_id, str) or not item_id.isascii()
                or not item_id.isdecimal() or int(item_id) < 1
                or fields.get(audit.columns["message_id"]) not in (None, "")
                or not isinstance(fields.get(audit.columns["filename"]), str)
                or not fields[audit.columns["filename"]].strip()
                or not notes[match.end():].strip()):
            raise ResetError("A document audit identity is invalid; reconcile before retrying")
        if fields.get(audit.columns["outcome"]) not in (
                "Success", "Stopped", "Uncertain", "To Be Checked"):
            raise ResetError("A document audit is unresolved or invalid; reconcile before retrying")
        number = int(item_id)
        if number in seen_items:
            raise ResetError("Duplicate document audit IDs; reconcile before retrying")
        seen_items.add(number)
        if identity not in latest or number > latest[identity][0]:
            latest[identity] = (number, fields.get(audit.columns["outcome"]))

    if any(identity not in latest or latest[identity][1] != "Uncertain" for identity in retry_ids):
        raise ResetError("An Uncertain copy lacks a latest Uncertain audit; reconcile before retrying")
    return sources


def _working_copy(graph, libraries, columns, key, item_id, source_id):
    drive = libraries[key]["drive_id"]
    item = _item(graph, drive, item_id)
    entry = graph.request(f"/drives/{quote(drive)}/items/{quote(item_id)}/listItem?$expand=fields")
    fields = entry.get("fields")
    if (not isinstance(entry.get("id"), str) or not entry["id"]
            or not isinstance(entry.get("eTag"), str) or not entry["eTag"]
            or not isinstance(fields, dict)
            or _source_identity(key, fields, columns) != ("document", source_id)):
        raise ResetError("Retry working copy correlation is invalid; reconcile")
    return item, entry


def _finished_source(graph, site_id, libraries, columns, source, baseline, previous, reference, outcome):
    item = _item(graph, libraries["main_server"]["drive_id"], source["drive_item_id"])
    parent = item.get("parentReference")
    if (item.get("name") != source["name"] or item["size"] != baseline["size"]
            or _quick_xor(item) != _quick_xor(baseline)
            or not isinstance(parent, dict) or parent.get("driveId") != libraries["main_server"]["drive_id"]
            or not isinstance(parent.get("path"), str) or "/root:" not in parent["path"]):
        raise ResetError("Main Server content changed during retry; reconcile")
    relative = urllib.parse.unquote(parent["path"].partition("/root:")[2]).strip("/")
    folders = tuple(relative.split("/")) if relative else ()
    if folders != source["folders"]:
        raise ResetError("Main Server folder changed during retry; reconcile")
    path = (f"/sites/{site_id}/lists/{quote(libraries['main_server']['list_id'])}"
            f"/items/{quote(source['list_item_id'])}")
    entry = graph.request(path + "?$expand=fields")
    fields = entry.get("fields")
    notes = fields.get(columns["redaction_notes"]) if isinstance(fields, dict) else None
    expected = "Yes" if outcome == "Success" else "No"
    if (str(entry.get("id")) != str(source["list_item_id"])
            or not isinstance(entry.get("eTag"), str) or not entry["eTag"]
            or not isinstance(fields, dict) or fields.get(columns["redaction_processed"]) != expected
            or not isinstance(notes, str)
            or not notes.startswith(f"Run reference: {reference}\nOutcome: {outcome}\n")
            or (previous and not notes.endswith("\n\n" + previous))):
        raise ResetError("Main Server retry outcome is unverified; reconcile")


def _confirm_deleted(graph, drive, item_id):
    try:
        _item(graph, drive, item_id)
    except ResetError as error:
        cause = error.__cause__
        if isinstance(cause, urllib.error.HTTPError) and cause.code == 404:
            cause.close()
            return
        raise ResetError("Retired Uncertain copy could not be verified; reconcile") from error
    raise ResetError("Retired Uncertain copy is still present; reconcile")


def retry_document(graph, copy_api, downloader, uploader, audit, site_id, libraries,
                   source_columns, working_columns, settings, rules, lists,
                   source, existing_documents, run_id):
    """Retry one authorized cohort member; partial handoffs require reconciliation."""
    identity = source.get("list_item_id")
    old = existing_documents.get(identity)
    if (source.get("expected_status") != "No" or not isinstance(old, dict)
            or old.get("library") != "uncertain"):
        raise ResetError("A correlated Uncertain retry candidate is required")
    history = audit.ensure_document_clear(identity, include_history=True)
    if not history or history[0][1] != "Uncertain":
        raise ResetError("The latest document audit is not Uncertain; reconcile")
    old_id, old_etag = old.get("drive_item_id"), old.get("etag")
    if (not isinstance(old_id, str) or not old_id or not isinstance(old_etag, str)
            or not old_etag or old_etag == "*"):
        raise ResetError("Uncertain working copy identity is invalid; reconcile")
    old_item, old_entry = _working_copy(
        graph, libraries, working_columns, "uncertain", old_id, identity)
    if old_item["eTag"] != old_etag:
        raise ResetError("Uncertain working copy changed; reconcile")
    permit = _RetryPermit(identity, source["content_etag"], source["list_etag"],
                          old_id, old_etag, run_id)
    retry_source = {**source, "_retry_permit": permit}
    list_path = _check_source(graph, site_id, libraries, source_columns, retry_source)
    before = graph.request(list_path + "?$expand=fields")
    previous_fields = before.get("fields")
    if (str(before.get("id")) != str(identity) or before.get("eTag") != source["list_etag"]
            or not isinstance(previous_fields, dict)
            or previous_fields.get(source_columns["redaction_processed"]) != "No"):
        raise ResetError("Main Server metadata changed before retry; reconcile")
    previous = previous_fields.get(source_columns["redaction_notes"])
    if previous is not None and not isinstance(previous, str):
        raise ResetError("Main Server notes are invalid; reconcile")
    baseline = _item(graph, libraries["main_server"]["drive_id"], source["drive_item_id"])
    if (baseline["eTag"] != source["content_etag"]
            or not isinstance(_quick_xor(baseline), str) or not _quick_xor(baseline)
            or isinstance(baseline["size"], bool) or baseline["size"] < 0):
        raise ResetError("Main Server content cannot be verified; reconcile")
    result = process_document_chain(
        graph, copy_api, downloader, uploader, audit, site_id, libraries, source_columns,
        working_columns, settings, rules, lists, retry_source, existing_documents)
    audit_id, reference = result.get("audit_item_id"), result.get("run_reference")
    if not isinstance(audit_id, str) or not audit_id or not isinstance(reference, str) or not reference:
        raise ResetError("Retry audit identity is missing; reconcile")
    _, audit_fields = audit._read_item(audit_id)
    outcome = audit_fields.get(audit.columns["outcome"])
    notes = audit_fields.get(audit.columns["processing_notes"])
    prefix = f"Main Server list item ID: {identity}\n"
    if not isinstance(notes, str) or not notes.startswith(prefix):
        raise ResetError("Retry audit source identity is unverified; reconcile")
    current_notes = AuditLog._current_attempt_notes(notes[len(prefix):])
    if not current_notes.strip() or notes != AuditLog._append_document_history(prefix + current_notes, history):
        raise ResetError("Retry audit history is unverified; reconcile")
    statuses = {"Success": "success", "Stopped": "stopped",
                "To Be Checked": "to_be_checked"}
    if (outcome not in {"Success", "Stopped", "To Be Checked", "Uncertain"}
            or audit_fields.get(audit.columns["run_reference"]) != reference
            or audit_fields.get(audit.columns["filename"]) != source["name"]
            or audit_fields.get(audit.columns["message_id"]) not in (None, "")
            or (outcome == "Uncertain" and result.get("status") not in {"uncertain", "stopped"})
            or (outcome != "Uncertain" and statuses.get(outcome) != result.get("status"))):
        raise ResetError("Retry outcome is incomplete or inconsistent; reconcile")
    _finished_source(graph, site_id, libraries, source_columns, source, baseline, previous, reference, outcome)

    replacement_id = result.get("drive_item_id")
    destination = result.get("destination_key")
    if result.get("status") == "stopped" and replacement_id and destination is None:
        destination = "processing"
    if outcome == "Uncertain" and not replacement_id:
        return result
    if ((outcome == "Success" and destination != "processed")
            or (outcome == "Uncertain" and destination != "uncertain")
            or (outcome == "Stopped" and destination not in (None, "processing"))
            or (outcome == "To Be Checked"
                and destination != "to_be_checked"
                and (not isinstance(destination, str) or not destination.startswith("library:")))):
        raise ResetError("Retry destination does not match its outcome; reconcile")
    if replacement_id:
        if (not isinstance(replacement_id, str) or not isinstance(destination, str)
                or destination not in libraries
                or (destination == "uncertain" and replacement_id == old_id)):
            raise ResetError("Retry replacement identity is invalid; reconcile")
        replacement, replacement_entry = _working_copy(
            graph, libraries, working_columns, destination, replacement_id, identity)
        parent = replacement.get("parentReference")
        parent_path = parent.get("path") if isinstance(parent, dict) else None
        expected_folders = ((f"__RedactIT_Retry_{run_id}", *source["folders"])
                            if destination == "uncertain" else source["folders"])
        relative = (urllib.parse.unquote(parent_path.partition("/root:")[2]).strip("/")
                    if isinstance(parent_path, str) and "/root:" in parent_path else None)
        actual_folders = tuple(relative.split("/")) if relative else ()
        if (replacement.get("name") != source["name"] or not _quick_xor(replacement)
                or not isinstance(parent, dict)
                or parent.get("driveId") != libraries[destination]["drive_id"]
                or relative is None or actual_folders != expected_folders
                or replacement_entry["fields"].get(
                    working_columns[destination]["source_filepath"]) != document_source_filepath(source)):
            raise ResetError("Retry replacement could not be verified; reconcile")
    elif outcome != "Stopped":
        raise ResetError("Retry replacement is missing; reconcile")

    current, current_entry = _working_copy(
        graph, libraries, working_columns, "uncertain", old_id, identity)
    if current["eTag"] != old_etag or current_entry["eTag"] != old_entry["eTag"]:
        raise ResetError("Uncertain working copy changed during retry; reconcile")
    uncertain_drive = libraries["uncertain"]["drive_id"]
    graph.request(f"/drives/{quote(uncertain_drive)}/items/{quote(old_id)}",
                  method="DELETE", etag=old_etag)
    _confirm_deleted(graph, uncertain_drive, old_id)

    if outcome == "Uncertain":
        parent = ensure_folder_path(graph, uncertain_drive, source["folders"])
        graph.request(f"/drives/{quote(uncertain_drive)}/items/{quote(replacement_id)}",
                      method="PATCH", body={"parentReference": {"id": parent}}, etag=replacement["eTag"])
        moved, moved_entry = _working_copy(
            graph, libraries, working_columns, "uncertain", replacement_id, identity)
        if (moved.get("name") != source["name"] or moved["size"] != replacement["size"]
                or _quick_xor(moved) != _quick_xor(replacement)
                or moved.get("parentReference", {}).get("id") != parent
                or moved_entry["fields"].get(
                    working_columns["uncertain"]["source_filepath"]) != document_source_filepath(source)):
            raise ResetError("Retry replacement move could not be verified; reconcile")
    return result
