import subprocess
import sys
import tempfile
import unittest
import builtins
from contextlib import nullcontext, redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
from unittest.mock import Mock, patch

from audit_log import AuditError
from reset_poc import ResetError
from run_document import LocalRunLock, find_source, main, process_document_chain
from test_run_poc import LISTS, RULES
from test_stage_documents import SOURCE


class DocumentRunTests(unittest.TestCase):
    def test_chain_only_advances_staged_and_queued_documents(self):
        graph, copy_api, downloader, uploader, audit = (Mock() for _ in range(5))
        args = (graph, copy_api, downloader, uploader, audit, "site", {}, {}, {}, {}, RULES, LISTS, SOURCE, {})
        staged = {"status": "staged", "drive_item_id": "working"}
        queued = {"status": "queued_for_ai", "audit_item_id": "audit", "run_reference": "04122026_1301_1"}
        with patch("run_document.stage_document", return_value={"status": "stopped"}) as stage, \
             patch("run_document.queue_ai_document", return_value=queued) as queue, \
             patch("run_document.process_ai_document", return_value={"status": "awaiting_final_verification"}) as ai:
            self.assertEqual(process_document_chain(*args)["status"], "stopped")
            queue.assert_not_called()
            ai.assert_not_called()
            stage.return_value = staged
            queue.return_value = {"status": "uncertain"}
            self.assertEqual(process_document_chain(*args)["status"], "uncertain")
            ai.assert_not_called()
            queue.return_value = queued
            result = process_document_chain(*args)
            self.assertEqual(result["status"], "awaiting_final_verification")
            self.assertEqual(result["run_reference"], queued["run_reference"])
            self.assertEqual(result["audit_item_id"], "audit")
            self.assertIsNone(ai.call_args.kwargs["label_policy"])
            args[9]["label_policy"] = {"required": False}
            process_document_chain(*args)
            self.assertEqual(ai.call_args.kwargs["label_policy"], {"required": False})

    def test_source_selection_requires_exact_unique_id(self):
        with patch("run_document.documents", return_value=iter([SOURCE])):
            self.assertEqual(find_source(None, {}, {}, 42), SOURCE)
        with patch("run_document.documents", return_value=iter([SOURCE, SOURCE])):
            with self.assertRaisesRegex(ResetError, "ambiguous"):
                find_source(None, {}, {}, 42)
        with patch("run_document.documents", return_value=iter([])):
            with self.assertRaisesRegex(ResetError, "not marked"):
                find_source(None, {}, {}, 42)

    def test_preview_has_no_processing_or_confirmation(self):
        settings = {"auth": {}, "site_url": "https://example.invalid"}
        output = StringIO()
        with patch("run_document.load_env_file"), \
             patch("run_document.load_settings", return_value=settings), \
             patch("run_document.get_token", return_value="token"), \
             patch("run_document.Graph"), \
             patch("run_document.resolve_libraries", return_value=("site", {"main_server": {}})), \
             patch("run_document.find_columns", return_value={}), \
             patch("run_document.working_columns", return_value={}), \
             patch("run_document.existing_copies", return_value=({}, {})), \
             patch("run_document.find_source", return_value=SOURCE), \
             patch("run_document.Reader"), \
             patch("run_document.snapshot", return_value=(RULES, LISTS, "digest", {})), \
             patch("run_document.pricing_for"), \
             patch("run_document.AuditLog") as audit, \
             patch("run_document.process_document_chain") as chain, \
             patch("builtins.input") as confirmation, \
             patch("run_document.LocalRunLock") as lock, \
             redirect_stdout(output):
            self.assertEqual(main(["--source-id", "42"]), 0)
        chain.assert_not_called()
        confirmation.assert_not_called()
        lock.assert_not_called()
        audit.return_value.ensure_document_clear.assert_called_once_with(42)
        self.assertIn("Preview only", output.getvalue())

    def test_preview_stops_on_unresolved_audit_before_confirmation_or_processing(self):
        settings = {"auth": {}, "site_url": "https://example.invalid"}
        output = StringIO()
        with patch("run_document.load_env_file"), \
             patch("run_document.load_settings", return_value=settings), \
             patch("run_document.get_token", return_value="token"), \
             patch("run_document.Graph"), \
             patch("run_document.resolve_libraries", return_value=("site", {"main_server": {}})), \
             patch("run_document.find_columns", return_value={}), \
             patch("run_document.working_columns", return_value={}), \
             patch("run_document.existing_copies", return_value=({}, {})), \
             patch("run_document.find_source", return_value=SOURCE), \
             patch("run_document.Reader"), \
             patch("run_document.snapshot", return_value=(RULES, LISTS, "digest", {})), \
             patch("run_document.pricing_for"), \
             patch("run_document.AuditLog") as audit, \
             patch("run_document.process_document_chain") as chain, \
             patch("builtins.input") as confirmation, \
             redirect_stderr(output):
            audit.return_value.ensure_document_clear.side_effect = AuditError("reconcile audit item")
            self.assertEqual(main(["--source-id", "42"]), 2)
        chain.assert_not_called()
        confirmation.assert_not_called()
        self.assertIn("reconcile audit item", output.getvalue())

    def test_local_lock_prevents_another_process_and_releases(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "run.lock"
            program = (
                "import sys\n"
                "from pathlib import Path\n"
                "from run_document import LocalRunLock\n"
                "with LocalRunLock(Path(sys.argv[1])):\n"
                " print('locked', flush=True)\n"
                " input()\n"
            )
            child = subprocess.Popen([sys.executable, "-B", "-c", program, str(path)],
                                     stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                     stderr=subprocess.PIPE, text=True)
            try:
                self.assertEqual(child.stdout.readline().strip(), "locked")
                with self.assertRaisesRegex(ResetError, "holds the processing lock"):
                    with LocalRunLock(path):
                        pass
            finally:
                child.communicate(input="\n", timeout=10)
            self.assertEqual(child.returncode, 0)
            with LocalRunLock(path):
                pass

    def test_local_lock_fails_closed_when_windows_lock_is_unavailable(self):
        real_import = builtins.__import__

        def non_windows_import(name, *args, **kwargs):
            if name == "msvcrt":
                raise ImportError("not available")
            return real_import(name, *args, **kwargs)

        with patch("builtins.__import__", side_effect=non_windows_import):
            with self.assertRaisesRegex(ResetError, "distributed lock"):
                with LocalRunLock():
                    self.fail("Lock must not be bypassed")

    def test_invalid_source_id_fails_without_connecting(self):
        with patch("run_document.load_settings") as load, redirect_stderr(StringIO()):
            with self.assertRaises(SystemExit):
                main(["--source-id", "0"])
        load.assert_not_called()

    def test_apply_requires_confirmation_and_reports_pending(self):
        settings = {"auth": {}, "site_url": "https://example.invalid"}
        output = StringIO()
        with patch("run_document.load_env_file"), \
             patch("run_document.load_settings", return_value=settings), \
             patch("run_document.LocalRunLock", side_effect=nullcontext), \
             patch("run_document.get_token", return_value="token"), \
             patch("run_document.Graph"), \
             patch("run_document.resolve_libraries", return_value=("site", {"main_server": {}})), \
             patch("run_document.find_columns", return_value={}), \
             patch("run_document.working_columns", return_value={}), \
             patch("run_document.existing_copies", return_value=({}, {})), \
             patch("run_document.find_source", return_value=SOURCE), \
             patch("run_document.Reader"), \
             patch("run_document.snapshot", return_value=(RULES, LISTS, "digest", {})), \
             patch("run_document.pricing_for"), \
             patch("run_document.AuditLog"), \
             patch("run_document.CopyApi"), \
             patch("run_document.WorkingDownload"), \
             patch("run_document.NewFileUpload"), \
             patch("run_document.process_document_chain", return_value={
                 "status": "awaiting_label_policy", "run_reference": "04122026_1301_1"}) as chain, \
             patch("builtins.input", side_effect=["NO", "PROCESS"]), \
             redirect_stdout(output):
            self.assertEqual(main(["--source-id", "42", "--apply"]), 1)
            chain.assert_not_called()
            self.assertEqual(main(["--source-id", "42", "--apply"]), 1)
            chain.assert_called_once()
        self.assertIn("04122026_1301_1", output.getvalue())
        self.assertIn("Processing remains pending", output.getvalue())


if __name__ == "__main__":
    unittest.main()
