import json
import threading
import unittest
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from unittest.mock import Mock

from azure.core.exceptions import AzureError, ResourceModifiedError

from enterprise_heartbeat import (ClaimHeartbeat, HeartbeatConfig, HeartbeatConfigError,
                                  build_lease_probe)
from enterprise_storage import (ClaimNotCurrentError, EnterpriseStorage, EnterpriseStorageError)
from enterprise_sweeper import sweep_stale_claims
from enterprise_worker import EnterpriseWorkerError, process_work_message
from enterprise_write_guard import WriteGuard
from run_poc import snapshot
from test_enterprise_recovery import PagedRows
from test_enterprise_storage import RUN, SOURCE, FakeContainer, FakeQueue, FakeTable
from test_run_poc import FakeReader

START = datetime(2026, 1, 1, tzinfo=timezone.utc)


def config(**changes):
    base = HeartbeatConfig.derive(interval_seconds=20, lease_seconds=120, max_external_write_seconds=240)
    return replace(base, **changes)


class ConfigTests(unittest.TestCase):
    def test_derived_settings_are_valid_and_tight(self):
        cfg = HeartbeatConfig.derive(interval_seconds=20, lease_seconds=120, max_external_write_seconds=240,
                                     renewal_interval_seconds=40)
        self.assertEqual((cfg.self_fence_seconds, cfg.probe_max_age_seconds, cfg.quiet_seconds),
                         (40, 90, 270))

    def test_unsafe_relationships_are_refused(self):
        for changes in ({"interval_seconds": 50},              # more than a third of the lease
                        {"self_fence_seconds": 30},            # under two intervals
                        {"self_fence_seconds": 130},           # beyond the lease
                        {"probe_max_age_seconds": 60},         # probe could call a live worker dead
                        {"probe_grace_seconds": 10},           # below the skew
                        {"quiet_seconds": 200},                # below write bound plus skew
                        {"renewal_interval_seconds": 10},      # renewal faster than heartbeat
                        {"renewal_interval_seconds": 120},     # renewal not inside the lease
                        {"lease_seconds": True}, {"interval_seconds": 0},
                        {"skew_seconds": float("nan")}):
            with self.subTest(changes=changes), self.assertRaises(HeartbeatConfigError):
                config(**changes)

    def test_write_bound_is_required(self):
        with self.assertRaises(TypeError):
            HeartbeatConfig.derive(interval_seconds=20, lease_seconds=120)


class HeartbeatBase(unittest.TestCase):
    def setUp(self):
        self.table = FakeTable()
        self.now = START
        self.store = EnterpriseStorage(self.table, FakeQueue(), FakeContainer(), clock=lambda: self.now)
        self.digest = self.store.write_snapshot(RUN, snapshot(FakeReader())[3])
        self.job_id = self.store.create_job(RUN, "document", "42", SOURCE, self.digest)
        self.coordination = Mock()

    def claim(self):
        claim = self.store.claim(RUN, self.job_id)
        return replace(claim, guard=WriteGuard(self.store, claim, self.coordination))

    def heartbeat_row(self):
        return self.table.rows[(f"heartbeat-{RUN}-{self.job_id[:2]}", self.job_id)][0]

    def job_row(self):
        return dict(self.table.rows[(f"{RUN}-{self.job_id[:2]}", self.job_id)][0])


class StorageHeartbeatTests(HeartbeatBase):
    def test_beats_are_recorded_apart_from_the_job_row(self):
        claim = self.claim()
        before = self.job_row()
        self.now += timedelta(seconds=10)
        self.store.record_heartbeat(claim, lease_seconds=120)
        self.now += timedelta(seconds=10)
        result = self.store.record_heartbeat(claim, lease_seconds=120)
        self.assertEqual(result["seq"], 2)
        self.assertEqual(self.job_row(), before)
        evidence = self.store.read_liveness_evidence(RUN, self.job_id)
        self.assertEqual(evidence["heartbeat"]["beat_at"], START + timedelta(seconds=20))
        self.assertEqual(evidence["heartbeat"]["lease_until"], START + timedelta(seconds=140))

    def test_clock_never_moves_a_heartbeat_backwards(self):
        claim = self.claim()
        self.now += timedelta(seconds=10)
        self.store.record_heartbeat(claim, lease_seconds=120)
        self.now = START
        self.store.record_heartbeat(claim, lease_seconds=120)
        self.assertEqual(self.store.read_liveness_evidence(RUN, self.job_id)["heartbeat"]["beat_at"],
                         START + timedelta(seconds=10))

    def test_fenced_out_holder_cannot_beat(self):
        claim = self.claim()
        self.store.quarantine_uncertain_claim(RUN, self.job_id)
        with self.assertRaises(ClaimNotCurrentError):
            self.store.record_heartbeat(claim, lease_seconds=120)
        self.assertNotIn((f"heartbeat-{RUN}-{self.job_id[:2]}", self.job_id), self.table.rows)

    def test_newer_fence_in_the_heartbeat_row_stops_an_older_holder(self):
        claim = self.claim()
        self.store.record_heartbeat(claim, lease_seconds=120)
        row = self.table.rows[(f"heartbeat-{RUN}-{self.job_id[:2]}", self.job_id)]
        self.table.rows[(f"heartbeat-{RUN}-{self.job_id[:2]}", self.job_id)] = (
            {**row[0], "fence": claim.fence + 1, "token": "b" * 32}, row[1] + 1)
        with self.assertRaises(ClaimNotCurrentError):
            self.store.record_heartbeat(claim, lease_seconds=120)

    def test_a_concurrent_replace_is_retried_then_fails_closed(self):
        claim = self.claim()
        self.store.record_heartbeat(claim, lease_seconds=120)
        real = self.table.update_entity
        calls = []

        def flaky(**kwargs):
            calls.append(1)
            if len(calls) < 3:
                raise ResourceModifiedError("conflict")
            return real(**kwargs)

        self.table.update_entity = flaky
        self.store.record_heartbeat(claim, lease_seconds=120)
        self.table.update_entity = Mock(side_effect=ResourceModifiedError("conflict"))
        with self.assertRaises(EnterpriseStorageError):
            self.store.record_heartbeat(claim, lease_seconds=120)

    def test_corrupt_heartbeat_row_fails_closed(self):
        claim = self.claim()
        self.store.record_heartbeat(claim, lease_seconds=120)
        key = (f"heartbeat-{RUN}-{self.job_id[:2]}", self.job_id)
        self.table.rows[key] = ({**self.table.rows[key][0], "seq": "x"}, 5)
        with self.assertRaises(EnterpriseStorageError):
            self.store.record_heartbeat(claim, lease_seconds=120)


class ClaimHeartbeatTests(HeartbeatBase):
    def test_beat_records_and_tracks_success(self):
        claim = self.claim()
        beat = ClaimHeartbeat(self.store, claim, claim.guard, config(), clock=lambda: self.now)
        self.assertTrue(beat.beat())
        self.assertEqual((beat.beats, beat.failures), (1, 0))
        self.assertEqual(self.heartbeat_row()["seq"], 1)

    def test_a_failed_beat_is_tolerated_until_the_self_fence_age(self):
        claim = self.claim()
        beat = ClaimHeartbeat(self.store, claim, claim.guard, config(), clock=lambda: self.now)
        beat.beat()
        self.store.record_heartbeat = Mock(side_effect=AzureError("down"))
        self.now += timedelta(seconds=20)
        self.assertTrue(beat.beat())
        self.assertFalse(claim.guard.tombstoned)
        self.now += timedelta(seconds=20)  # 40s without a success: the self-fence age
        self.assertFalse(beat.beat())
        self.assertTrue(claim.guard.tombstoned)
        self.assertEqual(beat.ended, "self_fenced")

    def test_a_failure_from_claim_time_counts_even_if_no_beat_ever_succeeded(self):
        claim = self.claim()
        self.store.record_heartbeat = Mock(side_effect=AzureError("down"))
        beat = ClaimHeartbeat(self.store, claim, claim.guard, config(), clock=lambda: self.now)
        beat.beat()
        self.now += timedelta(seconds=45)
        self.assertFalse(beat.beat())
        self.assertTrue(claim.guard.tombstoned)

    def test_fence_loss_tombstones_the_guard_and_stops(self):
        claim = self.claim()
        beat = ClaimHeartbeat(self.store, claim, claim.guard, config(), clock=lambda: self.now)
        self.store.quarantine_uncertain_claim(RUN, self.job_id)
        self.assertFalse(beat.beat())
        self.assertTrue(claim.guard.tombstoned)
        self.assertEqual(beat.ended, "fenced_out")

    def test_a_tombstoned_guard_stops_beating(self):
        claim = self.claim()
        beat = ClaimHeartbeat(self.store, claim, claim.guard, config(), clock=lambda: self.now)
        claim.guard.tombstone()
        self.assertFalse(beat.beat())
        self.assertNotIn((f"heartbeat-{RUN}-{self.job_id[:2]}", self.job_id), self.table.rows)

    def test_background_thread_beats_and_stops_on_exit(self):
        claim = self.claim()
        fast = config(interval_seconds=0.01, lease_seconds=0.05, self_fence_seconds=0.02,
                      probe_max_age_seconds=1, probe_grace_seconds=0.1, skew_seconds=0.1,
                      max_external_write_seconds=0.1, quiet_seconds=0.2)
        beat = ClaimHeartbeat(self.store, claim, claim.guard, fast)
        with beat:
            for _ in range(500):
                if beat.beats >= 3:
                    break
                threading.Event().wait(0.01)
        self.assertGreaterEqual(beat.beats, 3)
        count = beat.beats
        threading.Event().wait(0.05)
        self.assertEqual(beat.beats, count)

    def test_an_unvalidated_config_is_refused(self):
        claim = self.claim()
        with self.assertRaises(HeartbeatConfigError):
            ClaimHeartbeat(self.store, claim, claim.guard, {"interval_seconds": 1})


class ProbeTests(HeartbeatBase):
    def probe(self):
        return build_lease_probe(self.store, config(), now=lambda: self.now)

    def test_probe_reports_live_then_expired_from_stored_evidence(self):
        claim = self.claim()
        self.store.record_heartbeat(claim, lease_seconds=120)
        observed = {"state": "claimed"}
        self.now = START + timedelta(seconds=60)
        self.assertEqual(self.probe()(RUN, self.job_id, observed), "live")
        self.now = START + timedelta(seconds=120 + 29)
        self.assertEqual(self.probe()(RUN, self.job_id, observed), "live")  # lease plus grace
        self.now = START + timedelta(seconds=120 + 31)
        self.assertEqual(self.probe()(RUN, self.job_id, observed), "expired")

    def test_a_claim_with_no_heartbeat_uses_its_own_change_time_as_evidence(self):
        self.claim()
        self.now = START + timedelta(seconds=30)
        self.assertEqual(self.probe()(RUN, self.job_id, {"state": "claimed"}), "live")
        self.now = START + timedelta(seconds=400)
        self.assertEqual(self.probe()(RUN, self.job_id, {"state": "claimed"}), "expired")

    def test_unreadable_evidence_is_unknown_and_absent_is_never_inferred(self):
        self.claim()
        self.table.rows.pop((f"{RUN}-{self.job_id[:2]}", self.job_id))
        self.assertEqual(self.probe()(RUN, self.job_id, {"state": "claimed"}), "unknown")

    def test_sweeper_fences_a_job_only_after_heartbeats_lapse(self):
        plain = self.table.query_entities
        self.table.query_entities = lambda *a, **k: PagedRows(plain(*a, **k))
        claim = self.claim()
        self.store.record_heartbeat(claim, lease_seconds=120)
        cfg = config()
        self.now = START + timedelta(seconds=60)
        result = sweep_stale_claims(self.store, run_id=RUN, coordination=self.coordination,
                                    lease_probe=self.probe(), heartbeat_config=cfg)
        self.assertEqual(self.job_row()["state"], "claimed")
        self.assertEqual(len(result["quarantined"]), 0)
        self.now = START + timedelta(seconds=400)
        sweep_stale_claims(self.store, run_id=RUN, coordination=self.coordination,
                           lease_probe=self.probe(), heartbeat_config=cfg)
        row = self.job_row()
        self.assertEqual(row["state"], "reconciliation")
        self.assertEqual(row["quiet_until"], (self.now + timedelta(seconds=cfg.quiet_seconds)).strftime("%Y-%m-%dT%H:%M:%S.%fZ"))

    def test_sweeper_refuses_a_quiet_period_below_the_configuration(self):
        with self.assertRaises(HeartbeatConfigError):
            sweep_stale_claims(self.store, run_id=RUN, coordination=self.coordination,
                               lease_probe=self.probe(), quiet_seconds=10, heartbeat_config=config())


class WorkerHeartbeatTests(HeartbeatBase):
    def message(self):
        return json.dumps({"run_id": RUN, "job_id": self.job_id})

    def test_worker_beats_during_processing_and_guard_ends_after(self):
        seen = {}

        def document(claim, rules, lists):
            seen["beat"] = dict(self.heartbeat_row())
            seen["guard"] = claim.guard
            return {"status": "success", "run_reference": f"E{RUN}_{claim.job_id}"}

        cfg = config(interval_seconds=3600, lease_seconds=3 * 3600, self_fence_seconds=7200,
                     probe_max_age_seconds=4 * 3600, probe_grace_seconds=30, skew_seconds=30,
                     max_external_write_seconds=60, quiet_seconds=90)
        result = process_work_message(self.store, self.message(), coordination=self.coordination,
                                      process_document=document, process_email=Mock(), heartbeat=cfg)
        self.assertEqual(result["status"], "completed")
        self.assertEqual(seen["beat"]["seq"], 1)
        self.assertTrue(seen["guard"].tombstoned)

    def test_worker_refuses_an_unvalidated_heartbeat_before_claiming(self):
        with self.assertRaises(EnterpriseWorkerError):
            process_work_message(self.store, self.message(), coordination=self.coordination,
                                 process_document=Mock(), process_email=Mock(), heartbeat={"x": 1})
        self.assertEqual(self.job_row()["state"], "pending")


if __name__ == "__main__":
    unittest.main()
