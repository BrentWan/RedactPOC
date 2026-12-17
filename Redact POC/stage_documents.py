"""Audit, check and stage eligible documents; content evaluation is separate."""
import urllib.parse
from datetime import datetime

from audit_log import AuditError, LONDON
from copy_working_item import copy_item, ensure_folder_path
from reset_poc import ResetError, quote
from run_poc import folder_decision
from working_metadata import document_source_filepath, set_correlation


def _check_source(graph, site_id, libraries, columns, source):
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
            or fields.get(columns["redaction_processed"]) != "not yet"):
        raise ResetError("Source list metadata changed; do not process this version")
    return list_path


def _mark_source(graph, list_path, columns, source, reason, status):
    date = datetime.now(LONDON).date().isoformat()
    values = {columns["redaction_processed"]: status,
              columns["redaction_notes"]: reason,
              columns["redaction_date"]: date + "T00:00:00Z"}
    path = list_path + "/fields"
    graph.request(path, method="PATCH", body=values, etag=source["list_etag"])
    actual = graph.request(path)
    actual_date = actual.get(columns["redaction_date"])
    if (actual.get(columns["redaction_processed"]) != status
            or actual.get(columns["redaction_notes"]) != reason
            or not isinstance(actual_date, str) or actual_date[:10] != date):
        raise ResetError("Source processing metadata could not be verified")


def _mark_stopped(graph, list_path, columns, source, reason):
    _mark_source(graph, list_path, columns, source, reason, "No")


def _mark_processed(graph, list_path, columns, source, reason):
    _mark_source(graph, list_path, columns, source, reason, "Yes")


def stage_document(graph, copy_api, audit, site_id, libraries, source_columns,
                   working_columns, rules, lists, source, existing_documents):
    audit_id, reference = audit.start_item(filename=source["name"], source_item_id=source["list_item_id"])
    outcome = None
    try:
        list_path = _check_source(graph, site_id, libraries, source_columns, source)
        decision, reason = folder_decision(rules, source["folders"], lists)
        if decision:
            _mark_stopped(graph, list_path, source_columns, source, reason)
            outcome = "Stopped" if decision == "do_not_share" else "Uncertain"
            result = {"status": "stopped", "reason": reason}
        elif source["list_item_id"] in existing_documents:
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
