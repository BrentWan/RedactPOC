"""Discover eligible development sources without downloading their content."""
from reset_poc import ResetError, mailbox_folder_paths, quote


def has_redact_category(categories):
    return any(category.casefold().startswith("redact") for category in categories)


def documents(graph, library, columns, *, retry_ids=None):
    if retry_ids is not None and (not isinstance(retry_ids, (set, frozenset))
                                  or any(type(value) is not int or not 1 <= value <= 2 ** 53
                                         for value in retry_ids)):
        raise ResetError("Retry source IDs must be a set of positive Main Server IDs")
    drive = quote(library["drive_id"])
    folders = [("root", ())]
    seen = set()
    while folders:
        folder_id, ancestors = folders.pop()
        if folder_id in seen:
            raise ResetError("Repeated Main Server folder detected")
        seen.add(folder_id)
        parent = "root" if folder_id == "root" else f"items/{quote(folder_id)}"
        path = (f"/drives/{drive}/{parent}/children"
                "?$select=id,name,folder,file,eTag,remoteItem&$top=200")
        for item in graph.pages(path):
            if item.get("remoteItem") is not None:
                raise ResetError("Main Server contains a shortcut; inspect it before processing")
            item_id, name = item.get("id"), item.get("name")
            if not isinstance(item_id, str) or not item_id or not isinstance(name, str) or not name:
                raise ResetError("A Main Server item has no valid identifier or name")
            if "folder" in item:
                folders.append((item_id, ancestors + (name,)))
            elif "file" in item:
                if name.startswith("~$"):
                    continue
                if not item.get("eTag"):
                    raise ResetError("A Main Server document has no content version")
                path = f"/drives/{drive}/items/{quote(item_id)}/listItem?$expand=fields"
                entry = graph.request(path)
                fields = entry.get("fields")
                if not isinstance(fields, dict) or not entry.get("id") or not entry.get("eTag"):
                    raise ResetError("A Main Server document has incomplete list metadata")
                status = fields.get(columns["redaction_processed"])
                if status not in {"not yet", "No", "Yes"}:
                    raise ResetError(f"A Main Server document has an unsupported processing status: {status!r}")
                if status == ("not yet" if retry_ids is None else "No"):
                    raw_id = entry["id"]
                    if retry_ids is not None and (
                            isinstance(raw_id, bool) or not isinstance(raw_id, (str, int))
                            or (isinstance(raw_id, str)
                                and (not raw_id.isascii() or not raw_id.isdecimal()))):
                        raise ResetError("A Main Server document has an invalid list item ID")
                    try:
                        source_id = int(raw_id)
                    except (TypeError, ValueError) as error:
                        raise ResetError("A Main Server document has an invalid list item ID") from error
                    if source_id < 1:
                        raise ResetError("A Main Server document has an invalid list item ID")
                    if retry_ids is None or source_id in retry_ids:
                        source = {"drive_item_id": item_id, "list_item_id": source_id,
                                  "name": name, "folders": ancestors, "content_etag": item["eTag"],
                                  "list_etag": entry["eTag"]}
                        if retry_ids is not None:
                            source["expected_status"] = "No"
                        yield source
            else:
                raise ResetError("Main Server contains an unsupported item")


def messages(graph, settings):
    base, folders = mailbox_folder_paths(graph, settings)
    for folder_id, folder_path in folders:
        root = f"{base}/mailFolders/{quote(folder_id)}"
        for item in graph.pages(root + "/messages?$select=id,categories,changeKey&$top=100"):
            categories = item.get("categories")
            if (not isinstance(item.get("id"), str) or not item["id"]
                    or not isinstance(item.get("changeKey"), str) or not item["changeKey"]
                    or not isinstance(categories, list) or not all(isinstance(c, str) for c in categories)):
                raise ResetError("A mailbox message has incomplete identity, version or categories")
            if not has_redact_category(categories):
                yield {"message_id": item["id"], "change_key": item["changeKey"],
                       "folder_id": folder_id, "folders": folder_path}
