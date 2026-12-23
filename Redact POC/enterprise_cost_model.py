"""Cost and throughput model for the provisional 500,000-file / 72-hour goal.

UNPROVEN ESTIMATE ONLY. Every price, token count, rate and multiplier is a
required caller-supplied assumption; this module holds no prices or defaults.
Results are low/high ranges and must not be quoted as measured cost or time.
"""
import math

LABEL = "UNPROVEN ESTIMATE - derived solely from caller-supplied assumptions"

REQUIRED = (
    "files", "deadline_hours",
    "ai_input_tokens_per_doc", "ai_output_tokens_per_doc",
    "ai_input_price_per_million_tokens", "ai_output_price_per_million_tokens",
    "storage_transactions_per_doc", "storage_price_per_10k_transactions",
    "hosting_cost_per_worker_hour", "docs_per_worker_hour",
    "retry_rate", "monitoring_cost_total",
)


class AssumptionError(ValueError):
    pass


def _pair(name, value):
    """Accept a scalar or (low, high); return (low, high)."""
    if value is None:
        raise AssumptionError(f"assumption '{name}' is required (no defaults)")
    low, high = (value, value) if isinstance(value, (int, float)) else value
    if low < 0 or high < low:
        raise AssumptionError(f"assumption '{name}' must satisfy 0 <= low <= high")
    return float(low), float(high)


def estimate(assumptions):
    missing = [k for k in REQUIRED if assumptions.get(k) is None]
    if missing:
        raise AssumptionError("missing required assumptions: " + ", ".join(missing))
    a = {k: _pair(k, assumptions[k]) for k in REQUIRED}
    if a["docs_per_worker_hour"][0] <= 0:
        raise AssumptionError("docs_per_worker_hour must be greater than 0")
    if a["deadline_hours"][0] <= 0:
        raise AssumptionError("deadline_hours must be greater than 0")

    out = {"label": LABEL, "assumptions": assumptions}
    ranges = {}
    for idx, bound in enumerate(("low", "high")):
        g = {k: v[idx] for k, v in a.items()}
        attempts = g["files"] * (1 + g["retry_rate"])  # retries re-run the whole doc
        ai = attempts * (
            g["ai_input_tokens_per_doc"] * g["ai_input_price_per_million_tokens"]
            + g["ai_output_tokens_per_doc"] * g["ai_output_price_per_million_tokens"]
        ) / 1e6
        storage = attempts * g["storage_transactions_per_doc"] * g["storage_price_per_10k_transactions"] / 1e4
        # Fewest workers that meet the deadline at this bound's throughput.
        workers = math.ceil(attempts / (g["docs_per_worker_hour"] * g["deadline_hours"]))
        worker_hours = attempts / g["docs_per_worker_hour"]
        hosting = worker_hours * g["hosting_cost_per_worker_hour"]
        ranges[bound] = {
            "attempts": attempts, "ai": ai, "storage": storage, "hosting": hosting,
            "monitoring": g["monitoring_cost_total"],
            "total": ai + storage + hosting + g["monitoring_cost_total"],
            "workers_needed": workers, "worker_hours": worker_hours,
        }
    # Low/high of each output pair independently; the low/high of inputs need
    # not be ordered consistently (e.g. higher throughput lowers cost), so sort.
    result = {}
    for key in ranges["low"]:
        pair = sorted((ranges["low"][key], ranges["high"][key]))
        result[key] = {"low": pair[0], "high": pair[1]}
    out["ranges"] = result
    return out
