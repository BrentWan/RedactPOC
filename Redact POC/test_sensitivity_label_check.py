import unittest
from unittest.mock import Mock

from reset_poc import ResetError
from sensitivity_label_check import check_working_label, source_label_ids
from test_stage_documents import LIBRARIES


LABEL = "11111111-1111-4111-8111-111111111111"
OTHER = "22222222-2222-4222-8222-222222222222"
POLICY = {"required": True, "label_id": LABEL}


class LabelCheckTests(unittest.TestCase):
    def setUp(self):
        self.graph = Mock()

    def check(self, policy=POLICY, libraries=LIBRARIES, library="processing"):
        return check_working_label(self.graph, libraries, library, "output", policy)

    def test_no_requirement_and_missing_policy_do_not_call_graph(self):
        self.assertEqual(self.check({"required": False}), {"status": "not_required"})
        self.assertEqual(self.check(None), {"status": "policy_not_configured"})
        self.assertEqual(self.check({"skip_checks": True}), {"status": "checks_disabled"})
        self.graph.request.assert_not_called()

    def test_required_label_is_checked_without_assigning(self):
        cases = [
            ([], "required_label_missing"),
            ([{"sensitivityLabelId": OTHER}], "existing_label_conflict"),
            ([{"sensitivityLabelId": LABEL.upper()}], "required_label_present"),
        ]
        for labels, status in cases:
            with self.subTest(status=status):
                self.graph.reset_mock()
                self.graph.request.return_value = {"value": {"labels": labels}}
                self.assertEqual(self.check(), {"status": status, "label_id": LABEL})
                self.graph.request.assert_called_once_with(
                    "/drives/working-drive/items/output/extractSensitivityLabels", method="POST")

    def test_bad_policy_is_rejected_without_graph(self):
        for policy in ({}, {"skip_checks": 1}, {"required": "false"}, {"required": True},
                       {"required": True, "label_id": "invalid"}):
            with self.subTest(policy=policy):
                with self.assertRaises(ResetError):
                    self.check(policy)
        self.graph.request.assert_not_called()

    def test_malformed_extraction_is_not_treated_as_unlabelled(self):
        for response in ({}, None, {"value": {"labels": None}},
                         {"value": {"labels": [{}]}},
                         {"value": {"labels": [{"sensitivityLabelId": "invalid"}]}}):
            with self.subTest(response=response):
                self.graph.request.return_value = response
                with self.assertRaises(ResetError):
                    self.check()

    def test_graph_errors_are_not_suppressed(self):
        self.graph.request.side_effect = ResetError("HTTP 423")
        with self.assertRaisesRegex(ResetError, "HTTP 423"):
            self.check()

    def test_never_extracts_labels_from_main_server(self):
        with self.assertRaises(ResetError):
            self.check(library="main_server")
        alias = {**LIBRARIES, "processing": LIBRARIES["main_server"]}
        with self.assertRaises(ResetError):
            self.check(libraries=alias)
        self.graph.request.assert_not_called()

    def test_source_labels_are_checked_separately_for_preservation(self):
        self.graph.request.return_value = {"value": {"labels": [{"sensitivityLabelId": LABEL.upper()}]}}
        self.assertEqual(source_label_ids(self.graph, LIBRARIES, "source"), {LABEL})
        self.graph.request.assert_called_once_with(
            "/drives/source-drive/items/source/extractSensitivityLabels", method="POST")


if __name__ == "__main__":
    unittest.main()
