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

    @property
    def verified_complete(self):
        return (self.discovered > 0 and not self.missing and not self.stuck
                and not self.blocked and not self.conflicting and not self.unexpected)

    def to_dict(self):
        return {
            "discovered": self.discovered, "terminal": self.terminal,
            "missing": self.missing, "stuck": self.stuck, "blocked": self.blocked,
            "duplicates": self.duplicates, "conflicting": self.conflicting,
            "unexpected": self.unexpected, "state_counts": self.state_counts,
            "verified_complete": self.verified_complete,
        }


def verify_completion(discovered_ids, outcomes):
    """outcomes: iterable of (item_id, state) pairs, possibly repeated."""
    discovered = list(dict.fromkeys(discovered_ids))
    dset = set(discovered)
    by_item = {}
    for item_id, state in outcomes:
        by_item.setdefault(item_id, []).append(state)

    report = CompletionReport(discovered=len(discovered))
    for item_id in discovered:
        states = by_item.get(item_id)
        if not states:
            report.missing.append(item_id)
            continue
        if any(s in BLOCKED_STATES for s in states):
            report.blocked.append(item_id)
        terminal = [s for s in states if s in TERMINAL_STATES]
        if len(terminal) > 1:
            report.duplicates.append(item_id)
            if len(set(terminal)) > 1:
                report.conflicting.append(item_id)
        if not terminal:
            report.stuck.append(item_id)
            continue
        report.terminal += 1
        final = terminal[-1]
        report.state_counts[final] = report.state_counts.get(final, 0) + 1
    report.unexpected = sorted(i for i in by_item if i not in dset)
    return report
