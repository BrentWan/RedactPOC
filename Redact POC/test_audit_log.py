import unittest
import math
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from urllib.parse import parse_qs, urlsplit

from audit_log import AuditError, AuditLog, STAGING_RECONCILED, STAGING_RECONCILIATION_NOTE
from enterprise_identity import enterprise_job_id
from reset_poc import ResetError


SETTINGS = {
    "site_url": "https://example.sharepoint.com/sites/test",
    "redaction_runs": {
        "list_url": "https://example.sharepoint.com/sites/test/Lists/Redaction%20Runs",
        "column_display_names": {
            "run_reference": "Run Reference", "outcome": "Outcome",
            "processing_notes": "Processing Notes", "filename": "Filename",
            "processing_mode": "Processing Mode",
            "message_id": "Message ID", "estimated_cost": "Est Run Cost",
            "reconciliation_status": "Reconciliation Status",
            "formulas_present": "Formulas present",
            "ai_confidence": "AI Confidence",
        },
    },
}


class FakeGraph:
    def __init__(self):
        self.items = {}
        self.versions = {}
        self.fail_post = False
        self.unique = True
        self.processing_notes_max_length = None
        self.item_list_reads = 0

    def pages(self, path):
        if "/lists?" in path:
            return iter([{"id": "list", "webUrl": SETTINGS["redaction_runs"]["list_url"]}])
        if path.endswith("/columns"):
            cols = [
                {"displayName": "Run Reference", "name": "RunReference",
                 "text": {"maxLength": 255}, "enforceUniqueValues": self.unique},
                {"displayName": "Outcome", "name": "Outcome",
                 "choice": {"choices": ["Success", "Fail", "To Be Checked", "Stopped", "Uncertain"]}},
                {"displayName": "Processing Notes", "name": "ProcessingNotes",
                 "text": {"maxLength": self.processing_notes_max_length}},
                {"displayName": "Processing Mode", "name": "ProcessingMode",
                 "text": {"maxLength": 255}},
                {"displayName": "Filename", "name": "Filename", "text": {"maxLength": 255}},
                {"displayName": "Message ID", "name": "MessageID", "text": {"maxLength": 255}},
                {"displayName": "Est Run Cost", "name": "EstRunCost", "number": {}},
                {"displayName": "AI Confidence", "name": "AIConfidence", "number": {}},
                {"displayName": "Reconciliation Status", "name": "ReconciliationStatus",
                 "choice": {"choices": [STAGING_RECONCILED], "allowTextEntry": False}},
                {"displayName": "Formulas present", "name": "FormulasPresent",
                 "choice": {"choices": ["Yes", "No"], "allowTextEntry": False}},
            ]
            return iter(cols)
        if "/items?" in path:
            self.item_list_reads += 1
            query = parse_qs(urlsplit(path).query)
            if "$filter" in query:
                value = query["$filter"][0].split("'")[1]
                return iter([item for item in self.items.values() if item.get("RunReference") == value])
            return iter([{"id": item_id, "fields": fields.copy()}
                         for item_id, fields in self.items.items()])
        raise AssertionError(path)

    def request(self, path, method="GET", body=None, etag=None):
        if path.startswith("/sites/example.sharepoint.com:"):
            return {"id": "site"}
        if method == "POST":
            if self.fail_post:
                raise ResetError("POST failed with HTTP 403")
            fields = body["fields"]
            if any(item["RunReference"] == fields["RunReference"] for item in self.items.values()):
                raise ResetError("POST failed with HTTP 400")
            item_id = str(len(self.items) + 1)
            self.items[item_id] = fields.copy()
            self.versions[item_id] = 1
            return {"id": item_id}
        item_id = path.split("/items/")[1].split("/")[0].split("?")[0]
        if method == "PATCH":
            if etag != str(self.versions[item_id]):
                raise ResetError("PATCH failed with HTTP 412")
            self.items[item_id].update(body)
            self.versions[item_id] += 1
            return {}
        if "?$expand=fields" in path:
            return {"id": item_id, "eTag": str(self.versions[item_id]), "fields": self.items[item_id].copy()}
        return self.items[item_id].copy()


class AuditTests(unittest.TestCase):
    def test_enterprise_audits_use_stable_distinct_job_references(self):
        graph = FakeGraph()
        run_id = "a" * 32
        job_id = enterprise_job_id("document", "42")
        audit = AuditLog(graph, SETTINGS, processing_mode="Enterprise",
                         enterprise_run_id=run_id, enterprise_job_id=job_id)
        item, reference = audit.start_item(filename="example.txt", source_item_id=42)
        self.assertEqual(reference, f"E{run_id}_{job_id}")
        self.assertEqual(graph.items[item]["ProcessingMode"], "Enterprise")
        audit.finish_item(item, "Uncertain", "Requires review.")
        email_job = enterprise_job_id("email", "synthetic-message")
        second = AuditLog(graph, SETTINGS, processing_mode="Enterprise",
                          enterprise_run_id=run_id, enterprise_job_id=email_job)
        _, second_reference = second.start_item(message_id="synthetic-message")
        self.assertEqual(second_reference, f"E{run_id}_{email_job}")

    def test_duplicate_enterprise_reference_fails_without_waiting(self):
        graph = FakeGraph()
        kwargs = {"processing_mode": "Enterprise",
                  "enterprise_run_id": "a" * 32,
                  "enterprise_job_id": enterprise_job_id("email", "first-message")}
        first = AuditLog(graph, SETTINGS, **kwargs)
        first.start_item(message_id="first-message", retry_email=True)
        waits = []
        second = AuditLog(graph, SETTINGS, sleep=lambda seconds: waits.append(seconds), **kwargs)
        with self.assertRaisesRegex(AuditError, "already exists"):
            second.start_item(message_id="first-message", retry_email=True)
        self.assertEqual(waits, [])
        self.assertEqual(len(graph.items), 1)

    def test_enterprise_reference_requires_valid_run_and_job_ids(self):
        for run_id, job_id in ((None, "b" * 64), ("a" * 32, None), ("bad", "b" * 64)):
            with self.subTest(run_id=run_id, job_id=job_id):
                with self.assertRaisesRegex(AuditError, "Enterprise"):
                    AuditLog(FakeGraph(), SETTINGS, processing_mode="Enterprise",
                             enterprise_run_id=run_id, enterprise_job_id=job_id)

    def test_enterprise_job_reference_must_match_source_identity(self):
        graph = FakeGraph()
        audit = AuditLog(graph, SETTINGS, processing_mode="Enterprise",
                         enterprise_run_id="a" * 32,
                         enterprise_job_id=enterprise_job_id("document", "42"))
        with self.assertRaisesRegex(AuditError, "does not match"):
            audit.start_item(filename="example.txt", source_item_id=43)
        self.assertEqual(graph.items, {})
        with self.assertRaisesRegex(AuditError, "require Enterprise"):
            AuditLog(graph, SETTINGS, processing_mode="Parallel", enterprise_run_id="a" * 32)

    def test_pre_ai_enterprise_audit_can_be_recovered(self):
        graph = FakeGraph()
        original = AuditLog(graph, SETTINGS, processing_mode="Enterprise",
                            enterprise_run_id="a" * 32,
                            enterprise_job_id=enterprise_job_id("document", "42"))
        item, reference = original.start_item(filename="example.txt", source_item_id=42)
        recovered = AuditLog(graph, SETTINGS)
        recovered.recover_pending_document(item_id=item, reference=reference,
                                           filename="example.txt", source_item_id=42)
        recovered.begin_ai_request(item)
        self.assertEqual(graph.items[item]["ProcessingMode"], "Enterprise")

    def test_enterprise_recovery_rejects_mismatched_mode_or_job(self):
        for variant in ("wrong-mode", "wrong-job"):
            with self.subTest(variant=variant):
                graph = FakeGraph()
                original = AuditLog(graph, SETTINGS, processing_mode="Enterprise",
                                    enterprise_run_id="a" * 32,
                                    enterprise_job_id=enterprise_job_id("document", "42"))
                item, reference = original.start_item(filename="example.txt", source_item_id=42)
                if variant == "wrong-mode":
                    graph.items[item]["ProcessingMode"] = "Parallel"
                else:
                    replacement = f"E{'a' * 32}_{enterprise_job_id('document', '43')}"
                    graph.items[item]["RunReference"] = replacement
                    reference = replacement
                recovered = AuditLog(graph, SETTINGS)
                with self.assertRaisesRegex(AuditError, "cannot be verified"):
                    recovered.recover_pending_document(item_id=item, reference=reference,
                                                       filename="example.txt", source_item_id=42)
                self.assertEqual(recovered.pending, {})

    def test_processing_mode_is_recorded_for_documents_and_emails(self):
        for mode in ("Sequential", "Parallel", "Manual"):
            with self.subTest(mode=mode):
                graph = FakeGraph()
                audit = AuditLog(graph, SETTINGS, processing_mode=mode)
                document, _ = audit.start_item(filename="example.txt", source_item_id=42)
                email, _ = audit.start_item(message_id="example-message")
                for item in (document, email):
                    self.assertEqual(graph.items[item]["ProcessingMode"], mode)
                    audit.finish_item(item, "Uncertain", "Requires review.")
                    self.assertEqual(graph.items[item]["ProcessingMode"], mode)

    def test_mode_is_required_to_start_but_not_to_read_existing_audits(self):
        graph = FakeGraph()
        audit = AuditLog(graph, SETTINGS)
        self.assertEqual(audit.unresolved_document_audits(), [])
        with self.assertRaisesRegex(AuditError, "Processing mode is required"):
            audit.start_item(filename="example.txt", source_item_id=42)
        self.assertEqual(graph.items, {})

    def test_unverified_processing_mode_blocks_audit_creation(self):
        class WrongModeGraph(FakeGraph):
            def request(self, path, method="GET", body=None, etag=None):
                result = super().request(path, method, body, etag)
                if method == "GET" and "?$expand=fields" in path:
                    result["fields"]["ProcessingMode"] = "Parallel"
                return result

        graph = WrongModeGraph()
        audit = AuditLog(graph, SETTINGS, processing_mode="Sequential")
        with self.assertRaisesRegex(AuditError, "could not be verified"):
            audit.start_item(filename="example.txt", source_item_id=42)
        self.assertEqual(len(graph.items), 1)

    def test_processing_mode_column_must_be_writable_text_with_sufficient_length(self):
        for variant in ("missing", "readonly", "number", "short"):
            with self.subTest(variant=variant):
                graph = FakeGraph()
                original_pages = graph.pages

                def columns(path):
                    for column in original_pages(path):
                        if column.get("name") == "ProcessingMode":
                            if variant == "missing":
                                continue
                            if variant == "readonly":
                                column["readOnly"] = True
                            elif variant == "number":
                                column.pop("text")
                                column["number"] = {}
                            elif variant == "short":
                                column["text"]["maxLength"] = 5
                        yield column

                graph.pages = columns
                with self.assertRaises(AuditError):
                    AuditLog(graph, SETTINGS, processing_mode="Sequential")
                self.assertEqual(graph.items, {})

    def test_recovery_keeps_legacy_blank_processing_mode(self):
        graph = FakeGraph()
        original = AuditLog(graph, SETTINGS, processing_mode="Sequential")
        item, reference = original.start_item(filename="example.txt", source_item_id=42)
        graph.items[item].pop("ProcessingMode")
        recovered = AuditLog(graph, SETTINGS)
        recovered.recover_pending_document(item_id=item, reference=reference,
                                           filename="example.txt", source_item_id=42)
        recovered.begin_ai_request(item)
        self.assertNotIn("ProcessingMode", graph.items[item])

    def test_concurrent_items_receive_distinct_audit_references(self):
        graph = FakeGraph()
        audit = AuditLog(graph, SETTINGS, processing_mode="Sequential")
        barrier = threading.Barrier(4)

        def create(number):
            barrier.wait(timeout=5)
            return audit.start_item(filename=f"item-{number}.txt", source_item_id=number)

        with ThreadPoolExecutor(max_workers=4) as executor:
            results = list(executor.map(create, range(1, 5)))
        self.assertEqual(len({item for item, _ in results}), 4)
        self.assertEqual(len({reference for _, reference in results}), 4)
        self.assertEqual(set(audit.pending), {item for item, _ in results})

    def test_numeric_readback_noise_does_not_interrupt_audit_completion(self):
        class NoisyReadbackGraph(FakeGraph):
            def request(self, path, method="GET", body=None, etag=None):
                result = super().request(path, method, body, etag)
                if method == "GET" and "?$expand=fields" in path:
                    for field in ("EstRunCost", "AIConfidence"):
                        value = result["fields"].get(field)
                        if value:
                            result["fields"][field] = math.nextafter(value, math.inf)
                return result

        graph = NoisyReadbackGraph()
        audit = AuditLog(graph, SETTINGS, processing_mode="Sequential")
        item, _ = audit.start_item(filename="example.xlsx", source_item_id=137)
        audit.begin_ai_request(item)
        audit.record_ai_cost(item, 0.007717991)
        audit.record_ai_confidence(item, 87.12)
        audit.begin_ai_recheck(item)
        audit.record_ai_cost(item, 0.001)
        audit.record_ai_confidence(item, 85.12)
        audit.finish_item(item, "Uncertain", "Image requires review.")
        self.assertEqual(graph.items[item]["EstRunCost"], 0.008717991)
        self.assertEqual(graph.items[item]["AIConfidence"], 85.12)
        self.assertEqual(graph.items[item]["Outcome"], "Uncertain")
        self.assertNotIn(item, audit.pending)

    def test_invalid_numeric_readbacks_are_rejected(self):
        for invalid in (True, "0.007717991", float("nan"), float("inf"), -0.007717991):
            with self.subTest(value=invalid):
                class InvalidReadbackGraph(FakeGraph):
                    def request(self, path, method="GET", body=None, etag=None):
                        result = super().request(path, method, body, etag)
                        if method == "GET" and "?$expand=fields" in path:
                            if result["fields"].get("EstRunCost"):
                                result["fields"]["EstRunCost"] = invalid
                        return result

                audit = AuditLog(InvalidReadbackGraph(), SETTINGS, processing_mode="Sequential")
                item, _ = audit.start_item(filename="example.xlsx", source_item_id=137)
                audit.begin_ai_request(item)
                with self.assertRaises(AuditError):
                    audit.record_ai_cost(item, 0.007717991)
                self.assertTrue(audit.is_ai_cost_unknown(item))

    def test_numeric_fields_survive_sharepoint_precision_on_recheck(self):
        class SharePointPrecisionGraph(FakeGraph):
            def request(self, path, method="GET", body=None, etag=None):
                result = super().request(path, method, body, etag)
                if method == "PATCH":
                    item_id = path.split("/items/")[1].split("/")[0]
                    for field in ("EstRunCost", "AIConfidence"):
                        value = self.items[item_id].get(field)
                        if value is not None:
                            self.items[item_id][field] = float(format(value, ".15g"))
                return result

        graph = SharePointPrecisionGraph()
        audit = AuditLog(graph, SETTINGS, processing_mode="Sequential")
        item, _ = audit.start_item(filename="example.docx", source_item_id=16)
        audit.begin_ai_request(item)
        audit.record_ai_cost(item, 0.005733527)
        audit.record_ai_confidence(item, 90)
        audit.begin_ai_recheck(item)
        audit.record_ai_cost(item, 0.009997625)
        audit.record_ai_confidence(item, 87.12345678901234)
        self.assertEqual(graph.items[item]["EstRunCost"], 0.015731152)
        self.assertEqual(graph.items[item]["AIConfidence"], 87.1234567890123)
        self.assertFalse(audit.is_ai_cost_unknown(item))
        audit.finish_item(item, "Uncertain", "Model identity requires review.")
        self.assertEqual(graph.items[item]["Outcome"], "Uncertain")

    def test_numeric_normalisation_does_not_accept_a_changed_cost(self):
        class ChangedCostGraph(FakeGraph):
            def request(self, path, method="GET", body=None, etag=None):
                result = super().request(path, method, body, etag)
                if method == "PATCH" and body.get("EstRunCost") is not None:
                    item_id = path.split("/items/")[1].split("/")[0]
                    self.items[item_id]["EstRunCost"] = body["EstRunCost"] + 0.000001
                return result

        audit = AuditLog(ChangedCostGraph(), SETTINGS, processing_mode="Sequential")
        item, _ = audit.start_item(filename="example.docx", source_item_id=16)
        audit.begin_ai_request(item)
        with self.assertRaisesRegex(AuditError, "could not be verified"):
            audit.record_ai_cost(item, 0.005733527)
        self.assertTrue(audit.is_ai_cost_unknown(item))

    def test_confidence_is_lowest_across_requests_and_missing_is_unknown(self):
        graph = FakeGraph()
        audit = AuditLog(graph, SETTINGS, processing_mode="Sequential")
        item, _ = audit.start_item(filename="example.txt", source_item_id=42)
        self.assertIsNone(graph.items[item]["AIConfidence"])
        audit.begin_ai_request(item)
        audit.record_ai_cost(item, 0.1)
        audit.record_ai_confidence(item, 83)
        self.assertEqual(graph.items[item]["AIConfidence"], 83)
        audit.begin_ai_recheck(item)
        self.assertIsNone(graph.items[item]["AIConfidence"])
        audit.record_ai_cost(item, 0.1)
        audit.record_ai_confidence(item, 47)
        self.assertEqual(graph.items[item]["AIConfidence"], 47)
        audit.begin_ai_recheck(item)
        audit.record_ai_cost(item, 0.1)
        audit.begin_ai_recheck(item)
        audit.record_ai_cost(item, 0.1)
        audit.record_ai_confidence(item, 95)
        self.assertIsNone(graph.items[item]["AIConfidence"])
        audit.finish_item(item, "Uncertain", "Requires review.")
        self.assertIn("AI confidence unavailable", graph.items[item]["ProcessingNotes"])

    def test_invalid_confidence_is_rejected(self):
        graph = FakeGraph()
        audit = AuditLog(graph, SETTINGS, processing_mode="Sequential")
        item, _ = audit.start_item(filename="example.txt", source_item_id=42)
        audit.begin_ai_request(item)
        for value in (True, -1, 101, float("nan"), "80", None):
            with self.subTest(value=value), self.assertRaises(AuditError):
                audit.record_ai_confidence(item, value)
        self.assertIsNone(graph.items[item]["AIConfidence"])

    def test_invalidated_assessment_clears_previously_recorded_confidence(self):
        graph = FakeGraph()
        audit = AuditLog(graph, SETTINGS, processing_mode="Sequential")
        item, _ = audit.start_item(filename="example.txt", source_item_id=42)
        audit.begin_ai_request(item)
        audit.record_ai_cost(item, 0.1)
        audit.record_ai_confidence(item, 90)
        audit.invalidate_ai_confidence(item)
        self.assertIsNone(graph.items[item]["AIConfidence"])
        audit.finish_item(item, "Uncertain", "Invalid assessment.")
        self.assertIn("AI confidence unavailable", graph.items[item]["ProcessingNotes"])

    def test_formula_presence_is_unknown_until_inspected_and_persists(self):
        graph = FakeGraph()
        audit = AuditLog(graph, SETTINGS, processing_mode="Sequential")
        item, _ = audit.start_item(filename="example.xlsx", source_item_id=42)
        self.assertIsNone(graph.items[item]["FormulasPresent"])
        audit.record_formula_presence(item, True)
        audit.begin_ai_request(item)
        self.assertEqual(graph.items[item]["FormulasPresent"], "Yes")
        self.assertIn("no longer calculate", graph.items[item]["ProcessingNotes"])
        audit.record_ai_cost(item, 0)
        audit.finish_item(item, "Uncertain", "Requires review.")
        self.assertEqual(graph.items[item]["FormulasPresent"], "Yes")
        self.assertIn("no longer calculate", graph.items[item]["ProcessingNotes"])

    def test_formula_presence_no_and_changed_result(self):
        graph = FakeGraph()
        audit = AuditLog(graph, SETTINGS, processing_mode="Sequential")
        item, _ = audit.start_item(filename="example.xlsx", source_item_id=42)
        audit.record_formula_presence(item, False)
        self.assertEqual(graph.items[item]["FormulasPresent"], "No")
        with self.assertRaisesRegex(AuditError, "changed"):
            audit.record_formula_presence(item, True)

    def test_incomplete_formula_inspection_stays_blank_and_records_risk(self):
        graph = FakeGraph()
        audit = AuditLog(graph, SETTINGS, processing_mode="Sequential")
        item, _ = audit.start_item(filename="example.xlsx", source_item_id=42)
        audit.record_formula_presence(item, None)
        self.assertIsNone(graph.items[item]["FormulasPresent"])
        audit.finish_item(item, "Uncertain", "Requires review.")
        self.assertIn("formula presence is unknown", graph.items[item]["ProcessingNotes"])

    def test_person_assessment_persists_in_pending_and_final_audit_only(self):
        graph = FakeGraph()
        audit = AuditLog(graph, SETTINGS, processing_mode="Sequential")
        item, _ = audit.start_item(filename="example.txt", source_item_id=42)
        audit.record_person_assessment(item, 'AI existing-person assessment: ["current resident"]')
        audit.note_pending(item, "Awaiting verification.")
        self.assertIn("current resident", graph.items[item]["ProcessingNotes"])
        audit.finish_item(item, "Uncertain", "Requires review.")
        self.assertIn("current resident", graph.items[item]["ProcessingNotes"])

    def test_only_a_recorded_staging_reconciliation_allows_a_retry(self):
        graph = FakeGraph()
        audit = AuditLog(graph, SETTINGS, processing_mode="Sequential")
        item, _ = audit.start_item(filename="example.docx", source_item_id=42)
        audit.finish_item(item, "Fail", "Staging failed: Copy verification failed for destination copy; reconcile it")
        with self.assertRaisesRegex(AuditError, "unresolved"):
            audit.ensure_document_clear(42)
        graph.items[item]["ReconciliationStatus"] = STAGING_RECONCILED
        with self.assertRaisesRegex(AuditError, "invalid"):
            audit.ensure_document_clear(42)
        graph.items[item]["ProcessingNotes"] += STAGING_RECONCILIATION_NOTE
        audit.ensure_document_clear(42)
        self.assertEqual(graph.items[item]["Outcome"], "Fail")

    def test_reconciliation_marker_cannot_resolve_other_or_unidentified_failures(self):
        for outcome, notes, cost in [
            ("Fail", "Main Server list item ID: 42\nOther failure" + STAGING_RECONCILIATION_NOTE, 0),
            ("Fail", "Staging failed: Copy verification failed for destination copy" + STAGING_RECONCILIATION_NOTE, 0),
            ("Fail", "Main Server list item ID: 42\nStaging failed: Copy verification failed for destination copy"
             + STAGING_RECONCILIATION_NOTE, None),
            ("Fail", "Main Server list item ID: 42\nStaging failed: Copy verification failed for destination copy"
             + STAGING_RECONCILIATION_NOTE, False),
            ("Success", "Main Server list item ID: 42\nStaging failed: Copy verification failed for destination copy"
             + STAGING_RECONCILIATION_NOTE, 0),
        ]:
            with self.subTest(outcome=outcome, notes=notes, cost=cost):
                graph = FakeGraph()
                audit = AuditLog(graph, SETTINGS, processing_mode="Sequential")
                item, _ = audit.start_item(filename="example.docx", source_item_id=42)
                graph.items[item].update({"Outcome": outcome, "ProcessingNotes": notes,
                                          "EstRunCost": cost, "ReconciliationStatus": STAGING_RECONCILED})
                with self.assertRaises(AuditError):
                    audit.ensure_document_clear(42)

    def test_one_run_keeps_start_timestamp_and_distinguishes_sources(self):
        graph = FakeGraph()
        current = [datetime(2026, 12, 4, 13, 1, tzinfo=timezone.utc)]
        audit = AuditLog(graph, SETTINGS, processing_mode="Sequential", now=lambda: current[0])
        current[0] += timedelta(minutes=2)
        doc, first = audit.start_item(filename="example.docx", source_item_id=42)
        current[0] += timedelta(minutes=5)
        email, second = audit.start_item(message_id="immutable-message-id")
        self.assertEqual((first, second), ("04122026_1301_1", "04122026_1301_2"))
        audit.finish_item(doc, "Stopped", "Folder stop rule matched.")
        audit.finish_item(email, "Uncertain", "Needs review.")
        self.assertEqual(graph.items[doc]["ProcessingNotes"],
                         "Main Server list item ID: 42\nFolder stop rule matched.")
        self.assertEqual(graph.items[email]["MessageID"], "immutable-message-id")
        self.assertEqual(graph.items[email]["Outcome"], "Uncertain")
        self.assertEqual(graph.items[doc]["EstRunCost"], 0)
        self.assertEqual(graph.items[email]["EstRunCost"], 0)

    def test_ai_cost_is_unknown_before_request_and_recorded_when_available(self):
        graph = FakeGraph()
        audit = AuditLog(graph, SETTINGS, processing_mode="Sequential")
        item, _ = audit.start_item(filename="example.txt", source_item_id=42)
        audit.begin_ai_request(item)
        self.assertIsNone(graph.items[item]["EstRunCost"])
        self.assertTrue(audit.is_ai_cost_unknown(item))
        with self.assertRaisesRegex(AuditError, "already has an AI request"):
            audit.begin_ai_request(item)
        audit.record_ai_cost(item, 0.000123456)
        self.assertEqual(graph.items[item]["EstRunCost"], 0.000123456)
        self.assertFalse(audit.is_ai_cost_unknown(item))
        audit.finish_item(item, "Uncertain", "Needs review.")
        self.assertEqual(graph.items[item]["EstRunCost"], 0.000123456)

    def test_failed_or_invalid_ai_cost_is_not_recorded_as_zero(self):
        graph = FakeGraph()
        audit = AuditLog(graph, SETTINGS, processing_mode="Sequential")
        item, _ = audit.start_item(message_id="message")
        audit.begin_ai_request(item)
        for value in (None, -1, float("nan"), True):
            with self.subTest(value=value), self.assertRaises(AuditError):
                audit.record_ai_cost(item, value)
        self.assertTrue(audit.is_ai_cost_unknown(item))
        self.assertIsNone(graph.items[item]["EstRunCost"])
        with self.assertRaisesRegex(AuditError, "cost is unknown"):
            audit.finish_item(item, "Success", "Complete.")
        audit.finish_item(item, "Uncertain", "Model cost unknown.")
        self.assertIsNone(graph.items[item]["EstRunCost"])

    def test_recheck_records_total_and_interruption_leaves_cost_unknown(self):
        graph = FakeGraph()
        audit = AuditLog(graph, SETTINGS, processing_mode="Sequential")
        item, _ = audit.start_item(message_id="message")
        audit.begin_ai_request(item)
        audit.record_ai_cost(item, 0.1)
        audit.begin_ai_recheck(item)
        self.assertIsNone(graph.items[item]["EstRunCost"])
        self.assertTrue(audit.is_ai_cost_unknown(item))
        audit.record_ai_cost(item, 0.2)
        self.assertAlmostEqual(graph.items[item]["EstRunCost"], 0.3)
        audit.begin_ai_recheck(item)
        with self.assertRaisesRegex(AuditError, "cost is unknown"):
            audit.finish_item(item, "Success", "Complete.")
        audit.finish_item(item, "Uncertain", "Recheck cost unknown.")
        self.assertIsNone(graph.items[item]["EstRunCost"])

    def test_person_diagnostics_survive_recheck_cost_updates_and_finish(self):
        graph = FakeGraph()
        audit = AuditLog(graph, SETTINGS, processing_mode="Sequential")
        item, _ = audit.start_item(message_id="message")
        audit.begin_ai_request(item)
        audit.record_ai_cost(item, 0.1)
        audit.record_person_diagnostic(item, 'Person diagnostic: ["First Person"]')
        audit.begin_ai_recheck(item)
        self.assertIn("First Person", graph.items[item]["ProcessingNotes"])
        audit.record_ai_cost(item, 0.2)
        self.assertIn("First Person", graph.items[item]["ProcessingNotes"])
        audit.record_person_diagnostic(item, 'Person diagnostic: ["Second Person"]')
        audit.record_person_assessment(item, "Existing assessment")
        audit.finish_item(item, "Uncertain", "Needs review.")
        notes = graph.items[item]["ProcessingNotes"]
        self.assertIn("First Person", notes)
        self.assertIn("Second Person", notes)
        self.assertIn("Existing assessment", notes)

    def test_collision_waits_and_starts_new_minute_with_one(self):
        graph = FakeGraph()
        current = [datetime(2026, 12, 4, 13, 1, tzinfo=timezone.utc)]
        first = AuditLog(graph, SETTINGS, processing_mode="Sequential", now=lambda: current[0])
        first.start_item(message_id="first")
        waits = []
        def wait(_seconds):
            waits.append(True)
            current[0] += timedelta(minutes=1)
        second = AuditLog(graph, SETTINGS, processing_mode="Sequential", now=lambda: current[0], sleep=wait)
        _, reference = second.start_item(message_id="second")
        self.assertEqual(reference, "04122026_1302_1")
        self.assertEqual(len(waits), 1)

    def test_failures_and_long_identifiers_stop_without_truncating(self):
        graph = FakeGraph()
        audit = AuditLog(graph, SETTINGS, processing_mode="Sequential")
        with self.assertRaisesRegex(AuditError, "column limit"):
            audit.start_item(message_id="x" * 256)
        self.assertEqual(graph.items, {})
        graph.fail_post = True
        with self.assertRaisesRegex(ResetError, "HTTP 403"):
            audit.start_item(message_id="message")
        self.assertEqual(graph.items, {})

    def test_unique_reference_and_final_outcome_are_required(self):
        graph = FakeGraph()
        graph.unique = False
        with self.assertRaisesRegex(AuditError, "unique"):
            AuditLog(graph, SETTINGS, processing_mode="Sequential")
        graph.unique = True
        audit = AuditLog(graph, SETTINGS, processing_mode="Sequential")
        item, _ = audit.start_item(message_id="message")
        with self.assertRaisesRegex(AuditError, "Unsupported"):
            audit.finish_item(item, "Success-ish", "notes")
        self.assertNotIn("Outcome", graph.items[item])

    def test_unverified_writes_are_reported(self):
        class BadReadGraph(FakeGraph):
            def request(self, path, method="GET", body=None, etag=None):
                result = super().request(path, method, body, etag)
                if method == "GET" and "?$expand=fields" in path:
                    result["fields"]["ProcessingNotes"] = "unexpected"
                return result
        graph = BadReadGraph()
        audit = AuditLog(graph, SETTINGS, processing_mode="Sequential")
        with self.assertRaisesRegex(AuditError, "could not be verified"):
            audit.start_item(message_id="message")
        self.assertEqual(len(graph.items), 1)

    def test_pre_ai_document_can_be_recovered_but_stale_worker_cannot_start(self):
        graph = FakeGraph()
        original = AuditLog(graph, SETTINGS, processing_mode="Sequential")
        item, reference = original.start_item(filename="example.txt", source_item_id=42)
        recovered = AuditLog(graph, SETTINGS, processing_mode="Sequential")
        recovered.recover_pending_document(item_id=item, reference=reference,
                                           filename="example.txt", source_item_id=42)
        self.assertEqual(recovered.pending[item], 42)
        recovered.begin_ai_request(item)
        with self.assertRaisesRegex(ResetError, "HTTP 412"):
            original.begin_ai_request(item)
        self.assertIsNone(graph.items[item]["EstRunCost"])

    def test_recovery_rejects_ai_attempts_legacy_and_identity_mismatch(self):
        for state in ("attempted", "recorded", "legacy", "identity", "finished"):
            with self.subTest(state=state):
                graph = FakeGraph()
                original = AuditLog(graph, SETTINGS, processing_mode="Sequential")
                item, reference = original.start_item(filename="example.txt", source_item_id=42)
                if state in ("attempted", "recorded"):
                    original.begin_ai_request(item)
                if state == "recorded":
                    original.record_ai_cost(item, 0)
                if state == "legacy":
                    graph.items[item]["ProcessingNotes"] = (
                        "Main Server list item ID: 42\nProcessing started; final outcome pending.")
                if state == "finished":
                    original.finish_item(item, "Stopped", "A stop.")
                recovered = AuditLog(graph, SETTINGS, processing_mode="Sequential")
                with self.assertRaisesRegex(AuditError, "reconcile manually"):
                    recovered.recover_pending_document(
                        item_id=item, reference=reference, filename="example.txt",
                        source_item_id=43 if state == "identity" else 42)
                self.assertEqual(recovered.pending, {})

    def test_changed_audit_item_cannot_be_overwritten(self):
        graph = FakeGraph()
        audit = AuditLog(graph, SETTINGS, processing_mode="Sequential")
        item, _ = audit.start_item(filename="example.txt", source_item_id=42)
        graph.items[item]["ProcessingNotes"] = "Someone else's update"
        graph.versions[item] += 1
        with self.assertRaisesRegex(ResetError, "HTTP 412"):
            audit.finish_item(item, "Stopped", "A stop.")
        self.assertEqual(graph.items[item]["ProcessingNotes"], "Someone else's update")
        self.assertNotIn("Outcome", graph.items[item])

    def test_unresolved_document_audit_blocks_new_attempt_even_without_a_working_copy(self):
        for state in ("pending", "requested", "usage_recorded", "failed"):
            with self.subTest(state=state):
                graph = FakeGraph()
                old = AuditLog(graph, SETTINGS, processing_mode="Sequential")
                item, _ = old.start_item(filename="before.txt", source_item_id=42)
                if state in ("requested", "usage_recorded"):
                    old.begin_ai_request(item)
                if state == "usage_recorded":
                    old.record_ai_cost(item, 0.001)
                if state == "failed":
                    old.finish_item(item, "Fail", "Copy failed; reconcile.")
                restarted = AuditLog(graph, SETTINGS, processing_mode="Sequential", now=lambda: old.started_at + timedelta(minutes=5))
                with self.assertRaisesRegex(AuditError, "reconcile"):
                    restarted.start_item(filename="renamed.txt", source_item_id=42)
                self.assertEqual(len(graph.items), 1)

    def test_unrelated_or_completed_audits_do_not_block_new_document(self):
        graph = FakeGraph()
        audit = AuditLog(graph, SETTINGS, processing_mode="Sequential")
        finished, _ = audit.start_item(filename="same.txt", source_item_id=42)
        audit.finish_item(finished, "Uncertain", "Reconciled by operator.")
        audit.start_item(filename="same.txt", source_item_id=420)
        audit.start_item(message_id="pending-email")
        audit.start_item(filename="renamed.txt", source_item_id=42, retry_document=True)
        self.assertEqual(len(graph.items), 4)

    def test_document_retry_notes_include_prior_attempts_newest_first_without_recursion(self):
        graph = FakeGraph()
        audit = AuditLog(graph, SETTINGS, processing_mode="Sequential")
        first, _ = audit.start_item(filename="example.txt", source_item_id=42)
        audit.finish_item(first, "Uncertain", "First attempt unique note.")
        first_note = graph.items[first]["ProcessingNotes"]

        second, _ = audit.start_item(
            filename="example.txt", source_item_id=42, retry_document=True)
        self.assertIn("First attempt unique note.", graph.items[second]["ProcessingNotes"])
        audit.finish_item(second, "Uncertain", "Second attempt unique note.")
        second_note = graph.items[second]["ProcessingNotes"]

        third, _ = audit.start_item(
            filename="example.txt", source_item_id=42, retry_document=True)
        third_note = graph.items[third]["ProcessingNotes"]
        self.assertIn("Previous attempts: 2", third_note)
        self.assertLess(third_note.index("Audit item 2 outcome: Uncertain"),
                        third_note.index("Audit item 1 outcome: Uncertain"))
        self.assertLess(third_note.index("Second attempt unique note."),
                        third_note.index("First attempt unique note."))
        self.assertEqual(third_note.count("First attempt unique note."), 1)
        self.assertEqual(graph.items[first]["ProcessingNotes"], first_note)
        self.assertEqual(graph.items[second]["ProcessingNotes"], second_note)

        audit.finish_item(third, "Uncertain", "Third attempt unique note.")
        self.assertIn("Second attempt unique note.", graph.items[third]["ProcessingNotes"])
        self.assertIn("First attempt unique note.", graph.items[third]["ProcessingNotes"])

    def test_normal_document_attempt_does_not_copy_prior_audit_notes(self):
        graph = FakeGraph()
        audit = AuditLog(graph, SETTINGS, processing_mode="Sequential")
        previous, _ = audit.start_item(filename="example.txt", source_item_id=42)
        audit.finish_item(previous, "Success", "Previous success notes.")
        current, _ = audit.start_item(filename="example.txt", source_item_id=42)
        audit.finish_item(current, "Uncertain", "Current uncertainty.")
        self.assertNotIn("Previous success notes.", graph.items[current]["ProcessingNotes"])
        self.assertIn("Previous success notes.", graph.items[previous]["ProcessingNotes"])

    def test_document_history_does_not_mix_source_ids_or_email_attempts(self):
        graph = FakeGraph()
        audit = AuditLog(graph, SETTINGS, processing_mode="Sequential")
        same_source, _ = audit.start_item(filename="same.txt", source_item_id=42)
        audit.finish_item(same_source, "Uncertain", "Same source history.")
        other_source, _ = audit.start_item(filename="other.txt", source_item_id=43)
        audit.finish_item(other_source, "Uncertain", "Different source history.")
        email, _ = audit.start_item(message_id="source-message")
        audit.finish_item(email, "Uncertain", "Email history.")

        retry, _ = audit.start_item(
            filename="renamed.txt", source_item_id=42, retry_document=True)
        notes = graph.items[retry]["ProcessingNotes"]
        self.assertIn("Same source history.", notes)
        self.assertNotIn("Different source history.", notes)
        self.assertNotIn("Email history.", notes)
        self.assertNotIn("source-message", notes)

    def test_pre_ai_document_retry_with_history_can_be_recovered(self):
        graph = FakeGraph()
        original = AuditLog(graph, SETTINGS, processing_mode="Sequential")
        first, _ = original.start_item(filename="example.txt", source_item_id=42)
        original.finish_item(first, "Uncertain", "Prior attempt note.")

        writer = AuditLog(
            graph, SETTINGS, processing_mode="Sequential",
            now=lambda: original.started_at + timedelta(minutes=5))
        retry, reference = writer.start_item(
            filename="example.txt", source_item_id=42, retry_document=True)
        recovered = AuditLog(graph, SETTINGS, processing_mode="Sequential")
        recovered.recover_pending_document(
            item_id=retry, reference=reference, filename="example.txt", source_item_id=42)
        recovered.begin_ai_request(retry)

        self.assertIn("Prior attempt note.", graph.items[retry]["ProcessingNotes"])

    def test_pre_ai_retry_without_embedded_history_remains_recoverable(self):
        graph = FakeGraph()
        original = AuditLog(graph, SETTINGS, processing_mode="Sequential")
        first, _ = original.start_item(filename="example.txt", source_item_id=42)
        original.finish_item(first, "Uncertain", "Prior attempt note.")

        writer = AuditLog(
            graph, SETTINGS, processing_mode="Sequential",
            now=lambda: original.started_at + timedelta(minutes=5))
        retry, reference = writer.start_item(
            filename="example.txt", source_item_id=42, retry_document=False)
        recovered = AuditLog(graph, SETTINGS, processing_mode="Sequential")
        recovered.recover_pending_document(
            item_id=retry, reference=reference, filename="example.txt", source_item_id=42)
        recovered.begin_ai_request(retry)

        self.assertNotIn("Prior attempt note.", graph.items[retry]["ProcessingNotes"])

    def test_document_history_frames_marker_text_without_losing_or_duplicating_it(self):
        graph = FakeGraph()
        audit = AuditLog(graph, SETTINGS, processing_mode="Sequential")
        marker_text = "\n\n--- Previous document attempts (newest first) ---\n\n"
        first, _ = audit.start_item(filename="example.txt", source_item_id=42)
        audit.finish_item(first, "Uncertain", f"Outcome text: before{marker_text}after.")

        second, _ = audit.start_item(
            filename="example.txt", source_item_id=42, retry_document=True)
        self.assertIn(f"before{marker_text}after.", graph.items[second]["ProcessingNotes"])
        audit.finish_item(second, "Stopped", "Second attempt reason.")

        third, _ = audit.start_item(
            filename="example.txt", source_item_id=42, retry_document=True)
        notes = graph.items[third]["ProcessingNotes"]
        self.assertEqual(notes.count(marker_text), 1)
        self.assertIn("Audit item 2 outcome: Stopped", notes)
        self.assertIn("Audit item 1 outcome: Uncertain", notes)
        self.assertLess(notes.index("Audit item 2 outcome: Stopped"),
                        notes.index("Audit item 1 outcome: Uncertain"))
        self.assertIn(f"before{marker_text}after.", notes)

    def test_retry_history_rejects_non_numeric_matching_audit_ids(self):
        graph = FakeGraph()
        graph.items["not-numeric"] = {
            "RunReference": "legacy", "Outcome": "Uncertain",
            "ProcessingNotes": "Main Server list item ID: 42\nPrior note.",
            "Filename": "example.txt", "MessageID": None,
        }
        audit = AuditLog(graph, SETTINGS, processing_mode="Sequential")
        normal, _ = audit.start_item(
            filename="other.txt", source_item_id=42, retry_document=False)
        self.assertNotIn("Prior note.", graph.items[normal]["ProcessingNotes"])

        with self.assertRaisesRegex(AuditError, "not numeric"):
            audit.start_item(
                filename="example.txt", source_item_id=42, retry_document=True)
        self.assertEqual(len(graph.items), 2)

    def test_document_history_reuses_outstanding_audit_scan(self):
        graph = FakeGraph()
        audit = AuditLog(graph, SETTINGS, processing_mode="Sequential")
        first, _ = audit.start_item(filename="example.txt", source_item_id=42)
        self.assertEqual(graph.item_list_reads, 1)
        audit.finish_item(first, "Uncertain", "Prior attempt.")

        graph.item_list_reads = 0
        retry, _ = audit.start_item(filename="example.txt", source_item_id=42, retry_document=True)
        self.assertEqual(graph.item_list_reads, 1)
        self.assertIn("Prior attempt.", graph.items[retry]["ProcessingNotes"])

        graph.item_list_reads = 0
        with self.assertRaisesRegex(AuditError, "unresolved"):
            audit.start_item(filename="example.txt", source_item_id=42, retry_document=True)
        self.assertEqual(graph.item_list_reads, 1)

    def test_document_history_column_limit_fails_without_creating_retry(self):
        graph = FakeGraph()
        graph.processing_notes_max_length = 220
        audit = AuditLog(graph, SETTINGS, processing_mode="Sequential")
        item, _ = audit.start_item(filename="example.txt", source_item_id=42)
        audit.finish_item(item, "Uncertain", "A" * 100)
        original = graph.items[item].copy()

        with self.assertRaisesRegex(AuditError, "column limit"):
            audit.start_item(
                filename="example.txt", source_item_id=42, retry_document=True)
        self.assertEqual(len(graph.items), 1)
        self.assertEqual(graph.items[item], original)

    def test_reconciled_staging_failure_with_history_remains_retryable(self):
        graph = FakeGraph()
        audit = AuditLog(graph, SETTINGS, processing_mode="Sequential")
        first, _ = audit.start_item(filename="example.txt", source_item_id=42)
        audit.finish_item(first, "Uncertain", "Earlier attempt.")
        retry, _ = audit.start_item(
            filename="example.txt", source_item_id=42, retry_document=True)
        audit.finish_item(
            retry, "Fail",
            "Staging failed: Copy verification failed for destination copy; reconcile it")
        graph.items[retry]["ReconciliationStatus"] = STAGING_RECONCILED
        graph.items[retry]["ProcessingNotes"] += STAGING_RECONCILIATION_NOTE

        audit.ensure_document_clear(42)
        self.assertIn("Earlier attempt.", graph.items[retry]["ProcessingNotes"])

    def test_unidentified_unresolved_audit_blocks_document_until_reviewed(self):
        for fields in ({"Filename": "old.txt", "ProcessingNotes": "old format"},
                       {"Filename": "old.txt", "MessageID": "ambiguous"}):
            with self.subTest(fields=fields):
                graph = FakeGraph()
                graph.items["1"] = {"RunReference": "legacy", **fields}
                audit = AuditLog(graph, SETTINGS, processing_mode="Sequential")
                with self.assertRaisesRegex(AuditError, "reconcile"):
                    audit.start_item(filename="new.txt", source_item_id=42)
                self.assertEqual(len(graph.items), 1)

    def test_preview_identifies_pending_and_failed_audits_without_exposing_notes(self):
        graph = FakeGraph()
        audit = AuditLog(graph, SETTINGS, processing_mode="Sequential")
        pending, _ = audit.start_item(filename="sensitive.txt", source_item_id=42)
        failed, _ = audit.start_item(filename="other.txt", source_item_id=43)
        audit.finish_item(failed, "Fail", "Sensitive details.")
        audit.start_item(message_id="private-message-id")
        issues = audit.unresolved_document_audits()
        self.assertEqual(issues, [
            {"kind": "unresolved_document_audit", "audit_item_id": pending,
             "main_server_id": 42, "status": "pending"},
            {"kind": "unresolved_document_audit", "audit_item_id": failed,
             "main_server_id": 43, "status": "failed"},
        ])
        self.assertNotIn("sensitive", repr(issues).lower())
        self.assertNotIn("private-message-id", repr(issues))

    def test_invalid_audit_outcome_is_reported_and_blocks_processing(self):
        graph = FakeGraph()
        graph.items["1"] = {"RunReference": "legacy", "Outcome": "invalid"}
        audit = AuditLog(graph, SETTINGS, processing_mode="Sequential")
        self.assertEqual(audit.unresolved_document_audits(),
                         [{"kind": "invalid_audit_outcome", "audit_item_id": "1"}])
        with self.assertRaisesRegex(AuditError, "reconcile"):
            audit.start_item(filename="new.txt", source_item_id=42)

    def test_unresolved_email_blocks_only_the_same_message(self):
        for state in ("pending", "requested", "failed"):
            with self.subTest(state=state):
                graph = FakeGraph()
                audit = AuditLog(graph, SETTINGS, processing_mode="Sequential")
                item, _ = audit.start_item(message_id="original-message")
                if state == "requested":
                    audit.begin_ai_request(item)
                if state == "failed":
                    audit.finish_item(item, "Fail", "Reconcile before retry.")
                with self.assertRaisesRegex(AuditError, "reconcile"):
                    audit.start_item(message_id="original-message")
                audit.start_item(message_id="different-message")
                self.assertEqual(len(graph.items), 2)

    def test_email_retry_keeps_old_pending_audit_and_creates_new_attempt(self):
        graph = FakeGraph()
        audit = AuditLog(graph, SETTINGS, processing_mode="Sequential")
        old, _ = audit.start_item(message_id="original-message")
        audit.note_pending(old, "Email extraction incomplete: Unsupported email content type: text/html")
        previous = graph.items[old].copy()
        new, _ = audit.start_item(message_id="original-message", retry_email=True)
        self.assertNotEqual(old, new)
        self.assertEqual(graph.items[old], previous)
        self.assertEqual(graph.items[new]["MessageID"], "original-message")

    def test_pending_reason_retains_ai_cost_state(self):
        graph = FakeGraph()
        audit = AuditLog(graph, SETTINGS, processing_mode="Sequential")
        item, _ = audit.start_item(message_id="message")
        audit.note_pending(item, "Email awaits review.")
        self.assertIn("AI request state: not started.", graph.items[item]["ProcessingNotes"])
        audit.begin_ai_request(item)
        audit.note_pending(item, "Model result not yet known.")
        self.assertIn("AI request state: requested; usage pending.", graph.items[item]["ProcessingNotes"])
        self.assertIsNone(graph.items[item]["EstRunCost"])
        audit.record_ai_cost(item, 0.001)
        audit.note_pending(item, "Final verification pending.")
        self.assertIn("AI request state: usage recorded.", graph.items[item]["ProcessingNotes"])
        self.assertEqual(graph.items[item]["EstRunCost"], 0.001)


if __name__ == "__main__":
    unittest.main()
