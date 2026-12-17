"""Conditionally record source correlation on a development working copy."""
from reset_poc import ResetError, is_working_library, quote


AI_QUEUE_NOTE = "Awaiting contextual AI assessment; not approved for sharing."
REDACTED_COPY_NOTE = "Redacted copy saved; final verification and any required label action pending."
TRANSFORMED_COPY_NOTE = "Transformed copy saved; final verification and any required label action pending."


def document_source_filepath(source):
    parts = ("Main Server", *source["folders"], source["name"])
    if any(not isinstance(part, str) or not part or "/" in part or "\\" in part for part in parts):
        raise ResetError("Document source path is invalid")
    return "/".join(parts)


def set_correlation(graph, site_id, libraries, columns, library_key, drive_item_id,
                    *, main_server_id=None, message_id=None, source_filepath=None, notes,
                    allow_matching_document=False, allow_matching_email=False):
    if not is_working_library(library_key, libraries):
        raise ResetError("Correlation can only be written to a working library")
    document = main_server_id is not None
    email = message_id is not None
    if document == email:
        raise ResetError("Exactly one document or email source identifier is required")
    if document and (isinstance(main_server_id, bool) or not isinstance(main_server_id, int)
                     or not 1 <= main_server_id <= 2 ** 53):
        raise ResetError("Invalid Main Server ID")
    if email and (not isinstance(message_id, str) or not message_id
                  or message_id != message_id.strip()):
        raise ResetError("Invalid Source Message ID")
    if document and (not isinstance(source_filepath, str)
                     or not source_filepath.startswith("Main Server/")):
        raise ResetError("Document source filepath is required")
    if email and source_filepath is not None:
        raise ResetError("Email source filepath must be blank")
    if not isinstance(notes, str) or not notes.strip():
        raise ResetError("Processing Notes are required")
    library = libraries[library_key]
    drive = quote(library["drive_id"])
    item = graph.request(f"/drives/{drive}/items/{quote(drive_item_id)}/listItem?$expand=fields")
    fields = item.get("fields")
    item_id = item.get("id")
    etag = item.get("eTag")
    if not isinstance(fields, dict) or not item_id or not etag:
        raise ResetError("Working copy metadata is incomplete; reconcile the copy")
    names = columns[library_key]
    current_doc = fields.get(names["main_server_id"])
    current_email = fields.get(names["source_message_id"])
    current_path = fields.get(names["source_filepath"])
    if current_path not in (None, "", source_filepath):
        raise ResetError("Working copy has a conflicting source filepath; reconcile before updating")
    if current_doc is not None or current_email not in (None, ""):
        same_document = (allow_matching_document and document and not isinstance(current_doc, bool)
                         and isinstance(current_doc, (int, float)) and current_doc == main_server_id
                         and current_email in (None, ""))
        same_email = (allow_matching_email and email and current_doc is None
                      and isinstance(current_email, str) and current_email == message_id)
        if not (same_document or same_email):
            raise ResetError("Working copy already has source correlation; reconcile before updating")
    values = {names["processing_notes"]: notes,
              names["main_server_id" if document else "source_message_id"]:
                  main_server_id if document else message_id}
    if document:
        values[names["source_filepath"]] = source_filepath
    path = (f"/sites/{site_id}/lists/{quote(library['list_id'])}"
            f"/items/{quote(item_id)}/fields")
    graph.request(path, method="PATCH", body=values, etag=etag)
    actual = graph.request(path)
    if any(actual.get(key) != value for key, value in values.items()):
        raise ResetError(f"Working copy {drive_item_id} correlation could not be verified")
    if document and actual.get(names["source_message_id"]) not in (None, ""):
        raise ResetError(f"Working copy {drive_item_id} has conflicting email correlation")
    if email and actual.get(names["main_server_id"]) is not None:
        raise ResetError(f"Working copy {drive_item_id} has conflicting document correlation")


def set_document_notes(graph, site_id, libraries, columns, library_key, drive_item_id,
                       main_server_id, notes, *, expected_list_etag):
    if not is_working_library(library_key, libraries):
        raise ResetError("Notes can only be written to a working library")
    if not isinstance(notes, str) or not notes.strip():
        raise ResetError("Processing Notes are required")
    library = libraries[library_key]
    item = graph.request(f"/drives/{quote(library['drive_id'])}/items/{quote(drive_item_id)}"
                         "/listItem?$expand=fields")
    fields = item.get("fields")
    names = columns[library_key]
    if (not isinstance(fields, dict) or not item.get("id")
            or not isinstance(expected_list_etag, str) or not expected_list_etag
            or item.get("eTag") != expected_list_etag
            or fields.get(names["main_server_id"]) != main_server_id
            or fields.get(names["source_message_id"]) not in (None, "")):
        raise ResetError("Working copy metadata version or document correlation is invalid")
    path = (f"/sites/{site_id}/lists/{quote(library['list_id'])}"
            f"/items/{quote(item['id'])}/fields")
    graph.request(path, method="PATCH", body={names["processing_notes"]: notes}, etag=expected_list_etag)
    actual = graph.request(path)
    if (actual.get(names["processing_notes"]) != notes
            or actual.get(names["main_server_id"]) != main_server_id
            or actual.get(names["source_message_id"]) not in (None, "")):
        raise ResetError("Working copy notes or document correlation could not be verified")
