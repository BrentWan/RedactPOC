"""Provision and verify tracked rule-selected review libraries."""
import json
import urllib.error
import urllib.request
import uuid
from urllib.parse import urlsplit

from copy_working_item import _NoRedirect
from reset_poc import ResetError, normalized_url, quote
from rules_engine import _norm
from run_poc import destination_outcome


_BUILTIN_COLUMNS = {"FileLeafRef", "Title", "_ExtendedDescription", "ContentType"}
_COPY_FIELDS = ("processing_notes", "main_server_id", "source_message_id", "source_filepath")
_MARKER = "RedactIT managed review destination; tracked in cloud coordination."


class SharePointLibrarySettings:
    def __init__(self, site_url):
        parsed = urlsplit(site_url)
        if (parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password
                or parsed.query or parsed.fragment):
            raise ResetError("The SharePoint site URL is invalid")
        try:
            from azure.core.exceptions import AzureError
            from azure.identity import ManagedIdentityCredential
        except ImportError as error:
            raise ResetError("Managed identity is required for library configuration") from error
        try:
            credential = ManagedIdentityCredential()
            try:
                token = credential.get_token(f"https://{parsed.netloc}/.default").token
            finally:
                credential.close()
        except AzureError as error:
            raise ResetError("SharePoint managed identity authentication failed") from error
        if not isinstance(token, str) or not token:
            raise ResetError("SharePoint managed identity returned an invalid token")
        self.site_url = site_url.rstrip("/")
        self.headers = {"Authorization": f"Bearer {token}", "Accept": "application/json;odata=nometadata"}
        self.opener = urllib.request.build_opener(_NoRedirect())

    def _url(self, list_id):
        try:
            value = str(uuid.UUID(list_id))
        except (ValueError, TypeError, AttributeError) as error:
            raise ResetError("The destination library identity is invalid") from error
        return f"{self.site_url}/_api/web/lists(guid'{value}')"

    def read(self, list_id):
        req = urllib.request.Request(
            self._url(list_id) + "?$select=Id,ParserDisabled,HasUniqueRoleAssignments",
            headers=self.headers)
        try:
            with self.opener.open(req, timeout=60) as response:
                result = json.load(response)
        except urllib.error.HTTPError as error:
            raise ResetError(f"SharePoint library settings read failed with HTTP {error.code}") from error
        except (urllib.error.URLError, TimeoutError, ValueError) as error:
            raise ResetError("SharePoint library settings could not be read") from error
        if (not isinstance(result, dict) or not isinstance(result.get("Id"), str)
                or result["Id"].casefold() != list_id.casefold()
                or not isinstance(result.get("ParserDisabled"), bool)
                or not isinstance(result.get("HasUniqueRoleAssignments"), bool)):
            raise ResetError("SharePoint returned incomplete library settings")
        return result

    def disable_parser(self, list_id):
        headers = {**self.headers, "Content-Type": "application/json;odata=verbose",
                   "X-HTTP-Method": "MERGE", "If-Match": "*"}
        body = json.dumps({"__metadata": {"type": "SP.List"}, "ParserDisabled": True}).encode("utf-8")
        req = urllib.request.Request(self._url(list_id), data=body, headers=headers, method="POST")
        try:
            with self.opener.open(req, timeout=60):
                pass
        except urllib.error.HTTPError as error:
            raise ResetError(f"SharePoint parser configuration failed with HTTP {error.code}") from error
        except (urllib.error.URLError, TimeoutError) as error:
            raise ResetError("SharePoint parser configuration failed") from error


def _column_schema(graph, site_id, library_id, settings):
    columns = list(graph.pages(f"/sites/{site_id}/lists/{quote(library_id)}/columns"))
    expected_names = settings["to_be_checked"]["column_display_names"]
    copied = []
    for field in _COPY_FIELDS:
        found = [c for c in columns if c.get("displayName") == expected_names[field]
                 and not c.get("readOnly") and not c.get("hidden")]
        if len(found) != 1 or not isinstance(found[0].get("name"), str):
            raise ResetError("The review template has missing or ambiguous tracking columns")
        column = found[0]
        kind = "number" if field == "main_server_id" else "text"
        if not isinstance(column.get(kind), dict):
            raise ResetError("The review template has an unsupported tracking column")
        copied.append({"name": column["name"], "displayName": column["displayName"],
                       "required": bool(column.get("required")), kind: column[kind]})
    allowed = _BUILTIN_COLUMNS | {c["name"] for c in copied}
    for column in columns:
        if (not column.get("hidden") and not column.get("readOnly")
                and column.get("name") not in allowed):
            raise ResetError("The review template has additional writable columns; inspect before provisioning")
    builtin = []
    for name in sorted(_BUILTIN_COLUMNS):
        found = [c for c in columns if c.get("name") == name and not c.get("hidden")
                 and not c.get("readOnly")]
        if len(found) != 1:
            raise ResetError("The review library has missing or ambiguous standard columns")
        column = found[0]
        builtin.append({key: column[key] for key in ("name", "displayName", "required", "text")
                        if key in column})
    return copied, builtin


def _verify_library(graph, rest, site_id, library_id, settings, expected_columns):
    config = rest.read(library_id)
    if not config["ParserDisabled"] or config["HasUniqueRoleAssignments"]:
        raise ResetError("A review library does not match required parser or inherited access settings")
    if _column_schema(graph, site_id, library_id, settings) != expected_columns:
        raise ResetError("A review library does not match the template tracking columns")


def rule_library_names(rules):
    names = {}
    for rule in rules:
        action = _norm(rule["Matched Action"])
        if action not in {"review", "redact names"}:
            continue
        fields = ["Matched Destination"]
        if action == "redact names" and _norm(rule["Subject Condition"]) == "primary subject":
            fields.append("Other Destination")
        for field in fields:
            name = rule[field]
            outcome = destination_outcome(name, review=action == "review")
            if outcome.startswith("library:"):
                key = outcome
                if key in names and names[key] != name:
                    raise ResetError("Destination names are ambiguous after normalization")
                names[key] = name
    return names


def check_destination_markers(graph, site_id, registry):
    listed = list(graph.pages(f"/sites/{site_id}/lists?$select=id,displayName,webUrl,description&$top=100"))
    registered = {entry["list_id"] for entry in registry if entry["list_id"]}
    marked = {item.get("id") for item in listed if item.get("description") == _MARKER}
    if None in marked or marked != registered:
        raise ResetError("Destination registry and marked libraries differ; reconcile before continuing")
    return listed


def validate_predefined_destinations(graph, site_id, settings, rules):
    target = normalized_url(settings["redaction_rules"]["list_url"])
    listed = list(graph.pages(f"/sites/{site_id}/lists?$select=id,webUrl&$top=100"))
    matches = [item for item in listed if normalized_url(item.get("webUrl", "")) == target]
    if len(matches) != 1 or not matches[0].get("id"):
        raise ResetError("The rules list is missing or ambiguous")
    columns = list(graph.pages(f"/sites/{site_id}/lists/{quote(matches[0]['id'])}/columns"))
    choices = {}
    for field in ("Matched Destination", "Other Destination"):
        found = [column for column in columns if column.get("displayName") == field]
        choice = found[0].get("choice") if len(found) == 1 else None
        if (not isinstance(choice, dict) or choice.get("allowTextEntry") is not False
                or not isinstance(choice.get("choices"), list)
                or any(not isinstance(value, str) or not value.strip() for value in choice["choices"])):
            raise ResetError("Destination columns must contain predefined choices without fill-in values")
        values = [_norm(value) for value in choice["choices"]]
        if len(set(values)) != len(values):
            raise ResetError("A destination Choice column contains ambiguous options")
        choices[field] = set(values)
    for rule in rules:
        action = _norm(rule["Matched Action"])
        if action not in {"review", "redact names"}:
            continue
        fields = ["Matched Destination"]
        if action == "redact names" and _norm(rule["Subject Condition"]) == "primary subject":
            fields.append("Other Destination")
        if any(_norm(rule[field]) not in choices[field] for field in fields):
            raise ResetError("A rule destination is not a predefined Choice option")


def provision_destinations(graph, rest, lock, site_id, libraries, settings, rules):
    names = rule_library_names(rules)
    registry = lock.destination_registry(site_id)
    if any(entry["state"] != "ready" for entry in registry):
        raise ResetError("An incomplete library creation requires reconciliation")
    template = libraries["to_be_checked"]["list_id"]
    template_config = rest.read(template)
    if not template_config["ParserDisabled"] or template_config["HasUniqueRoleAssignments"]:
        raise ResetError("The review template does not have the required parser and inherited access settings")
    schema = _column_schema(graph, site_id, template, settings)
    listed = check_destination_markers(graph, site_id, registry)
    tracked = {_norm(entry["name"]): entry for entry in registry}
    for entry in registry:
        matching = [item for item in listed if item.get("id") == entry["list_id"]]
        if (len(matching) != 1 or _norm(matching[0].get("displayName")) != _norm(entry["name"])
                or matching[0].get("description") != _MARKER):
            raise ResetError("A tracked destination library is missing or has changed")
        _verify_library(graph, rest, site_id, entry["list_id"], settings, schema)
        drive = graph.request(f"/sites/{site_id}/lists/{quote(entry['list_id'])}/drive")
        if not isinstance(drive.get("id"), str) or not drive["id"]:
            raise ResetError("A tracked destination has no drive")
        key = "library:" + _norm(entry["name"])
        libraries[key] = {"list_id": entry["list_id"], "drive_id": drive["id"],
                          "url": matching[0]["webUrl"]}
    fixed_ids = [item["drive_id"] for key, item in libraries.items() if not key.startswith("library:")]
    dynamic_ids = [item["drive_id"] for key, item in libraries.items() if key.startswith("library:")]
    if len(set(fixed_ids + dynamic_ids)) != len(fixed_ids + dynamic_ids):
        raise ResetError("Source and destination libraries must be distinct")
    for key, name in names.items():
        if _norm(name) in tracked:
            continue
        if any(_norm(item.get("displayName")) == _norm(name) for item in listed):
            raise ResetError("A same-named untracked list already exists; inspect it before using it")
        pending = {"name": name, "list_id": None, "state": "creating"}
        lock.set_destination_registry(site_id, registry + [pending])
        registry.append(pending)
        created = graph.request(f"/sites/{site_id}/lists", method="POST", body={
            "displayName": name, "description": _MARKER,
            "list": {"template": "documentLibrary"}, "columns": schema[0]})
        list_id = created.get("id")
        if not isinstance(list_id, str) or not list_id:
            raise ResetError("Library creation returned no identity; reconcile before retrying")
        pending = {"name": name, "list_id": list_id, "state": "provisioning"}
        lock.set_destination_registry(site_id, registry[:-1] + [pending])
        registry[-1] = pending
        rest.disable_parser(list_id)
        _verify_library(graph, rest, site_id, list_id, settings, schema)
        item = graph.request(f"/sites/{site_id}/lists/{quote(list_id)}?$select=id,displayName,webUrl,description")
        site_url = normalized_url(settings["site_url"])
        url = normalized_url(item.get("webUrl", ""))
        if (item.get("id") != list_id or _norm(item.get("displayName")) != _norm(name)
                or item.get("description") != _MARKER
                or url[0] != site_url[0] or not url[1].startswith(site_url[1] + "/")):
            raise ResetError("The new library identity or site could not be verified")
        drive = graph.request(f"/sites/{site_id}/lists/{quote(list_id)}/drive")
        if (not isinstance(drive.get("id"), str) or not drive["id"]
                or any(item["drive_id"] == drive["id"] for item in libraries.values())):
            raise ResetError("The new library drive is invalid or not distinct")
        ready = {"name": name, "list_id": list_id, "state": "ready"}
        lock.set_destination_registry(site_id, registry[:-1] + [ready])
        registry[-1] = ready
        libraries[key] = {"list_id": list_id, "drive_id": drive["id"], "url": item["webUrl"]}
    return libraries
