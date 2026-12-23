import json
import unittest
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import Mock

from enterprise_storage import EnterpriseStorage, EnterpriseStorageError, ReconciliationEvidence
from enterprise_sweeper import sweep_stale_claims
from enterprise_verifier import DestinationVerifier
from enterprise_worker import process_work_message, reconcile_job
from enterprise_write_guard import (FencedOutError, GuardedCopyApi, GuardedGraph, GuardedUploader,
                                    WriteGuard)
from run_poc import snapshot
from test_enterprise_recovery import PagedRows
from test_enterprise_storage import RUN, SOURCE, FakeContainer, FakeQueue, FakeTable
from test_run_poc import FakeReader

QUIET = 300


class FakeDestination:
    """Fictional SharePoint-like destination: create-if-not-exists by deterministic name."""

    def __init__(self):
        self.items = {}
        self.conflicts = 0

    def request(self, path, method="GET", body=None, etag=None):
        if method == "GET":
            return {"value": list(self.items)}
        if path in self.items:
            self.conflicts += 1
            raise FileExistsError("HTTP 409 name already exists")
        self.items[path] = body
        return {"id": path}


class WriteGuardTests(unittest.TestCase):
    def setUp(self):
        self.table = FakeTable()
        plain = self.table.query_entities
        self.table.query_entities = lambda *args, **kwargs: PagedRows(plain(*args, **kwargs))
        self.now = datetime(2026, 1, 1, tzinfo=timezone.utc)
        self.store = EnterpriseStorage(self.table, FakeQueue(), FakeContainer(), clock=lambda: self.now)
        digest = self.store.write_snapshot(RUN, snapshot(FakeReader())[3])
        self.job_id = self.store.create_job(RUN, "document", "42", SOURCE, digest)
        self.content = json.dumps({"run_id": RUN, "job_id": self.job_id})
        self.coordination = Mock()
        self.destination = FakeDestination()
        self.reference = f"E{RUN}_{self.job_id}"
        # Deterministic from run reference + job; never from the fence.
        self.output = f"/library/{self.reference}.docx"

    def row(self):
        return self.table.rows[(f"{RUN}-{self.job_id[:2]}", self.job_id)][0]

    def run_worker(self, processor):
        return process_work_message(self.store, self.content, coordination=self.coordination,
                                    process_document=processor, process_email=Mock())

    def fence_out(self):
        return sweep_stale_claims(self.store, run_id=RUN, coordination=self.coordination,
                                  lease_probe=lambda *args: "expired", quiet_seconds=QUIET)

    def success(self):
        return {"status": "success", "run_reference": self.reference}

    def verifier(self, probe="expired", with_signals=True):
        def outputs(reference, source):
            return {"complete": True, "items": [{"id": path, "complete": True}
                                                for path in self.destination.items]}

        audit = {"complete": True, "items": (
            [{"status": "success", "final": True}] if self.destination.items else [])}
        kwargs = {"holder_probe": lambda *args: probe, "now": lambda: self.now} if with_signals else {}
        return DestinationVerifier(
            self.store, audit=SimpleNamespace(find_records=lambda ref: audit),
            sharepoint=SimpleNamespace(find_outputs=outputs),
            mailbox=SimpleNamespace(find_effects=lambda ref, source: {"complete": True, "items": []}),
            **kwargs)

    def reconcile(self, verifier):
        return reconcile_job(self.store, run_id=RUN, job_id=self.job_id,
                             coordination=self.coordination, verifier=verifier)

    def test_stalled_worker_fenced_before_its_write_is_refused_and_job_runs_once(self):
        def stalled(claim, rules, lists):
            self.fence_out()  # the sweeper fences this holder while it is stalled
            GuardedGraph(self.destination, claim.guard).request(self.output, method="POST", body="late")
            return self.success()

        with self.assertRaises(ExceptionGroup):
            self.run_worker(stalled)
        self.assertEqual(self.destination.items, {})
        self.assertEqual(self.row()["state"], "reconciliation")
        self.now += timedelta(seconds=QUIET + 1)
        self.assertEqual(self.reconcile(self.verifier()), {"status": "pending"})

        def second(claim, rules, lists):
            GuardedGraph(self.destination, claim.guard).request(self.output, method="POST", body="ok")
            return self.success()

        self.assertEqual(self.run_worker(second)["status"], "completed")
        self.assertEqual(list(self.destination.items), [self.output])

    def test_late_write_after_the_check_is_seen_by_the_verifier_so_no_second_effect(self):
        def stalled(claim, rules, lists):
            claim.guard.check()  # passes; the holder then stalls before the destination applies it
            self.fence_out()
            self.destination.request(self.output, method="POST", body="late")
            return self.success()

        with self.assertRaises(EnterpriseStorageError):
            self.run_worker(stalled)
        self.now += timedelta(seconds=QUIET + 1)
        self.assertEqual(self.reconcile(self.verifier()), {"status": "completed"})
        self.assertEqual(list(self.destination.items), [self.output])
        self.assertIsNone(self.store.claim(RUN, self.job_id))

    def test_second_writer_after_a_late_write_converges_on_the_same_name(self):
        self.destination.request(self.output, method="POST", body="first")
        uploader = GuardedUploader(Mock(upload=lambda *a: self.destination.request(
            self.output, method="POST", body="second")), Mock())
        with self.assertRaises(FileExistsError):
            uploader.upload("drive", "parent", "name", b"x")
        self.assertEqual((len(self.destination.items), self.destination.conflicts), (1, 1))

    def test_absent_is_insufficient_before_the_quiet_period_or_without_a_stop_signal(self):
        self.store.claim(RUN, self.job_id)
        self.fence_out()
        self.assertEqual(self.verifier().verify(RUN, self.job_id).destination, "indeterminate")  # too early
        with self.assertRaises(EnterpriseStorageError):  # storage refuses even forged absent evidence
            self.store.resolve_reconciliation(ReconciliationEvidence(
                RUN, self.job_id, self.row().get("intent_id", ""), self.row()["fence"], "absent", None, "x"))
        self.now += timedelta(seconds=QUIET + 1)
        for name, verifier in {"holder still live": self.verifier(probe="live"),
                               "stop signal unknown": self.verifier(probe="unknown"),
                               "no probe or clock": self.verifier(with_signals=False)}.items():
            with self.subTest(name):
                self.assertEqual(verifier.verify(RUN, self.job_id).destination, "indeterminate")
        self.assertEqual(self.verifier().verify(RUN, self.job_id).destination, "absent")

    def test_sweep_without_quiet_period_cannot_be_released_by_absence(self):
        self.store.claim(RUN, self.job_id)
        sweep_stale_claims(self.store, run_id=RUN, coordination=self.coordination,
                           lease_probe=lambda *args: "expired")
        self.now += timedelta(days=1)
        self.assertEqual(self.verifier().verify(RUN, self.job_id).destination, "indeterminate")

    def test_self_quarantined_failure_does_not_need_a_quiet_period(self):
        def failing(claim, rules, lists):
            raise RuntimeError("fictional processor failure")

        with self.assertRaises(RuntimeError):
            self.run_worker(failing)
        self.assertEqual(self.verifier().verify(RUN, self.job_id).destination, "absent")

    def test_guard_refuses_writes_after_fence_failure_tombstone_or_finish(self):
        captured = []

        def processor(claim, rules, lists):
            captured.append(claim.guard)
            claim.guard.check()
            return self.success()

        self.run_worker(processor)
        with self.assertRaises(FencedOutError):
            captured[0].check()
        guard = WriteGuard(self.store, SimpleNamespace(run_id=RUN, job_id=self.job_id, token="x", fence=1))
        with self.assertRaises(FencedOutError):
            guard.check()
        self.assertTrue(guard.tombstoned)

    def test_guarded_graph_checks_only_writes_and_wrappers_check_first(self):
        guard = Mock()
        graph = GuardedGraph(self.destination, guard)
        graph.request("/x")
        guard.check.assert_not_called()
        graph.request("/x", method="PATCH", body={})
        self.assertEqual(guard.check.call_count, 1)
        guard.check.side_effect = FencedOutError("fenced")
        inner = Mock()
        with self.assertRaises(FencedOutError):
            GuardedCopyApi(inner, guard).start("a")
        with self.assertRaises(FencedOutError):
            GuardedUploader(inner, guard).upload("a")
        inner.start.assert_not_called()
        inner.upload.assert_not_called()


if __name__ == "__main__":
    unittest.main()
