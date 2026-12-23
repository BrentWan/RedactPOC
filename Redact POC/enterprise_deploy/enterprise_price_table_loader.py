"""Turn price_table.template.json into a price table for enterprise_cost_report.

The template holds PUBLIC LIST PRICES, NOT CONTRACT RATES. Two required
fields depend on workload choices and stay null in the template; this loader
derives them only from explicit caller inputs and fails closed otherwise.
"""
import json
import math
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import enterprise_cost_report as report  # noqa: E402

TEMPLATE = Path(__file__).resolve().parent / "price_table.template.json"
TABLE_OPS = ("read", "write", "batch_write", "delete", "list", "scan")
BLOB_OPS = ("read", "write", "other", "list_and_create_container")
HOSTING_PLANS = ("flex_on_demand", "flex_always_ready", "premium")


class PriceTableError(ValueError):
    pass


def load_template(path=TEMPLATE):
    with open(path, encoding="utf-8") as fh:
        return json.load(fh)


def _positive(name, value):
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value <= 0:
        raise PriceTableError(f"'{name}' must be a finite number > 0")
    return float(value)


def blended_storage_price(template, mix, redundancy="LRS"):
    """mix: {"table_read": share, "blob_write": share, ...}; shares sum to 1."""
    storage = template["components"]["storage"]
    prices = {}
    for op in TABLE_OPS:
        prices["table_" + op] = storage["table_operations_per_10k"][redundancy][op]
    for op in BLOB_OPS:
        prices["blob_" + op] = storage["blob_hot_operations_per_10k"][redundancy][op]
    if not isinstance(mix, dict) or not mix:
        raise PriceTableError("a storage transaction mix is required (no default)")
    unknown = sorted(set(mix) - set(prices))
    if unknown:
        raise PriceTableError("unknown storage operation(s): " + ", ".join(unknown))
    shares = [_positive(f"mix[{k}]", v) for k, v in mix.items()]
    if abs(sum(shares) - 1) > 1e-6:
        raise PriceTableError("storage mix shares must sum to 1")
    return sum(prices[k] * v for k, v in mix.items())


def worker_hour_price(template, hosting):
    """hosting: {"plan", "instance_memory_gb"} plus "vcpu" for premium.

    One worker-hour is one instance busy for one hour. The monthly free grant,
    per-execution charges and idle always-warm instances are not included.
    """
    if not isinstance(hosting, dict) or hosting.get("plan") not in HOSTING_PLANS:
        raise PriceTableError("hosting plan must be one of " + ", ".join(HOSTING_PLANS))
    gb = _positive("instance_memory_gb", hosting.get("instance_memory_gb"))
    comp = template["components"]["hosting"]
    plan = hosting["plan"]
    if plan == "flex_on_demand":
        return gb * 3600 * comp["flex_consumption"]["on_demand_execution_per_gb_second"]["value"]
    if plan == "flex_always_ready":
        flex = comp["flex_consumption"]
        return gb * 3600 * (flex["always_ready_baseline_per_gb_second"]["value"]
                            + flex["always_ready_execution_per_gb_second"]["value"])
    vcpu = _positive("vcpu", hosting.get("vcpu"))
    prem = comp["premium"]
    return vcpu * prem["vcpu_per_hour"]["value"] + gb * prem["memory_per_gib_hour"]["value"]


def build_price_table(template, storage_mix=None, hosting=None, redundancy="LRS"):
    if redundancy not in ("LRS", "ZRS"):
        raise PriceTableError("redundancy must be LRS or ZRS")
    table = {k: v for k, v in template.items() if k in report.PRICE_META + report.PRICE_FIELDS}
    table["storage_price_per_10k_transactions"] = blended_storage_price(template, storage_mix, redundancy)
    table["hosting_cost_per_worker_hour"] = worker_hour_price(template, hosting)
    table["source"] += f" Redundancy {redundancy}; derived storage/hosting rates use caller-supplied mix and sizing."
    report.validate_price_table(table)
    return table
