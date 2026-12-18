"""Unconnected Enterprise worker lifecycle; not a live processing entry point."""

from enterprise_storage import EnterpriseStorageError, _run_id, decode_work_message
from run_poc import restore_snapshot


class EnterpriseWorkerError(Exception):
    pass


HELD_STATUSES = {
    "stopped", "existing", "uncertain", "to_be_checked",
    "awaiting_cost_reconciliation", "awaiting_email_review",
    "awaiting_mailbox_update", "awaiting_final_verification",
    "awaiting_label_policy", "awaiting_label_review", "awaiting_label_assignment",
}


def _validate_worker_run(run_id):
    try:
        _run_id(run_id)
    except EnterpriseStorageError as error:
        raise EnterpriseWorkerError("Invalid worker run ID") from error


def _job_id_for_run(content, run_id):
    try:
        message_run_id, job_id = decode_work_message(content)
    except EnterpriseStorageError as error:
        raise EnterpriseWorkerError("Invalid work message; reconcile") from error
    if message_run_id != run_id:
        raise EnterpriseWorkerError("The received message belongs to a different run; reconcile")
    return job_id


def inspect_work_message(storage, content, *, run_id):
    """Observe a job for investigation, not for authorizing retry or acknowledgement."""
    _validate_worker_run(run_id)
    return storage.observe_job(run_id, _job_id_for_run(content, run_id))


def process_work_message(storage, content, *, coordination, process_document, process_email):
    try:
        run_id, job_id = decode_work_message(content)
    except EnterpriseStorageError as error:
        raise EnterpriseWorkerError("Invalid work message; reconcile") from error
    coordination.verify_enterprise_worker(run_id)
    claim = storage.claim(run_id, job_id)
    if claim is None:
        return {"status": "not_claimed"}
    snapshot = storage.read_snapshot(run_id, claim.snapshot_digest)
    rules, lists = restore_snapshot(snapshot)
    processor = process_document if claim.kind == "document" else process_email
    coordination.verify_enterprise_worker(run_id)
    result = processor(claim, rules, lists)
    if not isinstance(result, dict):
        raise EnterpriseWorkerError("Invalid processing result; reconcile")
    status = result.get("status")
    if not isinstance(status, str) or status not in HELD_STATUSES | {"success"}:
        raise EnterpriseWorkerError("Unsupported processing result; reconcile")
    reference = f"E{run_id}_{job_id}"
    if result.get("run_reference") != reference:
        raise EnterpriseWorkerError("Processing result has an invalid audit reference; reconcile")
    outcome = "completed" if status == "success" else "held"
    coordination.verify_enterprise_worker(run_id)
    storage.finish(claim, outcome, processing_status=status)
    return {"status": outcome, "processing_status": status, "run_reference": reference}


def process_received_message(storage, queue, message, *, coordination, process_document, process_email):
    message_id = getattr(message, "id", None)
    pop_receipt = getattr(message, "pop_receipt", None)
    content = getattr(message, "content", None)
    if any(not isinstance(value, str) or not value.strip()
           for value in (message_id, pop_receipt, content)):
        raise EnterpriseWorkerError("Invalid received message; reconcile")
    result = process_work_message(storage, content, coordination=coordination,
                                  process_document=process_document, process_email=process_email)
    if result["status"] == "not_claimed":
        return result
    run_id, job_id = decode_work_message(content)
    coordination.verify_enterprise_worker(run_id)
    storage.verify_finished(run_id, job_id, outcome=result["status"],
                            processing_status=result["processing_status"])
    queue.delete_message(message_id, pop_receipt)
    return result


def receive_and_process_one(storage, queue, *, run_id, visibility_timeout, coordination,
                            process_document, process_email):
    _validate_worker_run(run_id)
    if (isinstance(visibility_timeout, bool) or not isinstance(visibility_timeout, int)
            or not 1 <= visibility_timeout <= 7 * 24 * 60 * 60):
        raise EnterpriseWorkerError("A visibility timeout between 1 second and 7 days is required")
    coordination.verify_enterprise_worker(run_id)
    messages = iter(queue.receive_messages(
        messages_per_page=1, max_messages=1, visibility_timeout=visibility_timeout))
    empty = object()
    message = next(messages, empty)
    if message is empty:
        return {"status": "queue_empty"}
    _job_id_for_run(getattr(message, "content", None), run_id)
    return process_received_message(storage, queue, message, coordination=coordination,
                                    process_document=process_document, process_email=process_email)
