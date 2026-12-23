"""Provisional content evaluation of one queued document; no files are modified."""
import hashlib
import urllib.error
import urllib.parse
import urllib.request
from xml.etree.ElementTree import ParseError

from copy_working_item import _NoRedirect, _item, _quick_xor
from estimate_ai_cost import CostError, estimate_ai_cost, pricing_for
from extract_content import (FormulaReport, IncompleteContent, MAX_BYTES, excel_ignores_external_links,
                             excel_ignores_formulas,
                             extract_document_for_assessment)
from http_retry import open_with_429_retry
from pdf_document import classify_pdf, is_pdf
from powerpoint_document import sanitize_powerpoint_copy
from reset_poc import ResetError, quote
from rules_engine import _norm
from run_poc import (PocError, classify, content_failure_notes, decide_content, folder_decision, medical_uncertainty_notes,
                     person_match_notes, recheck_medical_identity, recheck_person_matches)
from stage_documents import _check_source
from word_image_assessment import classify_word_images, extract_word_for_assessment
from word_cid_image import remove_cid_image_links
from word_name_context import validate_word_name_context, word_name_candidates


RETRYABLE_VALIDATION_ERRORS = {
    "Model reported both complete and unresolved person matching":
        "contradictory person-match diagnostics",
    "Model medical uncertainty diagnostic is invalid: unexpected scope medical_status":
        "unexpected medical-status uncertainty scope",
    "Model primary subject is missing for a listed person":
        "listed primary subject missing from model assessment",
}


class WorkingDownload:
    def __init__(self, graph, site_url):
        self.graph = graph
        site = urllib.parse.urlsplit(site_url)
        if site.scheme != "https" or not site.hostname:
            raise ResetError("Invalid SharePoint site URL")
        self.host = site.hostname.casefold()
        self.opener = urllib.request.build_opener(_NoRedirect())

    def download(self, drive, item_id, expected_size):
        item = self.graph.request(f"/drives/{quote(drive)}/items/{quote(item_id)}")
        url = item.get("@microsoft.graph.downloadUrl")
        if item.get("id") != item_id or not isinstance(url, str):
            raise ResetError("Working copy download URL is unavailable")
        parsed = urllib.parse.urlsplit(url)
        try:
            port = parsed.port
        except ValueError as error:
            raise ResetError("Working copy download URL is invalid") from error
        if (parsed.scheme != "https" or not parsed.hostname
                or parsed.hostname.casefold() != self.host or parsed.username or parsed.password
                or port not in (None, 443) or parsed.fragment):
            raise ResetError("Refusing an untrusted working copy download URL")
        try:
            with open_with_429_retry(lambda: self.opener.open(url, timeout=60)) as response:
                data = response.read(MAX_BYTES + 1)
        except urllib.error.HTTPError as error:
            error.close()
            raise ResetError(f"Working copy download failed with HTTP {error.code}") from error
        except (urllib.error.URLError, TimeoutError) as error:
            raise ResetError("Working copy download failed or timed out") from error
        if len(data) > MAX_BYTES or len(data) != expected_size:
            raise ResetError("Working copy download size could not be verified")
        return data


def evaluate_staged_document(graph, downloader, audit, site_id, libraries, source_columns,
                             working_columns, settings, rules, lists, source, staged):
    audit_id = staged.get("audit_item_id")
    if (staged.get("status") != "queued_for_ai" or audit_id not in audit.pending
            or audit.pending[audit_id] != source["list_item_id"]):
        raise ResetError("An AI-queued document with its pending audit is required")
    item_id = staged.get("drive_item_id")
    if not isinstance(item_id, str) or not item_id:
        raise ResetError("The staged working copy ID is missing")
    _check_source(graph, site_id, libraries, source_columns, source)
    decision, _ = folder_decision(rules, source["folders"], lists)
    if decision:
        raise ResetError("Folder rules no longer permit content evaluation")
    source_drive = libraries["main_server"]["drive_id"]
    working_drive = libraries["ai_to_review"]["drive_id"]
    if source_drive == working_drive:
        raise ResetError("Source and AI queue drives must be distinct")
    original = _item(graph, source_drive, source["drive_item_id"])
    working = _item(graph, working_drive, item_id)
    parent = working.get("parentReference")
    if (original["eTag"] != source["content_etag"] or working.get("name") != source["name"]
            or not isinstance(parent, dict) or parent.get("driveId") != working_drive
            or not _quick_xor(original) or _quick_xor(working) != _quick_xor(original)
            or isinstance(working["size"], bool) or working["size"] < 0
            or working["size"] != original["size"]):
        raise ResetError("Working copy does not match the source version; reconcile it")
    metadata = graph.request(f"/drives/{quote(working_drive)}/items/{quote(item_id)}"
                             "/listItem?$expand=fields")
    fields = metadata.get("fields")
    columns = working_columns["ai_to_review"]
    if (not isinstance(fields, dict) or fields.get(columns["main_server_id"]) != source["list_item_id"]
            or fields.get(columns["source_message_id"]) not in (None, "")):
        raise ResetError("Working copy source correlation is invalid")

    transcription = None
    assessment = None
    unverified_formulas = False
    formula_report = FormulaReport()
    formula_scope = source["name"].lower().endswith((".xlsx", ".eml", ".msg"))
    document_images_clear = None
    cid_links_removed = 0
    printer_settings_removed = 0
    validation_retry_reason = None

    def classify_with_validation_retry(operation):
        nonlocal validation_retry_reason
        try:
            return operation()
        except PocError as error:
            retry_reason = RETRYABLE_VALIDATION_ERRORS.get(str(error))
            if (retry_reason is None or validation_retry_reason is not None
                    or audit.is_ai_cost_unknown(audit_id)):
                raise
            audit.begin_ai_recheck(audit_id)
            validation_retry_reason = retry_reason
            return operation()

    if working["size"] > MAX_BYTES:
        outcome, names, reason = "uncertain", [], (
            f"File exceeds the POC size limit ({working['size']} bytes; maximum {MAX_BYTES}); "
            "AI was not called")
    else:
        data = downloader.download(working_drive, item_id, working["size"])
        stage = "content extraction"
        def begin_person_recheck():
            nonlocal stage
            stage = "AI person-match recheck"
            audit.begin_ai_recheck(audit_id)

        try:
            content_rules = [rule for rule in rules if _norm(rule["Applies to"]) == "file or content"]
            record_rejected = lambda error: audit.record_person_diagnostic(audit_id, person_match_notes(error))
            if is_pdf(source["name"]):
                if not content_rules:
                    # PDF content is only read through the model; without an
                    # active content rule nothing requires that read, so hold.
                    raise IncompleteContent("PDF content requires an active content rule")
                stage = "AI cost configuration"
                pricing = pricing_for(settings)
                audit.begin_ai_request(audit_id)
                record_usage = lambda usage, model: audit.record_ai_cost(
                    audit_id, estimate_ai_cost(pricing, usage, model))
                record_confidence = lambda value: audit.record_ai_confidence(audit_id, value)
                stage = "AI PDF assessment"
                facts, transcription = recheck_person_matches(
                    lambda candidates: classify_with_validation_retry(
                        lambda: classify_pdf(
                            settings, rules, lists, data, on_usage=record_usage,
                            on_confidence=record_confidence,
                            **({"recheck_people": candidates} if candidates is not None else {}))),
                    begin_person_recheck, record_rejected)
                assessment = facts["existing_assessment"]
                stage = "AI medical identity recheck"
                facts = recheck_medical_identity(
                    settings, rules, lists, transcription, facts,
                    on_retry=lambda: audit.begin_ai_recheck(audit_id), on_usage=record_usage,
                    on_confidence=record_confidence, pdf_data=data)
                stage = "AI usage and cost validation"
                if audit.is_ai_cost_unknown(audit_id):
                    raise CostError("Model token usage was not recorded; AI cost unknown")
                stage = "rule evaluation"
                outcome, names, trail = decide_content(rules, lists, facts)
                reason = "; ".join(trail)
            elif content_rules:
                context = None
                signature_context = []
                images = []
                if source["name"].lower().endswith(".docx"):
                    stage = "Word shape, image and text extraction"
                    assessed, cid_links_removed = remove_cid_image_links(data)
                    text, images, signature_context = extract_word_for_assessment(
                        assessed, include_image_context=True)
                    candidates, paragraphs = word_name_candidates(assessed, rules, lists)
                    if candidates:
                        context = {"candidates": candidates, "paragraphs": paragraphs}
                else:
                    stage = "document text, formula and image extraction"
                    if source["name"].lower().endswith(".pptx"):
                        assessed, printer_settings_removed = sanitize_powerpoint_copy(data)
                    else:
                        assessed = data
                    text, unverified_formulas = extract_document_for_assessment(
                        source["name"], assessed, settings["email"]["max_embedded_depth"],
                        ignore_formulas=excel_ignores_formulas(settings), formula_report=formula_report,
                        inspect_formulas=excel_ignores_formulas(settings), assessment_images=images,
                        allow_external_links=excel_ignores_external_links(settings))
                if formula_scope and formula_report.workbooks:
                    audit.record_formula_presence(audit_id, formula_report.presence)
                formula_options = ({"formula_uncertainty_allowed": True}
                                   if formula_report.formulas_present and excel_ignores_formulas(settings) else {})
                stage = "AI cost configuration"
                pricing = pricing_for(settings)
                audit.begin_ai_request(audit_id)
                record_usage = lambda usage, model: audit.record_ai_cost(
                    audit_id, estimate_ai_cost(pricing, usage, model))
                record_confidence = lambda value: audit.record_ai_confidence(audit_id, value)
                stage = "AI text and image assessment" if images else "AI text assessment"
                if images:
                    image_options = ({"signature_context": signature_context}
                                     if any(signature_context) else {})
                    if context is not None:
                        facts, document_images_clear, assessments = recheck_person_matches(
                            lambda candidates: classify_with_validation_retry(
                                lambda: classify_word_images(
                                    settings, rules, lists, text, images, on_usage=record_usage,
                                    on_confidence=record_confidence, word_name_context=context,
                                    **image_options,
                                    **({"recheck_people": candidates} if candidates is not None else {}))),
                            begin_person_recheck, record_rejected)
                    else:
                        facts, document_images_clear = recheck_person_matches(
                            lambda candidates: classify_with_validation_retry(
                                lambda: classify_word_images(
                                    settings, rules, lists, text, images, on_usage=record_usage,
                                    on_confidence=record_confidence,
                                    **image_options, **formula_options,
                                    **({"recheck_people": candidates} if candidates is not None else {}))),
                            begin_person_recheck, record_rejected)
                elif context is not None:
                    facts, assessments = recheck_person_matches(
                        lambda candidates: classify_with_validation_retry(
                            lambda: classify(
                                settings, rules, lists, text, on_usage=record_usage,
                                on_confidence=record_confidence, word_name_context=context,
                                **formula_options,
                                **({"recheck_people": candidates} if candidates is not None else {}))),
                        begin_person_recheck, record_rejected)
                else:
                    facts = recheck_person_matches(
                        lambda candidates: classify_with_validation_retry(
                            lambda: classify(
                                settings, rules, lists, text, on_usage=record_usage,
                                on_confidence=record_confidence, **formula_options,
                                **({"recheck_people": candidates} if candidates is not None else {}))),
                        begin_person_recheck, record_rejected)
                assessment = facts["existing_assessment"]
                stage = "AI medical identity recheck"
                facts = recheck_medical_identity(
                    settings, rules, lists, text, facts,
                    on_retry=lambda: audit.begin_ai_recheck(audit_id), on_usage=record_usage,
                    on_confidence=record_confidence, images=images)
                stage = "AI usage and cost validation"
                if audit.is_ai_cost_unknown(audit_id):
                    raise CostError("Model token usage was not recorded; AI cost unknown")
                stage = "rule evaluation"
                outcome, names, trail = decide_content(
                    rules, lists, facts, medical_assessment_incomplete=(
                        unverified_formulas and not excel_ignores_formulas(settings)))
                reason = "; ".join(trail)
                if context is not None and outcome != "do_not_share":
                    stage = "contextual Word first-name validation"
                    try:
                        names = sorted(set(names) | set(validate_word_name_context(
                            candidates, assessments, names)))
                    except IncompleteContent:
                        audit.invalidate_ai_confidence(audit_id)
                        raise
            else:
                _, unverified_formulas = extract_document_for_assessment(
                    source["name"], data, settings["email"]["max_embedded_depth"],
                    ignore_formulas=excel_ignores_formulas(settings), formula_report=formula_report,
                    inspect_formulas=excel_ignores_formulas(settings),
                    allow_external_links=excel_ignores_external_links(settings))
                if formula_scope and formula_report.workbooks:
                    audit.record_formula_presence(audit_id, formula_report.presence)
                outcome, names, reason = "ready", [], "No active content rules"
        except (IncompleteContent, PocError, CostError, ValueError, ParseError) as error:
            if formula_report.formulas_present:
                audit.record_formula_presence(audit_id, True)
            outcome, names, reason = "uncertain", [], content_failure_notes(stage, error)
            if isinstance(error, PocError):
                audit.invalidate_ai_confidence(audit_id)
                assessment = getattr(error, "existing_assessment", assessment)
                diagnostic = medical_uncertainty_notes(
                    {"medical_uncertainties": getattr(error, "medical_uncertainties", [])})
                if diagnostic:
                    reason += "; " + diagnostic
            transcription = None
            if audit.is_ai_cost_unknown(audit_id) and "cost unknown" not in reason:
                reason += "; estimated AI cost unknown"

    if validation_retry_reason:
        reason += f"; one bounded AI validation retry attempted: {validation_retry_reason}"

    if unverified_formulas:
        if excel_ignores_formulas(settings):
            reason += ("; formula expressions and saved results were assessed when available; "
                       "other formulas and cached results may remain unredacted, stale or missing")
        else:
            if outcome != "do_not_share":
                outcome = "uncertain"
            reason += "; workbook formula results could not be verified; analysis is incomplete"
    if document_images_clear is False:
        if outcome != "do_not_share":
            outcome = "uncertain"
        reason += "; image content is sensitive or could not be verified"
        if facts.get("image_review_note"):
            reason += "; " + facts["image_review_note"]
    if formula_report.external_links_present:
        status = "included in content assessment" if assessment is not None else "not fully assessed"
        reason += ("; external workbook link was not followed; cached linked data was " + status
                   + "; cached values may be stale or missing; future linked changes were not assessed")

    _check_source(graph, site_id, libraries, source_columns, source)
    if _item(graph, working_drive, item_id)["eTag"] != working["eTag"]:
        raise ResetError("Working copy changed during evaluation; reconcile it")
    result = {"outcome": outcome, "names_to_redact": names, "reason": reason,
              "working_etag": working["eTag"], "drive_item_id": item_id,
              "audit_item_id": staged["audit_item_id"]}
    if assessment is not None:
        result["existing_assessment"] = assessment
    if transcription is not None:
        result["pdf_transcription"] = transcription
    if document_images_clear is True:
        key = ("assessed_word_sha256" if source["name"].lower().endswith(".docx")
               else "assessed_images_sha256")
        result[key] = hashlib.sha256(data).hexdigest()
        if cid_links_removed:
            result["remove_word_cid_links"] = True
    if printer_settings_removed:
        result["sanitize_powerpoint"] = True
        result["assessed_powerpoint_sha256"] = hashlib.sha256(data).hexdigest()
        result["reason"] += "; printer settings or cached thumbnails will be removed from the processed copy"
    return result
