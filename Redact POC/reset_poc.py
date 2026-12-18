"""Preview or manually reset the development POC; never delete source files."""
import argparse
import json
import sys
import urllib.error
import urllib.parse
import urllib.request

from http_retry import open_with_429_retry
from sharepoint_reader import GRAPH, SharePointError, get_token, load_env_file, load_settings


WORKING_LIBRARIES = ("processing", "processed", "to_be_checked", "uncertain", "ai_to_review")
CATEGORY = "Redaction Processed"
PROCESSING_CATEGORY = "Redaction Processing"
PROCESS_CATEGORIES = frozenset((CATEGORY.casefold(), PROCESSING_CATEGORY.casefold()))
CONFIRMATION = "RESET"
RESET_STATUS = "not yet"


class ResetError(Exception):
    pass


def is_working_library(key, libraries):
    return (isinstance(key, str) and key in libraries
            and (key in WORKING_LIBRARIES or key.startswith("library:"))
            and libraries[key].get("drive_id") != libraries.get("main_server", {}).get("drive_id"))


def quote(value):
    return urllib.parse.quote(str(value), safe="")


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class Graph:
    def __init__(self, token):
        self.headers = {"Authorization": f"Bearer {token}",
                        "Prefer": 'IdType="ImmutableId"'}

    def request(self, path, method="GET", body=None, etag=None, *, allow_redirects=True):
        url = path if path.startswith("https://") else GRAPH + path
        parsed = urllib.parse.urlsplit(url)
        if parsed.scheme != "https" or parsed.netloc.lower() != "graph.microsoft.com":
            raise ResetError("Refusing a non-Microsoft Graph URL")
        headers = dict(self.headers)
        data = None
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"
        if etag:
            headers["If-Match"] = etag
        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            if allow_redirects:
                opener = lambda: urllib.request.urlopen(req, timeout=60)
            else:
                restricted = urllib.request.build_opener(_NoRedirect())
                opener = lambda: restricted.open(req, timeout=60)
            with (open_with_429_retry(opener) if method == "GET" else opener()) as response:
                raw = response.read()
        except urllib.error.HTTPError as error:
            raise ResetError(f"{method} failed with HTTP {error.code}; no further changes attempted") from error
        except (urllib.error.URLError, TimeoutError) as error:
            raise ResetError(f"{method} failed due to a network error; no further changes attempted") from error
        if not raw:
            return {}
        try:
            return json.loads(raw)
        except (UnicodeDecodeError, json.JSONDecodeError) as error:
            raise ResetError("Microsoft Graph returned an invalid response") from error

    def pages(self, path):
        seen = set()
        while path:
            if path in seen:
                raise ResetError("Microsoft Graph returned a repeated page")
            seen.add(path)
            page = self.request(path)
            if not isinstance(page.get("value"), list):
                raise ResetError("Microsoft Graph returned an invalid collection")
            yield from page["value"]
            path = page.get("@odata.nextLink")


def normalized_url(value):
    parsed = urllib.parse.urlsplit(value)
    if parsed.scheme != "https" or not parsed.netloc or parsed.query or parsed.fragment:
        raise ResetError("A configured SharePoint URL is invalid")
    return (parsed.netloc.lower(), urllib.parse.unquote(parsed.path).rstrip("/").casefold())


def resolve_libraries(graph, settings, *, registry_checked=False):
    if settings.get("dynamic_destinations") is True and not registry_checked:
        raise ResetError("Dynamic destinations require the cloud lock and complete destination inventory")
    site = urllib.parse.urlsplit(settings["site_url"])
    if site.scheme != "https" or not site.netloc or not site.path:
        raise ResetError("The configured site URL is invalid")
    site_id = graph.request(f"/sites/{site.netloc}:{site.path}")["id"]
    keys = ("main_server",) + WORKING_LIBRARIES
    expected = {key: normalized_url(settings[key]["library_url"]) for key in keys}
    base = normalized_url(settings["site_url"])
    if any(host != base[0] or not path.startswith(base[1] + "/")
           for host, path in expected.values()):
        raise ResetError("All reset libraries must be in the configured site")
    if len(set(expected.values())) != len(expected):
        raise ResetError("Source and working libraries must be distinct")
    lists = list(graph.pages(f"/sites/{site_id}/lists?$select=id,displayName,webUrl&$top=100"))
    libraries = {}
    for key in keys:
        matches = [item for item in lists
                   if normalized_url(item["webUrl"]) == expected[key]]
        if len(matches) != 1:
            raise ResetError(f"Library {key} is missing or ambiguous")
        item = matches[0]
        drive = graph.request(f"/sites/{site_id}/lists/{quote(item['id'])}/drive")
        libraries[key] = {"list_id": item["id"], "drive_id": drive["id"],
                          "url": settings[key]["library_url"]}
    if len({item["drive_id"] for item in libraries.values()}) != len(keys):
        raise ResetError("Source and working drives must be distinct")
    return site_id, libraries


def find_columns(graph, site_id, library, settings):
    path = f"/sites/{site_id}/lists/{quote(library['list_id'])}/columns"
    columns = list(graph.pages(path))
    result = {}
    for key in ("redaction_processed", "redaction_notes", "redaction_date"):
        display = settings["main_server"]["column_display_names"][key]
        matches = [column for column in columns if column["displayName"] == display]
        if len(matches) != 1 or matches[0].get("readOnly"):
            raise ResetError(f"Main Server column {display!r} is missing, ambiguous or read-only")
        result[key] = matches[0]["name"]
        if key == "redaction_processed" and RESET_STATUS not in matches[0].get("choice", {}).get("choices", []):
            raise ResetError(f"Redaction Processed must be a choice containing {RESET_STATUS!r}")
    return result


def files_in_drive(graph, drive_id):
    folders = ["root"]
    visited = set()
    files = []
    while folders:
        folder = folders.pop()
        if folder in visited:
            raise ResetError("Repeated folder detected; reset stopped")
        visited.add(folder)
        parent = "root" if folder == "root" else f"items/{quote(folder)}"
        path = (f"/drives/{quote(drive_id)}/{parent}/children"
                "?$select=id,name,folder,file,eTag,remoteItem&$top=200")
        for item in graph.pages(path):
            if item.get("remoteItem") is not None:
                raise ResetError("A library contains a shortcut; inspect it before resetting")
            if "folder" in item:
                folders.append(item["id"])
            elif "file" in item:
                if not item.get("id") or not item.get("eTag"):
                    raise ResetError("A file is missing its identifier or version")
                files.append(item)
            else:
                raise ResetError("A library contains an unsupported item")
    return files


def working_drive_contents(graph, drive_id):
    root = graph.request(f"/drives/{quote(drive_id)}/root?$select=id")
    root_id = root.get("id")
    if not isinstance(root_id, str) or not root_id:
        raise ResetError("Working library root is missing its identifier")
    pending = [(root_id, 0)]
    seen = {root_id}
    files, folders = [], []
    while pending:
        parent_id, depth = pending.pop()
        parent = "root" if parent_id == root_id else f"items/{quote(parent_id)}"
        path = (f"/drives/{quote(drive_id)}/{parent}/children"
                "?$select=id,name,folder,file,eTag,parentReference,remoteItem&$top=200")
        for item in graph.pages(path):
            item_id = item.get("id")
            parent_ref = item.get("parentReference")
            if (not isinstance(item_id, str) or not item_id or item_id in seen
                    or not isinstance(item.get("name"), str) or not item["name"]
                    or not isinstance(item.get("eTag"), str) or not item["eTag"]
                    or not isinstance(parent_ref, dict)
                    or parent_ref.get("id") != parent_id
                    or parent_ref.get("driveId") != drive_id):
                raise ResetError("A working item has an invalid identity, parent or version")
            if item.get("remoteItem") is not None:
                raise ResetError("A working library contains a shortcut; inspect it before resetting")
            seen.add(item_id)
            if "folder" in item and "file" not in item:
                folders.append({"id": item_id, "name": item["name"],
                                "parent_id": parent_id, "depth": depth + 1})
                pending.append((item_id, depth + 1))
            elif "file" in item and "folder" not in item:
                files.append(item)
            else:
                raise ResetError("A working library contains an unsupported item")
    return files, folders


def mailbox_folder_paths(graph, settings):
    email = settings["email"]
    mailbox = quote(email["shared_mailbox"])
    base = f"/users/{mailbox}"
    parts = [part.strip() for part in email["mail_folder_path"].split("/") if part.strip()]
    if len(parts) != 2 or parts[0].casefold() != "inbox" or parts[1].casefold() != "redact emails":
        raise ResetError("Mailbox scope must be Inbox/Redact Emails")
    inbox_id = graph.request(f"{base}/mailFolders/inbox?$select=id")["id"]
    children = list(graph.pages(f"{base}/mailFolders/{quote(inbox_id)}/childFolders"
                                "?includeHiddenFolders=true&$select=id,displayName&$top=100"))
    matches = [child for child in children if child["displayName"].casefold() == parts[1].casefold()]
    if len(matches) != 1:
        raise ResetError("The Redact Emails mailbox folder is missing or ambiguous")
    folders = [(matches[0]["id"], ())]
    visited = set()
    ordered = []
    while folders:
        folder, path = folders.pop()
        if not isinstance(folder, str) or not folder:
            raise ResetError("A mailbox folder is missing its identifier")
        if folder in visited:
            raise ResetError("Repeated mailbox folder detected; reset stopped")
        visited.add(folder)
        ordered.append((folder, path))
        root = f"{base}/mailFolders/{quote(folder)}"
        for child in graph.pages(root + "/childFolders?includeHiddenFolders=true&$select=id,displayName&$top=100"):
            name = child.get("displayName")
            if not isinstance(name, str) or not name.strip():
                raise ResetError("A mailbox folder has no valid name")
            folders.append((child.get("id"), path + (name,)))
    return base, ordered


def mailbox_folders(graph, settings):
    base, folders = mailbox_folder_paths(graph, settings)
    return base, [folder for folder, _ in folders]


def mailbox_items(graph, settings):
    base, folders = mailbox_folders(graph, settings)
    messages = []
    for folder in folders:
        root = f"{base}/mailFolders/{quote(folder)}"
        for message in graph.pages(root + "/messages?$select=id,categories&$top=100"):
            categories = message.get("categories")
            if not isinstance(categories, list) or not all(isinstance(c, str) for c in categories):
                raise ResetError("A message has invalid or unavailable categories")
            if any(category.casefold() in PROCESS_CATEGORIES for category in categories):
                if not message.get("id"):
                    raise ResetError("A message is missing its identifier")
                messages.append(message["id"])
    return base, len(folders), messages


def inventory(graph, settings, *, dynamic_libraries=None):
    site_id, libraries = resolve_libraries(graph, settings, registry_checked=dynamic_libraries is not None)
    if dynamic_libraries is not None:
        if any(not isinstance(key, str) or not key.startswith("library:")
               for key in dynamic_libraries):
            raise ResetError("An untracked library cannot be included in reset")
        libraries.update(dynamic_libraries)
    keys = (*WORKING_LIBRARIES, *sorted(key for key in libraries if key.startswith("library:")))
    drives = [libraries[key]["drive_id"] for key in ("main_server", *keys)]
    if len(set(drives)) != len(drives):
        raise ResetError("Source and working drives must be distinct")
    columns = find_columns(graph, site_id, libraries["main_server"], settings)
    files = {"main_server": files_in_drive(graph, libraries["main_server"]["drive_id"])}
    folders = {}
    for key in keys:
        files[key], folders[key] = working_drive_contents(graph, libraries[key]["drive_id"])
    source = []
    source_drive = libraries["main_server"]["drive_id"]
    for item in files["main_server"]:
        entry = graph.request(f"/drives/{quote(source_drive)}/items/{quote(item['id'])}/listItem?$expand=fields")
        if not entry.get("id") or not entry.get("eTag"):
            raise ResetError("A source item is missing its list identifier or version")
        source.append({"id": entry["id"], "etag": entry["eTag"]})
    mailbox, folder_count, messages = mailbox_items(graph, settings)
    return {"site_id": site_id, "libraries": libraries, "columns": columns,
            "files": files, "folders": folders, "source": source, "mailbox": mailbox,
            "mail_folder_count": folder_count, "messages": messages}


def show_preview(plan, settings):
    print("\nRESET PREVIEW — no changes made yet")
    print(f"Site: {settings['site_url']}")
    keys = (*WORKING_LIBRARIES, *sorted(key for key in plan["libraries"] if key.startswith("library:")))
    for key in keys:
        print(f"  {plan['libraries'][key]['url']}: {len(plan['files'][key])} files and "
              f"{len(plan['folders'][key])} subfolders to delete")
    print(f"  Main Server: {len(plan['source'])} files to reset to '{RESET_STATUS}'; file contents remain intact")
    print(f"  Mailbox: {settings['email']['shared_mailbox']} / {settings['email']['mail_folder_path']}")
    print(f"    {plan['mail_folder_count']} folders; {len(plan['messages'])} messages to uncategorise")
    print("All files and subfolders in the listed working libraries are in scope, including other users' files.")
    print("Working library roots, Main Server contents and folders, other email categories and the category definition are retained.")
    print("Stop all other processing and mailbox edits before applying; this script cannot enforce that lock.")
    print("SharePoint and mailbox write permissions are required; failures may leave a partial reset.")


def apply_reset(graph, plan):
    counts = {"deleted": 0, "folders_deleted": 0, "source_updated": 0, "messages_updated": 0}
    keys = (*WORKING_LIBRARIES, *sorted(key for key in plan["libraries"] if key.startswith("library:")))
    if (set(plan["libraries"]) != {"main_server", *keys}
            or len({plan["libraries"][key]["drive_id"] for key in ("main_server", *keys)}) != len(keys) + 1):
        raise ResetError("Reset scope has untracked or duplicate libraries")
    try:
        for key in keys:
            drive = quote(plan["libraries"][key]["drive_id"])
            for item in plan["files"][key]:
                graph.request(f"/drives/{drive}/items/{quote(item['id'])}",
                              method="DELETE", etag=item["eTag"])
                counts["deleted"] += 1
            for folder in sorted(plan["folders"][key], key=lambda item: item["depth"], reverse=True):
                path = f"/drives/{drive}/items/{quote(folder['id'])}"
                current = graph.request(path + "?$select=id,name,folder,eTag,parentReference,remoteItem")
                parent = current.get("parentReference")
                if (current.get("id") != folder["id"] or current.get("name") != folder["name"]
                        or "folder" not in current or current.get("remoteItem") is not None
                        or not isinstance(current.get("eTag"), str) or not current["eTag"]
                        or not isinstance(parent, dict) or parent.get("id") != folder["parent_id"]
                        or parent.get("driveId") != plan["libraries"][key]["drive_id"]):
                    raise ResetError("A working folder changed; inspect it before deleting")
                if list(graph.pages(path + "/children?$select=id&$top=1")):
                    raise ResetError("A working folder is not empty; inspect it before deleting")
                graph.request(path, method="DELETE", etag=current["eTag"])
                counts["folders_deleted"] += 1
        fields = plan["columns"]
        base = f"/sites/{plan['site_id']}/lists/{quote(plan['libraries']['main_server']['list_id'])}"
        values = {fields["redaction_processed"]: RESET_STATUS, fields["redaction_notes"]: None,
                  fields["redaction_date"]: None}
        for item in plan["source"]:
            path = f"{base}/items/{quote(item['id'])}/fields"
            graph.request(path,
                          method="PATCH", body=values, etag=item["etag"])
            counts["source_updated"] += 1
            actual = graph.request(path)
            if (actual.get(fields["redaction_processed"]) != RESET_STATUS
                    or actual.get(fields["redaction_notes"]) not in (None, "")
                    or actual.get(fields["redaction_date"]) not in (None, "")):
                raise ResetError("Main Server metadata verification failed")
        for message_id in plan["messages"]:
            path = f"{plan['mailbox']}/messages/{quote(message_id)}"
            message = graph.request(path + "?$select=id,categories")
            categories = message.get("categories")
            if not isinstance(categories, list) or not all(isinstance(c, str) for c in categories):
                raise ResetError("A message has invalid or unavailable categories")
            remaining = [c for c in categories if c.casefold() not in PROCESS_CATEGORIES]
            if remaining != categories:
                etag = message.get("@odata.etag")
                if not isinstance(etag, str) or not etag:
                    raise ResetError("A message is missing its version; category update stopped")
                graph.request(path, method="PATCH", body={"categories": remaining}, etag=etag)
                counts["messages_updated"] += 1
                updated = graph.request(path + "?$select=id,categories")
                if updated.get("categories") != remaining:
                    raise ResetError("Mailbox category verification failed")
    except ResetError as error:
        raise ResetError(f"{error}\nPartial results: {counts}. Review before rerunning.") from error
    return counts


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply", action="store_true", help="prompt to apply the reset after preview")
    args = parser.parse_args(argv)
    try:
        load_env_file()
        settings = load_settings()
        graph = Graph(get_token(settings["auth"]))
        plan = inventory(graph, settings)
        show_preview(plan, settings)
        if not args.apply:
            print("\nPreview only. To reset, rerun with --apply and confirm.")
            return 0
        try:
            answer = input(f"\nType {CONFIRMATION} to confirm this destructive reset: ")
        except EOFError:
            raise ResetError("Confirmation unavailable; no changes made") from None
        if answer != CONFIRMATION:
            print("Confirmation did not match; no changes made.")
            return 1
        counts = apply_reset(graph, plan)
        remaining = inventory(graph, settings)
        if (any(remaining["files"][key] or remaining["folders"][key] for key in WORKING_LIBRARIES)
                or remaining["messages"]
                or {item["id"] for item in remaining["source"]} != {item["id"] for item in plan["source"]}):
            raise ResetError(f"Reset changes applied, but the final scope changed. Results: {counts}. Review and rerun.")
        print(f"Reset completed: {counts}")
        return 0
    except (ResetError, SharePointError, OSError, KeyError, ValueError) as error:
        print(f"Reset stopped: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
