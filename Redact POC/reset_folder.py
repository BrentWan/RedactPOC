"""Preview or reset selected source files and their correlated working copies."""
import argparse
import json
import os
import shutil
import subprocess
import sys

from audit_log import AuditError, AuditLog
from destination_libraries import check_destination_markers
from reset_poc import Graph, RESET_STATUS, ResetError, find_columns, quote, resolve_libraries
from rules_engine import _norm
from sharepoint_reader import Reader, SharePointError, load_env_file, load_settings
from working_inventory import existing_copies, working_columns


def function_storage_connection():
    keys = ("REDACT_FUNCTION_SUBSCRIPTION", "REDACT_FUNCTION_RESOURCE_GROUP", "REDACT_FUNCTION_NAME")
    values = [os.environ.get(key, "").strip() for key in keys]
    missing = [key for key, value in zip(keys, values) if not value or value.startswith("-")]
    if missing:
        raise ResetError("Set valid Function target configuration: " + ", ".join(missing))
    subscription, resource_group, function_name = values
    cli = shutil.which("az")
    if not cli:
        raise ResetError("Azure CLI is required to read the Function storage setting")
    command = [cli, "functionapp", "config", "appsettings", "list",
               "--subscription", subscription,
               "--resource-group", resource_group, "--name", function_name,
               "--output", "json", "--only-show-errors"]
    try:
        result = subprocess.run(command, capture_output=True, text=True, timeout=120, check=False)
    except (OSError, subprocess.TimeoutExpired) as error:
        raise ResetError("Could not run Azure CLI to read the Function storage setting") from error
    if result.returncode:
        raise ResetError("Azure CLI could not read the Function settings; check login and permissions")
    try:
        settings = json.loads(result.stdout)
    except json.JSONDecodeError as error:
        raise ResetError("Azure CLI returned invalid Function settings") from error
    if not isinstance(settings, list) or not all(isinstance(item, dict) for item in settings):
        raise ResetError("Azure CLI returned invalid Function settings")
    values = [item.get("value") for item in settings if item.get("name") == "AzureWebJobsStorage"]
    if (len(values) != 1 or not isinstance(values[0], str) or not values[0].strip()
            or values[0].startswith("@Microsoft.KeyVault(")):
        raise ResetError("The Function storage connection is missing or requires a Key Vault reference")
    return values[0]


def folder_parts(path):
    parts = path.replace("\\", "/").split("/")
    if not parts or any(not part or part in {".", ".."} for part in parts):
        raise ResetError("Specify a non-root folder path relative to Main Server")
    return parts


def children(graph, drive, parent):
    path = (f"/drives/{quote(drive)}/{parent}/children"
            "?$select=id,name,folder,file,eTag,remoteItem&$top=200")
    for item in graph.pages(path):
        if (not isinstance(item.get("id"), str) or not item["id"]
                or not isinstance(item.get("name"), str) or not item["name"]
                or item.get("remoteItem") is not None
                or ("folder" in item) == ("file" in item)):
            raise ResetError("A folder item is invalid or a shortcut; no reset applied")
        yield item


def inventory(graph, site_id, library, columns, path, *, include_not_yet=False):
    drive = library["drive_id"]
    parent = "root"
    parts = folder_parts(path)
    for part in parts:
        matches = [item for item in children(graph, drive, parent)
                   if "folder" in item and item["name"].casefold() == part.casefold()]
        if len(matches) != 1:
            raise ResetError("The specified folder was not found uniquely in Main Server")
        parent = f"items/{quote(matches[0]['id'])}"
    pending = [(parent, tuple(parts))]
    seen = set()
    targets = []
    skipped = 0
    while pending:
        parent, current = pending.pop()
        if parent in seen:
            raise ResetError("Repeated folder detected; no reset applied")
        seen.add(parent)
        for item in children(graph, drive, parent):
            item_path = current + (item["name"],)
            if "folder" in item:
                pending.append((f"items/{quote(item['id'])}", item_path))
                continue
            entry = graph.request(
                f"/drives/{quote(drive)}/items/{quote(item['id'])}/listItem?$expand=fields")
            fields = entry.get("fields")
            if (not isinstance(entry.get("id"), str) or not entry["id"]
                    or not isinstance(entry.get("eTag"), str) or not entry["eTag"]
                    or not isinstance(fields, dict)):
                raise ResetError("A file is missing its list identity, version or fields")
            status = fields.get(columns["redaction_processed"])
            if not isinstance(status, str) or status.casefold() not in {"no", "yes", "not yet"}:
                raise ResetError("A file has an invalid Redaction Processed value")
            if status.casefold() == "no" or (include_not_yet and status.casefold() == "not yet"):
                targets.append({"id": entry["id"], "etag": entry["eTag"],
                                "item_id": item["id"], "path": item_path,
                                "status": status.casefold()})
            else:
                skipped += 1
    if len({item["id"] for item in targets}) != len(targets):
        raise ResetError("Duplicate source identity detected; no reset applied")
    return sorted(targets, key=lambda item: item["path"]), skipped


def working_libraries(graph, settings, lock, site_id):
    resolved_site, libraries = resolve_libraries(graph, settings, registry_checked=True)
    if resolved_site != site_id:
        raise ResetError("Configured SharePoint site changed")
    registry = lock.destination_registry(site_id)
    if any(entry["state"] != "ready" for entry in registry):
        raise ResetError("An incomplete destination requires reconciliation")
    listed = check_destination_markers(graph, site_id, registry)
    for entry in registry:
        matches = [item for item in listed if item.get("id") == entry["list_id"]
                   and _norm(item.get("displayName")) == _norm(entry["name"])]
        if len(matches) != 1:
            raise ResetError("A tracked destination is missing or has changed")
        drive = graph.request(f"/sites/{site_id}/lists/{quote(entry['list_id'])}/drive")
        if not isinstance(drive.get("id"), str) or not drive["id"]:
            raise ResetError("A tracked destination has no drive")
        libraries["library:" + _norm(entry["name"])] = {
            "list_id": entry["list_id"], "drive_id": drive["id"], "url": matches[0]["webUrl"]}
    if len({item["drive_id"] for item in libraries.values()}) != len(libraries):
        raise ResetError("Source and destination libraries must be distinct")
    return libraries


def build_plan(graph, settings, lock, site_id, folder, include_not_yet):
    libraries = working_libraries(graph, settings, lock, site_id)
    source = libraries["main_server"]
    columns = find_columns(graph, site_id, source, settings)
    targets, skipped = inventory(graph, site_id, source, columns, folder,
                                 include_not_yet=include_not_yet)
    copy_columns = working_columns(graph, site_id, libraries, settings)
    copies, _ = existing_copies(graph, libraries, copy_columns)
    for item in targets:
        if not item["id"].isascii() or not item["id"].isdecimal() or int(item["id"]) < 1:
            raise ResetError("A source item has an invalid list ID")
        item["copy"] = copies.get(int(item["id"]))
    targets = [item for item in targets if item["status"] == "no" or item["copy"] is not None]
    for item in targets:
        copy = item["copy"]
        if copy is None:
            continue
        fields = copy_columns[copy["library"]]
        drive = libraries[copy["library"]]["drive_id"]
        entry = graph.request(f"/drives/{quote(drive)}/items/{quote(copy['drive_item_id'])}/listItem?$expand=fields")
        values = entry.get("fields")
        if (not isinstance(values, dict) or values.get(fields["main_server_id"]) != int(item["id"])
                or values.get(fields["source_message_id"]) not in (None, "")
                or not isinstance(entry.get("eTag"), str) or not entry["eTag"]):
            raise ResetError("Working copy correlation cannot be verified")
        copy["list_etag"] = entry["eTag"]
        copy["source_field"] = fields["main_server_id"]
        copy["message_field"] = fields["source_message_id"]
    audit = AuditLog(graph, settings)
    target_ids = {int(item["id"]) for item in targets}
    for issue in audit.unresolved_document_audits():
        if issue.get("kind") != "unresolved_document_audit" or issue.get("main_server_id") in target_ids:
            raise ResetError(f"Unresolved or invalid audit item {issue.get('audit_item_id')}; reconcile first")
    return {"libraries": libraries, "columns": columns, "targets": targets, "skipped": skipped}


def apply(graph, site_id, libraries, columns, targets):
    library = libraries["main_server"]
    base = f"/sites/{site_id}/lists/{quote(library['list_id'])}/items"
    values = {columns["redaction_processed"]: RESET_STATUS,
              columns["redaction_notes"]: None, columns["redaction_date"]: None}
    updated = deleted = 0
    current = None
    try:
        for item in targets:
            current = item["id"]
            path = f"{base}/{quote(current)}/fields"
            entry = graph.request(f"{base}/{quote(current)}?$expand=fields")
            fields = entry.get("fields")
            status = fields.get(columns["redaction_processed"]) if isinstance(fields, dict) else None
            if entry.get("eTag") != item["etag"] or not isinstance(status, str) or status.casefold() != item["status"]:
                raise ResetError("Source metadata changed after preview")
            copy = item["copy"]
            if copy is not None:
                drive = libraries[copy["library"]]["drive_id"]
                if drive == library["drive_id"]:
                    raise ResetError("Refusing to delete from the source library")
                work = graph.request(f"/drives/{quote(drive)}/items/{quote(copy['drive_item_id'])}/listItem?$expand=fields")
                work_fields = work.get("fields")
                if (work.get("eTag") != copy["list_etag"] or not isinstance(work_fields, dict)
                        or work_fields.get(copy["source_field"]) != int(current)
                        or work_fields.get(copy["message_field"]) not in (None, "")):
                    raise ResetError("Working copy metadata changed after preview")
                graph.request(f"/drives/{quote(drive)}/items/{quote(copy['drive_item_id'])}",
                              method="DELETE", etag=copy["etag"])
                deleted += 1
            graph.request(path, method="PATCH", body=values, etag=item["etag"])
            actual = graph.request(path)
            if (actual.get(columns["redaction_processed"]) != RESET_STATUS
                    or actual.get(columns["redaction_notes"]) not in (None, "")
                    or actual.get(columns["redaction_date"]) not in (None, "")):
                raise ResetError("Updated metadata could not be verified")
            updated += 1
    except ResetError as error:
        raise ResetError(f"{error}. Copies deleted: {deleted}; verified updates: {updated}; item {current} may require "
                         "reconciliation. Check before retrying.") from error
    return updated, deleted


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("folder", help="folder path relative to Main Server, including subfolders")
    parser.add_argument("--apply", action="store_true", help="prompt to apply after preview")
    parser.add_argument("--include-not-yet", action="store_true",
                        help="also include not yet files that still have a working copy")
    args = parser.parse_args(argv)
    try:
        folder_parts(args.folder)
        load_env_file()
        settings = load_settings()
        reader = Reader(settings)
        graph = Graph(reader._headers["Authorization"].removeprefix("Bearer "))
        connection = function_storage_connection()
        try:
            from cloud_lock import CloudRunLock
            from run_document import LocalRunLock
        except ImportError as error:
            raise ResetError("Cloud coordination dependencies are not installed") from error
        preview_error = None
        with LocalRunLock(), CloudRunLock.from_connection_string(connection) as lock:
            try:
                plan = build_plan(graph, settings, lock, reader.site_id, args.folder, args.include_not_yet)
            except (ResetError, AuditError, SharePointError, OSError, KeyError, ValueError) as error:
                preview_error = error
        if preview_error is not None:
            raise preview_error
        targets = plan["targets"]
        print(f"Site: {settings['site_url']}")
        print(f"Main Server folder: {args.folder} (including subfolders)")
        print(f"Source files to reset: {len(targets)}")
        for item in targets:
            copy = item["copy"]
            destination = copy["library"] if copy is not None else "none"
            print(f"  ID {item['id']}: {' / '.join(item['path'])} "
                  f"({item['status']}; working copy: {destination})")
        print("The listed working copies will be deleted; source file contents and audit records are retained.")
        print("Stop other processing and writers. Reset files may be picked up when processing resumes.")
        if not args.apply or not targets:
            print("Preview only; no changes made.")
            return 0
        if input("Type RESET FOLDER to confirm: ") != "RESET FOLDER":
            print("Confirmation did not match; no changes made.")
            return 1
        with LocalRunLock(), CloudRunLock.from_connection_string(connection) as lock:
            current = build_plan(graph, settings, lock, reader.site_id, args.folder, args.include_not_yet)
            if current != plan:
                raise ResetError("Folder contents or eligible metadata changed after preview; retry")
            updated, deleted = apply(graph, reader.site_id, plan["libraries"], plan["columns"], targets)
        print(f"Verified metadata updates: {updated}; working copies deleted: {deleted}")
        return 0
    except (ResetError, AuditError, SharePointError, OSError, KeyError, ValueError, EOFError) as error:
        print(f"Folder reset stopped: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
