"""Observed audit blockers; never an authorization to process or release a run."""

from collections import Counter

from audit_log import AuditError


class AuditPreflightSnapshot:
    def __init__(self):
        self.records_read = 0
        self._documents = {}
        self._emails = {}
        self._document_global = None
        self._email_global = None
        self._document_issue_counts = Counter()
        self._email_issue_counts = Counter()

    @classmethod
    def read(cls, audit):
        snapshot = cls()
        for item in audit.graph.pages(audit.base + "/items?$expand=fields&$top=200"):
            document_issue = audit._document_audit_issue(item)
            email_issue = audit._email_audit_issue(item)
            position = snapshot.records_read
            snapshot.records_read += 1
            if document_issue is not None:
                snapshot._document_issue_counts[document_issue["kind"]] += 1
                entry = (position, document_issue)
                if document_issue["kind"] == "unresolved_document_audit":
                    snapshot._documents.setdefault(document_issue["main_server_id"], entry)
                elif snapshot._document_global is None:
                    snapshot._document_global = entry
            if email_issue is not None:
                snapshot._email_issue_counts[email_issue["kind"]] += 1
                entry = (position, email_issue)
                if email_issue["kind"] == "unresolved_email_audit":
                    snapshot._emails.setdefault(email_issue["message_id"], entry)
                elif snapshot._email_global is None:
                    snapshot._email_global = entry
        return snapshot

    @property
    def document_blocker_count(self):
        return len(self._documents)

    @property
    def email_blocker_count(self):
        return len(self._emails)

    def summary(self):
        return {
            "records_read": self.records_read,
            "document_blocked_sources": self.document_blocker_count,
            "email_blocked_sources": self.email_blocker_count,
            "document_issues": dict(self._document_issue_counts),
            "email_issues": dict(self._email_issue_counts),
        }

    @staticmethod
    def _first_issue(source_issue, global_issue):
        if source_issue is None:
            entry = global_issue
        elif global_issue is None or source_issue[0] < global_issue[0]:
            entry = source_issue
        else:
            entry = global_issue
        return None if entry is None else dict(entry[1])

    def document_issue(self, source_item_id):
        if isinstance(source_item_id, bool) or not isinstance(source_item_id, int) or source_item_id < 1:
            raise AuditError("A positive Main Server ID is required")
        return self._first_issue(self._documents.get(source_item_id), self._document_global)

    def email_issue(self, message_id):
        if not isinstance(message_id, str) or not message_id or message_id != message_id.strip():
            raise AuditError("A valid source message ID is required")
        return self._first_issue(self._emails.get(message_id), self._email_global)
