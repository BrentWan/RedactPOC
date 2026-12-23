"""Preview unverified Enterprise storage access requirements; never applies them."""

import argparse
import json
import re
import sys

from auth_settings_preview import require_identifier
from coordinator_storage import validate_storage_names


def preview_storage_access(*, subscription_id, resource_group, enterprise_account,
                           existing_function_account, table_name, coordinator_object_id, worker_object_id):
    subscription_id = require_identifier(subscription_id, "subscription ID")
    coordinator_object_id = require_identifier(coordinator_object_id, "coordinator principal object ID")
    worker_object_id = require_identifier(worker_object_id, "worker principal object ID")
    if coordinator_object_id == worker_object_id:
        raise ValueError("Coordinator and worker principal object IDs must be different")
    if (not isinstance(resource_group, str) or re.fullmatch(r"[\w.()\-]{1,90}", resource_group) is None
            or resource_group.endswith(".")):
        raise ValueError("A valid resource group name is required")
    validate_storage_names(enterprise_account, table_name)
    validate_storage_names(existing_function_account, table_name)
    if enterprise_account == existing_function_account:
        raise ValueError("Enterprise and existing Function storage accounts must be different")

    account_scope = (f"/subscriptions/{subscription_id}/resourceGroups/{resource_group}"
                     f"/providers/Microsoft.Storage/storageAccounts/{enterprise_account}")
    return {
        "status": "offline_preview_only_not_verified",
        "supplied_existing_function_account": existing_function_account,
        "enterprise_storage_account_scope": account_scope,
        "candidate_coordinator_grant": {
            "principal_object_id": coordinator_object_id,
            "role": "Storage Table Data Contributor",
            "scope": f"{account_scope}/tableServices/default/tables/{table_name}",
            "warning": "This role also permits table deletion; assess a narrower custom role before use.",
        },
        "candidate_custom_role_permissions": {
            "status": "unverified_not_a_role_definition",
            "actions": [],
            "data_actions": [
                "Microsoft.Storage/storageAccounts/tableServices/tables/entities/read",
                "Microsoft.Storage/storageAccounts/tableServices/tables/entities/add/action",
                "Microsoft.Storage/storageAccounts/tableServices/tables/entities/update/action",
            ],
            "intended_assignment_scope": f"{account_scope}/tableServices/default/tables/{table_name}",
            "warning": (
                "Candidate for the current admission operations only; Azure behavior and effective access "
                "are unverified. Entity updates are not restricted to particular rows."
            ),
        },
        "worker_principal_object_id": worker_object_id,
        "requirements_not_verified": [
            "Confirm both supplied account names and both principal object IDs in the target environment.",
            "Set and verify AllowSharedKeyAccess=false on the separate Enterprise account only.",
            "Verify coordinator access and absence of worker direct admission-table access, including inherited roles.",
            "Review all principals, management permissions, role assignments, conditions, keys and SAS paths.",
            "Restrict who can change role assignments or re-enable Shared Key, and verify those restrictions.",
            "Test coordinator reads, queries, inserts, conditional updates and admission transactions in Azure.",
            "Verify coordinator entity and table deletion are denied and worker reads and writes are denied.",
            "Test the chosen role and transaction operations in an approved Azure environment.",
        ],
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--subscription-id", required=True)
    parser.add_argument("--resource-group", required=True)
    parser.add_argument("--enterprise-account", required=True)
    parser.add_argument("--existing-function-account", required=True)
    parser.add_argument("--table-name", required=True)
    parser.add_argument("--coordinator-object-id", required=True)
    parser.add_argument("--worker-object-id", required=True)
    args = parser.parse_args()
    try:
        result = preview_storage_access(
            subscription_id=args.subscription_id, resource_group=args.resource_group,
            enterprise_account=args.enterprise_account, existing_function_account=args.existing_function_account,
            table_name=args.table_name, coordinator_object_id=args.coordinator_object_id,
            worker_object_id=args.worker_object_id)
    except ValueError as error:
        parser.error(str(error))
    print("Preview only; not verified or applied. Protect identity and resource metadata.", file=sys.stderr)
    print(json.dumps(result, indent=2))
