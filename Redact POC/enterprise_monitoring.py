"""Monitoring status summary and retention decisions (pure local logic).

Times are epoch seconds passed in explicitly so behavior is deterministic.
"""
from dataclasses import dataclass

TERMINAL = frozenset({"succeeded", "failed", "uncertain", "skipped"})
BLOCKED = frozenset({"reconciliation"})  # always reported stuck, regardless of age


class StatusAccumulator:
    """Streaming form of status_summary: add each item once, then read summary()."""

    def __init__(self, now, stuck_after_seconds, window_seconds=3600, max_listed=None):
        self._now = now
        self._stuck_after = stuck_after_seconds
        self._window = window_seconds
        self._max_listed = max_listed
        self.counts = {}
        self.stuck = []
        self.blocked = []
        self.stuck_count = self.blocked_count = self.total_items = self.recent_terminal = 0

    def add(self, it):
        self.total_items += 1
        state = it["state"]
        self.counts[state] = self.counts.get(state, 0) + 1
        age = self._now - it["updated_at"]
        is_stuck = False
        if state in BLOCKED:
            self.blocked_count += 1
            if self._max_listed is None or len(self.blocked) < self._max_listed:
                self.blocked.append(it["item_id"])
            is_stuck = True
        elif state not in TERMINAL and age > self._stuck_after:
            is_stuck = True
        if is_stuck:
            self.stuck_count += 1
            if self._max_listed is None or len(self.stuck) < self._max_listed:
                self.stuck.append(it["item_id"])
        if state in TERMINAL and age <= self._window:
            self.recent_terminal += 1

    def summary(self, total_expected=None):
        terminal = sum(c for s, c in self.counts.items() if s in TERMINAL)
        total = total_expected if total_expected is not None else self.total_items
        rate_per_hour = self.recent_terminal * 3600.0 / self._window
        remaining = max(total - terminal, 0)
        eta_hours = (remaining / rate_per_hour) if rate_per_hour > 0 and remaining else (
            0.0 if remaining == 0 else None)  # None: no recent throughput, ETA unknown
        if self.blocked_count:
            eta_hours = None  # an ETA would hide work that cannot finish unaided
        return {
            "total": total, "terminal": terminal, "remaining": remaining,
            "state_counts": self.counts, "stuck": sorted(self.stuck), "blocked": sorted(self.blocked),
            "stuck_count": self.stuck_count, "blocked_count": self.blocked_count,
            "recent_rate_per_hour": rate_per_hour, "eta_hours": eta_hours,
            "unproven": "ETA extrapolates the recent window only",
        }


def status_summary(items, now, stuck_after_seconds, total_expected=None, window_seconds=3600,
                   max_listed=None):
    """items: iterable (consumed once) of dicts with item_id, state, updated_at (epoch seconds).

    updated_at may be -inf when the change time is unknown; such an item is never recent and,
    unless terminal, counts as stuck. max_listed caps the listed ids; *_count stay exact.
    """
    accumulator = StatusAccumulator(now, stuck_after_seconds, window_seconds, max_listed)
    for it in items:
        accumulator.add(it)
    return accumulator.summary(total_expected)


@dataclass(frozen=True)
class RetentionPolicy:
    days_by_kind: dict          # required, e.g. {"manifest": N, ...}; no defaults
    require_verified_complete: bool = True


def retention_decisions(artifacts, policy, now, run_verified_complete, legal_holds=()):
    """artifacts: dicts with name, kind, created_at (epoch seconds).

    Returns (delete, keep) name lists. Unknown kinds, held artifacts and
    unverified runs are always kept.
    """
    delete, keep = [], []
    holds = set(legal_holds)
    for a in artifacts:
        days = policy.days_by_kind.get(a["kind"])
        expired = days is not None and now - a["created_at"] >= days * 86400
        if (expired and a["name"] not in holds
                and (run_verified_complete or not policy.require_verified_complete)):
            delete.append(a["name"])
        else:
            keep.append(a["name"])
    return delete, keep
