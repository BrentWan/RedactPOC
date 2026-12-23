"""SharePoint audit records for a development processing run."""
import time
import math
import re
import threading
import urllib.parse
from datetime import datetime
from zoneinfo import ZoneInfo

from enterprise_identity import enterprise_job_id
from reset_poc import ResetError, normalized_url, quote


OUTCOMES = {"Success", "Fail", "To Be Checked", "Stopped", "Uncertain"}
LONDON = ZoneInfo("Europe/London")
NOT_STARTED = "AI request state: not started."
REQUESTED = "AI request state: requested; usage pending."
USAGE_RECORDED = "AI request state: usage recorded."
STAGING_RECONCILED = "Staging copy removed"
STAGING_RECONCILIATION_NOTE = (
    "\nReconciliation: unverified staging copy removed; retry authorised."
)
DOCUMENT_HISTORY_HEADER = "Document attempt history v1\n"


class AuditError(Exception):
    pass


class AuditLog:
    def __init__(self, graph, settings, now=None, sleep=None, *, processing_mode=None,
                 enterprise_run_id=None, enterprise_job_id=None):
        self.graph = graph
        if processing_mode not in (None, "Sequential", "Parallel", "Manual", "Enterprise"):
            raise AuditError("Invalid audit processing mode")
        if processing_mode == "Enterprise":
            if (not isinstance(enterprise_run_id, str)
                    or re.fullmatch(r"[0-9a-f]{32}", enterprise_run_id) is None
                    or not isinstance(enterprise_job_id, str)
                    or re.fullmatch(r"[0-9a-f]{64}", enterprise_job_id) is None):
                raise AuditError("Enterprise audit requires valid run and job IDs")
            self.enterprise_reference = f"E{enterprise_run_id}_{enterprise_job_id}"
            self.enterprise_job_id = enterprise_job_id
        else:
            if enterprise_run_id is not None or enterprise_job_id is not None:
                raise AuditError("Enterprise identifiers require Enterprise processing mode")
            self.enterprise_reference = None
            self.enterprise_job_id = None
        self.processing_mode = processing_mode
        self.now = now or (lambda: datetime.now(LONDON))
        self.sleep = sleep or time.sleep
        self.started_at = self.now().astimezone(LONDON)
        self.prefix = None
        self.sequence = 0
        self._start_lock = threading.Lock()
        self.pending = {}
        self.ai_requests = set()
        self.unknown_cost = set()
        self.previous_ai_cost = {}
        self.confidence_pending = set()
        self.confidence_incomplete = set()
        self.previous_ai_confidence = {}
        self.versions = {}
        self.snapshots = {}
        self.person_assessments = {}
        self.person_diagnostics = {}
        self.formula_notes = {}
        self.document_history = {}
        site = urllib.parse.urlsplit(settings["site_url"])
        target = normalized_url(settings["redaction_runs"]["list_url"])
        base = normalized_url(settings["site_url"])
        if target[0] != base[0] or not target[1].startswith(base[1] + "/"):
            raise AuditError("The audit list must be in the configured site")
        self.site_id = graph.request(f"/sites/{site.netloc}:{site.path}")["id"]
        lists = graph.pages(f"/sites/{self.site_id}/lists?$select=id,displayName,webUrl&$top=100")
        matches = [item for item in lists if normalized_url(item["webUrl"]) == target]
        if len(matches) != 1:
            raise AuditError("The audit list is missing or ambiguous")
        self.base = f"/sites/{self.site_id}/lists/{quote(matches[0]['id'])}"
        columns = list(graph.pages(self.base + "/columns"))
        self.columns = {}
        self.limits = {}
        display_names = dict(settings["redaction_runs"]["column_display_names"])
        display_names.setdefault("processing_mode", "Processing Mode")
        for key, display in display_names.items():
            found = [col for col in columns if col.get("displayName") == display and not col.get("readOnly")]
            if len(found) != 1:
                raise AuditError(f"Audit column {display!r} is missing, ambiguous or read-only")
            column = found[0]
            self.columns[key] = column["name"]
            if key == "outcome":
                if not OUTCOMES.issubset(set(column.get("choice", {}).get("choices", []))):
                    raise AuditError("The audit Outcome column is missing required choices")
            elif key == "reconciliation_status":
                choice = column.get("choice", {})
                if (STAGING_RECONCILED not in choice.get("choices", [])
                        or choice.get("allowTextEntry")):
                    raise AuditError("The audit reconciliation column has invalid choices")
            elif key == "estimated_cost":
                if "number" not in column:
                    raise AuditError(f"Audit column {display!r} must be a Number column")
            elif key == "ai_confidence":
                number = column.get("number")
                default = column.get("defaultValue") or {}
                if (not isinstance(number, dict) or column.get("required")
                        or default.get("value") not in (None, "")
                        or number.get("minimum", 0) > 0 or number.get("maximum", 100) < 100
                        or number.get("displayAs", "number") != "number"):
                    raise AuditError("AI Confidence must be an optional Number column supporting 0 to 100")
            elif key == "formulas_present":
                choice = column.get("choice", {})
                default = column.get("defaultValue") or {}
                if (not {"Yes", "No"}.issubset(set(choice.get("choices", [])))
                        or choice.get("allowTextEntry") or column.get("required")
                        or default.get("value") not in (None, "")):
                    raise AuditError(
                        "Formulas present must be an optional Yes/No choice with no default")
            else:
                if "text" not in column:
                    raise AuditError(f"Audit column {display!r} must be a text column")
                self.limits[key] = column["text"].get("maxLength")
            if key == "run_reference" and not column.get("enforceUniqueValues"):
                raise AuditError("Run Reference must enforce unique values")
        if set(self.columns) != {"run_reference", "outcome", "processing_notes", "filename", "message_id",
                                 "estimated_cost", "reconciliation_status", "formulas_present",
                                 "ai_confidence", "processing_mode"}:
            raise AuditError("The audit column configuration is incomplete")
        mode_limit = self.limits.get("processing_mode")
        if mode_limit is not None and mode_limit < len("Sequential"):
            raise AuditError("The audit Processing Mode column is too short")

    def _values(self, values):
        result = {}
        for key, value in values.items():
            if key == "formulas_present":
                if value not in (None, "Yes", "No"):
                    raise AuditError("Formulas present must be Yes, No or unknown")
                result[self.columns[key]] = value
                continue
            if key in {"estimated_cost", "ai_confidence"}:
                if (value is not None and
                        (isinstance(value, bool) or not isinstance(value, (int, float))
                         or not math.isfinite(value) or value < 0
                         or (key == "ai_confidence" and value > 100))):
                    raise AuditError(f"Invalid {key} value")
                # SharePoint Number columns retain 15 significant digits.
                result[self.columns[key]] = (
                    None if value is None else float(format(value, ".15g")))
                continue
            if value is not None and not isinstance(value, str):
                raise AuditError(f"Audit value {key} must be text")
            limit = self.limits.get(key)
            if value is not None and limit is not None and len(value) > limit:
                raise AuditError(f"Audit value {key} exceeds the SharePoint column limit of {limit}")
            result[self.columns[key]] = value
        return result

    def _reference_exists(self, reference):
        field = self.columns["run_reference"]
        query = urllib.parse.urlencode({
            "$expand": f"fields($select={field})",
            "$filter": f"fields/{field} eq '{reference}'",
        })
        return any(True for _ in self.graph.pages(self.base + "/items?" + query))

    def _create(self, reference, values):
        fields = self._values({"run_reference": reference, **values})
        item = self.graph.request(self.base + "/items", method="POST", body={"fields": fields})
        if not item.get("id"):
            raise AuditError("Audit creation returned no item ID; inspect the list before retrying")
        item_id = item["id"]
        version, actual = self._read_item(item_id)
        if any(actual.get(key) != value for key, value in fields.items()):
            raise AuditError(f"Audit item {item_id} could not be verified; inspect it before retrying")
        if actual.get(self.columns["outcome"]) not in (None, ""):
            raise AuditError(f"Audit item {item_id} is not pending; inspect it before retrying")
        self.versions[item_id] = version
        self.snapshots[item_id] = {**fields, self.columns["outcome"]: actual.get(self.columns["outcome"])}
        return item_id

    def _read_item(self, item_id):
        item = self.graph.request(self.base + f"/items/{quote(item_id)}?$expand=fields")
        if (not isinstance(item, dict) or str(item.get("id")) != str(item_id)
                or not isinstance(item.get("eTag"), str)
                or not item["eTag"] or not isinstance(item.get("fields"), dict)):
            raise AuditError(f"Audit item {item_id} has incomplete metadata; inspect before retrying")
        fields = dict(item["fields"])
        # Graph can return binary floating-point noise beyond SharePoint precision.
        fields.update(self._values({
            key: fields.get(self.columns[key]) for key in ("estimated_cost", "ai_confidence")
        }))
        return item["eTag"], fields

    def _patch_item(self, item_id, values):
        changes = self._values(values)
        expected = {**self.snapshots[item_id], **changes}
        path = self.base + f"/items/{quote(item_id)}/fields"
        try:
            self.graph.request(path, method="PATCH", body=changes, etag=self.versions[item_id])
            version, actual = self._read_item(item_id)
        except ResetError as error:
            raise ResetError(f"Audit item {item_id} update failed or is unverified; reconcile before retrying: "
                             f"{error}") from error
        if any(actual.get(key) != value for key, value in expected.items()):
            raise AuditError(f"Audit item {item_id} update could not be verified; reconcile before retrying")
        self.versions[item_id] = version
        self.snapshots[item_id] = expected

    @staticmethod
    def _pending_notes(source_item_id, state):
        prefix = "" if source_item_id is None else f"Main Server list item ID: {source_item_id}\n"
        return prefix + "Processing started; final outcome pending.\n" + state

    @staticmethod
    def _audit_fields(item):
        if not isinstance(item, dict) or not item.get("id") or not isinstance(item.get("fields"), dict):
            raise AuditError("An audit entry is incomplete; reconcile before processing")
        return item["fields"]

    def _document_attempt(self, item, source_item_id, *, exclude_item_id=None):
        if str(item.get("id")) == str(exclude_item_id):
            return None
        fields = self._audit_fields(item)
        notes = fields.get(self.columns["processing_notes"])
        match = re.match(
            r"^Main Server list item ID: ([1-9]\d{0,15})\n", notes) if isinstance(notes, str) else None
        if (match is None or int(match.group(1)) > 2 ** 53
                or int(match.group(1)) != source_item_id
                or fields.get(self.columns["message_id"]) not in (None, "")
                or not isinstance(fields.get(self.columns["filename"]), str)
                or not fields[self.columns["filename"]].strip()
                or fields.get(self.columns["outcome"]) not in OUTCOMES):
            return None
        audit_id = str(item["id"])
        if re.fullmatch(r"[1-9]\d*", audit_id) is None:
            raise AuditError(f"Audit item ID {audit_id!r} is not numeric; reconcile before retrying")
        body = self._current_attempt_notes(notes[match.end():])
        if not body.strip():
            return None
        return int(audit_id), fields[self.columns["outcome"]], body

    def _document_attempt_history(self, source_item_id, *, exclude_item_id=None):
        attempts = []
        for item in self.graph.pages(self.base + "/items?$expand=fields&$top=200"):
            attempt = self._document_attempt(
                item, source_item_id, exclude_item_id=exclude_item_id)
            if attempt is not None:
                attempts.append(attempt)

        # SharePoint list item IDs increase with creation order.
        attempts.sort(key=lambda attempt: attempt[0], reverse=True)
        return [(str(audit_id), outcome, body) for audit_id, outcome, body in attempts]

    @staticmethod
    def _current_attempt_notes(notes):
        if not notes.startswith(DOCUMENT_HISTORY_HEADER):
            return notes

        reconciliation_suffix = (
            STAGING_RECONCILIATION_NOTE if notes.endswith(STAGING_RECONCILIATION_NOTE) else "")
        if reconciliation_suffix:
            notes = notes[:-len(reconciliation_suffix)]
        offset = len(DOCUMENT_HISTORY_HEADER)

        def read_line():
            nonlocal offset
            end = notes.find("\n", offset)
            if end < 0:
                raise AuditError("Document attempt history is malformed; reconcile before retrying")
            line = notes[offset:end]
            offset = end + 1
            return line

        def read_payload(length):
            nonlocal offset
            if length > len(notes) - offset:
                raise AuditError("Document attempt history is malformed; reconcile before retrying")
            payload = notes[offset:offset + length]
            offset += length
            if offset >= len(notes) or notes[offset] != "\n":
                raise AuditError("Document attempt history is malformed; reconcile before retrying")
            offset += 1
            return payload

        def parse_length(value):
            try:
                return int(value)
            except ValueError as error:
                raise AuditError(
                    "Document attempt history is malformed; reconcile before retrying") from error

        current_line = re.fullmatch(r"Current attempt notes: (\d+)", read_line())
        if current_line is None:
            raise AuditError("Document attempt history is malformed; reconcile before retrying")
        current_notes = read_payload(parse_length(current_line.group(1)))
        previous_line = re.fullmatch(r"Previous attempts: (\d+)", read_line())
        if previous_line is None:
            raise AuditError("Document attempt history is malformed; reconcile before retrying")
        count = parse_length(previous_line.group(1))
        if count > len(notes):
            raise AuditError("Document attempt history is malformed; reconcile before retrying")
        for _ in range(count):
            attempt_line = re.fullmatch(
                r"Audit item ([1-9]\d*) outcome: (Success|Fail|To Be Checked|Stopped|Uncertain) "
                r"notes: (\d+)", read_line())
            if attempt_line is None:
                raise AuditError("Document attempt history is malformed; reconcile before retrying")
            read_payload(parse_length(attempt_line.group(3)))
        if offset != len(notes):
            raise AuditError("Document attempt history is malformed; reconcile before retrying")
        return current_notes + reconciliation_suffix

    @staticmethod
    def _append_document_history(notes, history):
        if not history:
            return notes
        prefix = re.match(r"^(Main Server list item ID: [1-9]\d{0,15}\n)", notes)
        body = notes[prefix.end():] if prefix else notes
        identity = prefix.group(1) if prefix else ""
        previous = []
        for item_id, outcome, attempt_notes in history:
            if re.fullmatch(r"[1-9]\d*", str(item_id)) is None:
                raise AuditError(f"Audit item ID {item_id!r} is not numeric; reconcile before retrying")
            previous.append(
                f"Audit item {item_id} outcome: {outcome} notes: {len(attempt_notes)}\n"
                f"{attempt_notes}\n")
        formatted = (
            DOCUMENT_HISTORY_HEADER
            + f"Current attempt notes: {len(body)}\n{body}\n"
            + f"Previous attempts: {len(history)}\n"
            + "".join(previous)
        )
        return identity + formatted

    def _document_audit_issue(self, item):
        fields = self._audit_fields(item)
        outcome = fields.get(self.columns["outcome"])
        resolution = fields.get(self.columns["reconciliation_status"])
        if resolution not in (None, "", STAGING_RECONCILED):
            return {"kind": "invalid_audit_resolution", "audit_item_id": item["id"]}
        if outcome not in (None, "") and (not isinstance(outcome, str) or outcome not in OUTCOMES):
            return {"kind": "invalid_audit_outcome", "audit_item_id": item["id"]}
        if outcome not in (None, "", "Fail"):
            return {"kind": "invalid_audit_resolution", "audit_item_id": item["id"]} if resolution else None
        filename = fields.get(self.columns["filename"])
        message_id = fields.get(self.columns["message_id"])
        notes = fields.get(self.columns["processing_notes"])
        if message_id not in (None, ""):
            if resolution:
                return {"kind": "invalid_audit_resolution", "audit_item_id": item["id"]}
            if (not isinstance(message_id, str) or not message_id.strip()
                    or filename not in (None, "")
                    or (isinstance(notes, str) and notes.startswith("Main Server list item ID:"))):
                return {"kind": "unidentified_unresolved_audit", "audit_item_id": item["id"]}
            return None
        match = re.match(r"^Main Server list item ID: ([1-9]\d{0,15})\n", notes) if isinstance(notes, str) else None
        if (not isinstance(filename, str) or not filename.strip() or match is None
                or int(match.group(1)) > 2 ** 53):
            return {"kind": "unidentified_unresolved_audit", "audit_item_id": item["id"]}
        if resolution:
            current_attempt = notes[:match.end()] + self._current_attempt_notes(notes[match.end():])
            if (outcome == "Fail"
                    and not isinstance(fields.get(self.columns["estimated_cost"]), bool)
                    and fields.get(self.columns["estimated_cost"]) == 0
                    and re.fullmatch(
                        r"Main Server list item ID: [1-9]\d{0,15}\n"
                        r"Staging failed: Copy verification failed for destination "
                        r"[A-Za-z0-9_-]+; reconcile it"
                        + re.escape(STAGING_RECONCILIATION_NOTE), current_attempt)):
                return None
            return {"kind": "invalid_audit_resolution", "audit_item_id": item["id"]}
        return {"kind": "unresolved_document_audit", "audit_item_id": item["id"],
                "main_server_id": int(match.group(1)), "status": "failed" if outcome == "Fail" else "pending"}

    def unresolved_document_audits(self):
        issues = []
        for item in self.graph.pages(self.base + "/items?$expand=fields&$top=200"):
            issue = self._document_audit_issue(item)
            if issue is not None:
                issues.append(issue)
        return issues

    def ensure_document_clear(self, source_item_id, *, include_history=False):
        if isinstance(source_item_id, bool) or not isinstance(source_item_id, int) or source_item_id < 1:
            raise AuditError("A positive Main Server ID is required")
        history = []
        for item in self.graph.pages(self.base + "/items?$expand=fields&$top=200"):
            issue = self._document_audit_issue(item)
            if issue is None:
                if include_history:
                    attempt = self._document_attempt(item, source_item_id)
                    if attempt is not None:
                        history.append(attempt)
                continue
            if issue["kind"] != "unresolved_document_audit":
                raise AuditError(f"Audit item {issue['audit_item_id']} has an invalid outcome or identity; "
                                 "reconcile before processing")
            if issue["main_server_id"] == source_item_id:
                raise AuditError(f"Main Server ID {source_item_id} has unresolved audit item {issue['audit_item_id']}; "
                                 "reconcile it before processing")
        if include_history:
            history.sort(key=lambda attempt: attempt[0], reverse=True)
            return [(str(audit_id), outcome, body) for audit_id, outcome, body in history]

    def _email_audit_issue(self, item):
        fields = self._audit_fields(item)
        outcome = fields.get(self.columns["outcome"])
        if outcome not in (None, "") and (not isinstance(outcome, str) or outcome not in OUTCOMES):
            return {"kind": "invalid_audit_outcome", "audit_item_id": item["id"]}
        if outcome not in (None, "", "Fail"):
            return None
        previous = fields.get(self.columns["message_id"])
        filename = fields.get(self.columns["filename"])
        notes = fields.get(self.columns["processing_notes"])
        if previous not in (None, ""):
            if (not isinstance(previous, str) or not previous.strip() or previous != previous.strip()
                    or filename not in (None, "")
                    or (isinstance(notes, str) and notes.startswith("Main Server list item ID:"))):
                return {"kind": "ambiguous_email_audit", "audit_item_id": item["id"]}
            return {"kind": "unresolved_email_audit", "audit_item_id": item["id"], "message_id": previous}
        match = re.match(r"^Main Server list item ID: ([1-9]\d{0,15})\n", notes) if isinstance(notes, str) else None
        if (not isinstance(filename, str) or not filename.strip() or match is None
                or int(match.group(1)) > 2 ** 53):
            return {"kind": "unidentified_unresolved_audit", "audit_item_id": item["id"]}
        return None

    def ensure_email_clear(self, message_id, *, allow_previous=False):
        if not isinstance(message_id, str) or not message_id or message_id != message_id.strip():
            raise AuditError("A valid source message ID is required")
        for item in self.graph.pages(self.base + "/items?$expand=fields&$top=200"):
            issue = self._email_audit_issue(item)
            if issue is None:
                continue
            audit_id = issue["audit_item_id"]
            if issue["kind"] == "invalid_audit_outcome":
                raise AuditError(f"Audit item {audit_id} has an invalid outcome; reconcile before processing")
            if issue["kind"] == "ambiguous_email_audit":
                raise AuditError(f"Audit item {audit_id} has ambiguous identity; reconcile before processing")
            if issue["kind"] == "unidentified_unresolved_audit":
                raise AuditError(f"Audit item {audit_id} has unknown identity; reconcile before processing")
            if issue["message_id"] == message_id and not allow_previous:
                raise AuditError(f"The email has unresolved audit item {audit_id}; reconcile before processing")

    def start_item(self, *, filename=None, source_item_id=None, message_id=None,
                   retry_email=False, retry_document=None):
        with self._start_lock:
            return self._start_item(filename=filename, source_item_id=source_item_id,
                                    message_id=message_id, retry_email=retry_email,
                                    retry_document=retry_document)

    def _start_item(self, *, filename=None, source_item_id=None, message_id=None,
                    retry_email=False, retry_document=None):
        if self.processing_mode is None:
            raise AuditError("Processing mode is required to create an audit item")
        if retry_document is not None and type(retry_document) is not bool:
            raise AuditError("Document retry flag must be a boolean or None")
        if retry_email and not message_id:
            raise AuditError("Email retry requires a source message ID")
        if message_id:
            if filename is not None or source_item_id is not None or retry_document:
                raise AuditError("An email audit item cannot also be a document")
        else:
            if not filename or not isinstance(source_item_id, int) or isinstance(source_item_id, bool) or source_item_id < 1:
                raise AuditError("A document needs a filename and a positive Main Server list item ID")
        if self.enterprise_reference is not None:
            kind = "email" if message_id else "document"
            source_id = message_id if message_id else str(source_item_id)
            if (not isinstance(source_id, str)
                    or enterprise_job_id(kind, source_id) != self.enterprise_job_id):
                raise AuditError("Enterprise audit job does not match the source")
        notes = self._pending_notes(source_item_id, NOT_STARTED)
        values = {"filename": filename, "message_id": message_id, "processing_notes": notes,
                  "estimated_cost": 0.0, "formulas_present": None, "ai_confidence": None,
                  "processing_mode": self.processing_mode}
        self._values(values)
        if source_item_id is not None:
            history = self.ensure_document_clear(
                source_item_id, include_history=retry_document is True) or []
            values["processing_notes"] = self._append_document_history(notes, history)
            self._values(values)
        else:
            self.ensure_email_clear(message_id, allow_previous=retry_email)
        if self.enterprise_reference is not None:
            try:
                item_id = self._create(self.enterprise_reference, values)
            except ResetError as error:
                if (("HTTP 400" in str(error) or "HTTP 409" in str(error))
                        and self._reference_exists(self.enterprise_reference)):
                    raise AuditError("Enterprise audit already exists; reconcile before retrying") from error
                raise
            self.pending[item_id] = source_item_id
            if source_item_id is not None:
                self.document_history[item_id] = history
            return item_id, self.enterprise_reference
        if self.prefix is None:
            prefix = self.started_at.strftime("%d%m%Y_%H%M")
            while True:
                reference = prefix + "_1"
                try:
                    item_id = self._create(reference, values)
                except ResetError as error:
                    if ("HTTP 400" not in str(error) and "HTTP 409" not in str(error)) or not self._reference_exists(reference):
                        raise
                    while self.now().astimezone(LONDON).strftime("%d%m%Y_%H%M") == prefix:
                        self.sleep(1)
                    prefix = self.now().astimezone(LONDON).strftime("%d%m%Y_%H%M")
                    continue
                self.prefix = prefix
                self.sequence = 1
                self.pending[item_id] = source_item_id
                if source_item_id is not None:
                    self.document_history[item_id] = history
                return item_id, reference
        reference = f"{self.prefix}_{self.sequence + 1}"
        item_id = self._create(reference, values)
        self.sequence += 1
        self.pending[item_id] = source_item_id
        if source_item_id is not None:
            self.document_history[item_id] = history
        return item_id, reference

    def recover_pending_document(self, *, item_id, reference, filename, source_item_id):
        if (not isinstance(item_id, str) or not item_id
                or not isinstance(reference, str)
                or not (re.fullmatch(r"\d{8}_\d{4}_[1-9]\d*", reference)
                        or re.fullmatch(r"E[0-9a-f]{32}_[0-9a-f]{64}", reference))
                or not isinstance(filename, str) or not filename
                or isinstance(source_item_id, bool) or not isinstance(source_item_id, int) or source_item_id < 1):
            raise AuditError("A valid audit ID, run reference, filename and Main Server ID are required")
        if item_id in self.pending:
            raise AuditError("The audit item is already pending in this process")
        version, fields = self._read_item(item_id)
        expected = self._values({"run_reference": reference, "filename": filename, "message_id": None,
                                 "processing_notes": self._pending_notes(source_item_id, NOT_STARTED),
                                 "estimated_cost": 0.0, "formulas_present": None,
                                 "ai_confidence": None})
        plain_notes = expected[self.columns["processing_notes"]]
        stored_notes = fields.get(self.columns["processing_notes"])
        history = []
        if stored_notes != plain_notes:
            history = self._document_attempt_history(source_item_id, exclude_item_id=item_id)
            expected[self.columns["processing_notes"]] = self._values({
                "processing_notes": self._append_document_history(plain_notes, history),
            })[self.columns["processing_notes"]]
        mode = fields.get(self.columns["processing_mode"])
        if mode not in (None, "", "Sequential", "Parallel", "Manual", "Enterprise"):
            raise AuditError("Audit processing mode cannot be verified; reconcile manually")
        if mode == "Enterprise":
            if (not reference.startswith("E")
                    or reference[34:] != enterprise_job_id("document", str(source_item_id))):
                raise AuditError("Enterprise audit identity cannot be verified; reconcile manually")
        elif reference.startswith("E"):
            raise AuditError("Enterprise audit mode cannot be verified; reconcile manually")
        expected[self.columns["processing_mode"]] = mode
        cost = fields.get(self.columns["estimated_cost"])
        if (isinstance(cost, bool) or not isinstance(cost, (int, float))
                or any(fields.get(key) != value for key, value in expected.items())
                or fields.get(self.columns["outcome"]) not in (None, "")):
            raise AuditError("Audit identity or pre-AI state cannot be verified; reconcile manually")
        self.versions[item_id] = version
        self.snapshots[item_id] = {**expected, self.columns["outcome"]: fields.get(self.columns["outcome"])}
        self.pending[item_id] = source_item_id
        self.document_history[item_id] = history

    def begin_ai_request(self, item_id):
        if item_id not in self.pending or item_id in self.ai_requests:
            raise AuditError("The audit item is not pending or already has an AI request")
        self.unknown_cost.add(item_id)
        self._patch_item(item_id, {"estimated_cost": None, "ai_confidence": None,
                                   "processing_notes": self._with_person_notes(
                                       item_id, self._pending_notes(self.pending[item_id], REQUESTED))})
        self.ai_requests.add(item_id)
        self.confidence_pending.add(item_id)

    def record_ai_confidence(self, item_id, value):
        if item_id not in self.pending or item_id not in self.confidence_pending:
            raise AuditError("No AI confidence assessment is pending for this audit item")
        if value is None:
            raise AuditError("AI confidence must be a number from 0 to 100")
        self._values({"ai_confidence": value})
        previous = self.previous_ai_confidence.pop(item_id, None)
        result = None if item_id in self.confidence_incomplete else (
            min(previous, value) if previous is not None else value)
        self._patch_item(item_id, {"ai_confidence": result})
        self.confidence_pending.discard(item_id)

    def invalidate_ai_confidence(self, item_id):
        if item_id not in self.pending:
            raise AuditError("The audit item is not pending")
        if item_id in self.ai_requests:
            self._patch_item(item_id, {"ai_confidence": None})
            self.confidence_incomplete.add(item_id)

    def record_ai_cost(self, item_id, amount):
        if (item_id not in self.ai_requests or item_id not in self.pending
                or item_id not in self.unknown_cost):
            raise AuditError("No AI request is pending for this audit item")
        if amount is None:
            raise AuditError("AI cost cannot be recorded without a numeric estimate")
        self._values({"estimated_cost": amount})
        amount += self.previous_ai_cost.get(item_id, 0)
        self._patch_item(item_id, {"estimated_cost": amount,
                                   "processing_notes": self._with_person_notes(
                                       item_id, self._pending_notes(self.pending[item_id], USAGE_RECORDED))})
        self.unknown_cost.discard(item_id)
        self.previous_ai_cost.pop(item_id, None)

    def begin_ai_recheck(self, item_id):
        if (item_id not in self.pending or item_id not in self.ai_requests
                or item_id in self.unknown_cost):
            raise AuditError("The previous AI request cost must be recorded before rechecking")
        previous = self.snapshots[item_id][self.columns["estimated_cost"]]
        self._values({"estimated_cost": previous})
        if previous is None:
            raise AuditError("The previous AI request cost is unknown")
        previous_confidence = self.snapshots[item_id].get(self.columns["ai_confidence"])
        if item_id in self.confidence_pending or previous_confidence is None:
            self.confidence_incomplete.add(item_id)
        self.unknown_cost.add(item_id)
        self._patch_item(item_id, {"estimated_cost": None, "ai_confidence": None,
                                   "processing_notes": self._with_person_notes(
                                       item_id, self._pending_notes(self.pending[item_id], REQUESTED))})
        self.previous_ai_cost[item_id] = previous
        self.previous_ai_confidence[item_id] = previous_confidence
        self.confidence_pending.add(item_id)

    def is_ai_cost_unknown(self, item_id):
        return item_id in self.unknown_cost

    def record_formula_presence(self, item_id, present):
        if item_id not in self.pending or (present is not None and type(present) is not bool):
            raise AuditError("A pending audit item and valid formula assessment are required")
        value = None if present is None else "Yes" if present else "No"
        previous = self.snapshots[item_id].get(self.columns["formulas_present"])
        if previous not in (None, "") and previous != value:
            raise AuditError("Formula presence changed during processing; reconcile the item")
        if previous == value and present is not None:
            return
        if present:
            self.formula_notes[item_id] = (
                "Workbook formulas present: formulas and cached results may be missing, stale, "
                "unredacted or change after recalculation. Under the formula-ignore policy, "
                "formula cells with detected names are converted to text and no longer calculate; "
                "other formula structures may not be redacted.")
        elif present is None:
            self.formula_notes[item_id] = (
                "Workbook formula presence is unknown: some workbook structures could not be inspected; "
                "formulas or cached results may remain unredacted, stale or missing.")
        state = (REQUESTED if item_id in self.unknown_cost else USAGE_RECORDED
                 if item_id in self.ai_requests else NOT_STARTED)
        notes = self._with_person_notes(
            item_id, self._pending_notes(self.pending[item_id], state))
        values = {"processing_notes": notes}
        if value is not None:
            values["formulas_present"] = value
        self._patch_item(item_id, values)

    def _with_person_notes(self, item_id, notes):
        if item_id in self.formula_notes:
            notes += "\n" + self.formula_notes[item_id]
        if item_id in self.person_assessments:
            notes += "\n" + self.person_assessments[item_id]
        for diagnostic in self.person_diagnostics.get(item_id, []):
            notes += "\n" + diagnostic
        notes = self._append_document_history(notes, self.document_history.get(item_id, []))
        return notes

    def note_pending(self, item_id, reason):
        if item_id not in self.pending or not isinstance(reason, str) or not reason.strip():
            raise AuditError("A pending audit item and reason are required")
        state = (REQUESTED if item_id in self.unknown_cost else USAGE_RECORDED
                 if item_id in self.ai_requests else NOT_STARTED)
        notes = self._with_person_notes(
            item_id, self._pending_notes(self.pending[item_id], state) + "\n" + reason)
        self._patch_item(item_id, {"processing_notes": notes})

    def record_person_assessment(self, item_id, notes):
        if item_id not in self.pending or not isinstance(notes, str) or not notes.strip():
            raise AuditError("A pending audit item and person assessment are required")
        self.person_assessments[item_id] = notes
        self.note_pending(item_id, "Person assessment recorded; processing remains pending.")

    def record_person_diagnostic(self, item_id, notes):
        if item_id not in self.pending or not isinstance(notes, str) or not notes.strip():
            raise AuditError("A pending audit item and person diagnostic are required")
        diagnostics = self.person_diagnostics.setdefault(item_id, [])
        if notes not in diagnostics:
            diagnostics.append(notes)
            self.note_pending(item_id, "Person-match diagnostic recorded; processing remains pending.")

    def finish_item(self, item_id, outcome, notes):
        if item_id not in self.pending:
            raise AuditError("The audit item is not pending in this run")
        if outcome not in OUTCOMES:
            raise AuditError("Unsupported audit outcome")
        if outcome == "Success" and item_id in self.unknown_cost:
            raise AuditError("Cannot mark an item successful while its AI cost is unknown")
        if not isinstance(notes, str) or not notes.strip():
            raise AuditError("A final audit note is required")
        if item_id in self.ai_requests and (
                item_id in self.confidence_pending or item_id in self.confidence_incomplete):
            notes += "\nAI confidence unavailable for at least one request."
        notes = self._with_person_notes(item_id, notes)
        source_item_id = self.pending[item_id]
        if source_item_id is not None:
            if not isinstance(source_item_id, int) or isinstance(source_item_id, bool) or source_item_id < 1:
                raise AuditError("The Main Server list item ID is invalid")
            notes = f"Main Server list item ID: {source_item_id}\n{notes}"
        self._patch_item(item_id, {"outcome": outcome, "processing_notes": notes})
        del self.pending[item_id]
        del self.versions[item_id]
        del self.snapshots[item_id]
        self.document_history.pop(item_id, None)
        self.person_assessments.pop(item_id, None)
        self.person_diagnostics.pop(item_id, None)
        self.formula_notes.pop(item_id, None)
        self.ai_requests.discard(item_id)
        self.unknown_cost.discard(item_id)
        self.previous_ai_cost.pop(item_id, None)
        self.confidence_pending.discard(item_id)
        self.confidence_incomplete.discard(item_id)
        self.previous_ai_confidence.pop(item_id, None)
