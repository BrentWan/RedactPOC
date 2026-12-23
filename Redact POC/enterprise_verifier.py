"""Read-only destination verifier for Enterprise jobs in reconciliation; not connected to live systems.

Readers are injected and must be read-only. Each returns a mapping
``{"complete": bool, "items": [...]}``; ``complete`` is true only when the listing is known to be
exhaustive. Anything else (errors, truncation, partial or conflicting state) is indeterminate and
leaves the job blocked. Absence is concluded only from exhaustive empty listings."""

import hashlib
from datetime import datetime, timezone

from enterprise_storage import CHANGED_AT_FORMAT, RESOLVABLE_STATUSES, ReconciliationEvidence

VERIFIER_ID = "enterprise_destination_verifier"
UNPROVEN_HOLDER_REASONS = ("interrupted_claim", "uncertain_write")


def expected_email_name(source, reference):
    """Deterministic email output name; mirrors run_email.process_email and never uses the fence."""
    return hashlib.sha256(source["message_id"].encode("utf-8")).hexdigest() + "_" + reference + ".eml"


def _items(result):
    """Return the items of an exhaustive listing, or None when the listing proves nothing."""
    if (not isinstance(result, dict) or result.get("complete") is not True
            or not isinstance(result.get("items"), list)):
        return None
    return result["items"]


class DestinationVerifier:
    """Callable usable as the ``verifier`` of ``reconcile_job``.

    audit.find_records(run_reference) -> items like {"status": str | None, "final": bool}; with the real
        audit list, ``final`` means the Outcome column is set and ``status`` is derived from it (see
        enterprise_readers.OUTCOME_STATUS). Pending items and awaiting_* results are never final.
    sharepoint.find_outputs(run_reference, source) -> items like {"id": str, "complete": bool}
    mailbox.find_effects(run_reference, source) -> items like {"id": str, "complete": bool}
    """

    def __init__(self, storage, *, audit, sharepoint, mailbox, holder_probe=None, now=None,
                 verified_by=VERIFIER_ID):
        self._storage = storage
        self._audit = audit
        self._sharepoint = sharepoint
        self._mailbox = mailbox
        self._holder_probe = holder_probe  # e.g. QueueLeaseProbe(...).holder_stopped
        self._now = now
        self._verified_by = verified_by

    def __call__(self, run_id, job_id, observed=None):
        return self.verify(run_id, job_id)

    def _evidence(self, descriptor, run_id, job_id, destination, status=None):
        return ReconciliationEvidence(
            run_id=run_id, job_id=job_id, intent_id=descriptor["intent_id"], fence=descriptor["fence"],
            destination=destination, processing_status=status, verified_by=self._verified_by)

    def verify(self, run_id, job_id):
        descriptor = self._storage.read_job_descriptor(run_id, job_id)
        if descriptor["state"] != "reconciliation":
            return self._evidence(descriptor, run_id, job_id, "indeterminate")
        reference = f"E{run_id}_{job_id}"
        try:
            audit = _items(self._audit.find_records(reference))
            outputs = _items(self._sharepoint.find_outputs(reference, descriptor["source"]))
            effects = (_items(self._mailbox.find_effects(reference, descriptor["source"]))
                       if descriptor["kind"] == "email" else [])
        except Exception:
            return self._evidence(descriptor, run_id, job_id, "indeterminate")
        if audit is None or outputs is None or effects is None:
            return self._evidence(descriptor, run_id, job_id, "indeterminate")
        if not audit and not outputs and not effects:
            if not self._absence_is_meaningful(run_id, job_id, descriptor):
                return self._evidence(descriptor, run_id, job_id, "indeterminate")
            return self._evidence(descriptor, run_id, job_id, "absent")
        status = self._terminal_status(descriptor, audit, outputs, effects, reference)
        if status is None:
            return self._evidence(descriptor, run_id, job_id, "indeterminate")
        return self._evidence(descriptor, run_id, job_id, "complete", status)

    def _absence_is_meaningful(self, run_id, job_id, descriptor):
        """An empty destination is a point-in-time reading. For a holder that was fenced without proof
        it stopped (sweeper quarantine), 'absent' also needs the recorded quiet period to have elapsed
        and a positive, current stop signal; otherwise a late write could still land after a retry.
        A holder that quarantined itself (it raised and tombstoned its own write guard) needs neither."""
        if descriptor.get("reason") not in UNPROVEN_HOLDER_REASONS:
            return True
        if self._holder_probe is None or self._now is None:
            return False
        try:
            quiet_until = descriptor.get("quiet_until")
            if not isinstance(quiet_until, str):
                return False
            now = self._now()
            if (not isinstance(now, datetime) or now.tzinfo is None
                    or now.astimezone(timezone.utc) < datetime.strptime(
                        quiet_until, CHANGED_AT_FORMAT).replace(tzinfo=timezone.utc)):
                return False
            return self._holder_probe(run_id, job_id, {"state": "reconciliation"}) in ("expired", "interrupted")
        except Exception:
            return False

    @staticmethod
    def _terminal_status(descriptor, audit, outputs, effects, reference=None):
        """Status only from exactly one final audit record whose destination effects are all complete."""
        if len(audit) != 1 or not isinstance(audit[0], dict) or audit[0].get("final") is not True:
            return None
        status = audit[0].get("status")
        if not isinstance(status, str) or status not in RESOLVABLE_STATUSES:
            return None  # e.g. a Fail outcome, or a held status the audit Outcome cannot prove
        if descriptor["kind"] == "document" and len(outputs) > 1:
            return None  # duplicate working copies need a person, not a verifier
        if descriptor["kind"] == "email":
            # The email output name is deterministic (message id + run reference); any other
            # name, or a second copy, is not the single effect this job may have produced.
            if len(outputs) > 1 or any(item.get("name") != expected_email_name(descriptor["source"], reference)
                                       for item in outputs if isinstance(item, dict)):
                return None
        if any(not isinstance(item, dict) or item.get("complete") is not True
               for item in (*outputs, *effects)):
            return None
        if status == "success":
            # A success must show its destination effect; the audit record alone is not enough.
            if not outputs or (descriptor["kind"] == "email" and not effects):
                return None
        return status
