"""Stale-claim sweeper: quarantines suspect claims into reconciliation; never retries or releases.

A claim record carries no trustworthy liveness. The injected ``lease_probe`` reports what the
caller observed ("expired" or "interrupted"); "live", "unknown", errors and anything else leave
the claim alone. Even "expired" is only a reason to fence the claim and verify the destination,
never proof that a retry is safe."""

from enterprise_heartbeat import HeartbeatConfig, HeartbeatConfigError
from enterprise_storage import EnterpriseStorageError
from enterprise_worker import quarantine_interrupted_claim

SUSPECT = ("expired", "interrupted")


def _quiet_period(quiet_seconds, heartbeat_config):
    if heartbeat_config is None:
        return quiet_seconds
    if not isinstance(heartbeat_config, HeartbeatConfig):
        raise HeartbeatConfigError("A validated HeartbeatConfig is required")
    if quiet_seconds is None:
        return heartbeat_config.quiet_seconds
    if quiet_seconds < heartbeat_config.quiet_seconds:
        raise HeartbeatConfigError("The quiet period is shorter than the heartbeat configuration allows")
    return quiet_seconds


def sweep_stale_claims(storage, *, run_id, coordination, lease_probe, quiet_seconds=None, page_size=100,
                       max_pages=1000, heartbeat_config=None):
    """Return counts and per-job outcomes; every swept job ends in reconciliation, not pending.

    ``quiet_seconds`` records a quiet period on each fenced job so the verifier cannot treat an
    absent destination as meaningful before a fenced-out holder's last write could have landed; without
    it the verifier leaves swept jobs blocked. With a ``heartbeat_config`` the quiet period defaults to
    its value and may not be shorter."""
    quiet_seconds = _quiet_period(quiet_seconds, heartbeat_config)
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
