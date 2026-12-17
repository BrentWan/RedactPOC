"""Read-only preview of working-copy correlation problems."""
import json
import sys

from audit_log import AuditError, AuditLog
from reset_poc import Graph, ResetError, resolve_libraries
from sharepoint_reader import SharePointError, get_token, load_env_file, load_settings
from working_inventory import reconciliation_report, working_columns


def main():
    try:
        load_env_file()
        settings = load_settings()
        graph = Graph(get_token(settings["auth"]))
        site_id, libraries = resolve_libraries(graph, settings)
        columns = working_columns(graph, site_id, libraries, settings)
        issues = reconciliation_report(graph, libraries, columns)
        issues.extend(AuditLog(graph, settings).unresolved_document_audits())
    except (AuditError, ResetError, SharePointError, OSError, KeyError, ValueError) as error:
        print(f"Reconciliation preview stopped: {error}", file=sys.stderr)
        return 2
    print(json.dumps({"issues": issues}, indent=2))
    print("Read-only preview; no item is approved or changed. "
          "Stop processing and inspect source, copies and audit before any retry.", file=sys.stderr)
    return 1 if issues else 0


if __name__ == "__main__":
    sys.exit(main())
