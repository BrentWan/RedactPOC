"""Monitoring status summary and retention decisions (pure local logic).

Times are epoch seconds passed in explicitly so behavior is deterministic.
"""
from dataclasses import dataclass

TERMINAL = frozenset({"succeeded", "failed", "uncertain", "skipped"})
BLOCKED = frozenset({"reconciliation"})  # always reported stuck, regardless of age


def status_summary(items, now, stuck_after_seconds, total_expected=None, window_seconds=3600):
    """items: iterable of dicts with item_id, state, updated_at (epoch seconds)."""
    items = list(items)
    counts = {}
    stuck = []
    blocked = []
    recent_terminal = 0
    for it in items:
        state = it["state"]
        counts[state] = counts.get(state, 0) + 1
        age = now - it["updated_at"]
        if state in BLOCKED:
            blocked.append(it["item_id"])
            stuck.append(it["item_id"])
        elif state not in TERMINAL and age > stuck_after_seconds:
            stuck.append(it["item_id"])
        if state in TERMINAL and age <= window_seconds:
            recent_terminal += 1
    terminal = sum(c for s, c in counts.items() if s in TERMINAL)
    total = total_expected if total_expected is not None else len(items)
    rate_per_hour = recent_terminal * 3600.0 / window_seconds
    remaining = max(total - terminal, 0)
    eta_hours = (remaining / rate_per_hour) if rate_per_hour > 0 and remaining else (
        0.0 if remaining == 0 else None)  # None: no recent throughput, ETA unknown
    if blocked:
        eta_hours = None  # an ETA would hide work that cannot finish unaided
    return {
        "total": total, "terminal": terminal, "remaining": remaining,
        "state_counts": counts, "stuck": sorted(stuck), "blocked": sorted(blocked),
        "recent_rate_per_hour": rate_per_hour, "eta_hours": eta_hours,
        "unproven": "ETA extrapolates the recent window only",
    }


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
