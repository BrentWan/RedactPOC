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
    def __init__(self, value="Yes", reset="No", mode="Sequential"):
        self.value = value
        self.reset = reset
        self.mode = mode
        self.mode_choices = ["Sequential", "Parallel"]
        self.version = 1
        self.item_count = 1
        self.patches = []
        self.extra_columns = []
        self.extra_fields = {}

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
            for name in self.extra_fields:
                if name in body:
                    self.extra_fields[name] = body[name]
            self.version += 1
            return {}
        return {"id": "1", "eTag": f"v{self.version}",
                "fields": {"StartTest": self.value, "ResetRedactionProcess": self.reset,
                           "ProcessingMode": self.mode, **self.extra_fields}}

    def pages(self, path):
        if "?$select=id,displayName,webUrl" in path:
            yield {"id": "list", "webUrl": SETTINGS["redaction_initiation"]["list_url"]}
        elif path.endswith("/columns"):
            yield {"name": "StartTest", "displayName": "Start Test",
                   "choice": {"choices": ["No", "Yes", "In Process"], "allowTextEntry": False}}
            yield {"name": "ResetRedactionProcess", "displayName": "Reset Redaction Process",
                   "choice": {"choices": ["No", "Yes", "In Process"], "allowTextEntry": False}}
            yield {"name": "ProcessingMode", "displayName": "Processing Mode",
                   "choice": {"choices": self.mode_choices, "allowTextEntry": False}}
            yield from self.extra_columns
        else:
            yield from ({"id": str(index + 1)} for index in range(self.item_count))


class InitiationControlTests(unittest.TestCase):
    def configured_graph(self, size=10, retry="No"):
        graph = FakeGraph()
        graph.extra_columns = [
            {"name": "BatchSize", "displayName": "Batch Size", "number": {}},
            {"name": "RetryUncertain", "displayName": "Retry Uncertain",
             "choice": {"choices": ["Yes", "No", "In Process"], "allowTextEntry": False}},
        ]
        graph.extra_fields = {"BatchSize": size, "RetryUncertain": retry}
        return graph

    def test_configured_controls_are_snapshotted_and_preserved_on_deferral(self):
        for retry in ("No",):
            with self.subTest(retry=retry):
                graph = self.configured_graph(5.0, retry)
                control = InitiationControl(graph, SETTINGS)
                claim = control.claim(supports_test_controls=True)
                self.assertEqual(claim["batch_size"], 5)
                self.assertIs(type(claim["batch_size"]), int)
                self.assertIs(claim["retry_uncertain"], retry == "Yes")
                control.defer_test(claim)
                self.assertEqual(graph.extra_fields, {"BatchSize": 5.0, "RetryUncertain": retry})
                self.assertEqual(graph.patches[-1][0], {"StartTest": "Yes"})
                graph.extra_fields.update(BatchSize=12, RetryUncertain="No")
                graph.version += 1
                next_claim = control.claim(supports_test_controls=True)
                self.assertEqual((next_claim["batch_size"], next_claim["retry_uncertain"]), (12, False))
                control.finish(next_claim)

    def test_control_display_names_resolve_sharepoint_internal_names(self):
        graph = self.configured_graph(3, "No")
        graph.extra_columns[0]["name"] = "Batch_x0020_Size"
        graph.extra_columns[1]["name"] = "Retry_x0020_Uncertain"
        graph.extra_fields = {"Batch_x0020_Size": 3, "Retry_x0020_Uncertain": "No"}
        control = InitiationControl(graph, SETTINGS)
        claim = control.claim(supports_test_controls=True)
        self.assertEqual((claim["batch_size"], claim["retry_uncertain"]), (3, False))
        control.defer_test(claim)
        self.assertEqual(graph.extra_fields,
                         {"Batch_x0020_Size": 3, "Retry_x0020_Uncertain": "No"})

    def test_invalid_values_block_before_claim_even_when_retrying(self):
        for size in (0, -1, 1.5, True, "2", float("nan"), float("inf")):
            with self.subTest(size=size):
                graph = self.configured_graph(size, "Yes")
                with self.assertRaisesRegex(ControlRequestBlocked, "Batch Size"):
                    InitiationControl(graph, SETTINGS).claim()
                self.assertEqual(graph.patches, [])
        for size in (None, ""):
            graph = self.configured_graph(size, "No")
            with self.assertRaisesRegex(ControlRequestBlocked, "Batch Size"):
                InitiationControl(graph, SETTINGS).claim()
            self.assertEqual(graph.patches, [])
        for retry in (None, "", "yes", True, ["Yes"]):
            with self.subTest(retry=retry):
                graph = self.configured_graph(retry=retry)
                with self.assertRaisesRegex(ControlRequestBlocked, "Retry Uncertain"):
                    InitiationControl(graph, SETTINGS).claim()
                self.assertEqual(graph.patches, [])

    def test_configured_controls_require_explicit_runner_support(self):
        for retry in ("No", "Yes"):
            graph = self.configured_graph(retry=retry)
            with self.assertRaisesRegex(ControlRequestBlocked, "runner"):
                InitiationControl(graph, SETTINGS).claim()
            self.assertEqual(graph.patches, [])
            for support in (False, None, 1):
                with self.subTest(retry=retry, support=support):
                    graph = self.configured_graph(retry=retry)
                    control = InitiationControl(graph, SETTINGS)
                    with self.assertRaisesRegex(ControlRequestBlocked, "runner"):
                        control.claim(supports_test_controls=support)
                    self.assertEqual(graph.patches, [])

    def test_blank_retry_size_is_claimed_by_a_capable_runner(self):
        for size in (None, ""):
            with self.subTest(size=size):
                graph = self.configured_graph(size, "Yes")
                control = InitiationControl(graph, SETTINGS)
                claim = control.claim(supports_test_controls=True)
                self.assertEqual((claim["batch_size"], claim["retry_uncertain"]), (size, True))
                control.finish(claim)
                self.assertEqual(graph.value, "No")

    def test_existing_retry_claim_preserves_blank_size_when_deferred(self):
        for size in (None, ""):
            with self.subTest(size=size):
                graph = self.configured_graph(size, "Yes")
                control = InitiationControl(graph, SETTINGS)
                claim = control.claim(supports_test_controls=True)
                control.defer_test(claim)
                self.assertEqual(graph.value, "In Process")
                self.assertEqual(graph.extra_fields["RetryUncertain"], "In Process")
                self.assertEqual(graph.extra_fields["BatchSize"], size)
                resumed = control.claim(supports_test_controls=True, resume_retry=True)
                control.finish(resumed)
                self.assertEqual(graph.value, "No")
                self.assertEqual(graph.extra_fields["RetryUncertain"], "No")

    def test_retry_can_start_without_start_test_and_finishes_both_forms(self):
        for start in ("No", "Yes"):
            with self.subTest(start=start):
                graph = self.configured_graph(1, "Yes")
                graph.value = start
                control = InitiationControl(graph, SETTINGS)
                claim = control.claim(supports_test_controls=True)
                self.assertTrue(claim["retry_uncertain"])
                self.assertEqual(claim["retry_start_test"], start == "Yes")
                self.assertEqual(graph.extra_fields["RetryUncertain"], "In Process")
                self.assertEqual(graph.value, "In Process" if start == "Yes" else "No")
                control.defer_test(claim)
                self.assertIsNone(control.claim(supports_test_controls=True))
                resumed = control.claim(supports_test_controls=True, resume_retry=True)
                control.finish(resumed)
                self.assertEqual(graph.extra_fields["RetryUncertain"], "No")
                self.assertEqual(graph.value, "No")

    def test_retry_requires_in_process_choice_and_reset_conflicts(self):
        graph = self.configured_graph(retry="Yes")
        graph.value = "No"
        graph.extra_columns[1]["choice"]["choices"] = ["No", "Yes"]
        with self.assertRaisesRegex(ControlRequestBlocked, "In Process"):
            InitiationControl(graph, SETTINGS).claim(supports_test_controls=True)
        self.assertEqual(graph.patches, [])
        graph.extra_columns[1]["choice"]["choices"].append("In Process")
        graph.reset = "Yes"
        with self.assertRaisesRegex(ControlRequestBlocked, "Reset and retry"):
            InitiationControl(graph, SETTINGS).claim(supports_test_controls=True)
        self.assertEqual(graph.patches, [])
        graph.extra_columns.append(dict(graph.extra_columns[1]))
        with self.assertRaisesRegex(ControlRequestBlocked, "Reset and retry"):
            InitiationControl(graph, SETTINGS).claim(supports_test_controls=True)
        self.assertEqual(graph.patches, [])

    def test_retry_does_not_finish_after_concurrent_control_change(self):
        graph = self.configured_graph(1, "Yes")
        graph.value = "No"
        control = InitiationControl(graph, SETTINGS)
        claim = control.claim(supports_test_controls=True)
        graph.extra_fields["BatchSize"] = 2
        graph.version += 1
        with self.assertRaisesRegex(ResetError, "changed"):
            control.finish(claim)
        self.assertEqual(graph.extra_fields["RetryUncertain"], "In Process")

    def test_idle_retry_control_with_ambiguous_or_invalid_value_is_blocked(self):
        for duplicate in (False, True):
            with self.subTest(duplicate=duplicate):
                graph = self.configured_graph(retry="invalid")
                graph.value = "No"
                if duplicate:
                    graph.extra_columns.append(dict(graph.extra_columns[1]))
                with self.assertRaisesRegex(ControlRequestBlocked, "Retry Uncertain"):
                    InitiationControl(graph, SETTINGS).claim(supports_test_controls=True)
                self.assertEqual(graph.patches, [])

    def test_invalid_or_partial_schemas_block_tests_but_not_resets(self):
        def partial(columns):
            columns.pop()

        def duplicate(columns):
            columns.append(dict(columns[0]))

        def readonly(columns):
            columns[0]["readOnly"] = True

        def non_number(columns):
            columns[0].pop("number")

        def invalid_choice(columns):
            columns[1]["choice"]["choices"] = ["Yes", "No", "Maybe"]

        def multi_choice(columns):
            columns[1]["choice"]["displayAs"] = "checkBoxes"

        def free_text(columns):
            columns[1]["choice"]["allowTextEntry"] = True

        def collision(columns):
            columns[0]["name"] = "StartTest"

        for change in (partial, duplicate, readonly, non_number, invalid_choice,
                       multi_choice, free_text, collision):
            with self.subTest(change=change.__name__):
                graph = self.configured_graph()
                change(graph.extra_columns)
                control = InitiationControl(graph, SETTINGS)
                with self.assertRaises(ControlRequestBlocked):
                    control.claim()
                self.assertEqual(graph.patches, [])
                graph.value, graph.reset = "No", "Yes"
                claim = control.claim(supports_test_controls=True)
                control.finish(claim)
                self.assertEqual(graph.reset, "No")

    def test_changes_to_controls_during_claim_prevent_finish_or_deferral(self):
        for end_method in ("finish", "defer_test"):
            for field, value in (("BatchSize", 11), ("RetryUncertain", "Yes"),
                                 ("BatchSize", 0)):
                with self.subTest(end_method=end_method, field=field, value=value):
                    graph = self.configured_graph()
                    control = InitiationControl(graph, SETTINGS)
                    claim = control.claim(supports_test_controls=True)
                    graph.extra_fields[field] = value
                    with self.assertRaisesRegex(ResetError, "changed"):
                        getattr(control, end_method)(claim)
                    self.assertEqual(graph.value, "In Process")
                    self.assertEqual(len(graph.patches), 1)

    def test_control_change_during_claim_patch_is_detected(self):
        graph = self.configured_graph()
        control = InitiationControl(graph, SETTINGS)
        original_request = graph.request

        def concurrent_change(path, method="GET", body=None, etag=None):
            result = original_request(path, method=method, body=body, etag=etag)
            if method == "PATCH":
                graph.extra_fields["BatchSize"] = 20
            return result

        graph.request = concurrent_change
        with self.assertRaisesRegex(ResetError, "could not be verified"):
            control.claim(supports_test_controls=True)
        self.assertEqual(graph.value, "In Process")

    def test_controls_added_or_removed_during_claim_are_rejected(self):
        for originally_configured in (False, True):
            with self.subTest(originally_configured=originally_configured):
                graph = self.configured_graph()
                columns = graph.extra_columns
                if not originally_configured:
                    graph.extra_columns = []
                control = InitiationControl(graph, SETTINGS)
                claim = control.claim(supports_test_controls=True)
                graph.extra_columns = [] if originally_configured else columns
                with self.assertRaisesRegex(ResetError, "changed"):
                    control.defer_test(claim)
                self.assertEqual(graph.value, "In Process")

    def test_claim_and_finish_use_conditional_versions(self):
        graph = FakeGraph()
        control = InitiationControl(graph, SETTINGS)
        claim = control.claim()
        self.assertEqual(claim, {"item_id": "1", "etag": "v2", "action": "test",
                                 "mode": "Sequential"})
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
        graph = FakeGraph("No", "Yes", mode=None)
        control = InitiationControl(graph, SETTINGS)
        claim = control.claim()
        self.assertEqual(claim, {"item_id": "1", "etag": "v2", "action": "reset"})
        self.assertEqual(graph.reset, "In Process")
        control.finish(claim)
        self.assertEqual(graph.reset, "No")
        self.assertEqual(graph.patches, [({"ResetRedactionProcess": "In Process"}, "v1"),
                                         ({"ResetRedactionProcess": "No"}, "v2")])

    def test_parallel_mode_is_snapshotted_and_deferral_can_pick_new_mode(self):
        graph = FakeGraph(mode="Parallel")
        control = InitiationControl(graph, SETTINGS)
        claim = control.claim()
        self.assertEqual(claim["mode"], "Parallel")
        control.defer_test(claim)
        graph.mode = "Sequential"
        graph.version += 1
        self.assertEqual(control.claim()["mode"], "Sequential")

    def test_enterprise_choice_preserves_existing_modes_but_cannot_be_started(self):
        for choice in ("Enterprise", "enterprise"):
            for mode in ("Sequential", "Parallel", choice):
                with self.subTest(choice=choice, mode=mode):
                    graph = FakeGraph(mode=mode)
                    graph.mode_choices.append(choice)
                    control = InitiationControl(graph, SETTINGS)
                    if mode == choice:
                        with self.assertRaisesRegex(ControlRequestBlocked, "not available"):
                            control.claim()
                        self.assertEqual(graph.patches, [])
                    else:
                        claim = control.claim()
                        self.assertEqual(claim["mode"], mode)
                        control.finish(claim)
                        self.assertEqual(graph.value, "No")

    def enterprise_graph(self, **kwargs):
        graph = FakeGraph(mode="Enterprise", **kwargs)
        graph.mode_choices.append("Enterprise")
        return graph

    def test_enterprise_opt_in_claims_only_an_enterprise_test_and_ends_only_with_the_opt_in(self):
        graph = self.enterprise_graph()
        control = InitiationControl(graph, SETTINGS)
        claim = control.claim(allow_enterprise=True)
        self.assertEqual((claim["mode"], claim["enterprise"], graph.value), ("Enterprise", True, "In Process"))
        with self.assertRaisesRegex(ResetError, "cannot be ended"):
            control.finish(claim)
        with self.assertRaisesRegex(ResetError, "cannot be ended"):
            control.defer_test(claim)
        self.assertEqual(graph.value, "In Process")
        control.finish(claim, allow_enterprise=True)
        self.assertEqual(graph.value, "No")
        self.assertIsNone(control.claim(allow_enterprise=True))

    def test_enterprise_opt_in_leaves_other_modes_resets_and_in_process_items_alone(self):
        for graph in (FakeGraph(mode="Sequential"), FakeGraph(mode="Parallel"),
                      self.enterprise_graph(reset="Yes"), self.enterprise_graph(value="In Process"),
                      self.enterprise_graph(value="No")):
            self.assertIsNone(InitiationControl(graph, SETTINGS).claim(allow_enterprise=True))
            self.assertEqual(graph.patches, [])

    def test_normal_claims_cannot_be_ended_as_enterprise_and_deferral_works_for_the_launcher(self):
        graph = FakeGraph()
        control = InitiationControl(graph, SETTINGS)
        claim = control.claim()
        with self.assertRaisesRegex(ResetError, "cannot be ended"):
            control.finish(claim, allow_enterprise=True)
        graph = self.enterprise_graph()
        control = InitiationControl(graph, SETTINGS)
        claim = control.claim(allow_enterprise=True)
        control.defer_test(claim, allow_enterprise=True)
        self.assertEqual(graph.value, "Yes")

    def test_enterprise_opt_in_honours_batch_size_and_rejects_retry(self):
        graph = self.configured_graph(7)
        graph.mode = "Enterprise"
        graph.mode_choices.append("Enterprise")
        claim = InitiationControl(graph, SETTINGS).claim(supports_test_controls=True, allow_enterprise=True)
        self.assertEqual((claim["batch_size"], claim["retry_uncertain"]), (7, False))
        retry = self.configured_graph(7, "Yes")
        retry.mode = "Enterprise"
        retry.mode_choices.append("Enterprise")
        with self.assertRaisesRegex(ControlRequestBlocked, "retry or reset"):
            InitiationControl(retry, SETTINGS).claim(supports_test_controls=True, allow_enterprise=True)
        self.assertEqual(retry.patches, [])
        unsupported = self.configured_graph(7)
        unsupported.mode = "Enterprise"
        unsupported.mode_choices.append("Enterprise")
        with self.assertRaisesRegex(ControlRequestBlocked, "runner"):
            InitiationControl(unsupported, SETTINGS).claim(allow_enterprise=True)
        self.assertEqual(unsupported.patches, [])

    def test_missing_or_invalid_mode_blocks_test_without_claiming(self):
        for mode in (None, "", "parallel", ["Parallel"]):
            with self.subTest(mode=mode):
                graph = FakeGraph(mode=mode)
                with self.assertRaisesRegex(ControlRequestBlocked, "Processing Mode"):
                    InitiationControl(graph, SETTINGS).claim()
                self.assertEqual(graph.patches, [])

    def test_mode_change_during_claim_is_rejected(self):
        graph = FakeGraph()
        control = InitiationControl(graph, SETTINGS)
        original_request = graph.request

        def concurrent_change(path, method="GET", body=None, etag=None):
            result = original_request(path, method=method, body=body, etag=etag)
            if method == "PATCH":
                graph.mode = "Parallel"
                graph.version += 1
            return result

        graph.request = concurrent_change
        with self.assertRaisesRegex(ResetError, "could not be verified"):
            control.claim()
        self.assertEqual(graph.value, "In Process")

    def test_mode_change_during_run_prevents_completion_or_deferral(self):
        for end_method in ("finish", "defer_test"):
            with self.subTest(end_method=end_method):
                graph = FakeGraph()
                control = InitiationControl(graph, SETTINGS)
                claim = control.claim()
                graph.mode = "Parallel"
                graph.version += 1
                with self.assertRaisesRegex(ResetError, "changed"):
                    getattr(control, end_method)(claim)
                self.assertEqual(graph.value, "In Process")

    def test_invalid_mode_column_schema_is_rejected(self):
        for change in ({"choices": ["Sequential", "Other"]}, {"allowTextEntry": True},
                       {"displayAs": "checkBoxes"}):
            with self.subTest(change=change):
                graph = FakeGraph()
                original_pages = graph.pages

                def invalid_columns(path):
                    for column in original_pages(path):
                        if column.get("name") == "ProcessingMode":
                            column["choice"].update(change)
                        yield column

                graph.pages = invalid_columns
                with self.assertRaisesRegex(ResetError, "single choice"):
                    InitiationControl(graph, SETTINGS)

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
