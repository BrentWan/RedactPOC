"""Stale-claim sweeper: quarantines suspect claims into reconciliation; never retries or releases.

A claim record carries no trustworthy liveness. The injected ``lease_probe`` reports what the
caller observed ("expired" or "interrupted"); "live", "unknown", errors and anything else leave
the claim alone. Even "expired" is only a reason to fence the claim and verify the destination,
never proof that a retry is safe."""

from enterprise_storage import EnterpriseStorageError
from enterprise_worker import quarantine_interrupted_claim

SUSPECT = ("expired", "interrupted")


def sweep_stale_claims(storage, *, run_id, coordination, lease_probe, quiet_seconds=None, page_size=100,
                       max_pages=1000):
    """Return counts and per-job outcomes; every swept job ends in reconciliation, not pending.

    ``quiet_seconds`` records a quiet period on each fenced job so the verifier cannot treat an
    absent destination as meaningful before a fenced-out holder's last write could have landed; without
    it the verifier leaves swept jobs blocked."""
    quarantined, skipped, failed = [], [], []
    continuation = None
    for _ in range(max_pages):
        page = storage.observe_investigation_page(
            run_id, state="claimed", max_items=page_size, continuation=continuation)
        for job_id in page["job_ids"]:
            try:
                observed = storage.observe_job(run_id, job_id)
                verdict = lease_probe(run_id, job_id, observed) if observed["state"] == "claimed" else None
            except Exception:
                failed.append(job_id)
                continue
            if verdict not in SUSPECT:
                skipped.append(job_id)
                continue
            try:
                descriptor = storage.read_job_descriptor(run_id, job_id)
                reason = "uncertain_write" if descriptor["intent"] == "in_flight" else "interrupted_claim"
                quarantine_interrupted_claim(storage, run_id=run_id, job_id=job_id,
                                             coordination=coordination, reason=reason,
                                             quiet_seconds=quiet_seconds)
                quarantined.append(job_id)
            except EnterpriseStorageError:
                failed.append(job_id)  # raced with a legitimate transition; leave it as found
        continuation = page["continuation"]
        if continuation is None:
            return {"quarantined": quarantined, "skipped": skipped, "failed": failed, "complete": True}
    return {"quarantined": quarantined, "skipped": skipped, "failed": failed, "complete": False}
