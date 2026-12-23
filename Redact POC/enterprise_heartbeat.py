"""Worker heartbeat for claimed Enterprise jobs, and the evidence it gives the stale-claim sweeper.

Local and unconnected. A heartbeat proves only that a fence-current claim holder was alive at a
moment; the lack of one proves nothing about whether a holder has stopped. It feeds
``QueueLeaseProbe`` so "live" / "expired" can come from stored data, and it lets a worker stop itself
when it can no longer show life.

Timing relationship (H = heartbeat interval, L = queue lease, S = self-fence age, M = probe heartbeat
max age, G = probe grace, K = assumed clock skew, W = longest external write after a guard check,
Q = sweeper quiet period). ``HeartbeatConfig`` refuses any settings that break these:

* ``H <= L / 3`` and, if renewal runs, ``H <= renewal interval``: several beats fit in one lease.
* ``2H <= S <= L``: a worker tolerates one failed beat, then tombstones its own write guard, so it
  stops writing before its lease lapses.
* ``S + H + K <= M``: the worker has stopped itself before the probe can call its heartbeat stale.
  The worker notices only on a beat tick, hence ``+ H``.
* ``G >= K``: the probe's grace covers clock skew.
* ``Q >= W + K``: after a fence, the one write that passed its check just before the fence has landed
  before an absent destination may count. It cannot bound a process frozen after its check.

The probe reports a job expired only after ``max(M, L + G)`` past its last evidence. Worker and
sweeper clocks are assumed to agree within K; nothing here measures that."""

from dataclasses import dataclass
from datetime import timedelta
from math import isfinite
from threading import Event, Thread

from enterprise_lease_probe import QueueLeaseProbe
from enterprise_storage import ClaimNotCurrentError, MAX_LEASE_SECONDS


class HeartbeatConfigError(ValueError):
    pass


def _positive(name, value):
    if (isinstance(value, bool) or not isinstance(value, (int, float)) or not isfinite(value)
            or not 0 < value <= MAX_LEASE_SECONDS):
        raise HeartbeatConfigError(f"{name} must be a positive number of seconds")


@dataclass(frozen=True)
class HeartbeatConfig:
    interval_seconds: float
    lease_seconds: float
    self_fence_seconds: float
    probe_max_age_seconds: float
    probe_grace_seconds: float
    skew_seconds: float
    max_external_write_seconds: float
    quiet_seconds: float
    renewal_interval_seconds: float | None = None

    def __post_init__(self):
        for name in ("interval_seconds", "lease_seconds", "self_fence_seconds", "probe_max_age_seconds",
                     "probe_grace_seconds", "skew_seconds", "max_external_write_seconds",
                     "quiet_seconds"):
            _positive(name, getattr(self, name))
        if self.renewal_interval_seconds is not None:
            _positive("renewal_interval_seconds", self.renewal_interval_seconds)
            if not self.interval_seconds <= self.renewal_interval_seconds < self.lease_seconds:
                raise HeartbeatConfigError(
                    "The heartbeat interval must not exceed the renewal interval, which must be below the lease")
        if self.interval_seconds * 3 > self.lease_seconds:
            raise HeartbeatConfigError("The heartbeat interval must be at most a third of the lease")
        if not self.interval_seconds * 2 <= self.self_fence_seconds <= self.lease_seconds:
            raise HeartbeatConfigError(
                "The self-fence age must be at least two heartbeat intervals and no more than the lease")
        if (self.self_fence_seconds + self.interval_seconds + self.skew_seconds
                > self.probe_max_age_seconds):
            raise HeartbeatConfigError(
                "The probe heartbeat max age must exceed the self-fence age plus one interval and the skew")
        if self.probe_grace_seconds < self.skew_seconds:
            raise HeartbeatConfigError("The probe grace must cover the assumed clock skew")
        if self.quiet_seconds < self.max_external_write_seconds + self.skew_seconds:
            raise HeartbeatConfigError(
                "The quiet period must cover the longest external write plus the assumed clock skew")

    @classmethod
    def derive(cls, *, interval_seconds, lease_seconds, max_external_write_seconds,
               renewal_interval_seconds=None, skew_seconds=30):
        """The tightest safe companions for a chosen interval, lease and write bound."""
        _positive("interval_seconds", interval_seconds)
        _positive("skew_seconds", skew_seconds)
        _positive("max_external_write_seconds", max_external_write_seconds)
        return cls(interval_seconds=interval_seconds, lease_seconds=lease_seconds,
                   self_fence_seconds=2 * interval_seconds,
                   probe_max_age_seconds=3 * interval_seconds + skew_seconds,
                   probe_grace_seconds=skew_seconds, skew_seconds=skew_seconds,
                   max_external_write_seconds=max_external_write_seconds,
                   quiet_seconds=max_external_write_seconds + skew_seconds,
                   renewal_interval_seconds=renewal_interval_seconds)

    def probe_kwargs(self):
        return {"grace_seconds": self.probe_grace_seconds,
                "heartbeat_max_age_seconds": self.probe_max_age_seconds,
                "skew_seconds": self.skew_seconds}


class ClaimHeartbeat:
    """Records heartbeats for one claim until stopped, fenced out or unable to show life.

    Use as a context manager around processing: it beats once at entry, then every interval on a
    background thread. ``beat()`` is one synchronous attempt and returns False once the heartbeat has
    ended. The guard is tombstoned when the claim is no longer current, or when no beat has succeeded
    for ``self_fence_seconds``, so a holder that cannot prove life stops writing."""

    def __init__(self, storage, claim, guard, config, clock=None):
        if not isinstance(config, HeartbeatConfig):
            raise HeartbeatConfigError("A validated HeartbeatConfig is required")
        self._storage = storage
        self._claim = claim
        self._guard = guard
        self._config = config
        self._clock = clock or storage.utcnow
        self._stopped = Event()
        self._thread = None
        self._last_success = None
        self.beats = 0
        self.failures = 0
        self.last_error = None
        self.ended = None  # "fenced_out", "self_fenced" or None while running

    def beat(self):
        if self.ended is not None or self._guard.tombstoned:
            return False
        started = self._clock()
        if self._last_success is None:
            self._last_success = started  # the claim itself is the first evidence of life
        try:
            self._storage.record_heartbeat(self._claim, lease_seconds=self._config.lease_seconds)
        except ClaimNotCurrentError:
            self.ended = "fenced_out"
            self._guard.tombstone()
            return False
        except Exception as error:
            self.failures += 1
            self.last_error = type(error).__name__
            age = (self._clock() - self._last_success).total_seconds()
            if age >= self._config.self_fence_seconds:
                self.ended = "self_fenced"
                self._guard.tombstone()
                return False
            return True
        self._last_success = started  # conservative: the write began no earlier than this
        self.beats += 1
        self.failures = 0
        return True

    def _run(self):
        try:
            while not self._stopped.wait(self._config.interval_seconds):
                if not self.beat():
                    return
        except Exception as error:  # the writer must never raise into the worker
            self.last_error = type(error).__name__
            self.ended = "self_fenced"
            self._guard.tombstone()

    def __enter__(self):
        self.beat()
        self._thread = Thread(target=self._run, name="enterprise-heartbeat", daemon=True)
        self._thread.start()
        return self

    def __exit__(self, *exc_info):
        self._stopped.set()
        if self._thread is not None:
            self._thread.join()
        return False


class HeartbeatReader:
    """``heartbeat`` source for QueueLeaseProbe, read from storage.

    Last evidence of life is the later of the heartbeat and the job's own change time: a claim,
    intent or quarantine write is itself proof something was alive then. Nothing found is reported
    as ``last_seen`` None, never as stopped."""

    def __init__(self, storage):
        self._storage = storage

    def observe(self, run_id, job_id):
        return {"complete": True, "last_seen": last_evidence(self._storage.read_liveness_evidence(
            run_id, job_id))}


class HeartbeatVisibility:
    """``visibility`` source for QueueLeaseProbe derived from stored evidence, not the queue.

    A queue message cannot be looked up per job, so the lease is estimated as the later of the
    recorded heartbeat lease and last evidence plus ``lease_seconds``; that is never earlier than the
    real visibility time. With no evidence at all the reading is incomplete (the probe says
    "unknown"). It never reports an absent message, so it never yields "interrupted"; inject a real
    queue reader to get that."""

    def __init__(self, storage, *, lease_seconds, now):
        _positive("lease_seconds", lease_seconds)
        self._storage = storage
        self._lease = timedelta(seconds=lease_seconds)
        self._now = now

    def observe(self, run_id, job_id):
        evidence = self._storage.read_liveness_evidence(run_id, job_id)
        seen = last_evidence(evidence)
        if seen is None:
            return {"complete": False}
        visible_at = seen + self._lease
        if evidence["heartbeat"] is not None:
            visible_at = max(visible_at, evidence["heartbeat"]["lease_until"])
        return {"complete": True, "state": "hidden" if visible_at > self._now() else "visible",
                "visible_at": visible_at}


def last_evidence(evidence):
    times = [evidence["changed_at"]]
    if evidence["heartbeat"] is not None:
        times.append(evidence["heartbeat"]["beat_at"])
    times = [value for value in times if value is not None]
    return max(times) if times else None


def build_lease_probe(storage, config, *, now):
    """A QueueLeaseProbe over stored heartbeat evidence using a validated config's timings."""
    if not isinstance(config, HeartbeatConfig):
        raise HeartbeatConfigError("A validated HeartbeatConfig is required")
    return QueueLeaseProbe(
        visibility=HeartbeatVisibility(storage, lease_seconds=config.lease_seconds, now=now),
        heartbeat=HeartbeatReader(storage), now=now, **config.probe_kwargs())
