"""Save a redacted copy as a new Processing file without replacing an item."""
import json
import urllib.error
import urllib.parse
import urllib.request

from copy_working_item import _NoRedirect, _item, _quick_xor, ensure_folder_path
from extract_content import MAX_BYTES
from prepare_redacted_document import PreparedRedaction
from reset_poc import ResetError, quote
from run_poc import is_review_outcome
from stage_documents import _check_source
from working_metadata import REDACTED_COPY_NOTE, TRANSFORMED_COPY_NOTE, document_source_filepath, set_correlation


class NewFileUpload:
    def __init__(self, graph, site_url):
        self.graph = graph
        site = urllib.parse.urlsplit(site_url)
        if site.scheme != "https" or not site.hostname:
            raise ResetError("Invalid SharePoint site URL")
        self.host = site.hostname.casefold()
        self.opener = urllib.request.build_opener(_NoRedirect())

    def upload(self, drive, parent, name, content):
        if (not isinstance(name, str) or not name or name in {".", ".."}
                or "/" in name or "\\" in name):
            raise ResetError("Output filename is invalid")
        if not isinstance(content, bytes) or not content or len(content) > MAX_BYTES:
            raise ResetError("Output content is empty, invalid or exceeds the size limit")
        path = f"/drives/{quote(drive)}/items/{quote(parent)}:/{quote(name)}:/createUploadSession"
        session = self.graph.request(path, method="POST",
                                     body={"item": {"@microsoft.graph.conflictBehavior": "fail",
                                                    "name": name}})
        url = session.get("uploadUrl")
        if not isinstance(url, str):
            raise ResetError("Upload session did not return a URL")
        parsed = urllib.parse.urlsplit(url)
        try:
            port = parsed.port
        except ValueError as error:
            raise ResetError("Upload session returned an invalid URL") from error
        if (parsed.scheme != "https" or not parsed.hostname
                or parsed.hostname.casefold() != self.host or parsed.username or parsed.password
                or port not in (None, 443) or parsed.fragment):
            raise ResetError("Refusing an untrusted upload session URL")
        request = urllib.request.Request(
            url, data=content, method="PUT",
            headers={"Content-Type": "application/octet-stream",
                     "Content-Length": str(len(content)),
                     "Content-Range": f"bytes 0-{len(content) - 1}/{len(content)}"})
        try:
            with self.opener.open(request, timeout=60) as response:
                if response.status != 201:
                    raise ResetError("New-file upload was not confirmed as created")
                item = json.load(response)
        except urllib.error.HTTPError as error:
            error.close()
            raise ResetError(f"New-file upload failed with HTTP {error.code}") from error
        except (urllib.error.URLError, TimeoutError, ValueError) as error:
            raise ResetError("New-file upload failed or returned invalid data") from error
        if not isinstance(item, dict) or not isinstance(item.get("id"), str) or not item["id"]:
            raise ResetError("New-file upload did not return an item ID")
        return item["id"]


def save_redacted_document(graph, uploader, downloader, audit, site_id, libraries, source_columns,
                           working_columns, source, queued, evaluation, prepared):
    audit_id = queued.get("audit_item_id")
    item_id = queued.get("drive_item_id")
    reference = queued.get("run_reference")
    if (queued.get("status") != "queued_for_ai" or audit_id not in audit.pending
            or audit.pending[audit_id] != source["list_item_id"]
            or not isinstance(reference, str) or not reference
            or not isinstance(prepared, PreparedRedaction)
            or prepared.drive_item_id != item_id
            or prepared.working_etag != evaluation.get("working_etag")
            or evaluation.get("drive_item_id") != item_id
            or evaluation.get("audit_item_id") != audit_id
            or (evaluation.get("outcome") != "ready_after_redaction"
                and not (evaluation.get("outcome") == "ready"
                         and (evaluation.get("remove_word_cid_links") is True
                              or evaluation.get("sanitize_powerpoint") is True))
                and not is_review_outcome(evaluation.get("outcome")))):
        raise ResetError("Prepared redaction does not match the queued item and pending audit")
    _check_source(graph, site_id, libraries, source_columns, source)
    original_drive = libraries["main_server"]["drive_id"]
    queue_drive = libraries["ai_to_review"]["drive_id"]
    processing_drive = libraries["processing"]["drive_id"]
    if len({original_drive, queue_drive, processing_drive}) != 3:
        raise ResetError("Source, AI queue and Processing drives must be distinct")
    original = _item(graph, original_drive, source["drive_item_id"])
    working = _item(graph, queue_drive, item_id)
    parent = working.get("parentReference")
    if (original["eTag"] != source["content_etag"] or working["eTag"] != prepared.working_etag
            or working.get("name") != source["name"] or not isinstance(parent, dict)
            or parent.get("driveId") != queue_drive or not _quick_xor(original)
            or _quick_xor(working) != _quick_xor(original) or working["size"] != original["size"]):
        raise ResetError("Queued copy does not match the assessed source version; reconcile it")
    entry = graph.request(f"/drives/{quote(queue_drive)}/items/{quote(item_id)}"
                          "/listItem?$expand=fields")
    fields = entry.get("fields")
    columns = working_columns["ai_to_review"]
    if (not isinstance(fields, dict) or fields.get(columns["main_server_id"]) != source["list_item_id"]
            or fields.get(columns["source_message_id"]) not in (None, "")):
        raise ResetError("Queued copy source correlation is invalid")

    folder = ensure_folder_path(graph, processing_drive, source["folders"])
    try:
        destination_id = uploader.upload(processing_drive, folder, source["name"], prepared.content)
        note = (TRANSFORMED_COPY_NOTE if evaluation.get("outcome") == "ready"
                else REDACTED_COPY_NOTE)
        set_correlation(graph, site_id, libraries, working_columns, "processing", destination_id,
                        main_server_id=source["list_item_id"],
                        source_filepath=document_source_filepath(source), notes=note)
        destination = _item(graph, processing_drive, destination_id)
        destination_parent = destination.get("parentReference")
        if (destination.get("name") != source["name"] or not isinstance(destination_parent, dict)
                or destination_parent.get("driveId") != processing_drive
                or destination_parent.get("id") != folder or destination["size"] != len(prepared.content)):
            raise ResetError("Saved redacted copy location or size could not be verified")
        if downloader.download(processing_drive, destination_id, len(prepared.content)) != prepared.content:
            raise ResetError("Saved redacted copy content could not be verified")
        if _item(graph, processing_drive, destination_id)["eTag"] != destination["eTag"]:
            raise ResetError("Saved redacted copy changed during verification")
        _check_source(graph, site_id, libraries, source_columns, source)
        if _item(graph, queue_drive, item_id)["eTag"] != prepared.working_etag:
            raise ResetError("Queued copy changed during output save")
        for drive, identity, key in ((queue_drive, item_id, "ai_to_review"),
                                     (processing_drive, destination_id, "processing")):
            current = graph.request(f"/drives/{quote(drive)}/items/{quote(identity)}"
                                    "/listItem?$expand=fields").get("fields")
            names = working_columns[key]
            if (not isinstance(current, dict)
                    or current.get(names["main_server_id"]) != source["list_item_id"]
                    or current.get(names["source_message_id"]) not in (None, "")
                    or (key == "processing" and current.get(names["processing_notes"]) != note)):
                raise ResetError(f"{key} copy source correlation or notes changed")
    except ResetError as error:
        raise ResetError("Redacted output save incomplete; reconcile Processing, AI To Review, "
                         f"source metadata and audit before retrying: {error}") from error
    return {"status": "awaiting_final_verification", "drive_item_id": destination_id,
            "working_etag": destination["eTag"], "audit_item_id": audit_id,
            "run_reference": reference}
