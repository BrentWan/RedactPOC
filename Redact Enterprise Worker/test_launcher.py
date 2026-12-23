import json
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

import launcher_runtime
from azure.core.exceptions import HttpResponseError
from connected_sources import documents, messages
from enterprise_storage import EnterpriseStorage
from initiation_control import ControlRequestBlocked, InitiationControl
from launcher_handler import LAUNCH_RECORD, run_launcher
from launcher_runtime import LauncherRuntime, MarkerGate, build_launcher_runtime
from launcher_settings import LauncherError, load_launcher_settings
from launcher_sources import SharePointEntrySource
from run_poc import snapshot
from test_enterprise_storage import FakeContainer, FakeQueue, FakeTable
from test_initiation_control import SETTINGS, FakeGraph
from test_run_poc import FakeReader
from worker_settings import WorkerConfigurationError

NOW = datetime(2026, 12, 23, 12, 0, tzinfo=timezone.utc)
SHAREPOINT = {**SETTINGS, "email": {"shared_mailbox": "mailbox", "mail_folder_path": "Inbox/Redact Emails"}}
COLUMNS = {"redaction_processed": "Status"}
LIBRARY = {"drive_id": "drive"}


def launcher_env(**extra):
    env = {"ENTERPRISE_LAUNCHER_ENABLED": "true",
           "EnterpriseLauncherStorage__tableServiceUri": "https://fictional.table.core.windows.net",
           "EnterpriseLauncherStorage__credential": "managedidentity",
           "EnterpriseLauncherStorage__clientId": "client-1",
           "EnterpriseLauncherQueue__queueServiceUri": "https://fictional.queue.core.windows.net",
           "EnterpriseLauncherQueue__credential": "managedidentity", "EnterpriseLauncherQueue__clientId": "client-1",
           "EnterpriseLauncherSnapshots__blobServiceUri": "https://fictional.blob.core.windows.net",
           "EnterpriseLauncherSnapshots__credential": "managedidentity",
           "EnterpriseLauncherSnapshots__clientId": "client-1",
           "EnterpriseLauncherCoordination__blobServiceUri": "https://fictional.blob.core.windows.net",
           "EnterpriseLauncherCoordination__credential": "managedidentity",
           "EnterpriseLauncherCoordination__clientId": "client-1",
           "ENTERPRISE_JOBS_TABLE_NAME": "enterprisejobs", "ENTERPRISE_WORK_QUEUE_NAME": "enterprise-work",
           "ENTERPRISE_SNAPSHOT_CONTAINER_NAME": "enterprise-snapshots"}
    env.update(extra)
    return {key: value for key, value in env.items() if value is not None}


def file(name, status="not yet"):
    return {"id": name, "name": f"{name}.docx", "file": {}, "eTag": f"c-{name}"}


class DiscoveryGraph(FakeGraph):
    """Initiation item plus a fictional Main Server tree and mailbox, served by request() and pages()."""

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.mode_choices.append("Enterprise")
        self.tree = {"root": [[{"id": "sub", "name": "Sub", "folder": {}}, file("d1")], [file("d2"), file("d3")]],
                     "sub": [[file("d4"), file("d5")]]}
        self.status = {"d1": "not yet", "d2": "not yet", "d3": "Yes", "d4": "not yet", "d5": "not yet"}
        self.mail = {"root": [[{"id": "m1", "changeKey": "k1", "categories": []},
                               {"id": "m2", "changeKey": "k2", "categories": ["Redaction Processed"]}],
                              [{"id": "m3", "changeKey": "k3", "categories": ["Other"]}]],
                     "nested": [[{"id": "m4", "changeKey": "k4", "categories": []}]]}
        self.fail_snapshot_reads = False

    @staticmethod
    def _page(pages, kind, key, index):
        body = {"value": pages[index]}
        if index + 1 < len(pages):
            body["@odata.nextLink"] = f"next:{kind}:{key}:{index + 1}"
        return body

    def request(self, path, method="GET", body=None, etag=None):
        if path.startswith("next:"):
            _, kind, key, index = path.split(":")
            return self._page((self.tree if kind == "doc" else self.mail)[key], kind, key, int(index))
        if path.startswith("/drives/drive/"):
            if path.endswith("/listItem?$expand=fields"):
                name = path.split("/")[4]
                return {"id": str(int(name[1:])), "eTag": f"l-{name}", "fields": {"Status": self.status[name]}}
            key = "root" if "/root/children" in path else path.split("/")[4]
            return self._page(self.tree[key], "doc", key, 0)
        if path.startswith("/users/mailbox/"):
            if "/mailFolders/inbox" in path:
                return {"id": "inbox"}
            key = path.split("/")[4]
            return self._page(self.mail[key], "mail", key, 0)
        return super().request(path, method=method, body=body, etag=etag)

    def pages(self, path):
        if path.startswith("/drives/drive/"):
            key = "root" if "/root/children" in path else path.split("/")[4]
            return iter([item for page in self.tree[key] for item in page])
        if path.startswith("/users/mailbox/"):
            folder = path.split("/")[4]
            if path.split("/")[5].startswith("childFolders"):
                return iter({"inbox": [{"id": "root", "displayName": "Redact Emails"}],
                             "root": [{"id": "nested", "displayName": "Subfolder"}], "nested": []}[folder])
            return iter([item for page in self.mail[folder] for item in page])
        return super().pages(path)


class FakeMarker:
    def __init__(self):
        self.run = None
        self.busy = False
        self.begun = []

    def active_run(self):
        return self.run

    def begin(self, run_id, prepare):
        if self.busy:
            raise LauncherError("lock_busy")
        prepare()
        self.run = run_id
        self.begun.append(run_id)


class FakeRuntime(LauncherRuntime):
    def entry_source(self, limit):
        return SharePointEntrySource(self.graph(), self.sharepoint, LIBRARY, COLUMNS,
                                     include_email=self.settings.include_email, limit=limit)


class LauncherFixture(unittest.TestCase):
    def setUp(self):
        self.graph = DiscoveryGraph(mode="Enterprise")
        self.table, self.queue = FakeTable(), FakeQueue()
        self.container = FakeContainer()
        self.storage = EnterpriseStorage(self.table, self.queue, self.container, clock=lambda: NOW)
        self.marker = FakeMarker()
        self.builds = []
        self.reader = FakeReader

    def build(self, settings):
        self.builds.append(settings)
        return FakeRuntime(settings, self.storage, self.marker, SHAREPOINT, graph_factory=lambda: self.graph,
                           reader_factory=lambda sharepoint: self.reader())

    def tick(self, **env):
        return run_launcher(build_runtime=self.build, environ=launcher_env(**env))

    def run_to_completion(self, limit=40, **env):
        results = []
        for _ in range(limit):
            results.append(self.tick(**env))
            if results[-1]["status"] == "discovery_complete":
                return results
        self.fail("discovery did not complete")

    def job_rows(self):
        return [row for (partition, _), (row, _) in self.table.rows.items() if "kind" in row]

    def sources(self):
        return sorted((row["kind"], json.loads(row["source"]).get("list_item_id") or
                       json.loads(row["source"])["message_id"]) for row in self.job_rows())


class DisabledAndSettingsTests(LauncherFixture):
    def test_anything_but_exactly_true_does_nothing(self):
        for value in (None, "", "false", "TRUE", "True", " true", "true ", "1", "yes"):
            with self.subTest(value=value):
                self.assertEqual(self.tick(ENTERPRISE_LAUNCHER_ENABLED=value), {"status": "disabled"})
        self.assertEqual(run_launcher(build_runtime=self.build, environ={}), {"status": "disabled"})
        self.assertEqual(self.builds, [])
        self.assertEqual(self.graph.patches, [])
        self.assertEqual(self.table.rows, {})

    def test_settings_fail_closed_before_any_client(self):
        for name, value in (("EnterpriseLauncherStorage__credential", "key"),
                            ("EnterpriseLauncherQueue__queueServiceUri", "http://fictional.queue.example"),
                            ("EnterpriseLauncherSnapshots__clientId", None),
                            ("ENTERPRISE_WORK_QUEUE_NAME", None), ("ENTERPRISE_LAUNCHER_MAX_PAGES", "0"),
                            ("ENTERPRISE_LAUNCHER_MAX_PAGES", "101")):
            with self.subTest(name=name, value=value), self.assertRaises(WorkerConfigurationError):
                self.tick(**{name: value})
        self.assertEqual(self.builds, [])
        settings = load_launcher_settings(launcher_env())
        self.assertEqual((settings.max_pages, settings.include_email), (1, False))
        self.assertTrue(load_launcher_settings(launcher_env(ENTERPRISE_LAUNCHER_EMAIL_ENABLED="true")).include_email)
        self.assertFalse(load_launcher_settings(launcher_env(ENTERPRISE_LAUNCHER_EMAIL_ENABLED="TRUE")).include_email)

    def test_function_app_timer_is_every_minute_and_gated(self):
        try:
            import function_app
        except ImportError:
            self.skipTest("azure-functions is not installed")
        function = function_app.enterprise_launcher._function
        self.assertEqual(function.get_trigger().schedule, "0 * * * * *")
        with mock.patch.dict("os.environ", {}, clear=True), mock.patch.object(function_app, "_launcher_runtime") as runtime:
            function.get_user_function()(mock.Mock())
            runtime.assert_not_called()


class ClaimOwnershipTests(LauncherFixture):
    def test_only_the_launcher_can_claim_enterprise(self):
        control = InitiationControl(self.graph, SHAREPOINT)
        with self.assertRaisesRegex(ControlRequestBlocked, "not available"):
            control.claim()
        with self.assertRaisesRegex(ControlRequestBlocked, "not available"):
            control.claim(supports_test_controls=True)
        self.assertEqual((self.graph.value, self.graph.patches), ("Yes", []))
        self.assertEqual(self.tick()["status"], "discovering")
        self.assertEqual(self.graph.value, "In Process")

    def test_poc_modes_resets_and_idle_items_are_left_to_the_poc(self):
        for graph in (DiscoveryGraph(mode="Sequential"), DiscoveryGraph(mode="Parallel"),
                      DiscoveryGraph(mode="Enterprise", reset="Yes"), DiscoveryGraph(mode="Enterprise", value="No"),
                      DiscoveryGraph(mode="Enterprise", value="In Process")):
            self.graph = graph
            self.assertEqual(self.tick(), {"status": "not_requested"})
            self.assertEqual(graph.patches, [])
        self.assertEqual((self.table.rows, self.marker.begun), ({}, []))

    def test_blocked_request_is_not_claimed(self):
        self.graph.mode = "Enterprise"
        self.graph.extra_columns = [{"name": "BatchSize", "displayName": "Batch Size", "number": {}},
                                    {"name": "RetryUncertain", "displayName": "Retry Uncertain",
                                     "choice": {"choices": ["Yes", "No", "In Process"], "allowTextEntry": False}}]
        self.graph.extra_fields = {"BatchSize": 0, "RetryUncertain": "No"}
        self.assertEqual(self.tick(), {"status": "blocked"})
        self.graph.extra_fields = {"BatchSize": 3, "RetryUncertain": "Yes"}
        self.assertEqual(self.tick(), {"status": "blocked"})
        self.assertEqual((self.graph.patches, self.marker.begun, self.table.rows), ([], [], {}))


class RunLifecycleTests(LauncherFixture):
    def test_run_resumes_across_ticks_and_finishes_the_item_once(self):
        results = self.run_to_completion()
        self.assertGreater(len(results), 1)  # bounded work per tick
        self.assertEqual([r["status"] for r in results[:-1]], ["discovering"] * (len(results) - 1))
        self.assertEqual(self.sources(), [("document", 1), ("document", 2), ("document", 4), ("document", 5)])
        self.assertEqual(results[-1]["discovered"], 4)
        self.assertEqual(len(self.queue.messages), 4)
        self.assertEqual(self.graph.value, "No")
        self.assertEqual([body["StartTest"] for body, _ in self.graph.patches], ["In Process", "No"])
        run_id = self.marker.run
        self.assertEqual(self.marker.begun, [run_id])
        digest = self.storage.write_snapshot(run_id, snapshot(FakeReader())[3])
        self.assertEqual(digest, snapshot(FakeReader())[2])
        launch = self.storage.read_checkpoint(run_id, LAUNCH_RECORD).value
        self.assertTrue(launch["finished"])
        self.assertEqual(launch["snapshot_digest"], digest)
        self.assertTrue(self.storage.read_checkpoint(run_id, "discovery").value["complete"])
        self.assertEqual(self.tick(), {"status": "run_active"})

    def test_a_new_request_while_a_run_is_active_never_relaunches(self):
        self.run_to_completion()
        run_id, jobs, patches = self.marker.run, len(self.job_rows()), list(self.graph.patches)
        self.graph.value = "Yes"
        self.graph.version += 1
        for _ in range(3):
            self.assertEqual(self.tick(), {"status": "run_active"})
        self.assertEqual((self.marker.run, len(self.job_rows()), self.graph.patches, self.graph.value),
                         (run_id, jobs, patches, "Yes"))

    def test_marker_without_a_launch_record_is_foreign_and_untouched(self):
        self.marker.run = "b" * 32
        self.assertEqual(self.tick(), {"status": "foreign_run"})
        self.assertEqual((self.graph.patches, self.table.rows), ([], {}))

    def test_replayed_ticks_after_a_crash_do_not_duplicate_work(self):
        self.tick()
        with mock.patch("launcher_handler.RunCoordinator.discover", side_effect=RuntimeError("fictional")):
            with self.assertRaises(RuntimeError):
                self.tick()
        self.run_to_completion()
        self.assertEqual(len(self.job_rows()), 4)
        self.assertEqual(len(self.queue.messages), 4)

    def test_batch_size_caps_discovery_across_pages(self):
        self.graph.extra_columns = [{"name": "BatchSize", "displayName": "Batch Size", "number": {}},
                                    {"name": "RetryUncertain", "displayName": "Retry Uncertain",
                                     "choice": {"choices": ["Yes", "No", "In Process"], "allowTextEntry": False}}]
        self.graph.extra_fields = {"BatchSize": 3, "RetryUncertain": "No"}
        self.run_to_completion(ENTERPRISE_LAUNCHER_EMAIL_ENABLED="true")
        self.assertEqual(self.sources(), [("document", 1), ("document", 2), ("document", 4)])
        self.assertEqual(self.graph.value, "No")
        self.assertEqual(self.graph.extra_fields, {"BatchSize": 3, "RetryUncertain": "No"})

    def test_email_discovery_is_opt_in_and_follows_documents(self):
        self.run_to_completion(ENTERPRISE_LAUNCHER_EMAIL_ENABLED="true")
        self.assertEqual(self.sources(), [("document", 1), ("document", 2), ("document", 4), ("document", 5),
                                          ("email", "m1"), ("email", "m3"), ("email", "m4")])

    def test_larger_page_budget_finishes_in_fewer_ticks(self):
        results = self.run_to_completion(ENTERPRISE_LAUNCHER_MAX_PAGES="50")
        self.assertEqual(len(results), 1)
        self.assertEqual(results[0]["status"], "discovery_complete")

    def test_busy_lock_defers_the_request_without_writing(self):
        self.marker.busy = True
        self.assertEqual(self.tick(), {"status": "deferred"})
        self.assertEqual((self.graph.value, self.table.rows, self.queue.messages), ("Yes", {}, []))
        self.marker.busy = False
        self.assertEqual(self.tick()["status"], "discovering")


class FailClosedTests(LauncherFixture):
    def test_snapshot_failure_leaves_the_item_in_process_with_no_marker_or_jobs(self):
        class BrokenReader(FakeReader):
            def read_list(self, name):
                raise RuntimeError("fictional outage")

        self.reader = BrokenReader
        with self.assertRaises(RuntimeError):
            self.tick()
        self.assertEqual((self.graph.value, self.marker.begun, self.table.rows), ("In Process", [], {}))
        self.assertEqual(self.tick(), {"status": "not_requested"})  # never relaunches by itself

    def test_marker_failure_after_prepare_is_not_retried(self):
        with mock.patch.object(FakeMarker, "begin", side_effect=LauncherError("marker_unverified")):
            with self.assertRaises(LauncherError) as caught:
                self.tick()
        self.assertEqual(caught.exception.code, "marker_unverified")
        self.assertEqual(self.graph.value, "In Process")

    def test_invalid_source_data_stops_discovery_with_a_safe_code(self):
        self.graph.status["d2"] = "surprise"
        self.tick()
        with self.assertRaises(LauncherError) as caught:
            self.run_to_completion()
        self.assertEqual(caught.exception.code, "source_status_unsupported")
        self.assertNotIn("surprise", str(caught.exception))
        self.assertEqual(self.graph.value, "In Process")

    def test_changed_item_prevents_completion(self):
        self.tick()
        self.graph.version += 1  # someone edited the control item mid-run
        with self.assertRaises(Exception):
            self.run_to_completion()
        self.assertEqual(self.graph.value, "In Process")

    def test_rule_selected_libraries_are_refused(self):
        with mock.patch("destination_libraries.rule_library_names", return_value={"x"}):
            with self.assertRaises(LauncherError) as caught:
                self.tick()
        self.assertEqual(caught.exception.code, "rule_libraries_unsupported")
        self.assertEqual(self.marker.begun, [])


class SourceTests(unittest.TestCase):
    def collect(self, graph, **kwargs):
        source = SharePointEntrySource(graph, SHAREPOINT, LIBRARY, COLUMNS, **kwargs)
        token, entries, calls = None, [], 0
        while True:
            token = json.loads(json.dumps(token))  # the token must survive a checkpoint round trip
            page, token = source.list_page(token)
            entries += page
            calls += 1
            if token is None:
                return entries, calls

    def test_entries_match_the_existing_generators(self):
        graph = DiscoveryGraph()
        entries, _ = self.collect(graph, include_email=True)
        expected = ([{"kind": "document", "source": item} for item in documents(graph, LIBRARY, COLUMNS)]
                    + [{"kind": "email", "source": item} for item in messages(graph, SHAREPOINT)])
        self.assertEqual(entries, expected)
        self.assertEqual(len(expected), 7)

    def test_documents_only_by_default_and_tokens_are_validated(self):
        entries, _ = self.collect(DiscoveryGraph(), include_email=False)
        self.assertEqual({entry["kind"] for entry in entries}, {"document"})
        source = SharePointEntrySource(DiscoveryGraph(), SHAREPOINT, LIBRARY, COLUMNS, include_email=False)
        for token in ({}, {"phase": "x", "emitted": 0}, {"phase": "email", "emitted": 0, "folders": None,
                                                           "index": 0, "link": None},
                      {"phase": "documents", "stack": "x", "folder": None, "link": None, "emitted": 0},
                      {"phase": "documents", "stack": [], "folder": None, "link": None, "emitted": -1}):
            with self.subTest(token=token), self.assertRaises(LauncherError):
                source.list_page(token)

    def test_limit_truncates_deterministically(self):
        for limit, count in ((1, 1), (2, 2), (4, 4), (50, 7)):
            entries, _ = self.collect(DiscoveryGraph(), include_email=True, limit=limit)
            self.assertEqual(len(entries), count, limit)

    def test_shortcuts_and_malformed_items_are_rejected(self):
        for mutate in (lambda g: g.tree["root"][0].append({"id": "s", "name": "s", "remoteItem": {}}),
                       lambda g: g.tree["root"][0].append({"id": "x", "name": "x"}),
                       lambda g: g.tree["root"][0].append({"id": "", "name": "x", "file": {}, "eTag": "e"})):
            graph = DiscoveryGraph()
            mutate(graph)
            with self.assertRaises(LauncherError):
                self.collect(graph, include_email=False)


class FakeLease:
    def __init__(self, blob):
        self.blob = blob

    def release(self):
        self.blob.leased = False


class FakeCoordinationBlob:
    def __init__(self):
        self.metadata, self.leased, self.exists = {}, False, False

    def upload_blob(self, data, *, overwrite):
        self.exists = True

    def acquire_lease(self, lease_duration):
        if self.leased:
            raise HttpResponseError("lease held")
        self.leased = True
        return FakeLease(self)

    def get_blob_properties(self, lease=None):
        if not self.exists:
            error = HttpResponseError("missing")
            error.status_code = 404
            raise error
        return mock.Mock(metadata=dict(self.metadata))

    def set_blob_metadata(self, metadata, *, lease):
        self.metadata = dict(metadata)


class FakeCoordinationContainer:
    def __init__(self):
        self.blob = FakeCoordinationBlob()

    def create_container(self):
        pass

    def get_blob_client(self, name):
        return self.blob


class MarkerGateTests(unittest.TestCase):
    def setUp(self):
        self.container = FakeCoordinationContainer()
        self.gate = MarkerGate(self.container, "processing.lock")
        self.blob = self.container.blob

    def test_begin_writes_the_marker_and_keeps_the_lock(self):
        self.assertIsNone(self.gate.active_run())
        prepared = []
        self.gate.begin("c" * 32, lambda: prepared.append(self.blob.metadata.copy()))
        self.assertEqual(prepared, [{}])  # prepared before the marker exists
        self.assertEqual(self.gate.active_run(), "c" * 32)
        self.assertTrue(self.blob.leased)
        with self.assertRaises(LauncherError) as caught:
            self.gate.begin("d" * 32, lambda: None)
        self.assertEqual(caught.exception.code, "lock_busy")
        self.assertEqual(self.gate.active_run(), "c" * 32)

    def test_failed_prepare_releases_the_lock_and_writes_nothing(self):
        def broken():
            raise RuntimeError("fictional")

        with self.assertRaises(RuntimeError):
            self.gate.begin("c" * 32, broken)
        self.assertEqual((self.blob.metadata, self.blob.leased), ({}, False))

    def test_busy_lock_is_reported_before_prepare(self):
        self.blob.exists = True
        self.blob.leased = True
        prepared = []
        with self.assertRaises(LauncherError) as caught:
            self.gate.begin("c" * 32, lambda: prepared.append(1))
        self.assertEqual((caught.exception.code, prepared), ("lock_busy", []))

    def test_invalid_or_batch_markers_fail_closed(self):
        self.blob.exists = True
        for metadata, code in (({"enterprise_run_id": "nope"}, "marker_invalid"),
                               ({"batch_run_id": "a" * 32}, "batch_marker_present")):
            self.blob.metadata = metadata
            with self.assertRaises(LauncherError) as caught:
                self.gate.active_run()
            self.assertEqual(caught.exception.code, code)


class RuntimeBuildTests(unittest.TestCase):
    def build(self, settings_json):
        with tempfile.TemporaryDirectory() as directory:
            if settings_json is not None:
                (Path(directory) / "sharepoint-settings.json").write_text(json.dumps(settings_json), encoding="utf-8")
            with mock.patch.object(launcher_runtime, "_DEPLOYMENT_DIR", Path(directory)), \
                    mock.patch.object(launcher_runtime, "_credential"), mock.patch.object(launcher_runtime, "_container"), \
                    mock.patch("azure.storage.queue.QueueClient") as queue, mock.patch("azure.data.tables.TableClient"):
                runtime = build_launcher_runtime(load_launcher_settings(launcher_env()))
            return runtime, queue

    def test_refuses_missing_settings_unmanaged_auth_and_dynamic_destinations(self):
        for payload, code in ((None, "sharepoint_settings_missing"),
                              ({"auth": {"method": "client_secret"}}, "managed_identity_required"),
                              ({"auth": {"method": "managed_identity"}, "dynamic_destinations": True},
                               "dynamic_destinations_unsupported")):
            with self.subTest(code=code), self.assertRaises(LauncherError) as caught:
                self.build(payload)
            self.assertEqual(caught.exception.code, code)

    def test_queue_messages_are_base64_encoded_for_the_queue_trigger(self):
        runtime, queue = self.build({"auth": {"method": "managed_identity"}})
        self.assertEqual(type(queue.call_args.kwargs["message_encode_policy"]).__name__, "TextBase64EncodePolicy")
        self.assertIsInstance(runtime.marker, MarkerGate)


if __name__ == "__main__":
    unittest.main()
