"""Unconnected Enterprise worker lifecycle; not a live processing entry point."""

from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, replace
from math import isfinite
from threading import Event, Lock
from time import monotonic

from enterprise_heartbeat import ClaimHeartbeat, HeartbeatConfig
from enterprise_storage import (EnterpriseStorageError, ReconciliationEvidence, _run_id,
                                decode_work_message)
from enterprise_write_guard import WriteGuard
from run_poc import restore_snapshot


class EnterpriseWorkerError(Exception):
    pass


HELD_STATUSES = {
    "stopped", "existing", "uncertain", "to_be_checked",
    "awaiting_cost_reconciliation", "awaiting_email_review",
    "awaiting_mailbox_update", "awaiting_final_verification",
    "awaiting_label_policy", "awaiting_label_review", "awaiting_label_assignment",
}


@dataclass(frozen=True)
class ReceivedWorkMessage:
    id: str
    pop_receipt: str
    content: str


def _validate_visibility_timeout(visibility_timeout):
    if (isinstance(visibility_timeout, bool) or not isinstance(visibility_timeout, int)
            or not 1 <= visibility_timeout <= 7 * 24 * 60 * 60):
        raise EnterpriseWorkerError("A visibility timeout between 1 second and 7 days is required")


def _validate_renewal(visibility_timeout, renewal_interval):
    if renewal_interval is None:
        if visibility_timeout is not None:
            _validate_visibility_timeout(visibility_timeout)
        return
    _validate_visibility_timeout(visibility_timeout)
    if (isinstance(renewal_interval, bool) or not isinstance(renewal_interval, int)
            or not 1 <= renewal_interval < visibility_timeout):
        raise EnterpriseWorkerError("The renewal interval must be positive and shorter than visibility")


def _received_message_parts(message):
    message_id = getattr(message, "id", None)
    pop_receipt = getattr(message, "pop_receipt", None)
    content = getattr(message, "content", None)
    if any(not isinstance(value, str) or not value.strip()
           for value in (message_id, pop_receipt, content)):
        raise EnterpriseWorkerError("Invalid received message; reconcile")
    return message_id, pop_receipt, content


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


def _update_message_visibility(queue, message, visibility_timeout):
    message_id, pop_receipt, content = _received_message_parts(message)
    updated = queue.update_message(message_id, pop_receipt, visibility_timeout=visibility_timeout)
    new_receipt = getattr(updated, "pop_receipt", None)
    if (getattr(updated, "id", None) != message_id
            or not isinstance(new_receipt, str) or not new_receipt.strip()):
        raise EnterpriseWorkerError("Invalid renewal response; reconcile")
    return ReceivedWorkMessage(message_id, new_receipt, content)


def renew_work_message(queue, message, *, run_id, visibility_timeout, coordination):
    """Renew once; a failed or uncertain renewal requires reconciliation."""
    _validate_worker_run(run_id)
    _validate_visibility_timeout(visibility_timeout)
    _, _, content = _received_message_parts(message)
    _job_id_for_run(content, run_id)
    coordination.verify_enterprise_worker(run_id)
    return _update_message_visibility(queue, message, visibility_timeout)


class WorkMessageReceipt:
    """Serialize this process's renewal and acknowledgement of one delivery."""

    def __init__(self, queue, message, *, run_id, coordination, visibility_deadline=None):
        _validate_worker_run(run_id)
        if (visibility_deadline is not None
                and (isinstance(visibility_deadline, bool)
                     or not isinstance(visibility_deadline, (int, float))
                     or not isfinite(visibility_deadline))):
            raise EnterpriseWorkerError("Invalid visibility deadline")
        message_id, pop_receipt, content = _received_message_parts(message)
        self._job_id = _job_id_for_run(content, run_id)
        self._content = content
        self._message = ReceivedWorkMessage(message_id, pop_receipt, content)
        self._run_id = run_id
        self._queue = queue
        self._coordination = coordination
        self._lock = Lock()
        self._usable = True
        self._visibility_deadline = visibility_deadline

    @property
    def content(self):
        return self._content

    @property
    def has_visibility_deadline(self):
        return self._visibility_deadline is not None

    def _require_usable(self):
        if not self._usable:
            raise EnterpriseWorkerError("The message receipt is unavailable; reconcile")

    def _require_visibility(self):
        if self._visibility_deadline is not None and monotonic() >= self._visibility_deadline:
            self._usable = False
            raise EnterpriseWorkerError("The message visibility deadline has passed; reconcile")

    def verify_enterprise_worker(self, run_id):
        with self._lock:
            self._require_usable()
            self._require_visibility()
            if run_id != self._run_id:
                raise EnterpriseWorkerError("The message belongs to a different run; reconcile")
            self._usable = False
            self._coordination.verify_enterprise_worker(run_id)
            self._require_visibility()
            self._usable = True

    def renew(self, visibility_timeout):
        _validate_visibility_timeout(visibility_timeout)
        with self._lock:
            self._require_usable()
            self._require_visibility()
            # An unsuccessful update may still have changed the server receipt.
            self._usable = False
            self._coordination.verify_enterprise_worker(self._run_id)
            self._require_visibility()
            started = monotonic()
            updated = _update_message_visibility(self._queue, self._message, visibility_timeout)
            self._require_visibility()
            if self._visibility_deadline is not None:
                self._visibility_deadline = started + visibility_timeout
                self._require_visibility()
            self._message = updated
            self._usable = True

    def _acknowledge_finished(self, storage, *, outcome, processing_status):
        with self._lock:
            self._require_usable()
            self._require_visibility()
            self._usable = False
            self._coordination.verify_enterprise_worker(self._run_id)
            self._require_visibility()
            storage.verify_finished(self._run_id, self._job_id, outcome=outcome,
                                    processing_status=processing_status)
            self._require_visibility()
            self._coordination.verify_enterprise_worker(self._run_id)
            self._require_visibility()
            self._queue.delete_message(self._message.id, self._message.pop_receipt)

    def close(self):
        with self._lock:
            self._usable = False


def _quarantine_after_failure(storage, claim, coordination, error, *, reason, label):
    guard = getattr(claim, "guard", None)
    if guard is not None:
        guard.tombstone()  # no further effect from this holder, whatever the quarantine outcome
    try:
        coordination.verify_enterprise_worker(claim.run_id)
        storage.quarantine_failed_claim(claim, reason=reason)
    except Exception as quarantine_error:
        raise ExceptionGroup(f"{label} and quarantine both failed; reconcile",
                             [error, quarantine_error]) from None


def _validate_heartbeat(heartbeat, visibility_timeout=None, renewal_interval=None):
    """The heartbeat must be a validated config that matches the lease and renewal actually used."""
    if heartbeat is None:
        return
    if not isinstance(heartbeat, HeartbeatConfig):
        raise EnterpriseWorkerError("A validated heartbeat configuration is required")
    if visibility_timeout is not None and heartbeat.lease_seconds != visibility_timeout:
        raise EnterpriseWorkerError("The heartbeat lease must equal the message visibility timeout")
    if renewal_interval is not None and heartbeat.interval_seconds > renewal_interval:
        raise EnterpriseWorkerError("The heartbeat interval must not exceed the renewal interval")


def process_work_message(storage, content, *, coordination, process_document, process_email,
                         heartbeat=None):
    _validate_heartbeat(heartbeat)
    try:
        run_id, job_id = decode_work_message(content)
    except EnterpriseStorageError as error:
        raise EnterpriseWorkerError("Invalid work message; reconcile") from error
    coordination.verify_enterprise_worker(run_id)
    claim = storage.claim(run_id, job_id)
    if claim is None:
        return {"status": "not_claimed"}
    claim = replace(claim, guard=WriteGuard(storage, claim, coordination))
    try:
        if heartbeat is None:
            return _process_claim(storage, claim, run_id, job_id, coordination,
                                  process_document, process_email)
        with ClaimHeartbeat(storage, claim, claim.guard, heartbeat):
            return _process_claim(storage, claim, run_id, job_id, coordination,
                                  process_document, process_email)
    finally:
        claim.guard.tombstone()


def _process_claim(storage, claim, run_id, job_id, coordination, process_document, process_email):
    try:
        snapshot = storage.read_snapshot(run_id, claim.snapshot_digest)
        rules, lists = restore_snapshot(snapshot)
    except Exception as snapshot_error:
        _quarantine_after_failure(storage, claim, coordination, snapshot_error,
                                  reason="snapshot_failure", label="Snapshot")
        raise
    processor = process_document if claim.kind == "document" else process_email
    coordination.verify_enterprise_worker(run_id)
    try:
        storage.begin_write_intent(claim)
    except Exception as intent_error:
        _quarantine_after_failure(storage, claim, coordination, intent_error,
                                  reason="intent_failure", label="Write intent")
        raise
    try:
        result = processor(claim, rules, lists)
        if not isinstance(result, dict):
            raise EnterpriseWorkerError("Invalid processing result; reconcile")
        status = result.get("status")
        if not isinstance(status, str) or status not in HELD_STATUSES | {"success"}:
            raise EnterpriseWorkerError("Unsupported processing result; reconcile")
        reference = f"E{run_id}_{job_id}"
        if result.get("run_reference") != reference:
            raise EnterpriseWorkerError("Processing result has an invalid audit reference; reconcile")
    except Exception as processing_error:
        _quarantine_after_failure(storage, claim, coordination, processing_error,
                                  reason="processor_failure", label="Processing")
        raise
    outcome = "completed" if status == "success" else "held"
    coordination.verify_enterprise_worker(run_id)
    try:
        storage.finish(claim, outcome, processing_status=status)
    except Exception as finish_error:
        # The destination write may have landed; never leave the claim looking retryable.
        try:
            _quarantine_after_failure(storage, claim, coordination, finish_error,
                                      reason="finish_failure", label="Finish write")
        except ExceptionGroup:
            # A fenced-out holder cannot quarantine; the record is already not retryable.
            if isinstance(finish_error, EnterpriseStorageError):
                raise finish_error from None
            raise
        raise
    return {"status": outcome, "processing_status": status, "run_reference": reference}


def settle_duplicate_delivery(storage, queue, message, *, run_id, coordination):
    """Delete a redelivered message only when its job is verifiably settled.

    A claimed, pending or reconciling job is retained: another delivery or a live
    holder is never proven stopped here."""
    _validate_worker_run(run_id)
    message_id, pop_receipt, content = _received_message_parts(message)
    job_id = _job_id_for_run(content, run_id)
    coordination.verify_enterprise_worker(run_id)
    try:
        settled = storage.verify_settled(run_id, job_id)
    except EnterpriseStorageError:
        return {"status": "retained"}
    coordination.verify_enterprise_worker(run_id)
    queue.delete_message(message_id, pop_receipt)
    return {"status": "duplicate_acknowledged", **settled}


def quarantine_interrupted_claim(storage, *, run_id, job_id, coordination, reason="interrupted_claim",
                                 quiet_seconds=None):
    """Fence an unproven claim into reconciliation; this is not a retry or a stopped-worker finding."""
    _validate_worker_run(run_id)
    coordination.verify_enterprise_worker(run_id)
    if quiet_seconds is None:
        storage.quarantine_uncertain_claim(run_id, job_id, reason=reason)
    else:
        storage.quarantine_uncertain_claim(run_id, job_id, reason=reason, quiet_seconds=quiet_seconds)
    return {"status": "reconciliation"}


def reconcile_job(storage, *, run_id, job_id, coordination, verifier):
    """Resolve a quarantined job only from evidence returned by an independent destination check.

    The verifier receives the observed job and must return ReconciliationEvidence; any
    failure, mismatch or inconclusive answer leaves the job blocked."""
    _validate_worker_run(run_id)
    coordination.verify_enterprise_worker(run_id)
    observed = storage.observe_job(run_id, job_id)
    if observed["state"] != "reconciliation":
        raise EnterpriseWorkerError("Only a job in reconciliation can be reconciled")
    try:
        evidence = verifier(run_id, job_id, observed)
    except Exception as error:
        raise EnterpriseWorkerError("Destination verification failed; job stays blocked") from error
    if (not isinstance(evidence, ReconciliationEvidence)
            or (evidence.run_id, evidence.job_id) != (run_id, job_id)
            or evidence.destination not in ("absent", "complete")):
        raise EnterpriseWorkerError("Destination verification was not conclusive; job stays blocked")
    coordination.verify_enterprise_worker(run_id)
    return {"status": storage.resolve_reconciliation(evidence)}


def verify_marker_release(storage, *, run_id, expected_job_count, coordination):
    """Raise unless every expected job is settled; callers must not clear the marker otherwise."""
    _validate_worker_run(run_id)
    coordination.verify_enterprise_worker(run_id)
    return storage.verify_run_reconciled(run_id, expected_job_count=expected_job_count)


def release_enterprise_marker(storage, *, run_id, expected_job_count, coordination, clear_marker):
    """The only sanctioned marker-clearing path: clear_marker runs after verified reconciliation.

    Verification is repeated immediately before clearing; any failure leaves the marker set."""
    verified = verify_marker_release(storage, run_id=run_id, expected_job_count=expected_job_count,
                                     coordination=coordination)
    verify_marker_release(storage, run_id=run_id, expected_job_count=expected_job_count,
                          coordination=coordination)
    clear_marker(run_id)
    return {"status": "marker_cleared", **verified}


def _renew_until_stopped(receipt, stopped, visibility_timeout, renewal_interval):
    while not stopped.wait(renewal_interval):
        receipt.renew(visibility_timeout)


def process_owned_work_message(storage, receipt, *, process_document, process_email,
                               visibility_timeout=None, renewal_interval=None, heartbeat=None):
    _validate_renewal(visibility_timeout, renewal_interval)
    _validate_heartbeat(heartbeat, visibility_timeout, renewal_interval)
    if renewal_interval is not None and not receipt.has_visibility_deadline:
        raise EnterpriseWorkerError("Periodic renewal requires a tracked visibility deadline")
    try:
        if renewal_interval is None:
            result = process_work_message(
                storage, receipt.content, coordination=receipt,
                process_document=process_document, process_email=process_email, heartbeat=heartbeat)
        else:
            stopped = Event()
            with ThreadPoolExecutor(max_workers=1, thread_name_prefix="enterprise-renewal") as executor:
                renewal = executor.submit(_renew_until_stopped, receipt, stopped,
                                          visibility_timeout, renewal_interval)
                try:
                    try:
                        result = process_work_message(
                            storage, receipt.content, coordination=receipt,
                            process_document=process_document, process_email=process_email,
                            heartbeat=heartbeat)
                    finally:
                        stopped.set()
                except Exception as processing_error:
                    try:
                        renewal.result()
                    except Exception as renewal_error:
                        raise ExceptionGroup("Processing and renewal both failed; reconcile",
                                             [processing_error, renewal_error]) from None
                    raise
                renewal.result()
        if result["status"] != "not_claimed":
            receipt._acknowledge_finished(storage, outcome=result["status"],
                                          processing_status=result["processing_status"])
        return result
    finally:
        receipt.close()


def process_received_message(storage, queue, message, *, coordination, process_document, process_email,
                             visibility_timeout=None, renewal_interval=None, visibility_started_at=None,
                             heartbeat=None):
    _validate_renewal(visibility_timeout, renewal_interval)
    _validate_heartbeat(heartbeat, visibility_timeout, renewal_interval)
    if (visibility_timeout is None) != (visibility_started_at is None):
        raise EnterpriseWorkerError("Visibility timeout and receive start must be provided together")
    deadline = None
    if visibility_started_at is not None:
        if (isinstance(visibility_started_at, bool)
                or not isinstance(visibility_started_at, (int, float))
                or not isfinite(visibility_started_at) or visibility_started_at > monotonic()):
            raise EnterpriseWorkerError("Invalid receive start time")
        deadline = visibility_started_at + visibility_timeout
    _, _, content = _received_message_parts(message)
    try:
        run_id, _ = decode_work_message(content)
    except EnterpriseStorageError as error:
        raise EnterpriseWorkerError("Invalid work message; reconcile") from error
    receipt = WorkMessageReceipt(queue, message, run_id=run_id, coordination=coordination,
                                 visibility_deadline=deadline)
    return process_owned_work_message(storage, receipt, process_document=process_document,
                                      process_email=process_email, visibility_timeout=visibility_timeout,
                                      renewal_interval=renewal_interval, heartbeat=heartbeat)


def receive_and_process_one(storage, queue, *, run_id, visibility_timeout, coordination,
                            process_document, process_email, renewal_interval=None, heartbeat=None):
    _validate_worker_run(run_id)
    _validate_visibility_timeout(visibility_timeout)
    if renewal_interval is not None:
        _validate_renewal(visibility_timeout, renewal_interval)
    _validate_heartbeat(heartbeat, visibility_timeout, renewal_interval)
    coordination.verify_enterprise_worker(run_id)
    visibility_started_at = monotonic()
    messages = iter(queue.receive_messages(
        messages_per_page=1, max_messages=1, visibility_timeout=visibility_timeout))
    empty = object()
    message = next(messages, empty)
    if message is empty:
        return {"status": "queue_empty"}
    _job_id_for_run(getattr(message, "content", None), run_id)
    return process_received_message(storage, queue, message, coordination=coordination,
                                    process_document=process_document, process_email=process_email,
                                    visibility_timeout=visibility_timeout, renewal_interval=renewal_interval,
                                    visibility_started_at=visibility_started_at, heartbeat=heartbeat)
