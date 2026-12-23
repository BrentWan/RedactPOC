"""Read-only destination verifier for Enterprise jobs in reconciliation; not connected to live systems.

Readers are injected and must be read-only. Each returns a mapping
``{"complete": bool, "items": [...]}``; ``complete`` is true only when the listing is known to be
exhaustive. Anything else (errors, truncation, partial or conflicting state) is indeterminate and
leaves the job blocked. Absence is concluded only from exhaustive empty listings."""

from enterprise_storage import RESOLVABLE_STATUSES, ReconciliationEvidence

VERIFIER_ID = "enterprise_destination_verifier"


def _items(result):
    """Return the items of an exhaustive listing, or None when the listing proves nothing."""
    if (not isinstance(result, dict) or result.get("complete") is not True
            or not isinstance(result.get("items"), list)):
        return None
    return result["items"]


class DestinationVerifier:
    """Callable usable as the ``verifier`` of ``reconcile_job``.

    audit.find_records(run_reference) -> items like {"status": str, "final": bool}
    sharepoint.find_outputs(run_reference, source) -> items like {"id": str, "complete": bool}
    mailbox.find_effects(run_reference, source) -> items like {"id": str, "complete": bool}
    """

    def __init__(self, storage, *, audit, sharepoint, mailbox, verified_by=VERIFIER_ID):
        self._storage = storage
        self._audit = audit
        self._sharepoint = sharepoint
        self._mailbox = mailbox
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
            return self._evidence(descriptor, run_id, job_id, "absent")
        status = self._terminal_status(descriptor, audit, outputs, effects)
        if status is None:
            return self._evidence(descriptor, run_id, job_id, "indeterminate")
        return self._evidence(descriptor, run_id, job_id, "complete", status)

    @staticmethod
    def _terminal_status(descriptor, audit, outputs, effects):
        """Status only from exactly one final audit record whose destination effects are all complete."""
        if len(audit) != 1 or not isinstance(audit[0], dict) or audit[0].get("final") is not True:
            return None
        status = audit[0].get("status")
        if not isinstance(status, str) or status not in RESOLVABLE_STATUSES:
            return None
        if any(not isinstance(item, dict) or item.get("complete") is not True
               for item in (*outputs, *effects)):
            return None
        if status == "success":
            # A success must show its destination effect; the audit record alone is not enough.
            if not outputs or (descriptor["kind"] == "email" and not effects):
                return None
        return status
