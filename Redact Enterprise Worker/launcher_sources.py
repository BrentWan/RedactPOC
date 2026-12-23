"""Resumable SharePoint discovery for the Enterprise launcher; no Azure imports.

``SharePointEntrySource.list_page(token)`` returns ``(entries, next_token)`` for the RunCoordinator:
entries are ``{"kind": "document"|"email", "source": {...}}`` with exactly the source shapes the POC's
``documents()`` and ``messages()`` generators produce. Those generators cannot resume, so this walks the
same tree one Microsoft Graph page at a time and keeps its position in a small JSON token. Eligibility
rules mirror the generators (documents whose Redaction Processed is "not yet", mailbox messages without
a "redact" category); a parity test keeps them aligned. Any malformed element raises LauncherError."""

from connected_sources import has_redact_category
from launcher_settings import LauncherError
from reset_poc import mailbox_folder_paths, quote

DOCUMENT_QUERY = "?$select=id,name,folder,file,eTag,remoteItem&$top=200"
MESSAGE_QUERY = "/messages?$select=id,categories,changeKey&$top=100"


def _text(value):
    return isinstance(value, str) and bool(value)


def _page(graph, path):
    page = graph.request(path)
    values = page.get("value") if isinstance(page, dict) else None
    if not isinstance(values, list) or not all(isinstance(item, dict) for item in values):
        raise LauncherError("graph_page_invalid")
    link = page.get("@odata.nextLink")
    if link is not None and not _text(link):
        raise LauncherError("graph_page_invalid")
    return values, link


def _count(value):
    return not isinstance(value, bool) and isinstance(value, int) and value >= 0


class SharePointEntrySource:
    def __init__(self, graph, settings, library, columns, *, include_email, limit=None):
        if limit is not None and (isinstance(limit, bool) or not isinstance(limit, int) or limit < 1):
            raise LauncherError("batch_limit_invalid")
        self._graph = graph
        self._settings = settings
        self._drive = quote(library["drive_id"])
        self._status_column = columns["redaction_processed"]
        self._email = include_email is True
        self._limit = limit

    def list_page(self, token):
        token = self._start() if token is None else self._checked(token)
        prior = token["emitted"]
        if self._limit is not None and prior >= self._limit:
            return [], None
        entries, following = self._advance(dict(token))
        if following is not None:
            following["emitted"] = prior + len(entries)
        if self._limit is not None and prior + len(entries) >= self._limit:
            return entries[:self._limit - prior], None  # cap reached: later items are never discovered
        return entries, following

    @staticmethod
    def _start():
        return {"phase": "documents", "stack": [["root", []]], "folder": None, "link": None, "emitted": 0}

    def _checked(self, token):
        if not isinstance(token, dict) or not _count(token.get("emitted")):
            raise LauncherError("discovery_token_invalid")
        phase = token.get("phase")
        if phase == "documents":
            valid = (set(token) == {"phase", "stack", "folder", "link", "emitted"}
                     and isinstance(token["stack"], list) and all(self._folder(item) for item in token["stack"])
                     and (token["folder"] is None or self._folder(token["folder"]))
                     and (token["link"] is None or _text(token["link"])))
        elif phase == "email" and self._email:
            folders = token.get("folders")
            valid = (set(token) == {"phase", "folders", "index", "link", "emitted"}
                     and (folders is None or (isinstance(folders, list) and all(self._folder(f) for f in folders)))
                     and _count(token["index"]) and (token["link"] is None or _text(token["link"])))
        else:
            valid = False
        if not valid:
            raise LauncherError("discovery_token_invalid")
        return token

    @staticmethod
    def _folder(item):
        return (isinstance(item, list) and len(item) == 2 and _text(item[0]) and isinstance(item[1], list)
                and all(_text(name) for name in item[1]))

    def _advance(self, token):
        return self._documents(token) if token["phase"] == "documents" else self._messages(token)

    def _documents(self, token):
        stack = [list(item) for item in token["stack"]]
        folder, link = token["folder"], token["link"]
        if folder is None:
            if not stack:
                return self._after_documents(token)
            folder, link = stack.pop(), None
        folder_id, ancestors = folder
        parent = "root" if folder_id == "root" else f"items/{quote(folder_id)}"
        values, following = _page(self._graph, link or f"/drives/{self._drive}/{parent}/children{DOCUMENT_QUERY}")
        entries = []
        for item in values:
            if item.get("remoteItem") is not None:
                raise LauncherError("source_shortcut")
            item_id, name = item.get("id"), item.get("name")
            if not _text(item_id) or not _text(name):
                raise LauncherError("source_item_invalid")
            if "folder" in item:
                if item_id == folder_id or any(item_id == known[0] for known in stack):
                    raise LauncherError("source_folder_repeated")
                stack.append([item_id, ancestors + [name]])
            elif "file" in item:
                if not name.startswith("~$"):
                    source = self._document(item_id, name, item.get("eTag"), ancestors)
                    if source is not None:
                        entries.append({"kind": "document", "source": source})
            else:
                raise LauncherError("source_item_invalid")
        done = following is None
        return entries, {"phase": "documents", "stack": stack, "folder": None if done else folder,
                         "link": following, "emitted": token["emitted"]}

    def _document(self, item_id, name, etag, ancestors):
        if not _text(etag):
            raise LauncherError("source_item_invalid")
        entry = self._graph.request(f"/drives/{self._drive}/items/{quote(item_id)}/listItem?$expand=fields")
        fields = entry.get("fields") if isinstance(entry, dict) else None
        if not isinstance(fields, dict) or not entry.get("id") or not _text(entry.get("eTag")):
            raise LauncherError("source_item_invalid")
        status = fields.get(self._status_column)
        if status not in {"not yet", "No", "Yes"}:
            raise LauncherError("source_status_unsupported")
        if status != "not yet":
            return None
        raw = entry["id"]
        if isinstance(raw, bool) or not isinstance(raw, (str, int)) or (
                isinstance(raw, str) and not (raw.isascii() and raw.isdecimal())) or int(raw) < 1:
            raise LauncherError("source_item_invalid")
        return {"drive_item_id": item_id, "list_item_id": int(raw), "name": name,
                "folders": tuple(ancestors), "content_etag": etag, "list_etag": entry["eTag"]}

    def _after_documents(self, token):
        if not self._email:
            return [], None
        return [], {"phase": "email", "folders": None, "index": 0, "link": None, "emitted": token["emitted"]}

    def _messages(self, token):
        folders = token["folders"]
        if folders is None:
            _, found = mailbox_folder_paths(self._graph, self._settings)
            if not found:
                return [], None
            return [], {**token, "folders": [[folder, list(path)] for folder, path in found]}
        index = token["index"]
        if index >= len(folders):
            return [], None
        folder_id, path = folders[index]
        base = f"/users/{quote(self._settings['email']['shared_mailbox'])}"
        start = token["link"] or f"{base}/mailFolders/{quote(folder_id)}{MESSAGE_QUERY}"
        values, following = _page(self._graph, start)
        entries = []
        for item in values:
            categories = item.get("categories")
            if (not _text(item.get("id")) or not _text(item.get("changeKey"))
                    or not isinstance(categories, list) or not all(isinstance(c, str) for c in categories)):
                raise LauncherError("source_item_invalid")
            if not has_redact_category(categories):
                entries.append({"kind": "email", "source": {
                    "message_id": item["id"], "change_key": item["changeKey"],
                    "folder_id": folder_id, "folders": tuple(path)}})
        if following is None:
            index += 1
        if following is None and index >= len(folders):
            return entries, None
        return entries, {**token, "index": index, "link": following}
