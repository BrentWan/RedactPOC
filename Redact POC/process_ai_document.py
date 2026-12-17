"""Evaluate one queued document and route only completed review outcomes."""
from xml.etree.ElementTree import ParseError
from zipfile import BadZipFile

from evaluate_staged_document import evaluate_staged_document
from extract_content import IncompleteContent
from prepare_redacted_document import prepare_redacted_document
from reset_poc import ResetError
from run_poc import existing_notes, is_review_outcome
from route_held_document import _route_copy, route_redacted_output
from save_redacted_document import save_redacted_document
from sensitivity_label_check import check_working_label, label_checks_disabled, validate_label_policy
from working_metadata import AI_QUEUE_NOTE


def process_ai_document(graph, copy_api, downloader, audit, site_id, libraries,
                        source_columns, working_columns, settings, rules, lists, source, queued, *,
                        uploader, label_policy):
    evaluation = evaluate_staged_document(
        graph, downloader, audit, site_id, libraries, source_columns, working_columns,
        settings, rules, lists, source, queued)
    if "existing_assessment" in evaluation:
        audit.record_person_assessment(queued["audit_item_id"], existing_notes(evaluation["existing_assessment"]))
    outcome = evaluation["outcome"]
    if outcome == "configured_uncertain":
        outcome = "uncertain"
    names = evaluation["names_to_redact"]
    remove_cid = evaluation.get("remove_word_cid_links") is True
    remove_printer = evaluation.get("sanitize_powerpoint") is True
    if not isinstance(names, list) or not all(isinstance(name, str) and name.strip() for name in names):
        raise ResetError("AI evaluation returned invalid redaction names")
    if (outcome == "ready" and names) or (outcome == "ready_after_redaction" and not names):
        raise ResetError("AI evaluation outcome and redaction names are inconsistent")
    if outcome == "ready" and not (remove_cid or remove_printer):
        validate_label_policy(label_policy)
        item_id, reference, etag, reason = (queued.get("drive_item_id"), queued.get("run_reference"),
                                            evaluation.get("working_etag"), evaluation.get("reason"))
        if (not all(isinstance(value, str) and value.strip() for value in (item_id, reference, etag, reason))
                or evaluation.get("drive_item_id") != item_id
                or evaluation.get("audit_item_id") != queued.get("audit_item_id")
                or queued.get("audit_item_id") not in audit.pending
                or audit.pending[queued["audit_item_id"]] != source["list_item_id"]):
            raise ResetError("AI evaluation does not match the queued item and pending audit")
        if (isinstance(label_policy, dict) and
                (label_checks_disabled(label_policy)
                 or source["name"].lower().endswith((".docx", ".xlsx", ".pdf")))):
            return _route_copy(
                graph, copy_api, audit, site_id, libraries, source_columns, working_columns, source,
                item_id=item_id, audit_id=queued["audit_item_id"], reference=reference,
                reason=reason, origin_key="ai_to_review", destination_key="processed",
                audit_outcome="Success", result_status="success", expected_etag=etag,
                expected_notes=AI_QUEUE_NOTE, label_policy=label_policy)
        audit.note_pending(queued["audit_item_id"],
                           "Assessment complete; final verification and source-label preservation "
                           "remain outstanding. " + evaluation["reason"])
        return {"status": "awaiting_final_verification", "evaluation": evaluation}
    if (outcome == "ready_after_redaction" or (outcome == "ready" and (remove_cid or remove_printer))
            or (is_review_outcome(outcome) and names)):
        try:
            prepared = prepare_redacted_document(
                graph, downloader, audit, site_id, libraries, source_columns, working_columns,
                settings, source, queued, evaluation)
        except (IncompleteContent, ValueError, ParseError, BadZipFile) as error:
            outcome = "uncertain"
            evaluation = {**evaluation, "reason": f"Redaction incomplete: {error}"}
        else:
            validate_label_policy(label_policy)
            saved = save_redacted_document(
                graph, uploader, downloader, audit, site_id, libraries, source_columns,
                working_columns, source, queued, evaluation, prepared)
            if (outcome in {"ready", "ready_after_redaction"} and isinstance(label_policy, dict)
                    and (label_checks_disabled(label_policy)
                         or source["name"].lower().endswith((".docx", ".xlsx", ".pdf")))):
                return route_redacted_output(
                    graph, copy_api, downloader, audit, site_id, libraries, source_columns,
                    working_columns, source, queued, evaluation, prepared, saved,
                    destination_key="processed", label_policy=label_policy)
            try:
                label_check = check_working_label(graph, libraries, "processing",
                                                  saved["drive_item_id"], label_policy)
            except ResetError as error:
                raise ResetError("Redacted output was saved but its label could not be checked; "
                                 f"reconcile Processing and AI To Review before retrying: {error}") from error
            statuses = {"policy_not_configured": "awaiting_label_policy",
                        "not_required": "awaiting_final_verification",
                        "checks_disabled": "awaiting_final_verification",
                        "required_label_present": "awaiting_final_verification",
                        "existing_label_conflict": "awaiting_label_review",
                        "required_label_missing": "awaiting_label_assignment"}
            if label_check["status"] not in {"not_required", "policy_not_configured", "checks_disabled"}:
                saved.pop("working_etag")
            if (is_review_outcome(outcome)
                    and label_check["status"] in {"not_required", "policy_not_configured", "checks_disabled"}
                    and (label_check["status"] == "checks_disabled"
                         or source["name"].lower().endswith((".docx", ".xlsx", ".pdf")))):
                return route_redacted_output(
                    graph, copy_api, downloader, audit, site_id, libraries, source_columns,
                    working_columns, source, queued, evaluation, prepared, saved,
                    destination_key=outcome, label_policy=label_policy)
            audit.note_pending(queued["audit_item_id"],
                               "Redacted copy saved; final verification and any required "
                               "sensitivity-label handling remain outstanding. " + evaluation["reason"])
            return {**saved, "status": statuses[label_check["status"]],
                    "label_check": label_check, "evaluation": evaluation}
    destinations = {"do_not_share": ("processing", "Stopped", "stopped"),
                    "to_be_checked": ("to_be_checked", "To Be Checked", "to_be_checked"),
                    "uncertain": ("uncertain", "Uncertain", "uncertain")}
    if isinstance(outcome, str) and outcome.startswith("library:") and outcome in libraries:
        destinations[outcome] = (outcome, "To Be Checked", "to_be_checked")
    if outcome not in destinations:
        raise ResetError("AI evaluation returned an unsupported outcome")
    reason = evaluation.get("reason")
    if outcome == "uncertain" and names and isinstance(reason, str):
        reason += "; working copy held without the requested name redaction."
    reference = queued.get("run_reference")
    item_id = queued.get("drive_item_id")
    etag = evaluation.get("working_etag")
    if (not all(isinstance(value, str) and value.strip() for value in (reason, reference, item_id, etag))
            or evaluation.get("drive_item_id") != item_id
            or evaluation.get("audit_item_id") != queued.get("audit_item_id")
            or queued.get("audit_item_id") not in audit.pending
            or audit.pending[queued["audit_item_id"]] != source["list_item_id"]):
        raise ResetError("AI evaluation does not match the queued item and pending audit")
    destination_key, audit_outcome, status = destinations[outcome]
    return _route_copy(graph, copy_api, audit, site_id, libraries, source_columns, working_columns,
                       source, item_id=item_id, audit_id=queued["audit_item_id"], reference=reference,
                       reason=reason, origin_key="ai_to_review", destination_key=destination_key,
                       audit_outcome=audit_outcome, result_status=status, expected_etag=etag)
