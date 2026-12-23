"""Gate, validation and one-message processing for the Enterprise worker; no Azure imports.

Functions semantics: returning normally lets the host delete the message, raising leaves it for retry
and, after maxDequeueCount, moves it to the poison queue. So every path that is not a verified,
settled outcome raises."""

import logging

from enterprise_heartbeat import build_lease_probe
from enterprise_storage import EnterpriseStorageError, decode_work_message
from enterprise_sweeper import sweep_stale_claims
from enterprise_worker import process_work_message
from worker_settings import (MAX_MESSAGE_CHARS, SWEEPER_FLAG, WORKER_FLAG, flag_enabled, load_storage_settings,
                             load_sweeper_run_id, load_worker_settings)

_logger = logging.getLogger("enterprise.worker")


class WorkerDisabledError(Exception):
    """The worker is not enabled; the message is left for retry and nothing is processed."""


class InvalidWorkMessageError(Exception):
    """The message is oversized or malformed; it is never processed and is left for the poison queue."""


def parse_work_message(body):
    if isinstance(body, (bytes, bytearray)):
        if len(body) > MAX_MESSAGE_CHARS * 4:
            raise InvalidWorkMessageError("The work message is too large")
        try:
            body = bytes(body).decode("utf-8")
        except UnicodeDecodeError:
            raise InvalidWorkMessageError("The work message is not valid text") from None
    if not isinstance(body, str) or not body.strip() or len(body) > MAX_MESSAGE_CHARS:
        raise InvalidWorkMessageError("The work message is missing or too large")
    try:
        run_id, job_id = decode_work_message(body)
    except EnterpriseStorageError:
        raise InvalidWorkMessageError("The work message is malformed") from None
    return body, run_id, job_id


def handle_work_message(body, *, build_runtime, environ=None):
    """Process exactly one message through the existing claim/fence/WriteGuard flow.

    ``build_runtime(settings)`` is called only after the gate, message and settings all validate."""
    if not flag_enabled(WORKER_FLAG, environ):
        raise WorkerDisabledError("The Enterprise worker is disabled")
    content, run_id, job_id = parse_work_message(body)
    settings = load_worker_settings(environ)
    runtime = build_runtime(settings)
    result = process_work_message(
        runtime.storage, content, coordination=runtime.coordination,
        process_document=runtime.process_document, process_email=runtime.process_email,
        heartbeat=runtime.heartbeat)
    runtime.coordination.verify_enterprise_worker(run_id)
    if result["status"] == "not_claimed":
        # Another delivery or holder may be live; only a committed result lets the host delete this one.
        runtime.storage.verify_settled(run_id, job_id)
        return {"status": "duplicate_settled"}
    runtime.storage.verify_finished(run_id, job_id, outcome=result["status"],
                                    processing_status=result["processing_status"])
    return result


def run_sweeper(*, build_runtime, environ=None):
    """Quarantine suspect claims for one configured run; never retries or releases anything."""
    if not flag_enabled(SWEEPER_FLAG, environ):
        return {"status": "disabled"}
    settings = load_storage_settings(environ)
    run_id = load_sweeper_run_id(environ)
    storage, coordination = build_runtime(settings)
    probe = build_lease_probe(storage, settings.heartbeat, now=storage.utcnow)
    result = sweep_stale_claims(storage, run_id=run_id, coordination=coordination, lease_probe=probe,
                                heartbeat_config=settings.heartbeat)
    _logger.info("enterprise_sweep quarantined=%d skipped=%d failed=%d complete=%s",
                 len(result["quarantined"]), len(result["skipped"]), len(result["failed"]),
                 result["complete"])
    return result
