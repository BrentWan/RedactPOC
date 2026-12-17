"""Summarise recorded per-item AI estimates for one run reference prefix."""
import argparse
import json
import math
import re
import sys
from decimal import Decimal

from audit_log import OUTCOMES, AuditError, AuditLog
from reset_poc import Graph, ResetError
from sharepoint_reader import SharePointError, get_token, load_env_file, load_settings


def run_cost_summary(audit, prefix):
    if not isinstance(prefix, str) or not re.fullmatch(r"\d{8}_\d{4}", prefix):
        raise AuditError("Run prefix must have the form DDMMYYYY_HHMM")
    columns = audit.columns
    known = Decimal(0)
    count = unknown = pending = 0
    seen = set()
    sequences = set()
    for item in audit.graph.pages(audit.base + "/items?$expand=fields&$top=200"):
        fields = item.get("fields")
        if not isinstance(fields, dict):
            raise AuditError("An audit item has incomplete fields; no total is available")
        reference = fields.get(columns["run_reference"])
        if not isinstance(reference, str):
            raise AuditError("An audit item has no valid run reference; no total is available")
        if not reference.startswith(prefix + "_"):
            continue
        suffix = reference[len(prefix) + 1:]
        if not re.fullmatch(r"[1-9]\d{0,9}", suffix) or reference in seen:
            raise AuditError("The run has an invalid or duplicate item reference")
        seen.add(reference)
        sequences.add(int(suffix))
        count += 1
        amount = fields.get(columns["estimated_cost"])
        if amount is None:
            unknown += 1
        elif (isinstance(amount, bool) or not isinstance(amount, (int, float))
              or not math.isfinite(amount) or amount < 0):
            raise AuditError("The run contains an invalid estimated cost")
        else:
            known += Decimal(str(amount))
        outcome = fields.get(columns["outcome"])
        if outcome in (None, ""):
            pending += 1
        elif outcome not in OUTCOMES:
            raise AuditError("The run contains an invalid audit outcome")
    if not count:
        raise AuditError("No audit items were found for that run")
    missing = max(sequences) - len(sequences)
    complete = unknown == 0 and pending == 0 and missing == 0
    return {"run_prefix": prefix, "currency": "USD", "items": count,
            "unknown_cost_items": unknown, "pending_items": pending, "missing_sequence_items": missing,
            "known_ai_cost_usd": float(known),
            "estimated_ai_cost_usd": float(known) if complete else None}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("run_prefix", help="Run prefix, for example 04122026_1301")
    args = parser.parse_args(argv)
    try:
        load_env_file()
        settings = load_settings()
        graph = Graph(get_token(settings["auth"]))
        result = run_cost_summary(AuditLog(graph, settings), args.run_prefix)
    except (AuditError, ResetError, SharePointError, OSError, KeyError, ValueError) as error:
        print(f"Run cost summary stopped: {error}", file=sys.stderr)
        return 2
    print(json.dumps(result, indent=2))
    print("AI token cost estimate only; shared infrastructure and other charges are excluded. "
          "Not an invoice; the audit scan cannot lock concurrent writers.", file=sys.stderr)
    return 0 if result["estimated_ai_cost_usd"] is not None else 1


if __name__ == "__main__":
    sys.exit(main())
