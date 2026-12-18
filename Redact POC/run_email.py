"""Preview or process one explicitly selected development mailbox message."""
import argparse
import hashlib
import sys
import urllib.error
import urllib.request
from contextlib import contextmanager, nullcontext
from xml.etree.ElementTree import ParseError

from audit_log import AuditError, AuditLog
from connected_sources import has_redact_category, messages
from copy_working_item import CopyApi, _NoRedirect, _item, copy_item, ensure_folder_path
from estimate_ai_cost import CostError, estimate_ai_cost, pricing_for
from evaluate_staged_document import WorkingDownload
from extract_content import FormulaReport, IncompleteContent, MAX_BYTES, excel_ignores_formulas, extract_bytes
from http_retry import open_with_429_retry
from redact_email import redact_email
from redact_working_copy import _patterns
from reset_poc import CATEGORY, PROCESSING_CATEGORY, Graph, ResetError, quote, resolve_libraries
from rules_engine import _norm
from run_document import LocalRunLock
from run_poc import (PocError, classify, content_failure_notes, decide_content, existing_notes, folder_decision, is_review_outcome,
                     matched_action, medical_uncertainty_notes, person_match_notes, recheck_medical_identity,
                     recheck_person_matches, snapshot)
from save_redacted_document import NewFileUpload
from sensitivity_label_check import label_checks_disabled
from sharepoint_reader import GRAPH, Reader, SharePointError, get_token, load_env_file, load_settings
from working_inventory import working_columns
from working_metadata import AI_QUEUE_NOTE, REDACTED_COPY_NOTE, set_correlation
from word_image_assessment import classify_word_images


class MailMime:
    def __init__(self, graph, settings):
        self.headers = graph.headers
        self.base = f"{GRAPH}/users/{quote(settings['email']['shared_mailbox'])}"
        self.opener = urllib.request.build_opener(_NoRedirect())

    def download(self, message_id):
        request = urllib.request.Request(f"{self.base}/messages/{quote(message_id)}/$value",
                                         headers=self.headers)
        try:
            with open_with_429_retry(lambda: self.opener.open(request, timeout=60)) as response:
                data = response.read(MAX_BYTES + 1)
        except urllib.error.HTTPError as error:
            error.close()
            raise ResetError(f"Mailbox MIME download failed with HTTP {error.code}") from error
        except (urllib.error.URLError, TimeoutError) as error:
            raise ResetError("Mailbox MIME download failed or timed out") from error
        if not data or len(data) > MAX_BYTES:
            raise IncompleteContent("Mailbox MIME is empty or exceeds the POC size limit")
        return data


def check_message(graph, settings, source):
    base = f"/users/{quote(settings['email']['shared_mailbox'])}"
    path = (f"{base}/messages/{quote(source['message_id'])}"
            "?$select=id,changeKey,parentFolderId,categories")
    item = graph.request(path)
    categories = item.get("categories")
    if (item.get("id") != source["message_id"] or item.get("changeKey") != source["change_key"]
            or item.get("parentFolderId") != source["folder_id"] or not isinstance(categories, list)
            or not all(isinstance(category, str) for category in categories)
            or any(category.casefold() == CATEGORY.casefold() for category in categories)):
        raise ResetError("Mailbox message identity, folder, version or category changed; reconcile")


def mark_email_processing(graph, settings, source):
    base = f"/users/{quote(settings['email']['shared_mailbox'])}"
    path = f"{base}/messages/{quote(source['message_id'])}"
    selection = "?$select=id,changeKey,parentFolderId,categories"
    item = graph.request(path + selection)
    categories = item.get("categories")
    etag = item.get("@odata.etag")
    if (item.get("id") != source["message_id"] or item.get("changeKey") != source["change_key"]
            or item.get("parentFolderId") != source["folder_id"]
            or not isinstance(categories, list) or not all(isinstance(value, str) for value in categories)
            or has_redact_category(categories)
            or not isinstance(etag, str) or not etag):
        raise ResetError("Mailbox message changed or cannot be version-checked; reconcile")
    expected = [*categories, PROCESSING_CATEGORY]
    try:
        graph.request(path, method="PATCH", body={"categories": expected}, etag=etag)
        updated = graph.request(path + selection)
    except ResetError as error:
        raise ResetError("Mailbox category update incomplete; reconcile before retrying") from error
    change_key = updated.get("changeKey")
    if (updated.get("id") != source["message_id"]
            or updated.get("parentFolderId") != source["folder_id"]
            or updated.get("categories") != expected
            or not isinstance(change_key, str) or not change_key):
        raise ResetError("Mailbox category update could not be verified; reconcile before retrying")
    return {**source, "change_key": change_key}


def mark_email_processed(graph, settings, source):
    base = f"/users/{quote(settings['email']['shared_mailbox'])}"
    path = f"{base}/messages/{quote(source['message_id'])}"
    selection = "?$select=id,changeKey,parentFolderId,categories"
    item = graph.request(path + selection)
    categories = item.get("categories")
    etag = item.get("@odata.etag")
    if (item.get("id") != source["message_id"] or item.get("changeKey") != source["change_key"]
            or item.get("parentFolderId") != source["folder_id"]
            or not isinstance(categories, list) or not all(isinstance(value, str) for value in categories)
            or sum(value.casefold() == PROCESSING_CATEGORY.casefold() for value in categories) != 1
            or any(value.casefold() == CATEGORY.casefold() for value in categories)
            or not isinstance(etag, str) or not etag):
        raise ResetError("Mailbox message changed or processing category is missing; reconcile")
    expected = [value for value in categories if value.casefold() != PROCESSING_CATEGORY.casefold()]
    expected.append(CATEGORY)
    try:
        graph.request(path, method="PATCH", body={"categories": expected}, etag=etag)
        updated = graph.request(path + selection)
    except ResetError as error:
        raise ResetError("Completed mailbox category update incomplete; reconcile") from error
    if (updated.get("id") != source["message_id"]
            or updated.get("parentFolderId") != source["folder_id"]
            or updated.get("categories") != expected
            or not isinstance(updated.get("changeKey"), str) or not updated["changeKey"]):
        raise ResetError("Completed mailbox category update could not be verified; reconcile")


def checked_copy(graph, downloader, libraries, columns, key, item_id, message_id, name, content, parent):
    drive = libraries[key]["drive_id"]
    item = _item(graph, drive, item_id)
    location = item.get("parentReference")
    fields = graph.request(f"/drives/{quote(drive)}/items/{quote(item_id)}"
                           "/listItem?$expand=fields").get("fields")
    names = columns[key]
    if (item.get("name") != name or not isinstance(location, dict)
            or location.get("driveId") != drive or location.get("id") != parent
            or item["size"] != len(content) or not isinstance(fields, dict)
            or fields.get(names["main_server_id"]) is not None
            or fields.get(names["source_message_id"]) != message_id
            or downloader.download(drive, item_id, len(content)) != content
            or _item(graph, drive, item_id)["eTag"] != item["eTag"]):
        raise ResetError(f"{key} email copy identity, correlation, contents or version is invalid")
    return item["eTag"]


def move_email_copy(graph, copy_api, downloader, site_id, libraries, columns, settings,
                    source, item_id, origin, destination, name, content, etag, note):
    origin_drive = libraries[origin]["drive_id"]
    destination_drive = libraries[destination]["drive_id"]
    if origin_drive == destination_drive:
        raise ResetError("Email working libraries must use different drives")
    parent = ensure_folder_path(graph, destination_drive, source["folders"])
    try:
        destination_id = copy_item(graph, copy_api, origin_drive, item_id, etag,
                                   destination_drive, parent, name)
        set_correlation(graph, site_id, libraries, columns, destination, destination_id,
                        message_id=source["message_id"], notes=note, allow_matching_email=True)
        destination_etag = checked_copy(graph, downloader, libraries, columns, destination,
                                        destination_id, source["message_id"], name, content, parent)
        check_message(graph, settings, source)
        graph.request(f"/drives/{quote(origin_drive)}/items/{quote(item_id)}",
                      method="DELETE", etag=etag)
    except ResetError as error:
        raise ResetError(f"Email handoff from {origin} to {destination} is incomplete; "
                         f"reconcile both copies and the audit: {error}") from error
    return destination_id, destination_etag


def save_redacted_email(graph, downloader, uploader, site_id, libraries, columns, settings,
                        source, queue_id, queue_etag, name, original, redacted):
    queue_drive = libraries["ai_to_review"]["drive_id"]
    processing_drive = libraries["processing"]["drive_id"]
    if queue_drive == processing_drive:
        raise ResetError("Email working libraries must use different drives")
    check_message(graph, settings, source)
    queue = _item(graph, queue_drive, queue_id)
    parent = queue.get("parentReference")
    if (not isinstance(parent, dict) or not parent.get("id")
            or checked_copy(graph, downloader, libraries, columns, "ai_to_review",
                            queue_id, source["message_id"], name, original, parent["id"]) != queue_etag):
        raise ResetError("Email queue copy changed before redaction; reconcile")
    folder = ensure_folder_path(graph, processing_drive, source["folders"])
    try:
        destination_id = uploader.upload(processing_drive, folder, name, redacted)
        set_correlation(graph, site_id, libraries, columns, "processing", destination_id,
                        message_id=source["message_id"], notes=REDACTED_COPY_NOTE)
        destination_etag = checked_copy(graph, downloader, libraries, columns, "processing", destination_id,
                                        source["message_id"], name, redacted, folder)
        check_message(graph, settings, source)
        if _item(graph, queue_drive, queue_id)["eTag"] != queue_etag:
            raise ResetError("Email queue copy changed while saving redaction")
    except ResetError as error:
        raise ResetError(f"Redacted email save incomplete; reconcile both copies and audit: {error}") from error
    return destination_id, destination_etag


def complete_email(graph, copy_api, downloader, audit, site_id, libraries, columns, settings,
                   source, audit_id, reference, queue_id, queue_etag, name, original, output,
                   reason, *, output_id=None, output_etag=None, destination="processed"):
    if not label_checks_disabled(settings.get("label_policy")):
        raise ResetError("Email completion requires the explicit POC label-check policy")
    if audit_id not in audit.pending or audit.pending[audit_id] is not None:
        raise ResetError("Email completion requires its pending audit")
    if audit.is_ai_cost_unknown(audit_id):
        reason = "AI cost is unknown; reconcile the audit before completing the handoff."
        audit.note_pending(audit_id, reason)
        return {"status": "awaiting_cost_reconciliation", "run_reference": reference}
    if destination != "processed" and not is_review_outcome(destination):
        raise ResetError("Email completion destination is invalid")
    if destination not in libraries:
        raise ResetError("Email completion destination is unavailable")
    redacted = output_id is not None
    if not redacted and (output != original or output_etag is not None):
        raise ResetError("Unredacted email output does not match the assessed copy")
    note = (reason or "Assessment complete") + "; label preservation not checked (POC)."
    if destination != "processed":
        note += " Human review required."
    try:
        check_message(graph, settings, source)
        queue_drive = libraries["ai_to_review"]["drive_id"]
        queue = _item(graph, queue_drive, queue_id)
        parent = queue.get("parentReference")
        if (not isinstance(parent, dict) or not parent.get("id")
                or checked_copy(graph, downloader, libraries, columns, "ai_to_review", queue_id,
                                source["message_id"], name, original, parent["id"]) != queue_etag):
            raise ResetError("Assessed email copy changed; reconcile")
        if redacted:
            processing_drive = libraries["processing"]["drive_id"]
            saved = _item(graph, processing_drive, output_id)
            saved_parent = saved.get("parentReference")
            if (not isinstance(output_etag, str) or not output_etag
                    or not isinstance(saved_parent, dict) or not saved_parent.get("id")
                    or checked_copy(graph, downloader, libraries, columns, "processing", output_id,
                                    source["message_id"], name, output, saved_parent["id"]) != output_etag):
                raise ResetError("Redacted email copy changed; reconcile")
            origin, item_id, etag = "processing", output_id, output_etag
        else:
            origin, item_id, etag = "ai_to_review", queue_id, queue_etag
        destination_id, _ = move_email_copy(
            graph, copy_api, downloader, site_id, libraries, columns, settings, source,
            item_id, origin, destination, name, output, etag, note)
        if redacted:
            check_message(graph, settings, source)
            if checked_copy(graph, downloader, libraries, columns, "ai_to_review", queue_id,
                            source["message_id"], name, original, parent["id"]) != queue_etag:
                raise ResetError("Assessed email copy changed during handoff")
            graph.request(f"/drives/{quote(queue_drive)}/items/{quote(queue_id)}",
                          method="DELETE", etag=queue_etag)
        if destination == "processed":
            mark_email_processed(graph, settings, source)
        audit.finish_item(audit_id, "Success" if destination == "processed" else "To Be Checked", note)
    except (ResetError, AuditError) as error:
        raise ResetError("Email completion incomplete; reconcile the mailbox, working copies, "
                         f"destination and audit before retrying: {error}") from error
    return {"status": "success" if destination == "processed" else "to_be_checked",
            "run_reference": reference, "drive_item_id": destination_id}


@contextmanager
def _email_phase(audit, audit_id, phase):
    audit.note_pending(audit_id, f"Email phase: {phase}.")
    try:
        yield
    except ResetError as error:
        audit.note_pending(
            audit_id, f"Email phase failed: {phase}. {error}; reconcile before retrying.")
        raise


def process_email(graph, copy_api, downloader, uploader, mime, audit, site_id, libraries,
                  columns, settings, rules, lists, source):
    message_id = source["message_id"]
    audit_id, reference = audit.start_item(message_id=message_id, retry_email=True)
    with _email_phase(audit, audit_id, "verify mailbox source"):
        check_message(graph, settings, source)
    with _email_phase(audit, audit_id, "mailbox category update"):
        source = mark_email_processing(graph, settings, source)
    decision, reason = folder_decision(rules, source["folders"], lists)
    if decision:
        audit.note_pending(audit_id, f"{reason}; final email outcome remains pending.")
        return {"status": "awaiting_mailbox_update", "run_reference": reference}
    try:
        with _email_phase(audit, audit_id, "download mailbox MIME"):
            content = mime.download(message_id)
    except IncompleteContent as error:
        audit.note_pending(audit_id, f"Email held: {error}")
        return {"status": "awaiting_email_review", "run_reference": reference}
    with _email_phase(audit, audit_id, "verify mailbox after download"):
        check_message(graph, settings, source)
    name = hashlib.sha256(message_id.encode("utf-8")).hexdigest() + "_" + reference + ".eml"
    drive = libraries["processing"]["drive_id"]
    with _email_phase(audit, audit_id, "resolve Processing folder"):
        parent = ensure_folder_path(graph, drive, source["folders"])
    with _email_phase(audit, audit_id, "upload Processing copy"):
        item_id = uploader.upload(drive, parent, name, content)
    with _email_phase(audit, audit_id, "record Processing correlation"):
        set_correlation(graph, site_id, libraries, columns, "processing", item_id,
                        message_id=message_id, notes="Email staged; assessment and label verification pending.")
    with _email_phase(audit, audit_id, "verify Processing copy"):
        etag = checked_copy(graph, downloader, libraries, columns, "processing", item_id,
                            message_id, name, content, parent)
    with _email_phase(audit, audit_id, "verify mailbox after staging"):
        check_message(graph, settings, source)
    formula_report = FormulaReport()
    ignore_formulas = excel_ignores_formulas(settings)
    images = []
    try:
        with _email_phase(audit, audit_id, "extract staged email"):
            text = extract_bytes(name, content, settings["email"]["max_embedded_depth"],
                                 formula_report=formula_report, inspect_formulas=ignore_formulas,
                                 assessment_images=images)
    except (IncompleteContent, ValueError, UnicodeError, LookupError, ParseError) as error:
        if formula_report.formulas_present:
            audit.record_formula_presence(audit_id, True)
        reason = content_failure_notes("email body and attachment extraction", error) + "; AI was not called"
        check_message(graph, settings, source)
        if _item(graph, drive, item_id)["eTag"] != etag:
            raise ResetError("Staged email changed during extraction; reconcile")
        with _email_phase(audit, audit_id, "route unreadable email to Uncertain"):
            move_email_copy(graph, copy_api, downloader, site_id, libraries, columns, settings,
                            source, item_id, "processing", "uncertain", name, content, etag, reason)
        audit.finish_item(audit_id, "Uncertain", reason)
        return {"status": "uncertain", "run_reference": reference}
    if formula_report.workbooks:
        audit.record_formula_presence(audit_id, formula_report.presence)
    for rule in rules:
        if (_norm(rule["Check Type"]) == "person-list lookup" and matched_action(rule) == "stop"):
            names = lists[_norm(rule["Check Value or Source"])]
            if any(_patterns([value])[0].search(text) for value in names):
                reason = f"{rule['Rule Name']}: deterministic stop; final email outcome pending."
                check_message(graph, settings, source)
                if _item(graph, drive, item_id)["eTag"] != etag:
                    raise ResetError("Staged email changed during precheck; reconcile")
                set_correlation(graph, site_id, libraries, columns, "processing", item_id,
                                message_id=message_id, notes=reason, allow_matching_email=True)
                audit.note_pending(audit_id, reason)
                return {"status": "awaiting_mailbox_update", "run_reference": reference}
    if not any(_norm(rule.get("Applies to")) == "file or content" for rule in rules):
        audit.note_pending(audit_id, "No content rules; final verification remains pending.")
        return {"status": "awaiting_final_verification", "run_reference": reference}
    with _email_phase(audit, audit_id, "handoff Processing copy to AI To Review"):
        queue_id, queue_etag = move_email_copy(graph, copy_api, downloader, site_id, libraries, columns,
                                               settings, source, item_id, "processing", "ai_to_review",
                                               name, content, etag, AI_QUEUE_NOTE)
    assessment = None
    stage = "AI cost configuration"
    def begin_person_recheck():
        nonlocal stage
        stage = "AI person-match recheck"
        audit.begin_ai_recheck(audit_id)

    try:
        pricing = pricing_for(settings)
        audit.begin_ai_request(audit_id)
        record_usage = lambda usage, model: audit.record_ai_cost(
            audit_id, estimate_ai_cost(pricing, usage, model))
        record_confidence = lambda value: audit.record_ai_confidence(audit_id, value)
        def assess(candidates):
            options = {"on_usage": record_usage, "on_confidence": record_confidence}
            if ignore_formulas and formula_report.formulas_present:
                options["formula_uncertainty_allowed"] = True
            if candidates is not None:
                options["recheck_people"] = candidates
            if images:
                return classify_word_images(settings, rules, lists, text, images, **options)
            return classify(settings, rules, lists, text, **options)

        stage = "AI email text and image assessment" if images else "AI email text assessment"
        result = recheck_person_matches(
            assess, begin_person_recheck,
            lambda error: audit.record_person_diagnostic(audit_id, person_match_notes(error)))
        facts, images_clear = result if images else (result, None)
        assessment = facts["existing_assessment"]
        stage = "AI medical identity recheck"
        facts = recheck_medical_identity(
            settings, rules, lists, text, facts,
            on_retry=lambda: audit.begin_ai_recheck(audit_id), on_usage=record_usage,
            on_confidence=record_confidence, **({"images": images} if images else {}))
        stage = "AI usage and cost validation"
        if audit.is_ai_cost_unknown(audit_id):
            raise CostError("Model token usage was not recorded; AI cost unknown")
        stage = "rule evaluation"
        outcome, names, trail = decide_content(rules, lists, facts)
        reason = "; ".join(trail)
        if images_clear is False:
            if outcome != "do_not_share":
                outcome = "uncertain"
            reason += "; image content is sensitive or could not be verified"
            if facts.get("image_review_note"):
                reason += "; " + facts["image_review_note"]
    except (PocError, CostError, ValueError) as error:
        outcome, names = "uncertain", []
        if isinstance(error, PocError):
            audit.invalidate_ai_confidence(audit_id)
            assessment = getattr(error, "existing_assessment", assessment)
        reason = content_failure_notes(stage, error)
        diagnostic = medical_uncertainty_notes(
            {"medical_uncertainties": getattr(error, "medical_uncertainties", [])})
        if diagnostic:
            reason += "; " + diagnostic
        if audit.is_ai_cost_unknown(audit_id) and "cost unknown" not in reason:
            reason += "; estimated AI cost unknown"
    if assessment is not None:
        audit.record_person_assessment(audit_id, existing_notes(assessment))
    check_message(graph, settings, source)
    if _item(graph, libraries["ai_to_review"]["drive_id"], queue_id)["eTag"] != queue_etag:
        raise ResetError("Email queue copy changed during assessment; reconcile")
    if outcome == "ready" and not names:
        if label_checks_disabled(settings.get("label_policy")):
            return complete_email(graph, copy_api, downloader, audit, site_id, libraries, columns,
                                  settings, source, audit_id, reference, queue_id, queue_etag,
                                  name, content, content, reason)
        audit_reason = reason
        reason = "AI assessment complete; final email verification remains pending."
        move_email_copy(graph, copy_api, downloader, site_id, libraries, columns, settings, source,
                        queue_id, "ai_to_review", "processing", name, content, queue_etag, reason)
        audit.note_pending(audit_id, reason + " " + audit_reason)
        return {"status": "awaiting_final_verification", "run_reference": reference}
    if (outcome == "ready_after_redaction" or is_review_outcome(outcome)) and names:
        try:
            redacted = redact_email(content, names, source["folders"],
                                    settings["email"]["max_embedded_depth"],
                                    ignore_excel_formulas=ignore_formulas,
                                    assessed_images_sha256=(hashlib.sha256(content).hexdigest()
                                                            if images and images_clear is True else None))
        except (IncompleteContent, ValueError, UnicodeError, LookupError) as error:
            outcome = "uncertain"
            reason = f"{reason}; email redaction held: {error}"
        else:
            saved = save_redacted_email(graph, downloader, uploader, site_id, libraries, columns,
                                        settings, source, queue_id, queue_etag, name, content, redacted)
            review = is_review_outcome(outcome)
            if label_checks_disabled(settings.get("label_policy")):
                output_id, output_etag = saved
                return complete_email(
                    graph, copy_api, downloader, audit, site_id, libraries, columns, settings, source,
                    audit_id, reference, queue_id, queue_etag, name, content, redacted, reason,
                    output_id=output_id, output_etag=output_etag,
                    destination=outcome if review else "processed")
            audit.note_pending(audit_id, f"{reason}; redacted working copy saved; "
                               + ("review, " if review else "")
                               + "final verification, label verification and mailbox update pending.")
            return {"status": "awaiting_email_review" if review else "awaiting_final_verification",
                    "run_reference": reference}
    elif outcome == "ready_after_redaction":
        outcome = "uncertain"
        reason = f"{reason}; redaction names were not supplied."
    routes = {"do_not_share": ("processing", "Stopped", "stopped"),
              "to_be_checked": ("to_be_checked", "To Be Checked", "to_be_checked"),
              "configured_uncertain": ("uncertain", "Uncertain", "uncertain"),
              "uncertain": ("uncertain", "Uncertain", "uncertain")}
    if isinstance(outcome, str) and outcome.startswith("library:") and outcome in libraries:
        routes[outcome] = (outcome, "To Be Checked", "to_be_checked")
    if outcome not in routes:
        raise ResetError("Email assessment returned an unsupported outcome")
    if outcome in {"uncertain", "configured_uncertain"} and names:
        reason += "; working copy held without the requested name redaction."
    destination, result, status = routes[outcome]
    move_email_copy(graph, copy_api, downloader, site_id, libraries, columns, settings, source,
                    queue_id, "ai_to_review", destination, name, content, queue_etag, reason)
    audit.finish_item(audit_id, result, reason)
    return {"status": status, "run_reference": reference}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    selection = parser.add_mutually_exclusive_group(required=True)
    selection.add_argument("--message-id", help="Immutable Graph message ID")
    selection.add_argument("--list", action="store_true", help="list eligible message IDs without reading content")
    parser.add_argument("--apply", action="store_true", help="prompt before processing the message")
    args = parser.parse_args(argv)
    if args.list and args.apply:
        parser.error("--list cannot be combined with --apply")
    try:
        load_env_file()
        settings = load_settings()
        with LocalRunLock() if args.apply else nullcontext():
            graph = Graph(get_token(settings["auth"]))
            if args.list:
                for source in messages(graph, settings):
                    print(source["message_id"])
                print("Message IDs are sensitive; handle this output securely.", file=sys.stderr)
                return 0
            site_id, libraries = resolve_libraries(graph, settings)
            columns = working_columns(graph, site_id, libraries, settings)
            selected = [source for source in messages(graph, settings) if source["message_id"] == args.message_id]
            if len(selected) != 1:
                raise ResetError("The selected message is missing, ambiguous or already categorised")
            source = selected[0]
            rules, lists, digest, _ = snapshot(Reader(settings))
            audit = AuditLog(graph, settings, processing_mode="Manual")
            audit.ensure_email_clear(args.message_id, allow_previous=True)
            print(f"Rule snapshot SHA-256: {digest}")
            if label_checks_disabled(settings.get("label_policy")):
                print("POC mode: label preservation is not checked or applied.")
            else:
                print("Successful email handoff requires the POC label-check policy.")
            if not args.apply:
                print("Preview only; no message content was downloaded and no changes were made.")
                return 0
            print("Processing can copy or delete working files, create audit entries,")
            print("send message and attachment content to the configured AI service and incur charges.")
            try:
                confirmation = input("Type PROCESS to process this one development email: ")
            except EOFError as error:
                raise ResetError("Confirmation unavailable; no processing started") from error
            if confirmation != "PROCESS":
                print("Confirmation did not match; no processing started.")
                return 1
            result = process_email(graph, CopyApi(graph, settings["site_url"]),
                                   WorkingDownload(graph, settings["site_url"]),
                                   NewFileUpload(graph, settings["site_url"]), MailMime(graph, settings),
                                   audit, site_id, libraries, columns, settings, rules, lists, source)
            print(f"Outcome: {result['status']}")
            print(f"Audit reference: {result['run_reference']}")
            if result["status"].startswith("awaiting_"):
                print("Processing remains pending; inspect the audit and working copies before retrying.")
                return 1
            return 0
    except (ResetError, AuditError, PocError, CostError, SharePointError, OSError, KeyError, ValueError) as error:
        print(f"Email run stopped: {error}", file=sys.stderr)
        print("If processing had started, reconcile the message, working copies and audit before retrying.",
              file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
