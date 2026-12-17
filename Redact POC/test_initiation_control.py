import unittest

from initiation_control import ControlRequestBlocked, InitiationControl
from reset_poc import ResetError


SETTINGS = {
    "site_url": "https://example.sharepoint.com/sites/test",
    "redaction_initiation": {
        "list_url": "https://example.sharepoint.com/sites/test/Lists/Redaction%20Initiation",
        "column_display_names": {"start_test": "Start Test",
                                 "reset_redaction_process": "Reset Redaction Process"},
    },
}


class FakeGraph:
    def __init__(self, value="Yes", reset="No"):
        self.value = value
        self.reset = reset
        self.version = 1
        self.item_count = 1
        self.patches = []

    def request(self, path, method="GET", body=None, etag=None):
        if path.startswith("/sites/example.sharepoint.com:"):
            return {"id": "site"}
        if method == "PATCH":
            if etag != f"v{self.version}":
                raise ResetError("Precondition failed")
            self.patches.append((body, etag))
            if "StartTest" in body:
                self.value = body["StartTest"]
            if "ResetRedactionProcess" in body:
                self.reset = body["ResetRedactionProcess"]
            self.version += 1
            return {}
        return {"id": "1", "eTag": f"v{self.version}",
                "fields": {"StartTest": self.value, "ResetRedactionProcess": self.reset}}

    def pages(self, path):
        if "?$select=id,displayName,webUrl" in path:
            yield {"id": "list", "webUrl": SETTINGS["redaction_initiation"]["list_url"]}
        elif path.endswith("/columns"):
            yield {"name": "StartTest", "displayName": "Start Test",
                   "choice": {"choices": ["No", "Yes", "In Process"], "allowTextEntry": False}}
            yield {"name": "ResetRedactionProcess", "displayName": "Reset Redaction Process",
                   "choice": {"choices": ["No", "Yes", "In Process"], "allowTextEntry": False}}
        else:
            yield from ({"id": str(index + 1)} for index in range(self.item_count))


class InitiationControlTests(unittest.TestCase):
    def test_claim_and_finish_use_conditional_versions(self):
        graph = FakeGraph()
        control = InitiationControl(graph, SETTINGS)
        claim = control.claim()
        self.assertEqual(claim, {"item_id": "1", "etag": "v2", "action": "test"})
        self.assertEqual(graph.value, "In Process")
        control.finish(claim)
        self.assertEqual(graph.value, "No")
        self.assertEqual(graph.patches, [({"StartTest": "In Process"}, "v1"),
                                         ({"StartTest": "No"}, "v2")])

    def test_deferring_a_test_requeues_it_with_the_claimed_version(self):
        graph = FakeGraph()
        control = InitiationControl(graph, SETTINGS)
        claim = control.claim()
        control.defer_test(claim)
        self.assertEqual(graph.value, "Yes")
        self.assertEqual(graph.patches[-1], ({"StartTest": "Yes"}, "v2"))
        self.assertEqual(control.claim()["action"], "test")

    def test_deferral_rejects_changed_control_or_reset_claim(self):
        graph = FakeGraph()
        control = InitiationControl(graph, SETTINGS)
        claim = control.claim()
        graph.version += 1
        with self.assertRaisesRegex(ResetError, "changed"):
            control.defer_test(claim)
        self.assertEqual(graph.value, "In Process")
        with self.assertRaisesRegex(ResetError, "Only a test"):
            control.defer_test({"action": "reset"})

    def test_no_or_in_process_does_not_claim(self):
        for value in ("No", "In Process"):
            with self.subTest(value=value):
                graph = FakeGraph(value)
                self.assertIsNone(InitiationControl(graph, SETTINGS).claim())
                self.assertEqual(graph.patches, [])

    def test_changed_control_is_not_reset(self):
        graph = FakeGraph()
        control = InitiationControl(graph, SETTINGS)
        claim = control.claim()
        graph.version += 1
        with self.assertRaisesRegex(ResetError, "changed"):
            control.finish(claim)
        self.assertEqual(graph.value, "In Process")
        self.assertEqual(len(graph.patches), 1)

    def test_missing_or_multiple_control_items_are_rejected(self):
        for count in (0, 2):
            with self.subTest(count=count):
                graph = FakeGraph()
                graph.item_count = count
                with self.assertRaisesRegex(ResetError, "exactly one"):
                    InitiationControl(graph, SETTINGS).claim()
                self.assertEqual(graph.patches, [])

    def test_stale_claim_is_rejected(self):
        graph = FakeGraph()
        control = InitiationControl(graph, SETTINGS)
        original_request = graph.request

        def concurrent_change(path, method="GET", body=None, etag=None):
            if method == "PATCH":
                graph.version += 1
            return original_request(path, method=method, body=body, etag=etag)

        graph.request = concurrent_change
        with self.assertRaisesRegex(ResetError, "Precondition"):
            control.claim()
        self.assertEqual(graph.value, "Yes")
        self.assertEqual(graph.patches, [])

    def test_reset_request_is_claimed_and_finished(self):
        graph = FakeGraph("No", "Yes")
        control = InitiationControl(graph, SETTINGS)
        claim = control.claim()
        self.assertEqual(claim, {"item_id": "1", "etag": "v2", "action": "reset"})
        self.assertEqual(graph.reset, "In Process")
        control.finish(claim)
        self.assertEqual(graph.reset, "No")
        self.assertEqual(graph.patches, [({"ResetRedactionProcess": "In Process"}, "v1"),
                                         ({"ResetRedactionProcess": "No"}, "v2")])

    def test_simultaneous_requests_are_blocked_without_changing_the_item(self):
        graph = FakeGraph("Yes", "Yes")
        with self.assertRaisesRegex(ControlRequestBlocked, "both"):
            InitiationControl(graph, SETTINGS).claim()
        self.assertEqual(graph.patches, [])

    def test_reset_in_process_blocks_test(self):
        graph = FakeGraph("Yes", "In Process")
        self.assertIsNone(InitiationControl(graph, SETTINGS).claim())
        self.assertEqual(graph.patches, [])

    def test_change_to_reset_switch_prevents_finishing_test(self):
        graph = FakeGraph()
        control = InitiationControl(graph, SETTINGS)
        claim = control.claim()
        graph.reset = "Yes"
        graph.version += 1
        with self.assertRaisesRegex(ResetError, "changed"):
            control.finish(claim)
        self.assertEqual(graph.value, "In Process")


if __name__ == "__main__":
    unittest.main()
