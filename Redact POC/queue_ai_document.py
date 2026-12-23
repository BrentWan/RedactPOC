"""Check a staged working document before placing it in the contextual-AI queue."""
from xml.etree.ElementTree import ParseError

from audit_log import AuditError
from copy_working_item import _item, _quick_xor, copy_item, ensure_folder_path
from extract_content import (FormulaReport, IncompleteContent, MAX_BYTES, excel_ignores_external_links,
                             excel_ignores_formulas,
                             extract_document_for_assessment)
from pdf_document import is_pdf
from powerpoint_document import sanitize_powerpoint_copy
from redact_working_copy import _patterns
from reset_poc import ResetError, quote
from route_held_document import route_held_document
from rules_engine import _norm
from run_poc import content_failure_notes, folder_decision, matched_action
from stage_documents import _check_source, _mark_stopped, _validate_attempt
from working_metadata import AI_QUEUE_NOTE, document_source_filepath, set_correlation, set_document_notes
from word_image_assessment import extract_word_for_assessment
from word_cid_image import remove_cid_image_links


def queue_ai_document(graph, copy_api, downloader, audit, site_id, libraries, source_columns,
                      working_columns, settings, rules, lists, source, staged):
    audit_id = staged.get("audit_item_id")
    if (staged.get("status") != "staged" or audit_id not in audit.pending
            or audit.pending[audit_id] != source["list_item_id"]):
        raise ResetError("A staged document with its pending audit is required")
    item_id = staged.get("drive_item_id")
    if not isinstance(item_id, str) or not item_id:
        raise ResetError("The staged working copy ID is missing")
    reference = staged.get("run_reference")
    _validate_attempt(reference, "Stopped")
    _check_source(graph, site_id, libraries, source_columns, source)
    if folder_decision(rules, source["folders"], lists)[0]:
        raise ResetError("Folder rules do not permit AI staging")
    if not any(_norm(rule.get("Applies to")) == "file or content" for rule in rules):
        raise ResetError("No content rule requires AI assessment")

    original_drive = libraries["main_server"]["drive_id"]
    processing_drive = libraries["processing"]["drive_id"]
    queue_drive = libraries["ai_to_review"]["drive_id"]
    if len({original_drive, processing_drive, queue_drive}) != 3:
        raise ResetError("Source, Processing and AI queue drives must be distinct")
    original = _item(graph, original_drive, source["drive_item_id"])
    working = _item(graph, processing_drive, item_id)
    parent = working.get("parentReference")
    if (original["eTag"] != source["content_etag"]
            or working.get("name") != source["name"]
            or not isinstance(parent, dict) or parent.get("driveId") != processing_drive
            or not _quick_xor(original) or _quick_xor(working) != _quick_xor(original)
            or working["size"] != original["size"]):
        raise ResetError("Working copy does not match the source version; reconcile it")
    entry = graph.request(f"/drives/{quote(processing_drive)}/items/{quote(item_id)}"
                          "/listItem?$expand=fields")
    fields = entry.get("fields")
    columns = working_columns["processing"]
    if (not isinstance(fields, dict) or not isinstance(entry.get("eTag"), str) or not entry["eTag"]
            or fields.get(columns["main_server_id"]) != source["list_item_id"]
            or fields.get(columns["source_message_id"]) not in (None, "")):
        raise ResetError("Processing copy source correlation is invalid")

    formula_report = FormulaReport()
    formula_scope = source["name"].lower().endswith((".xlsx", ".eml", ".msg"))
    try:
        if isinstance(working["size"], bool) or working["size"] < 0:
            raise ResetError("Working copy size is invalid")
        if working["size"] > MAX_BYTES:
            raise IncompleteContent(f"File exceeds the POC size limit "
                                    f"({working['size']} bytes; maximum {MAX_BYTES})")
        if is_pdf(source["name"]):
            # PDF text only becomes available through AI transcription, so the
            # deterministic exact-name stop check runs on the transcription
            # during evaluation instead; rule stops still apply there.
            text = None
        else:
            data = downloader.download(processing_drive, item_id, working["size"])
            if source["name"].lower().endswith(".docx"):
                assessed, _ = remove_cid_image_links(data)
                text, _ = extract_word_for_assessment(assessed)
            else:
                if source["name"].lower().endswith(".pptx"):
                    data, _ = sanitize_powerpoint_copy(data)
                text, _ = extract_document_for_assessment(
                    source["name"], data, settings["email"]["max_embedded_depth"],
                    ignore_formulas=excel_ignores_formulas(settings), formula_report=formula_report,
                    inspect_formulas=excel_ignores_formulas(settings), assessment_images=[],
                    allow_external_links=excel_ignores_external_links(settings))
    except (IncompleteContent, ValueError, ParseError) as error:
        if formula_report.formulas_present:
            audit.record_formula_presence(audit_id, True)
        outcome, reason = "held", content_failure_notes("pre-AI content extraction", error) + "; AI was not called"
    else:
        if formula_scope and formula_report.workbooks:
            audit.record_formula_presence(audit_id, formula_report.presence)
        outcome, reason = "needs_ai", None
        if text is not None:
            for rule in rules:
                if (_norm(rule["Check Type"]) == "person-list lookup"
                        and matched_action(rule) == "stop"):
                    names = lists[_norm(rule["Check Value or Source"])]
                    if any(_patterns([name])[0].search(text) for name in names):
                        outcome = "stopped"
                        reason = f"{rule['Rule Name']}: exact listed name matched; deterministic stop."
                        break

    list_path = _check_source(graph, site_id, libraries, source_columns, source)
    if _item(graph, processing_drive, item_id)["eTag"] != working["eTag"]:
        raise ResetError("Processing copy changed during precheck; reconcile it")
    if outcome in {"held", "stopped"}:
        try:
            set_document_notes(graph, site_id, libraries, working_columns, "processing", item_id,
                               source["list_item_id"], reason, expected_list_etag=entry["eTag"])
            if outcome == "stopped":
                _mark_stopped(graph, list_path, source_columns, source, reason,
                              reference=reference, outcome="Stopped")
                audit.finish_item(audit_id, "Stopped", reason)
        except (AuditError, ResetError) as error:
            raise ResetError("Precheck could not be fully recorded; reconcile Processing, "
                             f"Main Server metadata and the audit before retrying: {error}") from error
        result = {"status": outcome, "reason": reason, "drive_item_id": item_id,
                  "audit_item_id": audit_id, "run_reference": reference}
        if outcome == "held":
            return route_held_document(graph, copy_api, audit, site_id, libraries, source_columns,
                                       working_columns, source, result)
        return result

    folder = ensure_folder_path(graph, queue_drive, source["folders"])
    queue_id = copy_item(graph, copy_api, processing_drive, item_id, working["eTag"],
                         queue_drive, folder, source["name"])
    try:
        set_correlation(graph, site_id, libraries, working_columns, "ai_to_review", queue_id,
                        main_server_id=source["list_item_id"],
                        source_filepath=document_source_filepath(source),
                        notes=AI_QUEUE_NOTE, allow_matching_document=True)
        _check_source(graph, site_id, libraries, source_columns, source)
        queued = _item(graph, queue_drive, queue_id)
        queue_parent = queued.get("parentReference")
        if (queued.get("name") != source["name"] or not isinstance(queue_parent, dict)
                or queue_parent.get("driveId") != queue_drive or queue_parent.get("id") != folder
                or queued["size"] != working["size"] or _quick_xor(queued) != _quick_xor(working)):
            raise ResetError("AI queue copy changed")
        graph.request(f"/drives/{quote(processing_drive)}/items/{quote(item_id)}",
                      method="DELETE", etag=working["eTag"])
    except ResetError as error:
        raise ResetError("AI queue handoff incomplete; reconcile Processing and AI To Review "
                         f"before retrying: {error}") from error
    return {"status": "queued_for_ai", "drive_item_id": queue_id,
            "audit_item_id": audit_id, "run_reference": reference}
