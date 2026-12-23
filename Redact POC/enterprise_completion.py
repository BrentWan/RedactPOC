"""Completion verification: reconcile discovered items against recorded outcomes.

Pure logic over injected data. A run is only "verified complete" when every
discovered item has exactly one terminal outcome and nothing is unknown.
Absence of records is never treated as proof of completion.
"""
from dataclasses import dataclass, field

TERMINAL_STATES = frozenset({"succeeded", "failed", "uncertain", "skipped"})
BLOCKED_STATES = frozenset({"reconciliation"})  # unresolved write/claim; never complete


@dataclass
class CompletionReport:
    discovered: int = 0
    terminal: int = 0
    missing: list = field(default_factory=list)      # discovered, no outcome
    stuck: list = field(default_factory=list)        # non-terminal outcome
    blocked: list = field(default_factory=list)      # any reconciliation outcome
    duplicates: list = field(default_factory=list)   # >1 terminal outcome
    conflicting: list = field(default_factory=list)  # duplicates with differing states
    unexpected: list = field(default_factory=list)   # outcome for undiscovered item
    state_counts: dict = field(default_factory=dict)
    counts: dict = field(default_factory=dict)       # exact totals per list, even when lists are capped
    max_listed: int | None = None                    # cap on listed ids per category; None lists all

    def note(self, category, item_id):
        self.counts[category] = self.counts.get(category, 0) + 1
        listed = getattr(self, category)
        if self.max_listed is None or len(listed) < self.max_listed:
            listed.append(item_id)

    @property
    def verified_complete(self):
        blockers = ("missing", "stuck", "blocked", "conflicting", "unexpected")
        return self.discovered > 0 and not any(self.counts.get(name) for name in blockers)

    def to_dict(self):
        return {
            "discovered": self.discovered, "terminal": self.terminal,
            "missing": self.missing, "stuck": self.stuck, "blocked": self.blocked,
            "duplicates": self.duplicates, "conflicting": self.conflicting,
            "unexpected": self.unexpected, "state_counts": self.state_counts,
            "counts": dict(self.counts),
            "truncated": any(self.counts.get(name, 0) > len(getattr(self, name)) for name in self.counts),
            "verified_complete": self.verified_complete,
        }


def verify_completion(discovered_ids, outcomes):
    """outcomes: iterable of (item_id, state) pairs, possibly repeated."""
    report = CompletionReport()
    accumulate_completion(report, discovered_ids, outcomes)
    return report


def accumulate_completion(report, discovered_ids, outcomes):
    """Fold one disjoint slice (e.g. one id-prefix bucket) into report.

    Memory is bounded by the slice, so a run can be verified bucket by bucket; every discovered
    id must be in exactly one slice and every outcome in the slice of its id.
    """
    discovered = list(dict.fromkeys(discovered_ids))
    dset = set(discovered)
    by_item = {}
    for item_id, state in outcomes:
        by_item.setdefault(item_id, []).append(state)

    report.discovered += len(discovered)
    for item_id in discovered:
        states = by_item.get(item_id)
        if not states:
            report.note("missing", item_id)
            continue
        if any(s in BLOCKED_STATES for s in states):
            report.note("blocked", item_id)
        terminal = [s for s in states if s in TERMINAL_STATES]
        if len(terminal) > 1:
            report.note("duplicates", item_id)
            if len(set(terminal)) > 1:
                report.note("conflicting", item_id)
        if not terminal:
            report.note("stuck", item_id)
            continue
        report.terminal += 1
        final = terminal[-1]
        report.state_counts[final] = report.state_counts.get(final, 0) + 1
    for item_id in sorted(i for i in by_item if i not in dset):
        report.note("unexpected", item_id)
