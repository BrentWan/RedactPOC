import os
import threading
import time
import unittest
from contextlib import ExitStack
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock, patch

from batch_runner import BATCH_START_BUDGET_SECONDS, _new_cohort, _read_cohort, run_batch
from cloud_lock import CloudRunLock
from initiation_control import ControlRequestBlocked
from reset_poc import WORKING_LIBRARIES, ResetError
from test_initiation_control import FakeGraph as ControlGraph, SETTINGS as CONTROL_SETTINGS
from test_cloud_lock import MemoryCohort
from test_run_poc import LISTS, RULES


SETTINGS = {"site_url": "https://example.invalid", "ai": {"api_key_env_var": "TEST_BATCH_AI_KEY"}}
DOCUMENT = {"list_item_id": 42, "folders": ("Shared",)}
EMAIL = {"message_id": "immutable-message", "folders": ("Shared",)}


class BatchTests(unittest.TestCase):
    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.graph = Mock()
        self.lock = MagicMock()
        self.lock.reset_boundary.return_value = None
        self.lock.batch_state.return_value = None
        self.control = self.patch("InitiationControl").return_value
        self.control.claim.return_value = {"item_id": "1", "etag": "v2", "action": "test",
                                           "mode": "Sequential"}
        self.patch("resolve_libraries").return_value = ("site", {"main_server": {}})
        self.patch("find_columns").return_value = {}
        self.patch("working_columns").return_value = {}
        self.existing = self.patch("existing_copies")
        self.existing.return_value = ({}, {})
        self.patch("Reader")
        self.patch("snapshot").return_value = (RULES, LISTS, "digest", {})
        self.doc_sources = self.patch("documents")
        self.doc_sources.return_value = [DOCUMENT]
        self.email_sources = self.patch("messages")
        self.email_sources.return_value = [EMAIL]
        self.patch("pricing_for")
        self.audit = self.patch("AuditLog").return_value
        self.audit.graph.pages.return_value = []
        self.audit.base = "/audit"
        self.audit.columns = {"outcome": "Outcome", "message_id": "MessageID"}
        for name in ("CopyApi", "WorkingDownload", "NewFileUpload", "MailMime"):
            self.patch(name)
        self.document = self.patch("process_document_chain")
        self.document.return_value = {"status": "to_be_checked"}
        self.email = self.patch("process_email")
        self.email.return_value = {"status": "awaiting_email_review"}
        self.stack.enter_context(patch.dict(os.environ, {"TEST_BATCH_AI_KEY": "test-key"}))

    def patch(self, name):
        return self.stack.enter_context(patch("batch_runner." + name))

    def configure_batch(self, size, mode="Sequential"):
        claim = self.control.claim.return_value
        claim.update({"mode": mode, "batch_size": size, "retry_uncertain": False})
        self.control.base = "/sites/site/lists/control"
        state = {"value": None}

        def begin(data):
            state["value"] = {"data": data, "run_id": "a" * 32, "cursor": 0}
            return dict(state["value"])

        def advance(run_id, cursor):
            self.assertEqual(state["value"]["run_id"], run_id)
            state["value"]["cursor"] = cursor

        def finish(run_id, cursor):
            self.assertEqual((state["value"]["run_id"], state["value"]["cursor"]), (run_id, cursor))
            state["value"] = None

        self.lock.batch_state.side_effect = lambda: None if state["value"] is None else dict(state["value"])
        self.lock.begin_batch.side_effect = begin
        self.lock.advance_batch.side_effect = advance
        self.lock.finish_batch.side_effect = finish
        return state

    def test_batch_size_counts_documents_and_emails_in_both_modes(self):
        for mode, expected in (("Sequential", (3, 0)), ("Parallel", (2, 1))):
            with self.subTest(mode=mode):
                self.document.reset_mock()
                self.email.reset_mock()
                self.configure_batch(3, mode)
                self.doc_sources.return_value = [
                    {"list_item_id": i, "folders": ("Shared",)} for i in range(1, 5)]
                self.email_sources.return_value = [
                    {"message_id": f"message-{i}", "folders": ("Shared",)} for i in range(1, 5)]
                self.assertEqual(run_batch(self.graph, SETTINGS, self.lock)["status"], "finished")
                self.assertEqual((self.document.call_count, self.email.call_count), expected)

    def test_sequential_deferral_resumes_original_cohort_without_count_reset(self):
        state = self.configure_batch(3)
        self.doc_sources.return_value = [
            {"list_item_id": i, "folders": ("Shared",)} for i in range(1, 5)]
        self.email_sources.return_value = []
        with patch("batch_runner.time.monotonic", side_effect=[0, 1, BATCH_START_BUDGET_SECONDS]):
            result = run_batch(self.graph, SETTINGS, self.lock)
        self.assertEqual(result["status"], "deferred")
        self.assertEqual(state["value"]["cursor"], 1)
        self.doc_sources.return_value = [
            {"list_item_id": i, "folders": ("Shared",)} for i in (99, 2, 3, 4)]
        with patch("batch_runner.time.monotonic", return_value=0):
            self.assertEqual(run_batch(self.graph, SETTINGS, self.lock)["status"], "finished")
        attempted = [call.args[-2]["list_item_id"] for call in self.document.call_args_list]
        self.assertEqual(attempted, [1, 2, 3])
        self.assertIsNone(state["value"])

    def test_parallel_deferral_waits_for_inflight_and_preserves_cohort(self):
        state = self.configure_batch(5, "Parallel")
        self.doc_sources.return_value = [
            {"list_item_id": i, "folders": ("Shared",)} for i in range(1, 7)]
        self.email_sources.return_value = []
        with patch("batch_runner.time.monotonic", side_effect=[0, 1, 1, 1, 1] + [900] * 30):
            result = run_batch(self.graph, SETTINGS, self.lock)
        self.assertEqual(result["status"], "deferred")
        self.assertEqual(state["value"]["cursor"], 4)
        self.doc_sources.return_value = [
            {"list_item_id": i, "folders": ("Shared",)} for i in (99, 5, 6)]
        with patch("batch_runner.time.monotonic", return_value=0):
            self.assertEqual(run_batch(self.graph, SETTINGS, self.lock)["status"], "finished")
        self.assertEqual(sorted(call.args[-2]["list_item_id"] for call in self.document.call_args_list),
                         [1, 2, 3, 4, 5])
        self.assertIsNone(state["value"])

    def test_changed_batch_controls_or_missing_selected_source_stop_resume(self):
        for change in ("size", "missing"):
            with self.subTest(change=change):
                self.document.reset_mock()
                state = self.configure_batch(2)
                self.doc_sources.return_value = [
                    {"list_item_id": i, "folders": ("Shared",)} for i in (1, 2)]
                self.email_sources.return_value = []
                with patch("batch_runner.time.monotonic", side_effect=[0, 1, 900]):
                    run_batch(self.graph, SETTINGS, self.lock)
                if change == "size":
                    self.control.claim.return_value["batch_size"] = 3
                else:
                    self.doc_sources.return_value = []
                with self.assertRaisesRegex(ResetError, "binding|eligible"):
                    run_batch(self.graph, SETTINGS, self.lock)
                self.assertEqual(self.document.call_count, 1)
                self.assertEqual(state["value"]["cursor"], 1)

    def test_50000_item_cohort_contains_at_most_the_shared_limit(self):
        documents_found = [{"list_item_id": i} for i in range(1, 50001)]
        emails_found = [{"message_id": f"message-{i}"} for i in range(50000)]
        binding = {"site": "site", "control": "/control", "item": "1",
                   "mode": "Parallel", "size": 50000, "retry": False}
        data = _new_cohort(binding, documents_found, emails_found, {})
        jobs = _read_cohort(data, binding)
        self.assertEqual(len(jobs), 50000)
        self.assertEqual(sum(kind == "document" for kind, _ in jobs), 25000)
        self.assertEqual(len({(kind, identity) for kind, identity in jobs}), 50000)

    def test_retry_cohort_in_both_modes_excludes_email_and_ignores_limit(self):
        discover = self.patch("discover_uncertain_documents")
        retry_document = self.patch("retry_document")
        retry_document.return_value = {"status": "uncertain"}
        discover.return_value = [{"list_item_id": i, "folders": ("Shared",)} for i in range(1, 5)]
        self.existing.return_value = ({i: {"library": "uncertain"} for i in range(1, 5)}, {})
        for mode in ("Sequential", "Parallel"):
            with self.subTest(mode=mode):
                retry_document.reset_mock()
                self.configure_batch(1, mode)
                self.control.claim.return_value["retry_uncertain"] = True
                result = run_batch(self.graph, SETTINGS, self.lock)
                self.assertEqual(result["status"], "finished")
                self.assertEqual(result["counts"], {"document_uncertain": 4})
                self.assertEqual(sorted(call.args[-3]["list_item_id"]
                                        for call in retry_document.call_args_list), [1, 2, 3, 4])
                self.assertTrue(all(call.args[-1] == "a" * 32 for call in retry_document.call_args_list))
        self.doc_sources.assert_not_called()
        self.email_sources.assert_not_called()
        self.document.assert_not_called()
        self.email.assert_not_called()

    def test_retry_deferral_does_not_repeat_an_uncertain_attempt(self):
        state = self.configure_batch(1)
        self.control.claim.return_value["retry_uncertain"] = True
        discover = self.patch("discover_uncertain_documents")
        discover.return_value = [{"list_item_id": i, "folders": ("Shared",)} for i in (1, 2, 3)]
        self.existing.return_value = ({i: {"library": "uncertain"} for i in (1, 2, 3)}, {})
        retry_document = self.patch("retry_document")
        retry_document.return_value = {"status": "uncertain"}
        with patch("batch_runner.time.monotonic", side_effect=[0, 1, 900]):
            self.assertEqual(run_batch(self.graph, SETTINGS, self.lock)["status"], "deferred")
        self.assertEqual(state["value"]["cursor"], 1)
        with patch("batch_runner.time.monotonic", return_value=0):
            self.assertEqual(run_batch(self.graph, SETTINGS, self.lock)["status"], "finished")
        self.assertEqual([call.args[-3]["list_item_id"] for call in retry_document.call_args_list], [1, 2, 3])
        self.assertIsNone(state["value"])

    def test_retry_cohort_rejects_email_and_includes_50000_documents(self):
        binding = {"site": "site", "control": "/control", "item": "1",
                   "mode": "Parallel", "size": 1, "retry": True}
        data = _new_cohort(binding, [{"list_item_id": i} for i in range(1, 50001)], [EMAIL], {})
        self.assertEqual(len(_read_cohort(data, binding)), 50000)
        malformed = data.replace(b'["document",1]', b'["email","message"]', 1)
        with self.assertRaisesRegex(ResetError, "identity"):
            _read_cohort(malformed, binding)

    def test_configured_sharepoint_control_resumes_with_durable_blob_checkpoint(self):
        from initiation_control import InitiationControl

        control_graph = ControlGraph(mode="Sequential")
        control_graph.extra_columns = [
            {"name": "BatchSize", "displayName": "Batch Size", "number": {}},
            {"name": "RetryUncertain", "displayName": "Retry Uncertain",
             "choice": {"choices": ["No", "Yes"]}},
        ]
        control_graph.extra_fields = {"BatchSize": 3, "RetryUncertain": "No"}
        control = InitiationControl(control_graph, CONTROL_SETTINGS)
        properties = SimpleNamespace(metadata={})
        blob = Mock()
        blob.get_blob_properties.return_value = properties
        blob.set_blob_metadata.side_effect = lambda value, lease: setattr(properties, "metadata", value)
        cohort = MemoryCohort()
        container = Mock()
        container.get_blob_client.return_value = cohort
        lock = CloudRunLock(container, blob)
        self.doc_sources.return_value = [{"list_item_id": i, "folders": ("Shared",)} for i in (1, 2, 3, 4)]
        self.email_sources.return_value = []
        with patch("batch_runner.InitiationControl", return_value=control):
            with patch("batch_runner.time.monotonic", side_effect=[0, 1, 900]):
                self.assertEqual(run_batch(self.graph, SETTINGS, lock)["status"], "deferred")
            self.assertEqual(control_graph.value, "Yes")
            self.assertEqual(properties.metadata["batch_cursor"], "1")
            self.doc_sources.return_value = [
                {"list_item_id": i, "folders": ("Shared",)} for i in (99, 2, 3, 4)]
            with patch("batch_runner.time.monotonic", return_value=0):
                self.assertEqual(run_batch(self.graph, SETTINGS, lock)["status"], "finished")
        self.assertEqual([call.args[-2]["list_item_id"] for call in self.document.call_args_list], [1, 2, 3])
        self.assertEqual(control_graph.value, "No")
        self.assertEqual(properties.metadata, {})
        self.assertIsNone(cohort.data)

    def test_retry_control_runs_document_only_and_resumes_with_checkpoint(self):
        from initiation_control import InitiationControl

        control_graph = ControlGraph(value="No", mode="Sequential")
        control_graph.extra_columns = [
            {"name": "BatchSize", "displayName": "Batch Size", "number": {}},
            {"name": "RetryUncertain", "displayName": "Retry Uncertain",
             "choice": {"choices": ["No", "Yes", "In Process"]}},
        ]
        control_graph.extra_fields = {"BatchSize": 1, "RetryUncertain": "Yes"}
        control = InitiationControl(control_graph, CONTROL_SETTINGS)
        properties = SimpleNamespace(metadata={})
        blob = Mock()
        blob.get_blob_properties.return_value = properties
        blob.set_blob_metadata.side_effect = lambda value, lease: setattr(properties, "metadata", value)
        cohort = MemoryCohort()
        container = Mock()
        container.get_blob_client.return_value = cohort
        lock = CloudRunLock(container, blob)
        discover = self.patch("discover_uncertain_documents")
        discover.return_value = [{"list_item_id": i, "folders": ("Shared",)} for i in (1, 2, 3)]
        self.existing.return_value = ({i: {"library": "uncertain"} for i in (1, 2, 3)}, {})
        retry = self.patch("retry_document")
        retry.return_value = {"status": "uncertain"}
        with patch("batch_runner.InitiationControl", return_value=control):
            with patch("batch_runner.time.monotonic", side_effect=[0, 1, 900]):
                self.assertEqual(run_batch(self.graph, SETTINGS, lock)["status"], "deferred")
            self.assertEqual(control_graph.value, "No")
            self.assertEqual(control_graph.extra_fields["RetryUncertain"], "In Process")
            self.assertEqual(properties.metadata["batch_cursor"], "1")
            with patch("batch_runner.time.monotonic", return_value=0):
                self.assertEqual(run_batch(self.graph, SETTINGS, lock)["status"], "finished")
        self.assertEqual([call.args[-3]["list_item_id"] for call in retry.call_args_list], [1, 2, 3])
        self.assertEqual(control_graph.value, "No")
        self.assertEqual(control_graph.extra_fields["RetryUncertain"], "No")
        self.assertEqual(properties.metadata, {})
        self.assertIsNone(cohort.data)
        self.email_sources.assert_not_called()
        self.document.assert_not_called()
        self.email.assert_not_called()

    def test_runs_both_sources_and_finishes_after_processing(self):
        result = run_batch(self.graph, SETTINGS, self.lock)
        self.assertEqual(result["status"], "finished")
        self.assertEqual(result["counts"], {"document_to_be_checked": 1,
                                            "email_awaiting_email_review": 1})
        self.audit.ensure_document_clear.assert_called_once_with(42)
        self.audit.ensure_email_clear.assert_called_once_with("immutable-message", allow_previous=True)
        self.document.assert_called_once()
        self.email.assert_called_once()
        self.control.finish.assert_called_once_with(self.control.claim.return_value)

    def test_selected_mode_is_passed_to_audit(self):
        for mode in ("Sequential", "Parallel"):
            with self.subTest(mode=mode):
                self.control.claim.return_value["mode"] = mode
                with patch("batch_runner.AuditLog", return_value=self.audit) as audit:
                    run_batch(self.graph, SETTINGS, self.lock)
                audit.assert_called_once_with(self.graph, SETTINGS, processing_mode=mode)

    def test_enterprise_choice_is_blocked_before_claim_or_processing(self):
        from initiation_control import InitiationControl

        graph = ControlGraph(mode="Enterprise")
        graph.mode_choices.append("Enterprise")
        control = InitiationControl(graph, CONTROL_SETTINGS)
        with patch("batch_runner.InitiationControl", return_value=control):
            result = run_batch(self.graph, SETTINGS, self.lock)
        self.assertEqual(result["status"], "blocked")
        self.assertIn("not available", result["reason"])
        self.assertEqual(graph.patches, [])
        self.document.assert_not_called()
        self.email.assert_not_called()

    def test_enterprise_marker_blocks_batch_before_control_claim_for_both_modes(self):
        for mode in ("Sequential", "Parallel"):
            with self.subTest(mode=mode):
                self.control.claim.return_value["mode"] = mode
                blob = Mock()
                blob.get_blob_properties.return_value = SimpleNamespace(
                    metadata={"enterprise_run_id": "a" * 32})
                lock = CloudRunLock(Mock(), blob)
                with self.assertRaisesRegex(ResetError, "Enterprise.*reconcil"):
                    run_batch(self.graph, SETTINGS, lock)
                self.control.claim.assert_not_called()
                self.document.assert_not_called()
                self.email.assert_not_called()
                blob.acquire_lease.return_value.release.assert_not_called()

    def test_default_mode_processes_documents_before_emails_without_workers(self):
        order = []
        self.document.side_effect = lambda *args: order.append("document") or {"status": "success"}
        self.email.side_effect = lambda *args: order.append("email") or {"status": "success"}
        with patch("batch_runner.ThreadPoolExecutor") as executor:
            result = run_batch(self.graph, SETTINGS, self.lock)
        self.assertEqual(order, ["document", "email"])
        self.assertEqual(result["status"], "finished")
        executor.assert_not_called()

    def test_parallel_mode_processes_documents_and_emails_with_a_shared_limit(self):
        self.control.claim.return_value["mode"] = "Parallel"
        self.doc_sources.return_value = [{"list_item_id": i, "folders": ("Shared",)} for i in range(1, 4)]
        self.email_sources.return_value = [{"message_id": f"message-{i}", "folders": ("Shared",)}
                                           for i in range(1, 4)]
        barrier = threading.Barrier(4)
        mutex = threading.Lock()
        state = {"active": 0, "peak": 0, "started": []}

        def process(kind):
            with mutex:
                state["active"] += 1
                state["peak"] = max(state["peak"], state["active"])
                state["started"].append(kind)
                first_wave = len(state["started"]) <= 4
            if first_wave:
                barrier.wait(timeout=5)
            time.sleep(0.01)
            with mutex:
                state["active"] -= 1
            return {"status": "success"}

        self.document.side_effect = lambda *args: process("document")
        self.email.side_effect = lambda *args: process("email")
        result = run_batch(self.graph, SETTINGS, self.lock)
        self.assertEqual(result, {"status": "finished",
                                  "counts": {"document_success": 3, "email_success": 3}})
        self.assertEqual(state["peak"], 4)
        self.assertEqual(state["started"][:4].count("document"), 2)
        self.assertEqual(state["started"][:4].count("email"), 2)
        self.control.finish.assert_called_once()

    def test_sharepoint_parallel_choice_drives_the_batch(self):
        from initiation_control import InitiationControl

        graph = ControlGraph(mode="Parallel")
        control = InitiationControl(graph, CONTROL_SETTINGS)
        barrier = threading.Barrier(2)

        def process(*args):
            barrier.wait(timeout=5)
            return {"status": "success"}

        self.document.side_effect = process
        self.email.side_effect = process
        with patch("batch_runner.InitiationControl", return_value=control):
            result = run_batch(self.graph, SETTINGS, self.lock)
        self.assertEqual(result["counts"], {"document_success": 1, "email_success": 1})
        self.assertEqual(graph.value, "No")

    def test_parallel_and_sequential_modes_preserve_item_outcomes(self):
        self.doc_sources.return_value = [{"list_item_id": i, "folders": ("Shared",)} for i in range(1, 4)]
        self.email_sources.return_value = [{"message_id": f"message-{i}", "folders": ("Shared",)}
                                           for i in range(1, 4)]
        document_outcomes = {1: "stopped", 2: "uncertain", 3: "to_be_checked"}
        email_outcomes = {"message-1": "success", "message-2": "uncertain",
                          "message-3": "awaiting_final_verification"}
        self.document.side_effect = lambda *args: {"status": document_outcomes[args[-2]["list_item_id"]]}
        self.email.side_effect = lambda *args: {"status": email_outcomes[args[-1]["message_id"]]}
        sequential = run_batch(self.graph, SETTINGS, self.lock)
        self.control.claim.return_value["mode"] = "Parallel"
        parallel = run_batch(self.graph, SETTINGS, self.lock)
        self.assertEqual(parallel, sequential)
        self.assertEqual(sum(parallel["counts"].values()), 6)

    def test_parallel_failure_stops_new_items_and_waits_for_active_workers(self):
        self.control.claim.return_value["mode"] = "Parallel"
        self.doc_sources.return_value = [{"list_item_id": i, "folders": ("Shared",)} for i in range(1, 6)]
        self.email_sources.return_value = [{"message_id": f"message-{i}", "folders": ("Shared",)}
                                           for i in range(1, 5)]
        barrier = threading.Barrier(4)
        failure_seen = threading.Event()
        release = threading.Event()
        started = []
        mutex = threading.Lock()
        errors = []

        def process(kind, identity):
            with mutex:
                started.append((kind, identity))
            barrier.wait(timeout=5)
            if kind == "document" and identity == 1:
                failure_seen.set()
                raise ResetError("simulated HTTP 429")
            if not release.wait(timeout=5):
                raise AssertionError("Workers were not released")
            return {"status": "success"}

        self.document.side_effect = lambda *args: process("document", args[-2]["list_item_id"])
        self.email.side_effect = lambda *args: process("email", args[-1]["message_id"])

        def run():
            try:
                run_batch(self.graph, SETTINGS, self.lock)
            except Exception as error:
                errors.append(error)

        runner = threading.Thread(target=run)
        runner.start()
        try:
            self.assertTrue(failure_seen.wait(timeout=5))
            self.assertTrue(runner.is_alive())
            self.assertEqual(len(started), 4)
            self.control.finish.assert_not_called()
            self.control.defer_test.assert_not_called()
            self.lock.__exit__.assert_not_called()
        finally:
            release.set()
            runner.join(timeout=10)
        self.assertFalse(runner.is_alive())
        self.assertEqual(len(started), 4)
        self.assertEqual(len(errors), 1)
        self.assertIsInstance(errors[0], ResetError)
        self.assertIn("HTTP 429", str(errors[0]))
        self.assertIs(self.lock.__exit__.call_args.args[0], ResetError)

    def test_multiple_parallel_failures_are_reported_without_source_content(self):
        self.control.claim.return_value["mode"] = "Parallel"
        self.doc_sources.return_value = [{"list_item_id": i, "folders": ("Shared",)} for i in range(1, 5)]
        self.email_sources.return_value = []
        barrier = threading.Barrier(4)

        def fail(*args):
            barrier.wait(timeout=5)
            raise ResetError("private source content")

        self.document.side_effect = fail
        with self.assertLogs("batch_runner", level="ERROR") as captured, \
             self.assertRaises(ResetError):
            run_batch(self.graph, SETTINGS, self.lock)
        self.assertEqual(len(captured.output), 3)
        self.assertTrue(all("additional parallel item failed" in line for line in captured.output))
        self.assertNotIn("private source content", str(captured.output))
        self.control.finish.assert_not_called()

    def test_parallel_budget_defers_only_after_inflight_items_finish(self):
        self.control.claim.return_value["mode"] = "Parallel"
        self.doc_sources.return_value = [{"list_item_id": i, "folders": ("Shared",)} for i in range(1, 7)]
        self.email_sources.return_value = []
        with patch("batch_runner.time.monotonic", side_effect=[0, 1, 1, 1, 1] + [900] * 30):
            result = run_batch(self.graph, SETTINGS, self.lock)
        self.assertEqual(result, {"status": "deferred", "counts": {"document_to_be_checked": 4}})
        self.assertEqual(self.document.call_count, 4)
        self.control.defer_test.assert_called_once()
        self.control.finish.assert_not_called()

    def test_parallel_budget_with_no_started_items_stops_without_deferral(self):
        self.control.claim.return_value["mode"] = "Parallel"
        with patch("batch_runner.time.monotonic", side_effect=[0, BATCH_START_BUDGET_SECONDS]):
            with self.assertRaisesRegex(ResetError, "preparation exceeded"):
                run_batch(self.graph, SETTINGS, self.lock)
        self.document.assert_not_called()
        self.email.assert_not_called()
        self.control.defer_test.assert_not_called()
        self.control.finish.assert_not_called()

    def test_invalid_claimed_mode_stops_before_processing(self):
        self.control.claim.return_value["mode"] = "invalid"
        with self.assertRaisesRegex(ResetError, "claimed processing mode"):
            run_batch(self.graph, SETTINGS, self.lock)
        self.document.assert_not_called()
        self.email.assert_not_called()

    def test_long_batch_defers_between_documents_and_resumes_remaining_work(self):
        other = {"list_item_id": 43, "folders": ("Shared",)}
        self.doc_sources.return_value = [DOCUMENT, other]
        self.email_sources.return_value = []
        with patch("batch_runner.time.monotonic", side_effect=[0, 1, BATCH_START_BUDGET_SECONDS]):
            result = run_batch(self.graph, SETTINGS, self.lock)
        self.assertEqual(result, {"status": "deferred", "counts": {"document_to_be_checked": 1}})
        self.control.defer_test.assert_called_once_with(self.control.claim.return_value)
        self.control.finish.assert_not_called()
        self.assertEqual(self.document.call_args.args[-2]["list_item_id"], 42)

        self.existing.return_value = ({42: {"library": "to_be_checked"}}, {})
        self.document.reset_mock()
        with patch("batch_runner.time.monotonic", return_value=0):
            result = run_batch(self.graph, SETTINGS, self.lock)
        self.assertEqual(result["status"], "finished")
        self.assertEqual(self.document.call_args.args[-2]["list_item_id"], 43)
        self.control.finish.assert_called_once()

    def test_long_batch_defers_before_starting_an_email(self):
        with patch("batch_runner.time.monotonic", side_effect=[0, 1, BATCH_START_BUDGET_SECONDS]):
            result = run_batch(self.graph, SETTINGS, self.lock)
        self.assertEqual(result["status"], "deferred")
        self.document.assert_called_once()
        self.email.assert_not_called()
        self.control.defer_test.assert_called_once()
        self.control.finish.assert_not_called()

    def test_slow_preflight_stops_instead_of_requeueing_without_progress(self):
        with patch("batch_runner.time.monotonic", side_effect=[0, BATCH_START_BUDGET_SECONDS]), \
             self.assertRaisesRegex(ResetError, "preparation exceeded"):
            run_batch(self.graph, SETTINGS, self.lock)
        self.document.assert_not_called()
        self.email.assert_not_called()
        self.control.defer_test.assert_not_called()
        self.control.finish.assert_not_called()

    def test_dynamic_destinations_are_loaded_before_working_copy_inventory(self):
        settings = {**SETTINGS, "dynamic_destinations": True}
        key = "library:medical review"
        def destinations(graph, config, lock, site_id, libraries, rules):
            libraries[key] = {"drive_id": "custom", "list_id": "custom"}
            return {key: libraries[key]}
        check = self.patch("_destinations")
        check.side_effect = destinations
        run_batch(self.graph, settings, self.lock)
        check.assert_called_once()
        self.assertIn(key, self.existing.call_args.args[1])

    def test_dynamic_reset_inventories_tracked_destinations_before_and_after(self):
        self.control.claim.return_value["action"] = "reset"
        settings = {**SETTINGS, "dynamic_destinations": True}
        key = "library:medical review"
        dynamic = {key: {"drive_id": "custom", "list_id": "custom"}}
        self.patch("_destinations").return_value = dynamic
        plan = {"files": {**{k: [] for k in WORKING_LIBRARIES}, key: []},
                "folders": {**{k: [] for k in WORKING_LIBRARIES}, key: []},
                "source": [], "messages": []}
        inventory = self.patch("inventory")
        inventory.return_value = plan
        self.patch("apply_reset").return_value = {"deleted": 1}
        result = run_batch(self.graph, settings, self.lock)
        self.assertEqual(result["status"], "reset_finished")
        self.assertEqual(inventory.call_count, 2)
        self.assertTrue(all(call.kwargs["dynamic_libraries"] == dynamic
                            for call in inventory.call_args_list))

    def test_processing_failure_does_not_finish_or_continue(self):
        self.document.side_effect = ResetError("write could not be verified")
        with self.assertRaisesRegex(ResetError, "write could not be verified"):
            run_batch(self.graph, SETTINGS, self.lock)
        self.control.finish.assert_not_called()
        self.email.assert_not_called()

    def test_pending_document_audit_blocks_before_any_processing_and_releases_lock(self):
        self.doc_sources.return_value = [DOCUMENT, {"list_item_id": 16, "folders": ("Shared",)}]
        self.audit.unresolved_document_audits.return_value = [
            {"kind": "unresolved_document_audit", "audit_item_id": "74",
             "main_server_id": 16, "status": "pending"}]
        result = run_batch(self.graph, SETTINGS, self.lock)
        self.assertEqual(result, {"status": "blocked",
                                  "reason": "Unresolved or invalid audit item 74; no items were processed."})
        self.document.assert_not_called()
        self.email.assert_not_called()
        self.control.finish.assert_called_once_with(self.control.claim.return_value)
        self.lock.__exit__.assert_called_once_with(None, None, None)

    def test_unrelated_pending_audit_does_not_block_batch(self):
        self.audit.unresolved_document_audits.return_value = [
            {"kind": "unresolved_document_audit", "audit_item_id": "74",
             "main_server_id": 16, "status": "pending"}]
        self.assertEqual(run_batch(self.graph, SETTINGS, self.lock)["status"], "finished")

    def test_invalid_audit_blocks_without_logging_untrusted_identifier(self):
        self.audit.unresolved_document_audits.return_value = [
            {"kind": "unidentified_unresolved_audit", "audit_item_id": "private text"}]
        result = run_batch(self.graph, SETTINGS, self.lock)
        self.assertEqual(result["status"], "blocked")
        self.assertNotIn("private text", result["reason"])
        self.document.assert_not_called()
        self.control.finish.assert_called_once()

    def test_rule_failure_logs_phase_without_reference_data(self):
        self.stack.enter_context(patch("batch_runner.snapshot", side_effect=ResetError("sensitive-name")))
        with self.assertLogs("batch_runner", level="INFO") as captured:
            with self.assertRaises(ResetError):
                run_batch(self.graph, SETTINGS, self.lock)
        self.assertIn("validate rules and reference lists", captured.output[-1])
        self.assertNotIn("sensitive-name", str(captured.output))
        self.control.finish.assert_not_called()
        self.document.assert_not_called()
        self.email.assert_not_called()

    def test_no_request_does_not_discover_or_process(self):
        self.control.claim.return_value = None
        self.assertEqual(run_batch(self.graph, SETTINGS, self.lock), {"status": "not_requested"})
        self.doc_sources.assert_not_called()
        self.email_sources.assert_not_called()
        self.control.finish.assert_not_called()

    def test_blocked_reset_does_not_process_or_finish(self):
        self.control.claim.side_effect = ControlRequestBlocked("Automated reset is not ready")
        self.assertEqual(run_batch(self.graph, SETTINGS, self.lock),
                         {"status": "blocked", "reason": "Automated reset is not ready"})
        self.doc_sources.assert_not_called()
        self.email_sources.assert_not_called()
        self.control.finish.assert_not_called()

    def test_unknown_claim_fails_before_processing(self):
        self.control.claim.return_value = {"item_id": "1", "etag": "v2", "action": "unknown"}
        with self.assertRaisesRegex(ResetError, "Unsupported initiation action"):
            run_batch(self.graph, SETTINGS, self.lock)
        self.doc_sources.assert_not_called()
        self.control.finish.assert_not_called()

    def test_eligible_email_is_processed_despite_existing_copy_and_completed_audit(self):
        self.existing.return_value = ({}, {EMAIL["message_id"]: {"library": "processing"}})
        self.audit.graph.pages.return_value = [
            {"fields": {"Outcome": "To Be Checked", "MessageID": EMAIL["message_id"]}}]
        result = run_batch(self.graph, SETTINGS, self.lock)
        self.assertEqual(result["counts"]["email_awaiting_email_review"], 1)
        self.email.assert_called_once()
        self.control.finish.assert_called_once()

    def test_completed_email_before_reset_boundary_can_be_processed_again(self):
        self.lock.reset_boundary.return_value = 10
        self.audit.graph.pages.return_value = [
            {"id": "10", "fields": {"Outcome": "To Be Checked", "MessageID": EMAIL["message_id"]}}]
        run_batch(self.graph, SETTINGS, self.lock)
        self.audit.ensure_email_clear.assert_called_once_with(EMAIL["message_id"], allow_previous=True)
        self.email.assert_called_once()

    def test_completed_email_after_reset_boundary_is_processed_when_eligible(self):
        self.lock.reset_boundary.return_value = 10
        self.audit.graph.pages.return_value = [
            {"id": "11", "fields": {"Outcome": "To Be Checked", "MessageID": EMAIL["message_id"]}}]
        result = run_batch(self.graph, SETTINGS, self.lock)
        self.assertEqual(result["counts"]["email_awaiting_email_review"], 1)
        self.email.assert_called_once()

    def test_invalid_audit_id_with_reset_boundary_stops_processing(self):
        self.lock.reset_boundary.return_value = 10
        self.audit.graph.pages.return_value = [{"id": "invalid", "fields": {}}]
        with self.assertRaisesRegex(ResetError, "invalid list item ID"):
            run_batch(self.graph, SETTINGS, self.lock)
        self.document.assert_not_called()
        self.email.assert_not_called()
        self.control.finish.assert_not_called()

    def test_reset_verifies_scope_before_saving_boundary_and_finishing(self):
        self.control.claim.return_value["action"] = "reset"
        plan = {"files": {key: [] for key in WORKING_LIBRARIES},
                "folders": {key: [] for key in WORKING_LIBRARIES},
                "source": [{"id": "123"}], "messages": []}
        self.patch("inventory").return_value = plan
        apply = self.patch("apply_reset")
        apply.return_value = {"deleted": 1}
        self.audit.graph.pages.return_value = [{"id": "14", "fields": {}}]
        result = run_batch(self.graph, SETTINGS, self.lock)
        self.assertEqual(result, {"status": "reset_finished", "counts": {"deleted": 1}})
        apply.assert_called_once_with(self.graph, plan)
        self.lock.set_reset_boundary.assert_called_once_with("/audit", 14)
        self.control.finish.assert_called_once_with(self.control.claim.return_value)
        self.doc_sources.assert_not_called()

    def test_partial_reset_does_not_save_boundary_or_finish(self):
        self.control.claim.return_value["action"] = "reset"
        self.patch("inventory").return_value = {}
        self.patch("apply_reset").side_effect = ResetError("partial reset")
        with self.assertRaisesRegex(ResetError, "partial reset"):
            run_batch(self.graph, SETTINGS, self.lock)
        self.lock.set_reset_boundary.assert_not_called()
        self.control.finish.assert_not_called()

    def test_changed_final_reset_scope_does_not_save_boundary(self):
        self.control.claim.return_value["action"] = "reset"
        plan = {"files": {key: [] for key in WORKING_LIBRARIES},
                "folders": {key: [] for key in WORKING_LIBRARIES},
                "source": [{"id": "123"}], "messages": []}
        remaining = {**plan, "messages": ["new-message"]}
        self.patch("inventory").side_effect = [plan, remaining]
        self.patch("apply_reset").return_value = {"deleted": 1}
        with self.assertRaisesRegex(ResetError, "final scope changed"):
            run_batch(self.graph, SETTINGS, self.lock)
        self.lock.set_reset_boundary.assert_not_called()
        self.control.finish.assert_not_called()

    def test_unverified_boundary_does_not_finish_reset(self):
        self.control.claim.return_value["action"] = "reset"
        plan = {"files": {key: [] for key in WORKING_LIBRARIES},
                "folders": {key: [] for key in WORKING_LIBRARIES},
                "source": [{"id": "123"}], "messages": []}
        self.patch("inventory").return_value = plan
        self.patch("apply_reset").return_value = {"deleted": 1}
        self.lock.set_reset_boundary.side_effect = ResetError("boundary unverified")
        with self.assertRaisesRegex(ResetError, "boundary unverified"):
            run_batch(self.graph, SETTINGS, self.lock)
        self.control.finish.assert_not_called()

    def test_remaining_folder_does_not_finish_reset(self):
        self.control.claim.return_value["action"] = "reset"
        plan = {"files": {key: [] for key in WORKING_LIBRARIES},
                "folders": {key: [] for key in WORKING_LIBRARIES},
                "source": [], "messages": []}
        remaining = {**plan, "folders": {**plan["folders"], "processing": [{"id": "new"}]}}
        self.patch("inventory").side_effect = [plan, remaining]
        self.patch("apply_reset").return_value = {"deleted": 0, "folders_deleted": 1}
        with self.assertRaisesRegex(ResetError, "final scope changed"):
            run_batch(self.graph, SETTINGS, self.lock)
        self.lock.set_reset_boundary.assert_not_called()
        self.control.finish.assert_not_called()

    def test_missing_ai_credential_stops_before_processing(self):
        with patch.dict(os.environ, {"TEST_BATCH_AI_KEY": ""}):
            with self.assertRaisesRegex(ResetError, "credential is unavailable"):
                run_batch(self.graph, SETTINGS, self.lock)
        self.document.assert_not_called()
        self.email.assert_not_called()
        self.control.finish.assert_not_called()

    def test_duplicate_source_stops_before_processing(self):
        self.doc_sources.return_value = [DOCUMENT, DOCUMENT]
        with self.assertRaisesRegex(ResetError, "duplicate identities"):
            run_batch(self.graph, SETTINGS, self.lock)
        self.document.assert_not_called()
        self.control.finish.assert_not_called()


if __name__ == "__main__":
    unittest.main()
