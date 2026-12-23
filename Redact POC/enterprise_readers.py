"""Read-only audit, SharePoint and mailbox readers for the Enterprise DestinationVerifier.

Each reader takes an injected Graph-style transport (``request(path)``) wrapped so only GET is
reachable. Listings are exhaustive: paging is followed to the end, and a page cap, a repeated page or
any malformed element either raises or reports ``complete: False``. The verifier treats both as
indeterminate. Nothing here is connected to live systems by default."""

import re
import urllib.parse

from reset_poc import CATEGORY, PROCESSING_CATEGORY, quote
from working_inventory import working_keys
from working_metadata import AI_QUEUE_NOTE, REDACTED_COPY_NOTE, TRANSFORMED_COPY_NOTE

REFERENCE = re.compile(r"E[0-9a-f]{32}_[0-9a-f]{64}")
# The audit Outcome column has no one-to-one mapping to worker statuses: held "awaiting_*" and
# "existing" results leave the audit item pending, and "Fail" is never a resolvable status.
OUTCOME_STATUS = {"Success": "success", "Stopped": "stopped", "Uncertain": "uncertain",
                  "To Be Checked": "to_be_checked", "Fail": None}
INTERMEDIATE_NOTES = {AI_QUEUE_NOTE, REDACTED_COPY_NOTE, TRANSFORMED_COPY_NOTE}


class ReaderError(Exception):
    pass


class ReadOnlyGraph:
    """Exposes GET only, so a reader cannot write through the injected transport."""

    def __init__(self, graph):
        self._graph = graph

    def request(self, path):
        return self._graph.request(path)


def _list_pages(graph, path, max_pages):
    """Follow nextLink to the end; return (items, complete). Raises on malformed or repeated pages."""
    items, seen = [], set()
    for _ in range(max_pages):
        if path in seen:
            raise ReaderError("Microsoft Graph returned a repeated page")
        seen.add(path)
        page = graph.request(path)
        if not isinstance(page, dict) or not isinstance(page.get("value"), list):
            raise ReaderError("Microsoft Graph returned an invalid collection")
        items.extend(page["value"])
        path = page.get("@odata.nextLink")
        if not path:
            return items, True
        if not isinstance(path, str):
            raise ReaderError("Microsoft Graph returned an invalid next link")
    return items, False


def _page_limit(value):
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise ReaderError("A positive page limit is required")
    return value


class AuditRecordReader:
    """audit.find_records(reference) -> [{"reference", "outcome", "final", "status"}].

    ``final`` means the audit Outcome column is set. ``status`` is the worker status the outcome
    proves, or None when it proves none (Fail, or unrecognised mapping)."""

    def __init__(self, graph, base, columns, *, max_pages=10):
        self._graph = ReadOnlyGraph(graph)
        self._base = base
        self._columns = columns
        self._max_pages = _page_limit(max_pages)

    @classmethod
    def from_audit_log(cls, graph, audit, **kwargs):
        return cls(graph, audit.base, audit.columns, **kwargs)

    def find_records(self, reference):
        if not isinstance(reference, str) or REFERENCE.fullmatch(reference) is None:
            raise ReaderError("An Enterprise run reference is required")
        field = self._columns["run_reference"]
        query = urllib.parse.urlencode({
            "$expand": "fields", "$top": "200", "$filter": f"fields/{field} eq '{reference}'"})
        raw, complete = _list_pages(self._graph, f"{self._base}/items?{query}", self._max_pages)
        records = []
        for item in raw:
            fields = item.get("fields") if isinstance(item, dict) else None
            if not isinstance(fields, dict) or not item.get("id"):
                raise ReaderError("An audit record is incomplete")
            if fields.get(field) != reference:
                raise ReaderError("An audit record does not match the requested reference")
            outcome = fields.get(self._columns["outcome"])
            if outcome in (None, ""):
                records.append({"reference": reference, "outcome": None, "final": False, "status": None})
            elif isinstance(outcome, str) and outcome in OUTCOME_STATUS:
                records.append({"reference": reference, "outcome": outcome, "final": True,
                                "status": OUTCOME_STATUS[outcome]})
            else:
                raise ReaderError("An audit record has an invalid outcome")
        return {"complete": complete, "items": records}


class SharePointOutputReader:
    """sharepoint.find_outputs(reference, source) -> [{"id", "complete"}] across all working libraries.

    Documents are matched on the numeric Main Server ID column (it must be indexed for the filter);
    emails scan each list up to ``max_pages`` because the multi-line Source Message ID cannot be
    filtered. A copy is complete only when it has a file and its notes are past the intermediate
    stages."""

    def __init__(self, graph, site_id, libraries, columns, *, max_pages=25):
        self._graph = ReadOnlyGraph(graph)
        self._site_id = site_id
        self._libraries = libraries
        self._columns = columns
        self._max_pages = _page_limit(max_pages)

    def find_outputs(self, reference, source):
        if not isinstance(reference, str) or REFERENCE.fullmatch(reference) is None:
            raise ReaderError("An Enterprise run reference is required")
        document = isinstance(source, dict) and "list_item_id" in source
        if document:
            identity = source["list_item_id"]
            if isinstance(identity, bool) or not isinstance(identity, int) or identity < 1:
                raise ReaderError("The document identity is invalid")
        else:
            identity = source.get("message_id") if isinstance(source, dict) else None
            if not isinstance(identity, str) or not identity.strip():
                raise ReaderError("The email identity is invalid")
        outputs, complete = [], True
        for key in working_keys(self._libraries):
            names = self._columns[key]
            base = f"/sites/{quote(self._site_id)}/lists/{quote(self._libraries[key]['list_id'])}/items"
            params = {"$expand": "fields,driveItem($select=id,name,file)", "$top": "200"}
            if document:
                params["$filter"] = f"fields/{names['main_server_id']} eq {identity}"
            raw, finished = _list_pages(self._graph, f"{base}?{urllib.parse.urlencode(params)}",
                                        self._max_pages)
            complete = complete and finished
            for item in raw:
                fields = item.get("fields") if isinstance(item, dict) else None
                if not isinstance(fields, dict) or not item.get("id"):
                    raise ReaderError("A working copy record is incomplete")
                if document:
                    value = fields.get(names["main_server_id"])
                    if isinstance(value, bool) or not isinstance(value, (int, float)) or value != identity:
                        raise ReaderError("A working copy does not match the requested document")
                elif fields.get(names["source_message_id"]) != identity or fields.get(
                        names["main_server_id"]) is not None:
                    continue
                notes = fields.get(names["processing_notes"])
                drive_item = item.get("driveItem")
                done = (isinstance(drive_item, dict) and isinstance(drive_item.get("file"), dict)
                        and isinstance(notes, str) and bool(notes.strip())
                        and notes not in INTERMEDIATE_NOTES)
                name = drive_item.get("name") if isinstance(drive_item, dict) else None
                outputs.append({"id": f"{key}:{item['id']}", "complete": done,
                                "name": name if isinstance(name, str) else None})
        return {"complete": complete, "items": outputs}


class MailboxEffectReader:
    """mailbox.find_effects(reference, source) -> [{"id", "complete"}]; empty means untouched.

    The processing/processed categories are the only mailbox writes, so a lone processed category
    is a complete effect; the processing category (alone or with processed) is partial."""

    def __init__(self, graph, mailbox):
        if not isinstance(mailbox, str) or not mailbox.strip():
            raise ReaderError("A mailbox is required")
        self._graph = ReadOnlyGraph(graph)
        self._mailbox = mailbox

    def find_effects(self, reference, source):
        if not isinstance(reference, str) or REFERENCE.fullmatch(reference) is None:
            raise ReaderError("An Enterprise run reference is required")
        message_id = source.get("message_id") if isinstance(source, dict) else None
        if not isinstance(message_id, str) or not message_id.strip():
            raise ReaderError("The email identity is invalid")
        path = (f"/users/{quote(self._mailbox)}/messages/{quote(message_id)}"
                "?$select=id,parentFolderId,categories")
        item = self._graph.request(path)
        categories = item.get("categories") if isinstance(item, dict) else None
        if (item.get("id") != message_id or not isinstance(categories, list)
                or not all(isinstance(value, str) for value in categories)):
            raise ReaderError("The mailbox message could not be read")
        lowered = {value.casefold() for value in categories}
        processing = PROCESSING_CATEGORY.casefold() in lowered
        processed = CATEGORY.casefold() in lowered
        if not processing and not processed:
            return {"complete": True, "items": []}
        moved = item.get("parentFolderId") != source.get("folder_id")
        return {"complete": True,
                "items": [{"id": message_id, "complete": processed and not processing and not moved}]}


