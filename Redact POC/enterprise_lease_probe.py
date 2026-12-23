"""Conservative lease probe for the stale-claim sweeper, built from injected queue/heartbeat data.

``visibility.observe(run_id, job_id)`` -> {"complete": bool, "state": "hidden" | "visible" | "absent",
"visible_at": aware datetime | None} describes the job's work message. ``heartbeat.observe(run_id,
job_id)`` -> {"complete": bool, "last_seen": aware datetime | None}. Neither proves a worker has
stopped; "expired"/"interrupted" only justify fencing the claim for destination verification.
Anything missing, incomplete, malformed, skewed or erroring is "unknown"."""

from datetime import datetime, timedelta


def _aware(value):
    return isinstance(value, datetime) and value.tzinfo is not None and value.utcoffset() is not None


class QueueLeaseProbe:
    def __init__(self, *, visibility, heartbeat, now, grace_seconds=60, heartbeat_max_age_seconds=300,
                 skew_seconds=30):
        for value in (grace_seconds, heartbeat_max_age_seconds, skew_seconds):
            if isinstance(value, bool) or not isinstance(value, (int, float)) or value < 0:
                raise ValueError("Probe durations must be non-negative numbers")
        self._visibility = visibility
        self._heartbeat = heartbeat
        self._now = now
        self._grace = timedelta(seconds=grace_seconds)
        self._max_age = timedelta(seconds=heartbeat_max_age_seconds)
        self._skew = timedelta(seconds=skew_seconds)

    def __call__(self, run_id, job_id, observed=None):
        try:
            return self._probe(run_id, job_id, observed, "claimed")
        except Exception:
            return "unknown"

    def holder_stopped(self, run_id, job_id, observed=None):
        """Same evidence for a job already fenced into reconciliation; only a positive "expired" or
        "interrupted" reading may support treating an absent destination as meaningful."""
        try:
            return self._probe(run_id, job_id, observed, "reconciliation")
        except Exception:
            return "unknown"

    def _probe(self, run_id, job_id, observed, required_state):
        if not isinstance(observed, dict) or observed.get("state") != required_state:
            return "unknown"
        now = self._now()
        if not _aware(now):
            return "unknown"
        queue = self._visibility.observe(run_id, job_id)
        beat = self._heartbeat.observe(run_id, job_id)
        if (not isinstance(queue, dict) or queue.get("complete") is not True
                or not isinstance(beat, dict) or beat.get("complete") is not True):
            return "unknown"
        last_seen = beat.get("last_seen")
        if last_seen is not None and not _aware(last_seen):
            return "unknown"
        if last_seen is not None and last_seen > now + self._skew:
            return "unknown"  # a future heartbeat cannot be trusted either way
        if last_seen is not None and now - last_seen <= self._max_age:
            return "live"
        state = queue.get("state")
        if state in ("hidden", "visible"):
            visible_at = queue.get("visible_at")
            if state == "hidden" and not _aware(visible_at):
                return "unknown"
            if visible_at is not None and not _aware(visible_at):
                return "unknown"
            # Still hidden, or only just expired: the holder may yet renew.
            if visible_at is not None and visible_at + self._grace > now:
                return "live"
            return "expired"
        if state == "absent":
            return "interrupted"  # claimed in the table but the message is gone; never a settled job
        return "unknown"
