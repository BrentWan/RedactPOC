import unittest
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import Mock

from enterprise_lease_probe import QueueLeaseProbe
from enterprise_readers import (AuditRecordReader, MailboxEffectReader, ReaderError, ReadOnlyGraph,
                                SharePointOutputReader)
from enterprise_verifier import DestinationVerifier
from reset_poc import CATEGORY, PROCESSING_CATEGORY, WORKING_LIBRARIES

RUN = "a" * 32
JOB = "b" * 64
REF = f"E{RUN}_{JOB}"
AUDIT_COLUMNS = {"run_reference": "Title", "outcome": "Outcome"}
NAMES = {"main_server_id": "MainId", "source_message_id": "MsgId", "processing_notes": "Notes"}


class FakeGraph:
    """Serves canned responses by path substring and records every request."""

    def __init__(self, routes):
        self.routes = routes
        self.requests = []

    def request(self, path, method="GET", **kwargs):
        self.requests.append((method, path))
        for fragment, response in self.routes:
            if fragment in path:
                if isinstance(response, Exception):
                    raise response
                return response(path) if callable(response) else response
        raise AssertionError(f"unexpected {path}")


def audit_item(outcome, reference=REF, item_id="1"):
    return {"id": item_id, "fields": {"Title": reference, "Outcome": outcome}}


class AuditReaderTests(unittest.TestCase):
    def reader(self, graph, **kwargs):
        return AuditRecordReader(graph, "/sites/s/lists/l", AUDIT_COLUMNS, **kwargs)

    def test_maps_outcomes_and_never_writes(self):
        cases = {"Success": ("success", True), "Stopped": ("stopped", True),
                 "Uncertain": ("uncertain", True), "To Be Checked": ("to_be_checked", True),
                 "Fail": (None, True), None: (None, False), "": (None, False)}
        for outcome, (status, final) in cases.items():
            with self.subTest(outcome=outcome):
                graph = FakeGraph([("/items", {"value": [audit_item(outcome)]})])
                result = self.reader(graph).find_records(REF)
                self.assertTrue(result["complete"])
                self.assertEqual((result["items"][0]["status"], result["items"][0]["final"]), (status, final))
                self.assertEqual({method for method, _ in graph.requests}, {"GET"})
                self.assertIn(f"'{REF}'", graph.requests[0][1].replace("%27", "'"))

    def test_follows_paging_and_reports_truncation(self):
        pages = {"p1": {"value": [], "@odata.nextLink": "p2"}, "p2": {"value": [audit_item("Success")]}}
        graph = FakeGraph([("/items", {"value": [], "@odata.nextLink": "p1"}), ("p1", pages["p1"]),
                           ("p2", pages["p2"])])
        result = self.reader(graph).find_records(REF)
        self.assertEqual((result["complete"], len(result["items"])), (True, 1))
        endless = FakeGraph([("/items", lambda path: {"value": [], "@odata.nextLink": path + "x"})])
        self.assertFalse(self.reader(endless, max_pages=3).find_records(REF)["complete"])

    def test_malformed_data_raises(self):
        for response in ({"value": "x"}, {"value": [{"id": "1"}]}, {"value": [audit_item("Bogus")]},
                         {"value": [audit_item("Success", reference=f"E{'c' * 32}_{JOB}")]}):
            with self.subTest(response=response), self.assertRaises(ReaderError):
                self.reader(FakeGraph([("/items", response)])).find_records(REF)
        with self.assertRaises(ReaderError):
            self.reader(FakeGraph([])).find_records("x' or 1 eq 1 or 'y")

    def test_read_only_graph_hides_writes(self):
        self.assertFalse(hasattr(ReadOnlyGraph(Mock()), "pages"))
        graph = Mock()
        ReadOnlyGraph(graph).request("/x")
        graph.request.assert_called_once_with("/x")


def libraries():
    return {key: {"list_id": key, "drive_id": key} for key in WORKING_LIBRARIES}


def working(item_id, notes="Done", file=True, main=42.0, message=None):
    item = {"id": item_id, "fields": {"MainId": main, "MsgId": message, "Notes": notes}}
    item["driveItem"] = {"id": "d", "file": {}} if file else {"id": "d"}
    return item


class SharePointReaderTests(unittest.TestCase):
    def reader(self, graph, **kwargs):
        return SharePointOutputReader(graph, "site", libraries(),
                                      {key: NAMES for key in WORKING_LIBRARIES}, **kwargs)

    def test_document_outputs_across_libraries(self):
        graph = FakeGraph([("lists/processed/", {"value": [working("9")]}), ("lists/", {"value": []})])
        result = self.reader(graph).find_outputs(REF, {"list_item_id": 42})
        self.assertEqual(result, {"complete": True, "items": [
            {"id": "processed:9", "complete": True, "name": None}]})
        self.assertEqual(len(graph.requests), len(WORKING_LIBRARIES))
        self.assertTrue(all("MainId" in path for _, path in graph.requests))

    def test_partial_copies_are_incomplete(self):
        from working_metadata import REDACTED_COPY_NOTE
        for item in (working("1", notes=REDACTED_COPY_NOTE), working("1", file=False), working("1", notes="")):
            with self.subTest(item=item):
                graph = FakeGraph([("lists/", {"value": [item]})])
                result = self.reader(graph, max_pages=1).find_outputs(REF, {"list_item_id": 42})
                self.assertTrue(all(not entry["complete"] for entry in result["items"]))

    def test_mismatched_document_or_truncation(self):
        with self.assertRaises(ReaderError):
            self.reader(FakeGraph([("lists/", {"value": [working("1", main=7.0)]})])).find_outputs(
                REF, {"list_item_id": 42})
        endless = FakeGraph([("lists/", lambda path: {"value": [], "@odata.nextLink": path + "x"})])
        self.assertFalse(self.reader(endless, max_pages=2).find_outputs(REF, {"list_item_id": 42})["complete"])

    def test_email_scan_matches_message_id_only(self):
        items = [working("1", main=None, message="m1"), working("2", main=None, message="other")]
        graph = FakeGraph([("lists/processing/", {"value": items}), ("lists/", {"value": []})])
        result = self.reader(graph).find_outputs(REF, {"message_id": "m1"})
        self.assertEqual([entry["id"] for entry in result["items"]], ["processing:1"])
        self.assertTrue(all("$filter" not in path for _, path in graph.requests))


class MailboxReaderTests(unittest.TestCase):
    SOURCE = {"message_id": "m1", "folder_id": "f1", "change_key": "c"}

    def effects(self, categories, folder="f1", message_id="m1"):
        graph = FakeGraph([("/messages/", {"id": message_id, "parentFolderId": folder,
                                           "categories": categories})])
        return MailboxEffectReader(graph, "shared@example.test").find_effects(REF, self.SOURCE)

    def test_category_states(self):
        self.assertEqual(self.effects(["Other"])["items"], [])
        self.assertEqual(self.effects([CATEGORY])["items"], [{"id": "m1", "complete": True}])
        self.assertFalse(self.effects([PROCESSING_CATEGORY])["items"][0]["complete"])
        self.assertFalse(self.effects([PROCESSING_CATEGORY, CATEGORY])["items"][0]["complete"])
        self.assertFalse(self.effects([CATEGORY], folder="moved")["items"][0]["complete"])

    def test_unreadable_message_raises(self):
        for categories, message_id in ((None, "m1"), (["x"], "other")):
            with self.subTest(categories=categories), self.assertRaises(ReaderError):
                self.effects(categories, message_id=message_id)


class VerifierWithRealReadersTests(unittest.TestCase):
    def verifier(self, audit_outcome, outputs):
        store = SimpleNamespace(read_job_descriptor=lambda run, job: {
            "kind": "document", "source": {"list_item_id": 42}, "state": "reconciliation",
            "intent_id": "i", "fence": 1})
        audit = SimpleNamespace(find_records=lambda ref: AuditRecordReader(
            FakeGraph([("/items", {"value": [] if audit_outcome is False else [audit_item(audit_outcome)]})]),
            "/b", AUDIT_COLUMNS).find_records(ref))
        sharepoint = SimpleNamespace(find_outputs=lambda ref, source: {"complete": True, "items": outputs})
        return DestinationVerifier(store, audit=audit, sharepoint=sharepoint, mailbox=Mock())

    def test_audit_semantics_through_the_verifier(self):
        done = [{"id": "x", "complete": True}]
        self.assertEqual(self.verifier(False, []).verify(RUN, JOB).destination, "absent")
        evidence = self.verifier("Success", done).verify(RUN, JOB)
        self.assertEqual((evidence.destination, evidence.processing_status), ("complete", "success"))
        for name, verifier in {"pending audit": self.verifier(None, done),
                               "fail outcome": self.verifier("Fail", done),
                               "pending audit, no output": self.verifier(None, []),
                               "duplicate copies": self.verifier("Success", done * 2)}.items():
            with self.subTest(name):
                self.assertEqual(verifier.verify(RUN, JOB).destination, "indeterminate")


class LeaseProbeTests(unittest.TestCase):
    NOW = datetime(2026, 12, 23, 12, 0, tzinfo=timezone.utc)

    def probe(self, queue, beat, **kwargs):
        return QueueLeaseProbe(visibility=SimpleNamespace(observe=lambda r, j: queue),
                               heartbeat=SimpleNamespace(observe=lambda r, j: beat),
                               now=lambda: self.NOW, **kwargs)

    def verdict(self, queue, beat, state="claimed", **kwargs):
        return self.probe(queue, beat, **kwargs)(RUN, JOB, {"state": state})

    def test_verdicts(self):
        ago = lambda seconds: self.NOW - timedelta(seconds=seconds)
        hidden = lambda seconds: {"complete": True, "state": "hidden", "visible_at": ago(-seconds)}
        beat = lambda last: {"complete": True, "last_seen": last}
        self.assertEqual(self.verdict(hidden(600), beat(None)), "live")
        self.assertEqual(self.verdict(hidden(-30), beat(None)), "live")  # inside grace
        self.assertEqual(self.verdict(hidden(-600), beat(ago(1000))), "expired")
        self.assertEqual(self.verdict(hidden(-600), beat(None)), "expired")
        self.assertEqual(self.verdict(hidden(-600), beat(ago(10))), "live")  # heartbeat wins
        self.assertEqual(self.verdict({"complete": True, "state": "visible", "visible_at": None},
                                      beat(ago(1000))), "expired")
        self.assertEqual(self.verdict({"complete": True, "state": "absent"}, beat(ago(1000))), "interrupted")
        self.assertEqual(self.verdict({"complete": True, "state": "absent"}, beat(ago(5))), "live")

    def test_everything_doubtful_is_unknown(self):
        good = {"complete": True, "state": "visible", "visible_at": None}
        stale = {"complete": True, "last_seen": None}
        for name, (queue, beat, state) in {
            "incomplete queue": ({**good, "complete": False}, stale, "claimed"),
            "incomplete heartbeat": (good, {"complete": False, "last_seen": None}, "claimed"),
            "naive heartbeat": (good, {"complete": True, "last_seen": datetime(2026, 1, 1)}, "claimed"),
            "future heartbeat": (good, {"complete": True, "last_seen": self.NOW + timedelta(hours=1)}, "claimed"),
            "unknown state": ({"complete": True, "state": "weird"}, stale, "claimed"),
            "hidden without deadline": ({"complete": True, "state": "hidden"}, stale, "claimed"),
            "not claimed": (good, stale, "pending"),
            "garbage": (None, stale, "claimed"),
        }.items():
            with self.subTest(name):
                self.assertEqual(self.verdict(queue, beat, state=state), "unknown")
        failing = QueueLeaseProbe(visibility=Mock(observe=Mock(side_effect=RuntimeError("down"))),
                                  heartbeat=Mock(), now=lambda: self.NOW)
        self.assertEqual(failing(RUN, JOB, {"state": "claimed"}), "unknown")
        self.assertEqual(QueueLeaseProbe(visibility=Mock(), heartbeat=Mock(), now=lambda: datetime(2026, 1, 1))(
            RUN, JOB, {"state": "claimed"}), "unknown")


if __name__ == "__main__":
    unittest.main()
