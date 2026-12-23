"""Go / hold / stop decision for a phased Enterprise batch (pure local logic).

Takes one batch's measured results and returns GO, HOLD or STOP with reason
codes. Fail closed: any missing, malformed or inconsistent measurement can never
produce GO. A reconciliation-blocked job or any failed integrity check never
produces GO. Threshold defaults are PROPOSED values for the user to tune (see
enterprise_deploy/phased_rollout_plan.md); they are not validated limits.
Output holds counts, rates and codes only - no document content or personal data.
"""
import math
from dataclasses import dataclass, field

GO, HOLD, STOP = "GO", "HOLD", "STOP"

COUNT_FIELDS = ("files_attempted", "succeeded", "to_be_checked", "uncertain", "stopped",
                "failed", "unfinished", "retry_attempts", "reconciliation_blocked",
                "audit_mismatches", "dead_lettered", "throttled_requests", "total_requests")
NUMBER_FIELDS = ("cost_per_file_actual", "cost_per_file_modelled_high",
                 "throughput_per_worker_hour", "modelled_throughput_per_worker_hour",
                 "oldest_queue_age_seconds")
BOOL_FIELDS = ("completion_verified", "marker_release_verified", "audit_reconciled",
               "uncertain_reviewed", "rule_snapshot_recorded")
OPTIONAL_NUMBER_FIELDS = ("previous_uncertain_rate",)
TERMINAL_FIELDS = ("succeeded", "to_be_checked", "uncertain", "stopped", "failed")

# name -> (hold at or above, stop at or above); throughput is a fraction of the
# modelled figure and is below-is-bad, so it is handled separately.
_BASE = {
    "failure_rate": (0.02, 0.10),
    "retry_rate": (0.10, 0.25),
    "uncertain_rate": (0.15, 0.30),
    "uncertain_rate_rise": (0.05, 0.15),
    "cost_ratio_vs_model_high": (1.10, 1.50),
    "queue_age_seconds": (3600, 4 * 3600),
    "throttle_rate": (0.01, 0.05),
}
_PHASE_OVERRIDES = {
    1: {},
    2: {"failure_rate": (0.015, 0.05), "retry_rate": (0.08, 0.20)},
    3: {"failure_rate": (0.01, 0.03), "retry_rate": (0.06, 0.15)},
    4: {"failure_rate": (0.01, 0.02), "retry_rate": (0.05, 0.10)},
}
# throughput as a fraction of modelled: (hold below, stop below)
_THROUGHPUT_FRACTION = (0.70, 0.30)
MIN_FILES_FOR_RATE_STOP = 50


class GateConfigError(ValueError):
    pass


@dataclass(frozen=True)
class GateReason:
    code: str
    severity: str  # HOLD or STOP
    message: str


@dataclass(frozen=True)
class GateResult:
    verdict: str
    reasons: tuple = field(default_factory=tuple)
    rates: dict = field(default_factory=dict)
    note: str = "Thresholds are proposed defaults for the user to tune."

    def to_dict(self):
        return {"verdict": self.verdict, "note": self.note, "rates": dict(self.rates),
                "reasons": [{"code": r.code, "severity": r.severity, "message": r.message}
                            for r in self.reasons]}


def default_thresholds(phase):
    if phase not in _PHASE_OVERRIDES:
        raise GateConfigError("phase must be 1, 2, 3 or 4")
    merged = {**_BASE, **_PHASE_OVERRIDES[phase]}
    merged["throughput_fraction"] = _THROUGHPUT_FRACTION
    merged["min_files_for_rate_stop"] = MIN_FILES_FOR_RATE_STOP
    return merged


def _merge_thresholds(phase, overrides):
    result = default_thresholds(phase)
    for key, value in (overrides or {}).items():
        if key not in result:
            raise GateConfigError(f"unknown threshold {key!r}")
        if key == "min_files_for_rate_stop":
            if isinstance(value, bool) or not isinstance(value, int) or value < 1:
                raise GateConfigError("min_files_for_rate_stop must be a positive integer")
        else:
            if (not isinstance(value, (tuple, list)) or len(value) != 2
                    or any(isinstance(v, bool) or not isinstance(v, (int, float))
                           or not math.isfinite(v) or v < 0 for v in value)):
                raise GateConfigError(f"threshold {key!r} must be (hold, stop) non-negative numbers")
            hold, stop = value
            bad_order = hold < stop if key == "throughput_fraction" else hold > stop
            if bad_order:
                raise GateConfigError(f"threshold {key!r} has hold beyond stop")
            value = (float(hold), float(stop))
        result[key] = value
    return result


def _is_count(value):
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


def _is_number(value):
    return (isinstance(value, (int, float)) and not isinstance(value, bool)
            and math.isfinite(value) and value >= 0)


def evaluate_batch(metrics, phase, thresholds=None):
    """Return a GateResult for one batch. Never raises for bad metrics (holds instead)."""
    limits = _merge_thresholds(phase, thresholds)
    reasons = []
    rates = {}

    def add(code, severity, message):
        reasons.append(GateReason(code, severity, message))

    if not isinstance(metrics, dict):
        add("metrics_missing", HOLD, "no measurements supplied")
        return GateResult(HOLD, tuple(reasons), rates)

    bad = []
    for name in COUNT_FIELDS:
        if not _is_count(metrics.get(name)):
            bad.append(name)
    for name in NUMBER_FIELDS:
        if not _is_number(metrics.get(name)):
            bad.append(name)
    for name in BOOL_FIELDS:
        if not isinstance(metrics.get(name), bool):
            bad.append(name)
    prev = metrics.get("previous_uncertain_rate")
    if prev is not None and not (_is_number(prev) and prev <= 1):
        bad.append("previous_uncertain_rate")
    for name in bad:
        add("missing_or_invalid:" + name, HOLD, f"{name} is missing or invalid (fail closed)")
    if bad:
        # Without trustworthy numbers only the unconditional hard stops can still be judged.
        blocked = metrics.get("reconciliation_blocked")
        if _is_count(blocked) and blocked > 0:
            add("reconciliation_blocked", HOLD, f"{blocked} reconciliation-blocked job(s)")
        return GateResult(STOP if any(r.severity == STOP for r in reasons) else HOLD,
                          tuple(reasons), rates)

    attempted = metrics["files_attempted"]
    terminal = sum(metrics[name] for name in TERMINAL_FIELDS)
    if attempted == 0:
        add("empty_batch", HOLD, "no files attempted")
    elif terminal + metrics["unfinished"] != attempted:
        add("counts_inconsistent", HOLD,
            "terminal outcomes plus unfinished do not equal files attempted")
    if metrics["total_requests"] < metrics["throttled_requests"]:
        add("counts_inconsistent", HOLD, "throttled requests exceed total requests")
    if metrics["uncertain"] + metrics["failed"] > attempted:
        add("counts_inconsistent", HOLD, "outcome counts exceed files attempted")

    # Hard integrity gates.
    if metrics["reconciliation_blocked"] > 0:
        add("reconciliation_blocked", HOLD,
            f"{metrics['reconciliation_blocked']} reconciliation-blocked job(s); must be zero")
    if metrics["audit_mismatches"] > 0:
        add("audit_mismatch", STOP,
            f"{metrics['audit_mismatches']} audit/job mismatch(es); integrity not proven")
    if metrics["dead_lettered"] > 0:
        add("dead_lettered", HOLD, f"{metrics['dead_lettered']} dead-lettered message(s)")
    if metrics["unfinished"] > 0:
        add("unfinished_jobs", HOLD, f"{metrics['unfinished']} job(s) not terminal")
    for name, label in (("completion_verified", "completion not verified"),
                        ("marker_release_verified", "marker release not verified"),
                        ("audit_reconciled", "audit not reconciled"),
                        ("uncertain_reviewed", "Uncertain items not reviewed"),
                        ("rule_snapshot_recorded", "rule change log / next-run snapshot not recorded")):
        if not metrics[name]:
            add(name, HOLD, label)

    if attempted > 0:
        rates = {
            "failure_rate": metrics["failed"] / attempted,
            "retry_rate": metrics["retry_attempts"] / attempted,
            "uncertain_rate": metrics["uncertain"] / attempted,
        }
        stop_allowed = attempted >= limits["min_files_for_rate_stop"]
        for key in ("failure_rate", "retry_rate", "uncertain_rate"):
            _grade(add, key, rates[key], limits[key], stop_allowed, high_is_bad=True)
        if prev is not None:
            rise = rates["uncertain_rate"] - prev
            rates["uncertain_rate_rise"] = rise
            _grade(add, "uncertain_rate_rise", rise, limits["uncertain_rate_rise"],
                   stop_allowed, high_is_bad=True)
        if metrics["total_requests"] > 0:
            rates["throttle_rate"] = metrics["throttled_requests"] / metrics["total_requests"]
            _grade(add, "throttle_rate", rates["throttle_rate"], limits["throttle_rate"],
                   stop_allowed, high_is_bad=True)
    if metrics["cost_per_file_modelled_high"] > 0:
        ratio = metrics["cost_per_file_actual"] / metrics["cost_per_file_modelled_high"]
        rates["cost_ratio_vs_model_high"] = ratio
        _grade(add, "cost_ratio_vs_model_high", ratio, limits["cost_ratio_vs_model_high"],
               True, high_is_bad=True)
    else:
        add("missing_or_invalid:cost_per_file_modelled_high", HOLD,
            "modelled cost per file must be above zero to compare (fail closed)")
    if metrics["modelled_throughput_per_worker_hour"] > 0:
        frac = (metrics["throughput_per_worker_hour"]
                / metrics["modelled_throughput_per_worker_hour"])
        rates["throughput_fraction_of_model"] = frac
        hold_below, stop_below = limits["throughput_fraction"]
        if frac < stop_below:
            add("throughput_fraction_of_model", STOP,
                f"throughput {frac:.2f} of model is below stop {stop_below:.2f}")
        elif frac < hold_below:
            add("throughput_fraction_of_model", HOLD,
                f"throughput {frac:.2f} of model is below hold {hold_below:.2f}")
    else:
        add("missing_or_invalid:modelled_throughput_per_worker_hour", HOLD,
            "modelled throughput must be above zero to compare (fail closed)")
    _grade(add, "queue_age_seconds", metrics["oldest_queue_age_seconds"],
           limits["queue_age_seconds"], True, high_is_bad=True)

    if any(r.severity == STOP for r in reasons):
        verdict = STOP
    elif reasons:
        verdict = HOLD
    else:
        verdict = GO
    return GateResult(verdict, tuple(reasons), rates)


def _grade(add, name, value, limit, stop_allowed, high_is_bad):
    hold_at, stop_at = limit
    if value >= stop_at:
        add(name, STOP if stop_allowed else HOLD,
            f"{name} {value:.4g} at or above stop {stop_at:g}"
            + ("" if stop_allowed else " (sample too small to stop; holding)"))
    elif value >= hold_at:
        add(name, HOLD, f"{name} {value:.4g} at or above hold {hold_at:g}")
