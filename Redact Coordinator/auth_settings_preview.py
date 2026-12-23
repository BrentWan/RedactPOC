"""Preview unvalidated coordinator authentication settings; never applies them."""

import argparse
import json
import sys
import uuid
from pathlib import Path


AUTHORITY_ENDPOINTS = {
    "global": "https://login.microsoftonline.com",
    "us-government": "https://login.microsoftonline.us",
    "china": "https://login.partner.microsoftonline.cn",
}


def require_identifier(value, label="identity"):
    if not isinstance(value, str):
        raise ValueError(f"An explicit canonical nonzero {label} is required")
    try:
        parsed = uuid.UUID(value)
    except ValueError as error:
        raise ValueError(f"An explicit canonical nonzero {label} is required") from error
    if not parsed.int or str(parsed) != value:
        raise ValueError(f"An explicit canonical nonzero {label} is required")
    return value


def preview_auth_settings(*, cloud, tenant_id, coordinator_app_id, worker_app_id, worker_object_id):
    if not isinstance(cloud, str) or cloud not in AUTHORITY_ENDPOINTS:
        raise ValueError("An explicit supported Azure cloud is required")
    tenant_id = require_identifier(tenant_id)
    coordinator_app_id = require_identifier(coordinator_app_id)
    worker_app_id = require_identifier(worker_app_id)
    worker_object_id = require_identifier(worker_object_id)
    if coordinator_app_id == worker_app_id:
        raise ValueError("The coordinator and worker applications must be separate")
    return {
        "properties": {
            "platform": {"enabled": True},
            "globalValidation": {
                "requireAuthentication": True,
                "unauthenticatedClientAction": "Return401",
                "excludedPaths": [],
            },
            "httpSettings": {"requireHttps": True},
            "identityProviders": {
                "azureActiveDirectory": {
                    "enabled": True,
                    "registration": {
                        "clientId": coordinator_app_id,
                        "openIdIssuer": f"{AUTHORITY_ENDPOINTS[cloud]}/{tenant_id}/v2.0",
                    },
                    "validation": {
                        "allowedAudiences": [coordinator_app_id],
                        "defaultAuthorizationPolicy": {
                            "allowedApplications": [worker_app_id],
                            "allowedPrincipals": {"identities": [worker_object_id]},
                        },
                    },
                },
            },
        },
    }


def compare_auth_settings(actual, *, cloud, tenant_id, coordinator_app_id, worker_app_id, worker_object_id):
    """Compare selected fields only; this does not verify Azure or authorize requests."""
    expected = preview_auth_settings(cloud=cloud, tenant_id=tenant_id, coordinator_app_id=coordinator_app_id,
                                     worker_app_id=worker_app_id, worker_object_id=worker_object_id)
    mismatches = []

    def compare(value, wanted, path):
        if isinstance(wanted, dict):
            for key, child in wanted.items():
                compare(value.get(key) if isinstance(value, dict) else None, child, f"{path}.{key}")
        elif type(value) is not type(wanted) or value != wanted:
            mismatches.append(path)

    compare(actual, expected, "")
    properties = actual.get("properties") if isinstance(actual, dict) else None
    platform = properties.get("platform") if isinstance(properties, dict) else None
    if not isinstance(platform, dict) or platform.get("configFilePath") not in (None, ""):
        mismatches.append("properties.platform.configFilePath")
    providers = properties.get("identityProviders") if isinstance(properties, dict) else None
    if isinstance(providers, dict):
        for name, provider in providers.items():
            if name == "azureActiveDirectory":
                continue
            if name == "customOpenIdConnectProviders":
                disabled = provider == {}
            else:
                disabled = isinstance(provider, dict) and provider.get("enabled") is False
            if not disabled:
                mismatches.append("properties.identityProviders.otherProviders")
                break
        aad = providers.get("azureActiveDirectory")
        validation = aad.get("validation") if isinstance(aad, dict) else None
        policy = validation.get("defaultAuthorizationPolicy") if isinstance(validation, dict) else None
        principals = policy.get("allowedPrincipals") if isinstance(policy, dict) else None
        if not isinstance(principals, dict) or principals.get("groups", []) != []:
            mismatches.append(
                "properties.identityProviders.azureActiveDirectory.validation.defaultAuthorizationPolicy.allowedPrincipals.groups")
        if isinstance(principals, dict) and set(principals) - {"identities", "groups"}:
            mismatches.append(
                "properties.identityProviders.azureActiveDirectory.validation.defaultAuthorizationPolicy.allowedPrincipals.other")
    return [path.lstrip(".") for path in mismatches]


def _read_comparison(path):
    def unique_keys(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise ValueError("Duplicate JSON keys")
            result[key] = value
        return result

    def reject_constant(value):
        raise ValueError("Invalid JSON constant")

    with Path(path).open("rb") as source:
        contents = source.read(1024 * 1024 + 1)
    if len(contents) > 1024 * 1024:
        raise ValueError("Comparison file exceeds size limit")
    return json.loads(contents.decode("utf-8"), object_pairs_hook=unique_keys, parse_constant=reject_constant)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cloud", choices=AUTHORITY_ENDPOINTS, required=True)
    parser.add_argument("--tenant-id", required=True)
    parser.add_argument("--coordinator-app-id", required=True)
    parser.add_argument("--worker-app-id", required=True)
    parser.add_argument("--worker-object-id", required=True)
    parser.add_argument("--compare-file", help="Compare selected fields of an existing local JSON file")
    args = parser.parse_args()
    try:
        settings = {"cloud": args.cloud, "tenant_id": args.tenant_id, "coordinator_app_id": args.coordinator_app_id,
                    "worker_app_id": args.worker_app_id, "worker_object_id": args.worker_object_id}
        result = preview_auth_settings(**settings)
    except ValueError as error:
        parser.error(str(error))
    if args.compare_file is not None:
        try:
            actual = _read_comparison(args.compare_file)
        except (OSError, UnicodeError, ValueError, RecursionError):
            parser.error("Cannot read a valid comparison JSON file")
        mismatches = compare_auth_settings(actual, **settings)
        status = "preview_fields_differ" if mismatches else "preview_fields_match_only"
        print("Offline comparison only; it does not verify Azure or authorize requests.", file=sys.stderr)
        print(json.dumps({"status": status, "mismatches": mismatches}, indent=2))
        sys.exit(1 if mismatches else 0)
    print("Preview only; not validated or applied. Protect identity metadata.", file=sys.stderr)
    print(json.dumps(result, indent=2))
