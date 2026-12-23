"""Fail-closed offline validator for an Enterprise client configuration (UNVALIDATED DRAFT).

Reads one local JSON file only. It makes no Azure, SharePoint or network calls and
proves nothing about the real client environment. Messages name the offending
path, never the offending value, so a mistakenly pasted secret is not echoed.
"""

import argparse
import hashlib
import json
import re
import sys

# SHA-256 of lowercase GUIDs and DNS/name labels belonging to the originating POC
# environment, so they are rejected without being stored in plain text.
OWN_ENVIRONMENT_HASHES = frozenset({
    "52913752fa23fba02a48af77e3bc1615a1cf973ea535bb4cd8d3b9cefcf6c2b6",
    "12b557fe33b439c38c32a78a666aaa347e4cf033e6fe96c1ac6feb462e4ed960",
    "956be5878453ad2d437f27ece5225060cc7da6e3cc7cd768be48142bb4f32c47",
    "23a84ed0a623f33e28b164e61592f708853e53c6c6135f3a5a7840cc3e9c64ef",
    "916c73dd9edec4a9ba3373de228851fa5db32b45974161e6a2d765fab8023c6d",
})

GUID = re.compile(r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}")
PLACEHOLDER = re.compile(
    r"<[^>]*>|replace[_ -]?me|changeme|\btodo\b|\btbd\b|\bxxx+\b|your[_-]|example\.(com|org)|\bplaceholder\b",
    re.IGNORECASE)
SECRET_KEY = re.compile(
    r"secret|password|passwd|token|connection_?string|\bsas\b|_sas|sas_|api_?key|account_?key|credential|private_?key",
    re.IGNORECASE)
SECRET_VALUE = re.compile(
    r"AccountKey=|SharedAccessSignature|DefaultEndpointsProtocol=|[?&]sig=|[?&]sv=\d{4}-|-----BEGIN|"
    r"\beyJ[A-Za-z0-9_-]{10,}\.|Bearer\s+\S{10,}|client_secret", re.IGNORECASE)
LONG_OPAQUE = re.compile(r"[A-Za-z0-9+=_-][A-Za-z0-9+/=_-]{39,}")
STORAGE_NAME = re.compile(r"[a-z0-9]{3,24}")
TABLE_NAME = re.compile(r"[A-Za-z][A-Za-z0-9]{2,62}")
RG_NAME = re.compile(r"[\w.()\-]{1,89}[\w()\-]")
EMAIL = re.compile(r"[^@\s]+@[^@\s]+\.[^@\s]+")

LIBRARIES = ("main_server", "processing", "processed", "to_be_checked", "uncertain")
LISTS = ("redaction_rules", "redaction_runs", "redaction_initiation", "former_residents", "former_staff",
         "closed_services", "existing_residents", "existing_staff", "existing_services")

SCHEMA = {
    "schema_version": None,
    "deployment_kind": None,
    "client": {"name": None, "tenant_id": None},
    "azure": {"subscription_id": None, "resource_group": None, "region": None},
    "identities": {k: None for k in (
        "coordinator_managed_identity_client_id", "coordinator_principal_object_id",
        "worker_managed_identity_client_id", "worker_principal_object_id")},
    "storage": {"enterprise_account": None, "existing_function_account": None,
                "admission_table": None, "allow_shared_key_access": None},
    "hosting": {"coordinator_function_app": None, "worker_function_app": None},
    "sharepoint": {"site_url": None, "access_model": None,
                   "library_urls": {k: None for k in LIBRARIES}, "list_urls": {k: None for k in LISTS}},
    "mailbox": {"shared_mailbox": None, "mail_folder_path": None, "access_scoped_to_mailbox": None},
    "ai": {"responses_endpoint": None, "deployment": None, "authentication": None,
           "pricing_basis_confirmed": None},
    "monitoring": {"log_analytics_workspace_resource_id": None, "alert_contact_group": None,
                   "budget_alert_configured": None},
    "recovery": {"retention_days": None, "recovery_test_reference": None},
    "pilot": {"disposable_data_only": None, "approval_reference": None},
}


def _hash(text):
    return hashlib.sha256(text.lower().encode("utf-8")).hexdigest()


def _no_duplicates(pairs):
    keys = [key for key, _ in pairs]
    if len(keys) != len(set(keys)):
        raise ValueError("Duplicate keys are not allowed")
    return dict(pairs)


def load_config(path):
    with open(path, "r", encoding="utf-8-sig") as handle:
        return json.loads(handle.read(), object_pairs_hook=_no_duplicates)


def _walk(node, schema, path, errors):
    """Yield (path, value) leaves; report unknown, missing and misplaced keys."""
    if not isinstance(node, dict):
        errors.append(f"{path or 'root'}: object required")
        return
    for key in node:
        if key == "_comment" and not path:
            continue
        if SECRET_KEY.search(key):
            errors.append(f"{path}{key}: secret-like setting names are forbidden")
        elif key not in schema:
            errors.append(f"{path}{key}: unknown setting")
    for key, sub in schema.items():
        if key not in node:
            errors.append(f"{path}{key}: missing")
        elif isinstance(sub, dict):
            _walk(node[key], sub, f"{path}{key}.", errors)


def _get(config, dotted):
    node = config
    for part in dotted.split("."):
        if not isinstance(node, dict) or part not in node:
            return None
        node = node[part]
    return node


def _strings(node, path=""):
    if isinstance(node, dict):
        for key, value in node.items():
            if key != "_comment" or path:
                yield from _strings(value, f"{path}{key}.")
    elif isinstance(node, str):
        yield path.rstrip("."), node


def _text(config, dotted, errors, *, allow_empty=False):
    value = _get(config, dotted)
    if not isinstance(value, str):
        errors.append(f"{dotted}: text required")
        return None
    if not value.strip():
        if not allow_empty:
            errors.append(f"{dotted}: empty")
        return None
    if value != value.strip() or PLACEHOLDER.search(value):
        errors.append(f"{dotted}: placeholder or untrimmed value")
        return None
    return value


def _guid(config, dotted, errors):
    value = _text(config, dotted, errors)
    if value is None:
        return None
    if GUID.fullmatch(value) is None or len(set(value.replace("-", "").lower())) < 3:
        errors.append(f"{dotted}: a real GUID is required")
        return None
    return value.lower()


def _https_url(config, dotted, errors):
    value = _text(config, dotted, errors)
    if value is None:
        return None
    match = re.fullmatch(r"https://([a-z0-9.-]+)(/[^\s?#]*)?", value, re.IGNORECASE)
    if match is None:
        errors.append(f"{dotted}: https URL without query or fragment required")
        return None
    return match.group(1).lower(), (match.group(2) or "").rstrip("/")


def _flag(config, dotted, errors, expected):
    if _get(config, dotted) is not expected:
        errors.append(f"{dotted}: must be {str(expected).lower()}")


def validate(config, extra_denied_hashes=()):
    """Return a list of problems; an empty list is necessary but not sufficient for deployment."""
    errors = []
    _walk(config, SCHEMA, "", errors)
    if errors and not isinstance(config, dict):
        return errors
    denied = set(OWN_ENVIRONMENT_HASHES) | {h.lower() for h in extra_denied_hashes}

    for path, value in _strings(config):
        if SECRET_VALUE.search(value) or (LONG_OPAQUE.fullmatch(value) and not value.startswith("/")):
            errors.append(f"{path}: looks like an embedded secret")
        tokens = {m.lower() for m in GUID.findall(value)}
        tokens.update(t for t in re.split(r"[./@:\s?&=#]+", value) if t)
        tokens.add(value)
        if any(_hash(token) in denied for token in tokens):
            errors.append(f"{path}: refers to the originating POC environment")

    if _get(config, "schema_version") != 1 or isinstance(_get(config, "schema_version"), bool):
        errors.append("schema_version: 1 required")
    kind = _get(config, "deployment_kind")
    if kind not in ("pilot", "production"):
        errors.append("deployment_kind: pilot or production required")

    _text(config, "client.name", errors)
    _guid(config, "client.tenant_id", errors)
    subscription = _guid(config, "azure.subscription_id", errors)
    group = _text(config, "azure.resource_group", errors)
    if group and RG_NAME.fullmatch(group) is None:
        errors.append("azure.resource_group: invalid name")
    region = _text(config, "azure.region", errors)
    if region and re.fullmatch(r"[a-z0-9]{3,30}", region) is None:
        errors.append("azure.region: lowercase region name required")

    ids = {key: _guid(config, f"identities.{key}", errors) for key in SCHEMA["identities"]}
    present = [v for v in ids.values() if v]
    if len(present) != len(set(present)):
        errors.append("identities: coordinator and worker identifiers must all be distinct")

    enterprise = _text(config, "storage.enterprise_account", errors)
    function_account = _text(config, "storage.existing_function_account", errors)
    for dotted, name in (("storage.enterprise_account", enterprise),
                         ("storage.existing_function_account", function_account)):
        if name and STORAGE_NAME.fullmatch(name) is None:
            errors.append(f"{dotted}: 3-24 lowercase letters and digits required")
    if enterprise and enterprise == function_account:
        errors.append("storage: Enterprise and existing Function accounts must differ")
    table = _text(config, "storage.admission_table", errors)
    if table and TABLE_NAME.fullmatch(table) is None:
        errors.append("storage.admission_table: invalid table name")
    _flag(config, "storage.allow_shared_key_access", errors, False)

    apps = [_text(config, f"hosting.{k}", errors) for k in SCHEMA["hosting"]]
    if all(apps) and apps[0].lower() == apps[1].lower():
        errors.append("hosting: coordinator and worker must be separate Function Apps")

    site = _https_url(config, "sharepoint.site_url", errors)
    if site and not site[0].endswith(".sharepoint.com"):
        errors.append("sharepoint.site_url: a SharePoint Online host is required")
    if _get(config, "sharepoint.access_model") != "sites_selected":
        errors.append("sharepoint.access_model: sites_selected required")
    for group_name, names in (("library_urls", LIBRARIES), ("list_urls", LISTS)):
        for name in names:
            dotted = f"sharepoint.{group_name}.{name}"
            parsed = _https_url(config, dotted, errors)
            if parsed and site and (parsed[0] != site[0] or not parsed[1].startswith(site[1] + "/")):
                errors.append(f"{dotted}: must be under sharepoint.site_url")

    mailbox = _text(config, "mailbox.shared_mailbox", errors)
    if mailbox and EMAIL.fullmatch(mailbox) is None:
        errors.append("mailbox.shared_mailbox: email address required")
    _text(config, "mailbox.mail_folder_path", errors)
    _flag(config, "mailbox.access_scoped_to_mailbox", errors, True)

    endpoint = _https_url(config, "ai.responses_endpoint", errors)
    if endpoint and not endpoint[0].endswith((".services.ai.azure.com", ".openai.azure.com")):
        errors.append("ai.responses_endpoint: Azure AI endpoint host required")
    _text(config, "ai.deployment", errors)
    if _get(config, "ai.authentication") != "managed_identity":
        errors.append("ai.authentication: managed_identity required")
    _flag(config, "ai.pricing_basis_confirmed", errors, True)

    workspace = _text(config, "monitoring.log_analytics_workspace_resource_id", errors)
    if workspace and subscription and not workspace.lower().startswith(f"/subscriptions/{subscription}/"):
        errors.append("monitoring.log_analytics_workspace_resource_id: must be in azure.subscription_id")
    _text(config, "monitoring.alert_contact_group", errors)
    _flag(config, "monitoring.budget_alert_configured", errors, True)

    days = _get(config, "recovery.retention_days")
    if type(days) is not int or not 1 <= days <= 3650:
        errors.append("recovery.retention_days: whole number 1-3650 required")
    _text(config, "recovery.recovery_test_reference", errors, allow_empty=kind == "pilot")

    _text(config, "pilot.approval_reference", errors)
    if kind == "pilot":
        _flag(config, "pilot.disposable_data_only", errors, True)
    elif not isinstance(_get(config, "pilot.disposable_data_only"), bool):
        errors.append("pilot.disposable_data_only: boolean required")
    return sorted(set(errors))


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("config", help="Path to a private, filled-in configuration JSON file")
    parser.add_argument("--deny-hash", action="append", default=[],
                        help="Additional SHA-256 (lowercase text) to reject, e.g. another environment's tenant ID")
    args = parser.parse_args(argv)
    try:
        config = load_config(args.config)
        problems = validate(config, args.deny_hash)
    except (OSError, ValueError) as error:
        print(f"FAIL: cannot read configuration ({type(error).__name__})")
        return 2
    if problems:
        print("FAIL: configuration is not acceptable")
        for problem in problems:
            print(f" - {problem}")
        return 1
    print("PASS (offline check only; this does not validate the Azure, SharePoint or mailbox environment)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
