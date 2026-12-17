"""Prepare and verify a redacted AI-queue copy in memory, without writing files."""
import hashlib
from dataclasses import dataclass, field

from copy_working_item import _item, _quick_xor
from extract_content import (IncompleteContent, MAX_BYTES, excel_ignores_formulas,
                             extract_bytes, extract_document_for_assessment)
from pdf_document import is_pdf, redact_pdf
from powerpoint_document import sanitize_powerpoint_copy
from redact_email import redact_email
from redact_working_copy import _patterns, redact
from reset_poc import ResetError, quote
from run_poc import is_review_outcome
from stage_documents import _check_source
from word_image_assessment import extract_word_for_assessment, office_media_bytes, word_media_bytes
from word_cid_image import remove_cid_image_links


@dataclass(frozen=True)
class PreparedRedaction:
    drive_item_id: str
    working_etag: str
    content: bytes = field(repr=False)


def prepare_redacted_document(graph, downloader, audit, site_id, libraries, source_columns,
                              working_columns, settings, source, queued, evaluation):
    audit_id = queued.get("audit_item_id")
    item_id = queued.get("drive_item_id")
    etag = evaluation.get("working_etag")
    names = evaluation.get("names_to_redact")
    remove_cid = evaluation.get("remove_word_cid_links") is True
    remove_printer = evaluation.get("sanitize_powerpoint") is True
    if remove_cid and not source["name"].lower().endswith(".docx"):
        raise ResetError("Word CID link removal requires a Word document")
    if remove_printer and not source["name"].lower().endswith(".pptx"):
        raise ResetError("PowerPoint printer settings removal requires a presentation")
    if (queued.get("status") != "queued_for_ai" or audit_id not in audit.pending
            or audit.pending[audit_id] != source["list_item_id"]
            or evaluation.get("audit_item_id") != audit_id
            or evaluation.get("drive_item_id") != item_id
            or not isinstance(item_id, str) or not item_id
            or not isinstance(etag, str) or not etag
            or not isinstance(names, list) or (not names and not (remove_cid or remove_printer))
            or any(not isinstance(name, str) or not name.strip() for name in names)
            or (evaluation.get("outcome") != "ready_after_redaction"
                and not (evaluation.get("outcome") == "ready" and (remove_cid or remove_printer))
                and not is_review_outcome(evaluation.get("outcome")))):
        raise ResetError("Redaction request does not match the queued item and pending audit")
    _check_source(graph, site_id, libraries, source_columns, source)
    original_drive = libraries["main_server"]["drive_id"]
    queue_drive = libraries["ai_to_review"]["drive_id"]
    if original_drive == queue_drive:
        raise ResetError("Source and AI queue drives must be distinct")
    original = _item(graph, original_drive, source["drive_item_id"])
    working = _item(graph, queue_drive, item_id)
    parent = working.get("parentReference")
    if (original["eTag"] != source["content_etag"] or working["eTag"] != etag
            or working.get("name") != source["name"] or not isinstance(parent, dict)
            or parent.get("driveId") != queue_drive or not _quick_xor(original)
            or _quick_xor(working) != _quick_xor(original) or working["size"] != original["size"]
            or isinstance(working["size"], bool) or working["size"] < 0):
        raise ResetError("Queued copy does not match the assessed source version; reconcile it")
    metadata = graph.request(f"/drives/{quote(queue_drive)}/items/{quote(item_id)}"
                             "/listItem?$expand=fields")
    fields = metadata.get("fields")
    columns = working_columns["ai_to_review"]
    if (not isinstance(fields, dict) or fields.get(columns["main_server_id"]) != source["list_item_id"]
            or fields.get(columns["source_message_id"]) not in (None, "")):
        raise ResetError("Queued copy source correlation is invalid")

    patterns = _patterns(names) if names else []
    if any(pattern.search(part) for pattern in patterns for part in (*source["folders"], source["name"])):
        raise IncompleteContent("A name requiring redaction appears in the source path")
    if working["size"] > MAX_BYTES:
        raise IncompleteContent("File exceeds the POC size limit")
    if is_pdf(source["name"]):
        transcription = evaluation.get("pdf_transcription")
        if not isinstance(transcription, str) or not transcription.strip():
            raise ResetError("The PDF transcription from assessment is required for redaction")
        if any(not pattern.search(transcription) for pattern in patterns):
            raise IncompleteContent("A redaction name is missing from the PDF transcription")
        data = downloader.download(queue_drive, item_id, working["size"])
        if not isinstance(data, bytes) or len(data) != working["size"]:
            raise ResetError("Queued PDF content size changed during redaction")
        output = redact_pdf(data, names)
    else:
        data = downloader.download(queue_drive, item_id, working["size"])
        original_data = data
        if remove_printer:
            digest = evaluation.get("assessed_powerpoint_sha256")
            if not isinstance(digest, str) or hashlib.sha256(data).hexdigest() != digest:
                raise ResetError("PowerPoint assessment does not match the queued content")
            data, removed = sanitize_powerpoint_copy(data)
            if not removed:
                raise ResetError("Assessed PowerPoint printer settings are missing")
        image_digest = evaluation.get("assessed_word_sha256")
        if remove_cid and image_digest is None:
            raise ResetError("Word CID link removal requires a verified image assessment")
        if image_digest is not None:
            if (not source["name"].lower().endswith(".docx") or not isinstance(data, bytes)
                    or not isinstance(image_digest, str)
                    or hashlib.sha256(original_data).hexdigest() != image_digest):
                raise ResetError("Word image assessment does not match the queued content")
            assessed, removed = remove_cid_image_links(data) if remove_cid else (data, 0)
            if remove_cid and not removed:
                raise ResetError("Assessed Word CID links are missing")
            _, original_images = extract_word_for_assessment(assessed)
            if not original_images:
                raise ResetError("The assessed Word images are missing")
            original_media = word_media_bytes(data)
            output = redact(source["name"], assessed, names, allow_word_images=True) if names else assessed
            text, output_images = extract_word_for_assessment(output)
            if output_images != original_images or word_media_bytes(output) != original_media:
                raise IncompleteContent("Word images changed during redaction")
        else:
            image_digest = evaluation.get("assessed_images_sha256")
            if image_digest is not None:
                if (not isinstance(data, bytes) or not isinstance(image_digest, str)
                        or hashlib.sha256(original_data).hexdigest() != image_digest):
                    raise ResetError("Document image assessment does not match the queued content")
                if source["name"].lower().endswith(".eml"):
                    output = redact_email(
                        data, names, source["folders"], settings["email"]["max_embedded_depth"],
                        ignore_excel_formulas=excel_ignores_formulas(settings),
                        assessed_images_sha256=image_digest)
                    text = extract_bytes(
                        source["name"], output, settings["email"]["max_embedded_depth"],
                        ignore_excel_formulas=excel_ignores_formulas(settings), assessment_images=[])
                elif source["name"].lower().endswith((".xlsx", ".pptx")):
                    powerpoint = source["name"].lower().endswith(".pptx")
                    original_images = []
                    extract_document_for_assessment(
                        source["name"], data, ignore_formulas=excel_ignores_formulas(settings),
                        assessment_images=original_images)
                    if not original_images:
                        raise ResetError("The assessed document images are missing")
                    output = redact(
                        source["name"], data, names, allow_excel_images=True,
                        allow_powerpoint_images=powerpoint,
                        ignore_excel_formulas=excel_ignores_formulas(settings)) if names else data
                    output_images = []
                    text, _ = extract_document_for_assessment(
                        source["name"], output, ignore_formulas=excel_ignores_formulas(settings),
                        assessment_images=output_images)
                    if (output_images != original_images
                            or office_media_bytes(output, "ppt" if powerpoint else "xl")
                            != office_media_bytes(data, "ppt" if powerpoint else "xl")):
                        raise IncompleteContent("Document images changed during redaction")
                else:
                    raise IncompleteContent("Image-preserving redaction is not supported for this format")
            elif source["name"].lower().endswith(".xlsx") and excel_ignores_formulas(settings):
                output = redact(source["name"], data, names, ignore_excel_formulas=True)
                text, _ = extract_document_for_assessment(
                    source["name"], output, settings["email"]["max_embedded_depth"], ignore_formulas=True)
            else:
                output = redact(source["name"], data, names) if names else data
                text = extract_bytes(source["name"], output, settings["email"]["max_embedded_depth"])
        if any(pattern.search(text) for pattern in patterns):
            raise IncompleteContent("A name remains in the extracted redacted content")
    _check_source(graph, site_id, libraries, source_columns, source)
    if _item(graph, queue_drive, item_id)["eTag"] != etag:
        raise ResetError("Queued copy changed during redaction; reconcile it")
    return PreparedRedaction(item_id, etag, output)
