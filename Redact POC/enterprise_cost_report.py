"""Actual-vs-modelled cost reporting and pilot measurement planning.

No prices are built in. The caller supplies observed usage records and an
explicit price table that must cite its source. Reported actual cost is only
as good as that table; it is labelled as computed from user-supplied prices,
not an invoice. Pilot extrapolations are statistical ranges from a small
number of batches and are not guarantees.
"""
import json
import math

import enterprise_cost_model

ACTUAL_LABEL = ("ACTUAL USAGE x USER-SUPPLIED PRICES - not an invoice; "
                "covers only the usage records supplied")
MODELLED_LABEL = enterprise_cost_model.LABEL
PILOT_LABEL = "UNPROVEN EXTRAPOLATION from pilot samples - not a commitment"

PRICE_FIELDS = ("ai_input_price_per_million_tokens", "ai_output_price_per_million_tokens",
                "storage_price_per_10k_transactions", "queue_price_per_10k_operations",
                "hosting_cost_per_worker_hour")
PRICE_META = ("source", "currency")
CATEGORIES = ("ai", "storage", "queue", "hosting")
GOAL_FILES = 500_000
GOAL_HOURS = 72

# Two-sided 95% Student t quantiles by degrees of freedom.
_T95 = {1: 12.706, 2: 4.303, 3: 3.182, 4: 2.776, 5: 2.571, 6: 2.447, 7: 2.365,
        8: 2.306, 9: 2.262, 10: 2.228, 12: 2.179, 15: 2.131, 20: 2.086,
        30: 2.042}


class ReportError(ValueError):
    pass


def _num(name, value, positive=False):
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise ReportError(f"'{name}' must be a finite number")
    if value < 0 or (positive and value == 0):
        raise ReportError(f"'{name}' must be {'> 0' if positive else '>= 0'}")
    return float(value)


def validate_price_table(table):
    if not isinstance(table, dict):
        raise ReportError("a price table is required (no built-in prices)")
    for key in PRICE_META:
        if not isinstance(table.get(key), str) or not table[key].strip():
            raise ReportError(f"price table must state '{key}' (cite where prices came from)")
    missing = [k for k in PRICE_FIELDS if table.get(k) is None]
    if missing:
        raise ReportError("price table missing: " + ", ".join(missing))
    return {k: _num(k, table[k]) for k in PRICE_FIELDS}


def _record_cost(rec, prices):
    cat = rec.get("category")
    if cat not in CATEGORIES:
        raise ReportError(f"usage record has unknown category {cat!r}")
    if cat == "ai":
        calls = _num("calls", rec.get("calls", 1))
        cost = (_num("input_tokens", rec.get("input_tokens", 0)) * prices["ai_input_price_per_million_tokens"]
                + _num("output_tokens", rec.get("output_tokens", 0)) * prices["ai_output_price_per_million_tokens"]) / 1e6
        return cost, calls
    if cat == "storage":
        return _num("transactions", rec.get("transactions")) * prices["storage_price_per_10k_transactions"] / 1e4, 0
    if cat == "queue":
        return _num("operations", rec.get("operations")) * prices["queue_price_per_10k_operations"] / 1e4, 0
    return _num("worker_hours", rec.get("worker_hours")) * prices["hosting_cost_per_worker_hour"], 0


def actual_cost(records, price_table):
    """Aggregate injected usage records into per-category and per-file cost.

    Records: {"file_id", "category", ...quantities, "retry": bool}. Records
    without a file_id count as run-level overhead, not per-file cost.
    """
    prices = validate_price_table(price_table)
    totals = dict.fromkeys(CATEGORIES, 0.0)
    per_file = {}
    retry_ai = 0.0
    ai_calls = retry_calls = 0.0
    for rec in records:
        cost, calls = _record_cost(rec, prices)
        cat = rec["category"]
        totals[cat] += cost
        fid = rec.get("file_id")
        if fid is not None:
            per_file[fid] = per_file.get(fid, 0.0) + cost
        if cat == "ai":
            ai_calls += calls
            if rec.get("retry"):
                retry_ai += cost
                retry_calls += calls
    return {"label": ACTUAL_LABEL, "price_source": price_table["source"],
            "currency": price_table["currency"],
            "by_category": totals, "total": sum(totals.values()),
            "files_observed": len(per_file),
            "per_file": per_file,
            "ai_retry_cost": retry_ai, "ai_calls": ai_calls, "ai_retry_calls": retry_calls}


def _variance(actual, low, high):
    mid = (low + high) / 2
    return {"actual": actual, "modelled_low": low, "modelled_high": high,
            "variance_vs_midpoint": actual - mid,
            "variance_pct_vs_midpoint": None if mid == 0 else (actual - mid) / mid * 100,
            "within_modelled_range": low <= actual <= high}


def compare(records, price_table, assumptions, monitoring_actual=None):
    """Compare actuals with the model scaled to the observed file count."""
    act = actual_cost(records, price_table)
    n = act["files_observed"]
    if n == 0:
        raise ReportError("no per-file usage records; cannot compare with the model")
    model = enterprise_cost_model.estimate(assumptions)
    files = assumptions["files"]
    files_hi = files[1] if isinstance(files, (tuple, list)) else files
    files_lo = files[0] if isinstance(files, (tuple, list)) else files
    r = model["ranges"]

    def scaled(key):
        # per-file modelled cost x observed files, using each bound's own file count
        return r[key]["low"] / files_hi * n, r[key]["high"] / files_lo * n

    cats = {}
    for cat, key in (("ai", "ai"), ("storage", "storage"), ("hosting", "hosting")):
        lo, hi = scaled(key)
        cats[cat] = _variance(act["by_category"][cat], lo, hi)
    cats["queue"] = {"actual": act["by_category"]["queue"], "modelled": None,
                     "note": "the cost model has no queue component"}
    lo = sum(cats[c]["modelled_low"] for c in ("ai", "storage", "hosting"))
    hi = sum(cats[c]["modelled_high"] for c in ("ai", "storage", "hosting"))
    comparable = sum(act["by_category"][c] for c in ("ai", "storage", "hosting"))
    total = _variance(comparable, lo, hi)
    total["note"] = "excludes queue (not modelled) and monitoring"
    per_file_actual = [act["per_file"][f] for f in sorted(act["per_file"], key=str)]
    mean = act["total"] / n
    return {"labels": [ACTUAL_LABEL, MODELLED_LABEL],
            "files_observed": n, "currency": act["currency"],
            "price_source": act["price_source"],
            "categories": cats, "total_comparable": total,
            "per_file": {"actual_mean": mean, "actual_max": max(per_file_actual),
                         "modelled_low": lo / n, "modelled_high": hi / n,
                         "by_file": act["per_file"]},
            "ai_retry": {"calls": act["ai_calls"], "retry_calls": act["ai_retry_calls"],
                         "retry_cost": act["ai_retry_cost"]},
            "monitoring": ({"actual": _num("monitoring_actual", monitoring_actual),
                            "modelled": r["monitoring"]["low"], "note":
                            "model monitoring is a whole-run figure, not scaled"}
                           if monitoring_actual is not None else None),
            "caveat": "Small or unrepresentative samples do not predict full-run cost."}


# ---- pilot measurement plan -------------------------------------------------

def _t95(df):
    if df > 120:
        return 1.96
    # Use the quantile for the nearest tabulated df at or below (conservative).
    return _T95[max(k for k in _T95 if k <= max(df, 1))]


def _wilson(k, n, z=1.96):
    p = k / n
    d = 1 + z * z / n
    centre = (p + z * z / (2 * n)) / d
    half = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / d
    return max(0.0, centre - half), min(1.0, centre + half)


def pilot_plan(batches, goal_files=GOAL_FILES, goal_hours=GOAL_HOURS,
               min_batches=3, min_total_files=1000):
    """Extrapolate measured batches to the goal, or refuse on thin data.

    batches: [{"files", "failed", "retry_attempts", "elapsed_hours", "workers"}]
    Throughput is files per worker-hour. Ranges are 95% intervals; with few
    batches the t quantile widens them sharply. Worker scaling beyond the
    measured concurrency is not demonstrated by this calculation.
    """
    out = {"label": PILOT_LABEL, "goal": {"files": goal_files, "hours": goal_hours}}
    reasons = []
    tps, files_t, failed_t, retry_t = [], 0, 0, 0
    max_workers = 0
    for i, b in enumerate(batches):
        f = _num(f"batch[{i}].files", b.get("files"), positive=True)
        fail = _num(f"batch[{i}].failed", b.get("failed"))
        ret = _num(f"batch[{i}].retry_attempts", b.get("retry_attempts"))
        hrs = _num(f"batch[{i}].elapsed_hours", b.get("elapsed_hours"), positive=True)
        wk = _num(f"batch[{i}].workers", b.get("workers"), positive=True)
        if fail > f:
            raise ReportError(f"batch[{i}] has more failures than files")
        tps.append(f / (hrs * wk))
        files_t += f
        failed_t += fail
        retry_t += ret
        max_workers = max(max_workers, wk)
    n = len(tps)
    if n < min_batches:
        reasons.append(f"only {n} batches; at least {min_batches} required")
    if files_t < min_total_files:
        reasons.append(f"only {int(files_t)} files measured; at least {min_total_files} required")
    if reasons:
        out.update(status="insufficient_data", reasons=reasons)
        return out
    mean = sum(tps) / n
    sd = math.sqrt(sum((x - mean) ** 2 for x in tps) / (n - 1))
    half = _t95(n - 1) * sd / math.sqrt(n)
    tp_lo, tp_hi = mean - half, mean + half
    if tp_lo <= 0:
        out.update(status="insufficient_data",
                   reasons=["throughput varies too much for a positive lower bound; "
                            "measure more batches"])
        return out
    fail_lo, fail_hi = _wilson(failed_t, files_t)
    # Retries per file can exceed 1; scale the Wilson bounds on the share of
    # files needing a retry only when retry_attempts <= files.
    rate = retry_t / files_t
    if retry_t <= files_t:
        r_lo, r_hi = _wilson(retry_t, files_t)
    else:
        r_lo, r_hi = rate * 0.8, rate * 1.25
        reasons.append("retry attempts exceed files; retry range is a crude +/-")
    # Failed files that are re-queued need extra attempts; best/worst pairing.
    def hours_needed(tp, retry):
        return goal_files * (1 + retry) / tp  # worker-hours

    wh_best, wh_worst = hours_needed(tp_hi, r_lo), hours_needed(tp_lo, r_hi)
    workers_best = math.ceil(wh_best / goal_hours)
    workers_worst = math.ceil(wh_worst / goal_hours)
    cv = sd / mean
    flags = list(reasons)
    if n < 10:
        flags.append(f"only {n} batches; interval is wide by design")
    if cv > 0.3:
        flags.append("high batch-to-batch variation in throughput")
    if workers_worst > max_workers:
        flags.append(f"goal needs up to {workers_worst} workers but at most "
                     f"{int(max_workers)} were measured; scaling is unproven")
    if fail_hi > 0.05:
        flags.append("failure rate upper bound exceeds 5%")
    out.update(
        status="ok" if not flags else "ok_with_flags",
        sample={"batches": n, "files": files_t, "max_workers_measured": max_workers},
        throughput_files_per_worker_hour={"mean": mean, "low": tp_lo, "high": tp_hi},
        failure_rate={"observed": failed_t / files_t, "low": fail_lo, "high": fail_hi},
        retry_rate={"observed": rate, "low": r_lo, "high": r_hi},
        worker_hours_for_goal={"low": wh_best, "high": wh_worst},
        workers_for_goal={"low": workers_best, "high": workers_worst},
        average_files_per_second_required=goal_files / (goal_hours * 3600),
        flags=flags)
    return out


# ---- rendering --------------------------------------------------------------

def build_report(run_summary):
    """run_summary: {"usage_records", "price_table", "assumptions",
    optional "monitoring_actual", optional "pilot_batches"}."""
    for key in ("usage_records", "price_table", "assumptions"):
        if run_summary.get(key) is None:
            raise ReportError(f"run summary missing '{key}'")
    report = {"cost": compare(run_summary["usage_records"], run_summary["price_table"],
                              run_summary["assumptions"], run_summary.get("monitoring_actual"))}
    if run_summary.get("pilot_batches") is not None:
        report["pilot"] = pilot_plan(run_summary["pilot_batches"])
    return report


def _money(v, cur):
    return f"{v:,.4f} {cur}"


def render_report(run_summary, fmt="text"):
    report = build_report(run_summary)
    if fmt == "json":
        return json.dumps(report, indent=2, sort_keys=True)
    if fmt != "text":
        raise ReportError("fmt must be 'text' or 'json'")
    c = report["cost"]
    cur = c["currency"]
    lines = [ACTUAL_LABEL, MODELLED_LABEL, f"Price source: {c['price_source']}",
             f"Files observed: {c['files_observed']}", ""]
    for name, v in c["categories"].items():
        if v.get("modelled", 0) is None:
            lines.append(f"{name:8} actual {_money(v['actual'], cur)}  (not modelled)")
        else:
            pct = v["variance_pct_vs_midpoint"]
            lines.append(f"{name:8} actual {_money(v['actual'], cur)}  modelled "
                         f"{_money(v['modelled_low'], cur)} - {_money(v['modelled_high'], cur)}  "
                         f"variance {'n/a' if pct is None else f'{pct:+.1f}%'}  "
                         f"{'within' if v['within_modelled_range'] else 'OUTSIDE'} range")
    t = c["total_comparable"]
    lines.append(f"TOTAL    actual {_money(t['actual'], cur)}  modelled "
                 f"{_money(t['modelled_low'], cur)} - {_money(t['modelled_high'], cur)}  ({t['note']})")
    pf = c["per_file"]
    lines.append(f"Per file: actual mean {_money(pf['actual_mean'], cur)}, max "
                 f"{_money(pf['actual_max'], cur)}; modelled {_money(pf['modelled_low'], cur)} - "
                 f"{_money(pf['modelled_high'], cur)}")
    rt = c["ai_retry"]
    lines.append(f"AI calls {rt['calls']:.0f} (retries {rt['retry_calls']:.0f}, "
                 f"retry cost {_money(rt['retry_cost'], cur)})")
    lines.append(c["caveat"])
    p = report.get("pilot")
    if p:
        lines += ["", p["label"]]
        if p["status"] == "insufficient_data":
            lines.append("INSUFFICIENT DATA - no extrapolation: " + "; ".join(p["reasons"]))
        else:
            tp, w = p["throughput_files_per_worker_hour"], p["workers_for_goal"]
            lines.append(f"Throughput/worker-hour 95%: {tp['low']:.1f} - {tp['high']:.1f}")
            lines.append(f"Workers for {p['goal']['files']} files in {p['goal']['hours']}h: "
                         f"{w['low']} - {w['high']}")
            lines += ["FLAG: " + f for f in p["flags"]]
    return "\n".join(lines)


def main(argv=None):
    import argparse
    import sys
    parser = argparse.ArgumentParser(description="Render an Enterprise cost report from a JSON run summary")
    parser.add_argument("summary", help="path to run summary JSON")
    parser.add_argument("--format", choices=("text", "json"), default="text")
    args = parser.parse_args(argv)
    with open(args.summary, encoding="utf-8") as fh:
        data = json.load(fh)
    try:
        print(render_report(data, args.format))
    except (ReportError, enterprise_cost_model.AssumptionError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
