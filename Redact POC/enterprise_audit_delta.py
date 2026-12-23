"""In-memory delta observations, never authorization or a live Graph client."""

from collections import Counter

from audit_log import AuditError


DELTA_AUDIT_FIELDS = (
    "outcome", "reconciliation_status", "filename", "message_id",
    "processing_notes", "estimated_cost",
)


def _validate_link(link):
    if not isinstance(link, str) or not link or link != link.strip():
        raise AuditError("A valid delta link is required")


def _read_delta_pages(audit, expected, pages, observe):
    required_fields = {audit.columns[key] for key in DELTA_AUDIT_FIELDS}
    finished = False
    seen = set()
    for entry in pages:
        if not isinstance(entry, (tuple, list)) or len(entry) != 2:
            raise AuditError("The delta page is invalid")
        request_link, response = entry
        if finished or request_link != expected or not isinstance(response, dict):
            raise AuditError("The delta page sequence is invalid")
        seen.add(expected)
        values = response.get("value")
        has_next = "@odata.nextLink" in response
        has_delta = "@odata.deltaLink" in response
        if not isinstance(values, list) or has_next == has_delta:
            raise AuditError("The delta page is incomplete")
        link = response["@odata.nextLink" if has_next else "@odata.deltaLink"]
        _validate_link(link)
        if has_next and link in seen:
            raise AuditError("The delta page sequence repeats")
        for item in values:
            if (not isinstance(item, dict) or not isinstance(item.get("id"), str)
                    or not item["id"] or item["id"] != item["id"].strip()):
                raise AuditError("A delta audit entry has an invalid ID")
            if "deleted" in item:
                raise AuditError("An audit entry was deleted; reconcile before continuing")
            fields = item.get("fields")
            if not isinstance(fields, dict) or not required_fields.issubset(fields):
                raise AuditError("A delta audit entry has incomplete fields")
            document = audit._document_audit_issue(item)
            email = audit._email_audit_issue(item)
            observe(item["id"], (document, email))
        expected = link
        finished = has_delta
    if not finished:
        raise AuditError("The delta enumeration did not finish")
    return expected


class AuditDeltaObservation:
    def __init__(self, audit, initial_link):
        _validate_link(initial_link)
        self._audit = audit
        self._next_link = initial_link
        self._issues = {}

    def apply(self, pages):
        changes = {}

        def observe(item_id, issues):
            kinds = tuple(issue["kind"] if issue else None for issue in issues)
            if any(kinds):
                changes[item_id] = kinds
            elif item_id in self._issues:
                changes[item_id] = None
            else:
                changes.pop(item_id, None)

        expected = _read_delta_pages(self._audit, self._next_link, pages, observe)
        for item_id, kinds in changes.items():
            if kinds is None:
                self._issues.pop(item_id, None)
            else:
                self._issues[item_id] = kinds
        self._next_link = expected

    def summary(self):
        documents = Counter()
        emails = Counter()
        for document, email in self._issues.values():
            if document:
                documents[document] += 1
            if email:
                emails[email] += 1
        return {"document_issues": dict(documents), "email_issues": dict(emails)}
