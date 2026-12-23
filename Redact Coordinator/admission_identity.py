"""Authenticate an admission request and log the outcome without token contents.

Returns a verified AuthenticatedWorker. Mapping to the admission transaction
must use its validated claims only (see enterprise_workload_policy), never
request headers or worker-supplied identifiers. Not wired to any route.
"""

import json
import logging
import re

from worker_identity import WorkerAuthenticationError, bearer_token, validate_worker_token

_GUID = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
_REASONS = {"Authentication required": "missing_credentials", "Malformed token": "malformed",
            "Invalid token": "invalid", "Token expired": "expired", "Worker is not permitted": "not_permitted",
            "Token already used": "replay", "Authentication unavailable": "unavailable",
            "Authentication is not configured": "not_configured"}


def log_admission_event(logger, outcome, reason, worker=None):
    """Emit one JSON line from an allow-list of fields; tokens and claims are never logged."""
    record = {"event": "admission_authentication", "outcome": outcome, "reason": reason}
    if worker is not None:
        for name in ("application_id", "object_id"):
            value = getattr(worker, name, None)
            if isinstance(value, str) and _GUID.match(value):
                record[name] = value
    logger.log(logging.INFO if outcome == "accepted" else logging.WARNING, json.dumps(record, sort_keys=True))


def authenticate_admission_request(authorization_header, configuration, clock, logger):
    """configuration: dict with policy, key_set and replay_guard. Fails closed on any problem."""
    worker = None
    try:
        token = bearer_token(authorization_header)
        worker = validate_worker_token(token, configuration["policy"], configuration["key_set"], clock())
        configuration["replay_guard"].check_and_record(worker)
    except WorkerAuthenticationError as error:
        log_admission_event(logger, "rejected", _REASONS.get(str(error), "rejected"), worker)
        raise WorkerAuthenticationError("Authentication failed") from None
    except Exception:
        log_admission_event(logger, "rejected", "internal_error")
        raise WorkerAuthenticationError("Authentication failed") from None
    log_admission_event(logger, "accepted", "verified", worker)
    return worker
