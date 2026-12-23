"""Route verified working copies and complete their audits."""
from audit_log import AuditError
from copy_working_item import _item, _quick_xor, copy_item, ensure_folder_path
from prepare_redacted_document import PreparedRedaction
from reset_poc import ResetError, quote
from run_poc import is_review_outcome
from sensitivity_label_check import (_label_id, label_checks_disabled, source_label_ids,
                                     validate_label_policy, working_label_ids)
from stage_documents import _check_source, _mark_processed, _mark_stopped, _validate_attempt
from working_metadata import (AI_QUEUE_NOTE, REDACTED_COPY_NOTE, TRANSFORMED_COPY_NOTE,
                              document_source_filepath, set_correlation)


def _route_copy(graph, copy_api, audit, site_id, libraries, source_columns, working_columns,
                source, *, item_id, audit_id, reference, reason, origin_key, destination_key,
                audit_outcome, result_status, expected_etag=None, expected_notes=None,
                label_policy=None):
    _validate_attempt(reference, audit_outcome)
    labels = {"processing": "Processing", "ai_to_review": "AI To Review",
              "uncertain": "Uncertain", "to_be_checked": "To Be Checked", "processed": "Processed"}
    success = result_status == "success"
    if success != (audit_outcome == "Success"):
        raise ResetError("Handoff status and audit outcome do not match")
    skip_labels = label_checks_disabled(label_policy)
    if success:
        if (origin_key != "ai_to_review" or destination_key != "processed"
                or audit_outcome != "Success" or not isinstance(label_policy, dict)
                or audit_id not in audit.pending
                or audit.pending[audit_id] != source["list_item_id"]):
            raise ResetError("Success handoff requires a pending assessment and explicit label policy")
        validate_label_policy(label_policy)
        if audit.is_ai_cost_unknown(audit_id):
            reason = "AI cost is unknown; reconcile the audit before completing the handoff."
            audit.note_pending(audit_id, reason)
            return {"status": "awaiting_cost_reconciliation", "reason": reason,
                    "audit_item_id": audit_id, "run_reference": reference}
        if skip_labels:
            reason += "; label preservation not checked (POC)."
    if destination_key.startswith("library:") and destination_key in libraries:
        labels[destination_key] = "Review library"
    _check_source(graph, site_id, libraries, source_columns, source)
    original_drive = libraries["main_server"]["drive_id"]
    origin_drive = libraries[origin_key]["drive_id"]
    destination_drive = libraries[destination_key]["drive_id"]
    if len({original_drive, origin_drive, destination_drive}) != 3:
        raise ResetError("Source and working-library drives must be distinct")
    original = _item(graph, original_drive, source["drive_item_id"])
    working = _item(graph, origin_drive, item_id)
    parent = working.get("parentReference")
    if (original["eTag"] != source["content_etag"] or working.get("name") != source["name"]
            or not isinstance(parent, dict) or parent.get("driveId") != origin_drive
            or not _quick_xor(original) or _quick_xor(working) != _quick_xor(original)
            or working["size"] != original["size"]
            or (expected_etag is not None and working["eTag"] != expected_etag)):
        raise ResetError("Working copy does not match the assessed source version; reconcile it")
    entry = graph.request(f"/drives/{quote(origin_drive)}/items/{quote(item_id)}"
                          "/listItem?$expand=fields")
    fields = entry.get("fields")
    columns = working_columns[origin_key]
    if (not isinstance(fields, dict) or fields.get(columns["main_server_id"]) != source["list_item_id"]
            or fields.get(columns["source_message_id"]) not in (None, "")
            or (expected_notes is not None and fields.get(columns["processing_notes"]) != expected_notes)):
        raise ResetError("Working copy source correlation or processing notes are invalid")

    if success and not skip_labels:
        if not source["name"].lower().endswith((".docx", ".xlsx", ".pdf")):
            raise ResetError("Success handoff needs a supported sensitivity-label check")
        try:
            source_labels = source_label_ids(graph, libraries, source["drive_item_id"])
            queue_labels = working_label_ids(graph, libraries, origin_key, item_id)
        except ResetError as error:
            reason = f"Sensitivity-label verification failed; review the working copy: {error}"
            audit.note_pending(audit_id, reason)
            return {"status": "awaiting_label_review", "reason": reason,
                    "audit_item_id": audit_id, "run_reference": reference}
        if source_labels != queue_labels:
            reason = "Source and assessed copy labels differ; review is required."
            audit.note_pending(audit_id, reason)
            return {"status": "awaiting_label_review", "reason": reason,
                    "audit_item_id": audit_id, "run_reference": reference}
        if label_policy["required"] and not source_labels:
            reason = "An unlabelled source requires Public before completion."
            audit.note_pending(audit_id, reason)
            return {"status": "awaiting_label_assignment", "reason": reason,
                    "audit_item_id": audit_id, "run_reference": reference}
        _check_source(graph, site_id, libraries, source_columns, source)
        working = _item(graph, origin_drive, item_id)
        if (working.get("name") != source["name"]
                or working.get("parentReference", {}).get("driveId") != origin_drive
                or _quick_xor(working) != _quick_xor(original)
                or working["size"] != original["size"]):
            raise ResetError("Working content changed during label checks")

    folders = source["folders"]
    permit = source.get("_retry_permit")
    if destination_key == "uncertain" and permit is not None:
        folders = (f"__RedactIT_Retry_{permit.run_id}", *folders)
    folder = ensure_folder_path(graph, destination_drive, folders)
    try:
        destination_id = copy_item(graph, copy_api, origin_drive, item_id, working["eTag"],
                                   destination_drive, folder, source["name"])
        set_correlation(graph, site_id, libraries, working_columns, destination_key, destination_id,
                        main_server_id=source["list_item_id"],
                        source_filepath=document_source_filepath(source), notes=reason,
                        allow_matching_document=True)
        list_path = _check_source(graph, site_id, libraries, source_columns, source)
        destination = _item(graph, destination_drive, destination_id)
        dest_parent = destination.get("parentReference")
        if (destination.get("name") != source["name"] or not isinstance(dest_parent, dict)
                or dest_parent.get("driveId") != destination_drive or dest_parent.get("id") != folder
                or destination["size"] != working["size"]
                or _quick_xor(destination) != _quick_xor(working)):
            raise ResetError(f"{labels[destination_key]} copy changed")
        if success and not skip_labels:
            if working_label_ids(graph, libraries, destination_key, destination_id) != source_labels:
                raise ResetError("Destination labels differ from the source")
            destination = _item(graph, destination_drive, destination_id)
            dest_parent = destination.get("parentReference")
            if (destination.get("name") != source["name"] or not isinstance(dest_parent, dict)
                    or dest_parent.get("driveId") != destination_drive or dest_parent.get("id") != folder
                    or destination["size"] != working["size"]
                    or _quick_xor(destination) != _quick_xor(working)):
                raise ResetError("Destination changed during label verification")
        if success:
            list_path = _check_source(graph, site_id, libraries, source_columns, source)
            if _item(graph, origin_drive, item_id)["eTag"] != working["eTag"]:
                raise ResetError("Assessed copy changed during handoff")
        graph.request(f"/drives/{quote(origin_drive)}/items/{quote(item_id)}",
                      method="DELETE", etag=working["eTag"])
        if success:
            _mark_processed(graph, list_path, source_columns, source, reason, reference=reference)
        else:
            _mark_stopped(graph, list_path, source_columns, source, reason,
                          reference=reference, outcome=audit_outcome)
        audit.finish_item(audit_id, audit_outcome, reason)
    except (AuditError, ResetError) as error:
        raise ResetError(f"{labels[destination_key]} handoff incomplete; reconcile "
                         f"{labels[origin_key]}, {labels[destination_key]}, "
                         f"Main Server metadata and the audit before retrying: {error}") from error
    result = {"status": result_status, "reason": reason, "drive_item_id": destination_id,
              "audit_item_id": audit_id, "run_reference": reference}
    if permit is not None:
        result["destination_key"] = destination_key
    return result


def route_held_document(graph, copy_api, audit, site_id, libraries, source_columns,
                        working_columns, source, held):
    audit_id = held.get("audit_item_id")
    item_id = held.get("drive_item_id")
    reference = held.get("run_reference")
    reason = held.get("reason")
    if (held.get("status") != "held" or audit_id not in audit.pending
            or audit.pending[audit_id] != source["list_item_id"]):
        raise ResetError("A held document with its pending audit is required")
    if not all(isinstance(value, str) and value.strip() for value in (item_id, reference, reason)):
        raise ResetError("The held document identifier, run reference or reason is missing")
    return _route_copy(graph, copy_api, audit, site_id, libraries, source_columns, working_columns,
                       source, item_id=item_id, audit_id=audit_id, reference=reference, reason=reason,
                       origin_key="processing", destination_key="uncertain", audit_outcome="Uncertain",
                       result_status="uncertain", expected_notes=reason)


def route_redacted_output(graph, copy_api, downloader, audit, site_id, libraries,
                          source_columns, working_columns, source, queued, evaluation, prepared, saved,
                          *, destination_key="to_be_checked", label_policy=None):
    audit_id = queued.get("audit_item_id")
    queue_id = queued.get("drive_item_id")
    output_id = saved.get("drive_item_id")
    success = destination_key == "processed"
    skip_labels = label_checks_disabled(label_policy)
    reference = queued.get("run_reference")
    _validate_attempt(reference, "Success" if success else "To Be Checked")
    if success:
        if not isinstance(label_policy, dict):
            raise ResetError("Successful handoff requires an explicit label policy")
        validate_label_policy(label_policy)
    if (audit_id not in audit.pending or audit.pending[audit_id] != source["list_item_id"]
            or (evaluation.get("outcome") not in {"ready", "ready_after_redaction"} if success
                else not is_review_outcome(evaluation.get("outcome"))
                or evaluation.get("outcome") != destination_key)
            or (evaluation.get("outcome") == "ready"
                and evaluation.get("remove_word_cid_links") is not True
                and evaluation.get("sanitize_powerpoint") is not True)
            or destination_key not in libraries
            or evaluation.get("audit_item_id") != audit_id
            or evaluation.get("drive_item_id") != queue_id
            or not isinstance(queue_id, str) or not queue_id
            or not isinstance(output_id, str) or not output_id
            or not isinstance(prepared, PreparedRedaction) or not prepared.content
            or prepared.drive_item_id != queue_id
            or prepared.working_etag != evaluation.get("working_etag")
            or not isinstance(evaluation.get("reason"), str) or not evaluation["reason"].strip()):
        raise ResetError("Redacted output does not match its pending assessment")
    if not skip_labels and not source["name"].lower().endswith((".docx", ".xlsx", ".pdf")):
        raise ResetError("Redacted output needs a supported sensitivity-label check")
    if success and audit.is_ai_cost_unknown(audit_id):
        reason = "AI cost is unknown; reconcile the audit before completing the handoff."
        audit.note_pending(audit_id, reason)
        return {"status": "awaiting_cost_reconciliation", "reason": reason,
                "audit_item_id": audit_id, "run_reference": queued["run_reference"]}
    source_drive = libraries["main_server"]["drive_id"]
    queue_drive = libraries["ai_to_review"]["drive_id"]
    output_drive = libraries["processing"]["drive_id"]
    review_drive = libraries[destination_key]["drive_id"]
    if len({source_drive, queue_drive, output_drive, review_drive}) != 4:
        raise ResetError("Source and working-library drives must be distinct")
    _check_source(graph, site_id, libraries, source_columns, source)
    original = _item(graph, source_drive, source["drive_item_id"])
    queue = _item(graph, queue_drive, queue_id)
    output = _item(graph, output_drive, output_id)
    if (original["eTag"] != source["content_etag"]
            or queue["eTag"] != evaluation.get("working_etag")
            or output["eTag"] != saved.get("working_etag")
            or queue.get("name") != source["name"] or output.get("name") != source["name"]
            or queue.get("parentReference", {}).get("driveId") != queue_drive
            or output.get("parentReference", {}).get("driveId") != output_drive
            or not _quick_xor(original) or _quick_xor(queue) != _quick_xor(original)
            or queue["size"] != original["size"] or output["size"] != len(prepared.content)
            or downloader.download(output_drive, output_id, output["size"]) != prepared.content):
        raise ResetError("Redacted copies no longer match their verified versions")
    if not skip_labels:
        try:
            source_labels = source_label_ids(graph, libraries, source["drive_item_id"])
            queue_labels = working_label_ids(graph, libraries, "ai_to_review", queue_id)
            output_labels = working_label_ids(graph, libraries, "processing", output_id)
        except ResetError as error:
            reason = f"Sensitivity-label verification failed; review the working copies: {error}"
            audit.note_pending(audit_id, reason)
            return {"status": "awaiting_label_review", "reason": reason, "audit_item_id": audit_id,
                    "run_reference": queued["run_reference"]}
        if source_labels != queue_labels:
            reason = "Source and assessed copy labels differ; review is required."
            audit.note_pending(audit_id, reason)
            return {"status": "awaiting_label_review", "reason": reason, "audit_item_id": audit_id,
                    "run_reference": queued["run_reference"]}
        required_labels = source_labels
        if success and not source_labels and label_policy["required"]:
            required_labels = {_label_id(label_policy["label_id"])}
            if not output_labels:
                reason = "An unlabelled source requires Public before completion."
                audit.note_pending(audit_id, reason)
                return {"status": "awaiting_label_assignment", "reason": reason, "audit_item_id": audit_id,
                        "run_reference": queued["run_reference"]}
        if output_labels != required_labels:
            reason = "Source, assessed copy and redacted output labels differ; review is required."
            audit.note_pending(audit_id, reason)
            return {"status": "awaiting_label_review", "reason": reason, "audit_item_id": audit_id,
                    "run_reference": queued["run_reference"]}
    _check_source(graph, site_id, libraries, source_columns, source)
    queue = _item(graph, queue_drive, queue_id)
    output = _item(graph, output_drive, output_id)
    if (queue.get("name") != source["name"] or output.get("name") != source["name"]
            or queue.get("parentReference", {}).get("driveId") != queue_drive
            or output.get("parentReference", {}).get("driveId") != output_drive
            or _quick_xor(queue) != _quick_xor(original) or queue["size"] != original["size"]
            or output["size"] != len(prepared.content)
            or downloader.download(output_drive, output_id, output["size"]) != prepared.content):
        raise ResetError("Working content changed during label checks")
    transformation = ("identified names redacted; " if evaluation.get("names_to_redact") else "")
    if evaluation.get("remove_word_cid_links") is True:
        transformation += "external CID image links removed; embedded images retained; "
    reason = (evaluation["reason"] + "; " + transformation
              + ("label preservation not checked (POC)." if skip_labels
                 else "source-label preservation verified." if success
                 else "human review required. Confirm source-label preservation before sharing."))
    if skip_labels and not success:
        reason += " Human review required."
    try:
        folder = ensure_folder_path(graph, review_drive, source["folders"])
        destination_id = copy_item(graph, copy_api, output_drive, output_id, output["eTag"],
                                   review_drive, folder, source["name"])
        set_correlation(graph, site_id, libraries, working_columns, destination_key, destination_id,
                        main_server_id=source["list_item_id"],
                        source_filepath=document_source_filepath(source), notes=reason,
                        allow_matching_document=True)
        destination = _item(graph, review_drive, destination_id)
        if (destination.get("name") != source["name"]
                or destination.get("parentReference", {}).get("driveId") != review_drive
                or destination.get("parentReference", {}).get("id") != folder
                or destination["size"] != len(prepared.content)
                or downloader.download(review_drive, destination_id, destination["size"]) != prepared.content):
            raise ResetError("Destination copy content or location could not be verified")
        if not skip_labels and working_label_ids(graph, libraries, destination_key, destination_id) != required_labels:
            raise ResetError("Destination copy labels differ from the assessed copy")
        destination = _item(graph, review_drive, destination_id)
        if (destination.get("name") != source["name"]
                or destination.get("parentReference", {}).get("driveId") != review_drive
                or destination.get("parentReference", {}).get("id") != folder
                or destination["size"] != len(prepared.content)
                or downloader.download(review_drive, destination_id, destination["size"]) != prepared.content
                or _item(graph, review_drive, destination_id)["eTag"] != destination["eTag"]):
            raise ResetError("Destination copy changed during label verification")
        for key, drive, item_id, expected_note in (
                ("ai_to_review", queue_drive, queue_id, AI_QUEUE_NOTE),
                ("processing", output_drive, output_id,
                 TRANSFORMED_COPY_NOTE if evaluation.get("outcome") == "ready" else REDACTED_COPY_NOTE),
                (destination_key, review_drive, destination_id, reason)):
            entry = graph.request(f"/drives/{quote(drive)}/items/{quote(item_id)}"
                                  "/listItem?$expand=fields")
            fields = entry.get("fields")
            names = working_columns[key]
            if (not isinstance(fields, dict)
                    or fields.get(names["main_server_id"]) != source["list_item_id"]
                    or fields.get(names["source_message_id"]) not in (None, "")
                    or fields.get(names["processing_notes"]) != expected_note):
                raise ResetError(f"{key} copy metadata changed during handoff")
        list_path = _check_source(graph, site_id, libraries, source_columns, source)
        if (_item(graph, queue_drive, queue_id)["eTag"] != queue["eTag"]
                or _item(graph, output_drive, output_id)["eTag"] != output["eTag"]):
            raise ResetError("A working copy changed during handoff")
        graph.request(f"/drives/{quote(output_drive)}/items/{quote(output_id)}",
                      method="DELETE", etag=output["eTag"])
        graph.request(f"/drives/{quote(queue_drive)}/items/{quote(queue_id)}",
                      method="DELETE", etag=queue["eTag"])
        if success:
            _mark_processed(graph, list_path, source_columns, source, reason, reference=reference)
        else:
            _mark_stopped(graph, list_path, source_columns, source, reason,
                          reference=reference, outcome="To Be Checked")
        audit.finish_item(audit_id, "Success" if success else "To Be Checked", reason)
    except (AuditError, ResetError) as error:
        raise ResetError("Redacted handoff incomplete; reconcile Processing, AI To Review, "
                         f"the destination library, source metadata and audit: {error}") from error
    result = {"status": "success" if success else "to_be_checked", "reason": reason,
              "drive_item_id": destination_id, "audit_item_id": audit_id,
              "run_reference": queued["run_reference"]}
    if source.get("_retry_permit") is not None:
        result["destination_key"] = destination_key
    return result
