import json
import unittest
from datetime import datetime, timezone
from unittest import mock

import worker_handler
from enterprise_heartbeat import HeartbeatConfig
from enterprise_storage import EnterpriseStorage, EnterpriseStorageError
from enterprise_worker import EnterpriseWorkerError
from run_poc import snapshot
from test_enterprise_storage import RUN, SOURCE, FakeContainer, FakeQueue, FakeTable
from test_run_poc import FakeReader
from worker_handler import InvalidWorkMessageError, WorkerDisabledError, handle_work_message, run_sweeper
from worker_runtime import MarkerCoordination, RuntimeCache, WorkerRuntime
from worker_settings import (MAX_MESSAGE_CHARS, WorkerConfigurationError, load_storage_settings,
                             load_worker_settings)

NOW = datetime(2026, 12, 23, 12, 0, tzinfo=timezone.utc)


def valid_env(**extra):
    env = {"ENTERPRISE_WORKER_ENABLED": "true",
           "EnterpriseStorage__tableServiceUri": "https://fictional.table.core.windows.net",
           "EnterpriseStorage__credential": "managedidentity", "EnterpriseStorage__clientId": "client-1",
           "ENTERPRISE_JOBS_TABLE_NAME": "enterprisejobs",
           "EnterpriseSnapshots__blobServiceUri": "https://fictional.blob.core.windows.net",
           "EnterpriseSnapshots__credential": "managedidentity", "EnterpriseSnapshots__clientId": "client-1",
           "ENTERPRISE_SNAPSHOT_CONTAINER_NAME": "snapshots",
           "EnterpriseCoordination__blobServiceUri": "https://fictional.blob.core.windows.net",
           "EnterpriseCoordination__credential": "managedidentity",
           "EnterpriseCoordination__clientId": "client-1",
           "ENTERPRISE_HEARTBEAT_INTERVAL_SECONDS": "20", "ENTERPRISE_HEARTBEAT_LEASE_SECONDS": "120",
           "ENTERPRISE_MAX_EXTERNAL_WRITE_SECONDS": "240", "APRYSE_LICENSE_KEY": "fictional-license"}
    env.update(extra)
    return {key: value for key, value in env.items() if value is not None}


class Fixture(unittest.TestCase):
    def setUp(self):
        self.table = FakeTable()
        self.storage = EnterpriseStorage(self.table, FakeQueue(), FakeContainer(), clock=lambda: NOW)
        self.digest = self.storage.write_snapshot(RUN, snapshot(FakeReader())[3])
        self.coordination = mock.Mock()
        self.document, self.email = mock.Mock(), mock.Mock()
        self.build = mock.Mock(side_effect=lambda settings: WorkerRuntime(
            self.storage, self.coordination, self.document, self.email,
            HeartbeatConfig.derive(interval_seconds=20, lease_seconds=120, max_external_write_seconds=240)))

    def job(self):
        job_id = self.storage.create_job(RUN, "document", "42", SOURCE, self.digest)
        return job_id, json.dumps({"run_id": RUN, "job_id": job_id})

    def row(self, job_id):
        return self.table.rows[(f"{RUN}-{job_id[:2]}", job_id)][0]

    def assertNothingHappened(self):
        self.build.assert_not_called()
        self.document.assert_not_called()
        self.email.assert_not_called()


class DisabledByDefaultTests(Fixture):
    def test_anything_but_exactly_true_does_nothing(self):
        _, message = self.job()
        for value in (None, "", "false", "TRUE", "True", " true", "true ", "1", "yes", "enabled"):
            with self.subTest(value=value):
                env = valid_env(ENTERPRISE_WORKER_ENABLED=value)
                with self.assertRaises(WorkerDisabledError):
                    handle_work_message(message, build_runtime=self.build, environ=env)
        with self.assertRaises(WorkerDisabledError):
            handle_work_message(message, build_runtime=self.build, environ={})
        self.assertNothingHappened()
        self.assertEqual(self.row(json.loads(message)["job_id"])["state"], "pending")

    def test_disabled_gate_precedes_message_validation(self):
        with self.assertRaises(WorkerDisabledError):
            handle_work_message("not json", build_runtime=self.build, environ={})

    def test_sweeper_disabled_by_default(self):
        for env in ({}, valid_env(ENTERPRISE_SWEEPER_ENABLED="TRUE"), valid_env(ENTERPRISE_SWEEPER_ENABLED="1")):
            self.assertEqual(run_sweeper(build_runtime=self.build, environ=env), {"status": "disabled"})
        self.build.assert_not_called()

    def test_function_app_entry_points_are_gated(self):
        try:
            import azure.functions as func
            import function_app
        except ImportError:
            self.skipTest("azure-functions is not installed")
        message = func.QueueMessage(id="m1", body=b"anything")
        queue_function = function_app.enterprise_work._function.get_user_function()
        with mock.patch.dict("os.environ", {}, clear=True), \
                mock.patch.object(function_app, "_worker_runtime") as runtime:
            with self.assertRaises(WorkerDisabledError):
                queue_function(message)
            function_app.enterprise_sweeper._function.get_user_function()(mock.Mock())
            runtime.assert_not_called()
        bindings = {binding.name: binding for binding in function_app.enterprise_work._function.get_bindings()}
        trigger = bindings["message"]
        self.assertEqual(trigger.connection, "EnterpriseQueue")
        self.assertEqual(trigger.queue_name, "%ENTERPRISE_WORK_QUEUE_NAME%")


class MessageValidationTests(Fixture):
    def test_invalid_messages_are_never_processed(self):
        _, valid = self.job()
        job_id = json.loads(valid)["job_id"]
        bad = ("", "   ", "not json", "[]", "null", json.dumps({"run_id": RUN}),
               json.dumps({"run_id": RUN, "job_id": job_id, "extra": 1}),
               '{"run_id": "%s", "run_id": "%s", "job_id": "%s"}' % (RUN, RUN, job_id),
               json.dumps({"run_id": "A" * 32, "job_id": job_id}),
               json.dumps({"run_id": RUN, "job_id": "z"}),
               json.dumps({"run_id": RUN, "job_id": job_id, "pad": "x" * MAX_MESSAGE_CHARS}),
               b"\xff\xfe", b"x" * (MAX_MESSAGE_CHARS * 4 + 1), None, 42)
        for body in bad:
            with self.subTest(body=str(body)[:30]):
                with self.assertRaises(InvalidWorkMessageError):
                    handle_work_message(body, build_runtime=self.build, environ=valid_env())
        self.assertNothingHappened()
        self.assertEqual(self.row(job_id)["state"], "pending")

    def test_bytes_body_is_accepted(self):
        job_id, message = self.job()
        self.document.return_value = {"status": "success", "run_reference": f"E{RUN}_{job_id}"}
        result = handle_work_message(message.encode(), build_runtime=self.build, environ=valid_env())
        self.assertEqual(result["status"], "completed")


class SettingsTests(Fixture):
    def test_incomplete_or_unsafe_settings_fail_before_building_anything(self):
        _, message = self.job()
        cases = {"missing table uri": {"EnterpriseStorage__tableServiceUri": None},
                 "plain http": {"EnterpriseStorage__tableServiceUri": "http://fictional.table.core.windows.net"},
                 "key credential": {"EnterpriseStorage__credential": "key"},
                 "no client id": {"EnterpriseSnapshots__clientId": None},
                 "no jobs table": {"ENTERPRISE_JOBS_TABLE_NAME": None},
                 "no snapshots": {"ENTERPRISE_SNAPSHOT_CONTAINER_NAME": " "},
                 "no coordination": {"EnterpriseCoordination__blobServiceUri": None},
                 "no heartbeat": {"ENTERPRISE_HEARTBEAT_INTERVAL_SECONDS": None},
                 "bad heartbeat": {"ENTERPRISE_HEARTBEAT_INTERVAL_SECONDS": "100"},
                 "non numeric": {"ENTERPRISE_MAX_EXTERNAL_WRITE_SECONDS": "soon"},
                 "no apryse license": {"APRYSE_LICENSE_KEY": None}}
        for name, change in cases.items():
            with self.subTest(name):
                with self.assertRaises(WorkerConfigurationError):
                    handle_work_message(message, build_runtime=self.build, environ=valid_env(**change))
        self.assertNothingHappened()

    def test_valid_settings_load_and_errors_do_not_echo_values(self):
        settings = load_worker_settings(valid_env())
        self.assertEqual(settings.storage.table_name, "enterprisejobs")
        self.assertEqual(settings.storage.coordination_container, "redactit-coordination")
        with self.assertRaises(WorkerConfigurationError) as caught:
            load_storage_settings(valid_env(EnterpriseStorage__credential="super-secret-value"))
        self.assertNotIn("super-secret-value", str(caught.exception))


class EnabledPathTests(Fixture):
    def test_processes_exactly_once_with_claim_fence_and_guard(self):
        job_id, message = self.job()
        seen = {}

        def process(claim, rules, lists):
            claim.guard.check()  # the fence is still current while processing
            seen.update(claim=claim, row_state=self.row(job_id)["state"])
            return {"status": "success", "run_reference": f"E{RUN}_{job_id}"}

        self.document.side_effect = process
        result = handle_work_message(message, build_runtime=self.build, environ=valid_env())
        self.assertEqual(result["status"], "completed")
        self.document.assert_called_once()
        self.email.assert_not_called()
        claim = seen["claim"]
        self.assertEqual((claim.run_id, claim.job_id, claim.fence, claim.kind), (RUN, job_id, 1, "document"))
        self.assertEqual(seen["row_state"], "claimed")
        self.assertTrue(claim.guard.tombstoned)  # no effect is possible after the invocation
        self.assertEqual(self.row(job_id)["state"], "completed")
        self.coordination.verify_enterprise_worker.assert_called_with(RUN)

    def test_redelivery_of_a_settled_job_is_acknowledged_without_processing(self):
        job_id, message = self.job()
        self.document.return_value = {"status": "success", "run_reference": f"E{RUN}_{job_id}"}
        handle_work_message(message, build_runtime=self.build, environ=valid_env())
        again = handle_work_message(message, build_runtime=self.build, environ=valid_env())
        self.assertEqual(again, {"status": "duplicate_settled"})
        self.document.assert_called_once()

    def test_message_for_a_job_held_by_another_claim_is_retained(self):
        job_id, message = self.job()
        self.storage.claim(RUN, job_id)  # another holder, not proven stopped
        with self.assertRaises(EnterpriseStorageError):
            handle_work_message(message, build_runtime=self.build, environ=valid_env())
        self.document.assert_not_called()
        self.assertEqual(self.row(job_id)["state"], "claimed")

    def test_processor_failure_quarantines_and_leaves_the_message_for_retry(self):
        job_id, message = self.job()
        holder = {}

        def fail(claim, rules, lists):
            holder["guard"] = claim.guard
            raise RuntimeError("fictional failure")

        self.document.side_effect = fail
        with self.assertRaises(RuntimeError):
            handle_work_message(message, build_runtime=self.build, environ=valid_env())
        self.assertEqual(self.row(job_id)["state"], "reconciliation")
        self.assertTrue(holder["guard"].tombstoned)
        with self.assertRaises(EnterpriseStorageError):  # the retry cannot claim or ack a quarantined job
            handle_work_message(message, build_runtime=self.build, environ=valid_env())
        self.document.assert_called_once()

    def test_unauthorised_run_marker_blocks_processing(self):
        _, message = self.job()
        self.coordination.verify_enterprise_worker.side_effect = EnterpriseWorkerError("not authorised")
        with self.assertRaises(EnterpriseWorkerError):
            handle_work_message(message, build_runtime=self.build, environ=valid_env())
        self.document.assert_not_called()

    def test_result_that_cannot_be_verified_is_not_acknowledged(self):
        job_id, message = self.job()
        self.document.return_value = {"status": "success", "run_reference": f"E{RUN}_{job_id}"}
        with mock.patch.object(self.storage, "verify_finished", side_effect=EnterpriseStorageError("x")):
            with self.assertRaises(EnterpriseStorageError):
                handle_work_message(message, build_runtime=self.build, environ=valid_env())


class SweeperTests(Fixture):
    def env(self, **extra):
        return valid_env(**{"ENTERPRISE_SWEEPER_ENABLED": "true", "ENTERPRISE_SWEEPER_RUN_ID": RUN, **extra})

    def test_enabled_sweeper_uses_configured_run_and_heartbeat(self):
        sweep = mock.Mock(return_value={"quarantined": [], "skipped": [], "failed": [], "complete": True})
        runtime = mock.Mock(return_value=(self.storage, self.coordination))
        with mock.patch.object(worker_handler, "sweep_stale_claims", sweep):
            run_sweeper(build_runtime=runtime, environ=self.env())
        kwargs = sweep.call_args.kwargs
        self.assertEqual(kwargs["run_id"], RUN)
        self.assertIs(kwargs["coordination"], self.coordination)
        self.assertEqual(kwargs["heartbeat_config"].interval_seconds, 20)

    def test_invalid_run_id_or_settings_fail_closed(self):
        for change in ({"ENTERPRISE_SWEEPER_RUN_ID": "ABC"}, {"ENTERPRISE_SWEEPER_RUN_ID": None},
                       {"EnterpriseStorage__credential": "key"}):
            with self.subTest(change=change), self.assertRaises(WorkerConfigurationError):
                run_sweeper(build_runtime=self.build, environ=self.env(**change))
        self.build.assert_not_called()

    def test_sweeper_quarantines_nothing_for_a_pending_job(self):
        job_id, _ = self.job()
        result = run_sweeper(build_runtime=lambda settings: (self.storage, self.coordination),
                             environ=self.env())
        self.assertEqual(result["quarantined"], [])
        self.assertEqual(self.row(job_id)["state"], "pending")


class RuntimeTests(unittest.TestCase):
    def test_cache_reuses_then_rebuilds_and_never_serves_stale_after_failure(self):
        now, builds = [0], []
        cache = RuntimeCache(clock=lambda: now[0], max_age=100)

        def factory():
            builds.append(1)
            return len(builds)

        self.assertEqual((cache.get(factory), cache.get(factory)), (1, 1))
        now[0] = 100
        self.assertEqual(cache.get(factory), 2)
        now[0] = 300

        def failing():
            raise RuntimeError("fictional")

        with self.assertRaises(RuntimeError):
            cache.get(failing)
        self.assertEqual(cache.get(factory), 3)

    def test_marker_coordination_is_read_only_and_exact(self):
        def blob(metadata):
            return mock.Mock(get_blob_properties=mock.Mock(return_value=mock.Mock(metadata=metadata)))

        MarkerCoordination(blob({"enterprise_run_id": RUN})).verify_enterprise_worker(RUN)
        for metadata in ({}, None, {"enterprise_run_id": "b" * 32},
                         {"enterprise_run_id": RUN, "batch_run_id": "x"}):
            with self.subTest(metadata=metadata), self.assertRaises(EnterpriseWorkerError):
                MarkerCoordination(blob(metadata)).verify_enterprise_worker(RUN)
        client = blob({"enterprise_run_id": RUN})
        MarkerCoordination(client).verify_enterprise_worker(RUN)
        self.assertEqual([call[0] for call in client.method_calls], ["get_blob_properties"])


if __name__ == "__main__":
    unittest.main()
