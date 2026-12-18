import unittest
from unittest.mock import patch

from audit_log import AuditError, AuditLog, STAGING_RECONCILED, STAGING_RECONCILIATION_NOTE
from enterprise_audit_preflight import AuditPreflightSnapshot
from test_audit_log import FakeGraph, SETTINGS


class EnterpriseAuditPreflightTests(unittest.TestCase):
    def setUp(self):
        self.graph = FakeGraph()
        self.audit = AuditLog(self.graph, SETTINGS)

    def test_one_pass_identifies_document_and_email_blockers_without_changing_audits(self):
        self.graph.items = {
            "1": {"Filename": "fictional.docx", "ProcessingNotes": "Main Server list item ID: 42\npending"},
            "2": {"MessageID": "fictional-message", "ProcessingNotes": "pending"},
            "3": {"Outcome": "Success", "Filename": "other.docx"},
            "4": {"Filename": "cleared.docx", "Outcome": "Fail", "EstRunCost": 0,
                  "ReconciliationStatus": STAGING_RECONCILED,
                  "ProcessingNotes": "Main Server list item ID: 43\n"
                  "Staging failed: Copy verification failed for destination copy; reconcile it"
                  + STAGING_RECONCILIATION_NOTE},
        }
        before = {item_id: fields.copy() for item_id, fields in self.graph.items.items()}
        with patch.object(self.graph, "pages", wraps=self.graph.pages) as pages:
            snapshot = AuditPreflightSnapshot.read(self.audit)
            self.assertEqual(pages.call_count, 1)
            self.assertEqual(snapshot.records_read, 4)
            self.assertEqual(snapshot.document_issue(42)["audit_item_id"], "1")
            self.assertIsNone(snapshot.document_issue(43))
            self.assertEqual(snapshot.email_issue("fictional-message")["audit_item_id"], "2")
            self.assertIsNone(snapshot.email_issue("other-message"))
            self.assertEqual(pages.call_count, 1)
        self.assertEqual(self.graph.items, before)

    def test_observed_blockers_match_existing_safety_checks_and_order(self):
        cases = [
            {"Outcome": "invalid"},
            {"Filename": "file", "ProcessingNotes": "missing identity"},
            {"MessageID": " bad ", "ProcessingNotes": "pending"},
            {"Filename": "file", "ProcessingNotes": "Main Server list item ID: 42\npending"},
            {"MessageID": "message", "ProcessingNotes": "pending"},
            {"Filename": "file", "Outcome": "Success", "ReconciliationStatus": STAGING_RECONCILED},
        ]
        for fields in cases:
            with self.subTest(fields=fields):
                self.graph.items = {"1": fields}
                snapshot = AuditPreflightSnapshot.read(self.audit)
                for source in (42, 99):
                    try:
                        self.audit.ensure_document_clear(source)
                    except AuditError:
                        blocked = True
                    else:
                        blocked = False
                    self.assertEqual(snapshot.document_issue(source) is not None, blocked)
                for message in ("message", "other"):
                    try:
                        self.audit.ensure_email_clear(message)
                    except AuditError:
                        blocked = True
                    else:
                        blocked = False
                    self.assertEqual(snapshot.email_issue(message) is not None, blocked)

        self.graph.items = {
            "1": {"Filename": "file", "ProcessingNotes": "Main Server list item ID: 42\npending"},
            "2": {"Outcome": "invalid"},
        }
        snapshot = AuditPreflightSnapshot.read(self.audit)
        self.assertEqual(snapshot.document_issue(42)["audit_item_id"], "1")
        self.assertEqual(snapshot.document_issue(99)["audit_item_id"], "2")

    def test_duplicates_and_global_blockers_preserve_first_observed_issue(self):
        document = {"Filename": "file", "ProcessingNotes": "Main Server list item ID: 42\npending"}
        email = {"MessageID": "message"}
        global_blocker = {"Outcome": "invalid"}
        for entries, document_id, email_id in (
                ([document, document, email, email, global_blocker], "1", "3"),
                ([global_blocker, document, document, email, email], "1", "1")):
            with self.subTest(entries=entries):
                self.graph.items = {str(i): fields for i, fields in enumerate(entries, 1)}
                snapshot = AuditPreflightSnapshot.read(self.audit)
                self.assertEqual(snapshot.document_blocker_count, 1)
                self.assertEqual(snapshot.email_blocker_count, 1)
                self.assertEqual(snapshot.document_issue(42)["audit_item_id"], document_id)
                self.assertEqual(snapshot.email_issue("message")["audit_item_id"], email_id)
                for source in (42, 99):
                    with self.assertRaises(AuditError) as raised:
                        self.audit.ensure_document_clear(source)
                    self.assertIn(snapshot.document_issue(source)["audit_item_id"], str(raised.exception))
                for message in ("message", "other"):
                    with self.assertRaises(AuditError) as raised:
                        self.audit.ensure_email_clear(message)
                    self.assertIn(snapshot.email_issue(message)["audit_item_id"], str(raised.exception))

    def test_queries_validate_identities_and_cannot_mutate_observed_issue(self):
        self.graph.items = {"1": {"MessageID": "message"}}
        snapshot = AuditPreflightSnapshot.read(self.audit)
        for source in (0, -1, True, "42"):
            with self.subTest(source=source), self.assertRaises(AuditError):
                snapshot.document_issue(source)
        for message in (None, "", " message "):
            with self.subTest(message=message), self.assertRaises(AuditError):
                snapshot.email_issue(message)
        snapshot.email_issue("message")["audit_item_id"] = "changed"
        self.assertEqual(snapshot.email_issue("message")["audit_item_id"], "1")

    def test_summary_counts_all_observed_issues_without_identifying_sources(self):
        self.graph.items = {
            "1": {"Filename": "file", "ProcessingNotes": "Main Server list item ID: 42\npending"},
            "2": {"Filename": "file", "ProcessingNotes": "Main Server list item ID: 42\npending"},
            "3": {"MessageID": "message"},
            "4": {"Outcome": "invalid"},
            "5": {"MessageID": " bad "},
            "6": {"Outcome": "Success"},
        }
        snapshot = AuditPreflightSnapshot.read(self.audit)
        expected = {
            "records_read": 6,
            "document_blocked_sources": 1,
            "email_blocked_sources": 1,
            "document_issues": {
                "unresolved_document_audit": 2,
                "invalid_audit_outcome": 1,
            },
            "email_issues": {
                "unresolved_email_audit": 1,
                "invalid_audit_outcome": 1,
                "ambiguous_email_audit": 1,
            },
        }
        self.assertEqual(snapshot.summary(), expected)
        snapshot.summary()["document_issues"]["invalid_audit_outcome"] = 99
        self.assertEqual(snapshot.summary(), expected)

    def test_summary_is_an_observation_not_a_live_view(self):
        self.graph.items = {
            "1": {"Filename": "file", "ProcessingNotes": "Main Server list item ID: 42\npending"},
            "2": {"Filename": "file", "ProcessingNotes": "Main Server list item ID: 42\npending"},
        }
        before = AuditPreflightSnapshot.read(self.audit)
        self.graph.items["1"]["Outcome"] = "Success"
        after = AuditPreflightSnapshot.read(self.audit)
        self.assertEqual(before.summary()["document_issues"]["unresolved_document_audit"], 2)
        self.assertEqual(after.summary()["document_issues"]["unresolved_document_audit"], 1)
        self.assertEqual(after.document_issue(42)["audit_item_id"], "2")
        self.graph.items["2"]["Outcome"] = "Success"
        latest = AuditPreflightSnapshot.read(self.audit)
        self.assertEqual(latest.summary()["document_issues"], {})
        self.assertEqual(latest.document_blocker_count, 0)
        self.assertEqual(before.summary()["document_issues"]["unresolved_document_audit"], 2)

    def test_incomplete_or_interrupted_read_fails_without_a_snapshot(self):
        for entries in ([{"id": "1", "fields": {}}, {"id": None, "fields": {}}],
                        [{"id": "1", "fields": {}}, {"id": "2", "fields": None}]):
            with self.subTest(entries=entries), patch.object(self.graph, "pages", return_value=iter(entries)):
                with self.assertRaisesRegex(AuditError, "incomplete"):
                    AuditPreflightSnapshot.read(self.audit)

        def interrupted():
            yield {"id": "1", "fields": {"Outcome": "Success"}}
            raise RuntimeError("fictional paging failure")

        with patch.object(self.graph, "pages", return_value=interrupted()):
            with self.assertRaisesRegex(RuntimeError, "paging failure"):
                AuditPreflightSnapshot.read(self.audit)

    def test_streams_500000_fictional_records_once_without_retaining_successes(self):
        def records():
            for number in range(500000):
                fields = {"Outcome": "Success"}
                if number == 12:
                    fields = {"Filename": "file", "ProcessingNotes": "Main Server list item ID: 42\npending"}
                elif number == 499999:
                    fields = {"MessageID": "fictional-message"}
                yield {"id": str(number + 1), "fields": fields}

        with patch.object(self.graph, "pages", return_value=records()) as pages:
            snapshot = AuditPreflightSnapshot.read(self.audit)
        pages.assert_called_once()
        self.assertEqual(snapshot.records_read, 500000)
        self.assertEqual(snapshot.document_issue(42)["audit_item_id"], "13")
        self.assertEqual(snapshot.email_issue("fictional-message")["audit_item_id"], "500000")
        self.assertEqual(snapshot.document_blocker_count, 1)
        self.assertEqual(snapshot.email_blocker_count, 1)


if __name__ == "__main__":
    unittest.main()
