import json
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import parse_qs, urlsplit
from unittest.mock import Mock, patch
from types import SimpleNamespace

from azure.core import MatchConditions
from azure.core.credentials import AzureSasCredential
from azure.core.exceptions import AzureError, ResourceExistsError, ResourceModifiedError, ResourceNotFoundError
from azure.core.paging import ItemPaged
from azure.data.tables import TableClient, TableEntity, UpdateMode

from enterprise_admission import EnterpriseAdmission as _Admission, EnterpriseAdmissionError
from enterprise_workload_policy import (
    AuthorizedOperator, AuthorizedWorkload, EnterpriseOperatorPolicy, EnterpriseWorkloadPolicy,
    EnterpriseWorkloadPolicyError, require_role_separation)
from cloud_lock import CloudRunLock
from reset_poc import ResetError
from test_enterprise_storage import FakeTable, FakeTableResponse, FakeTableTransport, RUN


WORKER = "b" * 32
OTHER_RUN = "e" * 32
ASSIGNED = (WORKER, "c" * 32, "d" * 32)
TENANT = "3f2a9c1e-7b44-4d0a-9e15-6c8d2f1b0a73"
AUDIENCE = "5c4b3a29-1807-4f6e-9d5c-4b3a29180716"
ISSUER = "https://login.example.invalid/fictional/v2.0"
WORKER_SETTINGS = dict(tenant_id=TENANT, principal_id="a1b2c3d4-1111-4222-8333-444455556666",
                       client_id="9e8d7c6b-5a49-4b38-8c27-1d0e9f8a7b65", audience=AUDIENCE,
                       issuer=ISSUER, role="Worker.Admit")
OPERATOR_SETTINGS = dict(tenant_id=TENANT, principal_id="b2c3d4e5-2222-4333-8444-555566667777",
                         client_id="8d7c6b5a-4938-4a27-9b16-0d9e8f7a6b54", audience=AUDIENCE,
                         issuer=ISSUER, role="Run.Operate")


def claims_for(settings):
    return {"tid": settings["tenant_id"], "oid": settings["principal_id"], "azp": settings["client_id"],
            "aud": settings["audience"], "iss": settings["issuer"], "ver": "2.0", "idtyp": "app",
            "roles": [settings["role"]]}


OPERATOR = EnterpriseOperatorPolicy(**OPERATOR_SETTINGS).authorize_validated_claims(claims_for(OPERATOR_SETTINGS))


class EnterpriseAdmission(_Admission):
    """Test harness: open/admit/drain shortcuts over the operator-owned run registry."""

    def open(self, run_id, workers=ASSIGNED, cap=None):
        self.create_run(run_id, OPERATOR, list(workers), cap or len(workers))

    def admit(self, run_id, worker_id):
        self._admit(run_id, worker_id)

    def drain(self, run_id):
        super().drain(run_id, OPERATOR)


class FakeAdmissionTable(FakeTable):
    def submit_transaction(self, operations):
        if not 1 <= len(operations) <= 100 or len({op[1]["PartitionKey"] for op in operations}) != 1:
            raise AssertionError("A same-partition transaction of up to 100 operations is required")
        with self.lock:
            staged = dict(self.rows)
            for operation in operations:
                kind, entity = operation[:2]
                key = (entity["PartitionKey"], entity["RowKey"])
                if kind == "create":
                    if key in staged:
                        raise ResourceExistsError("duplicate")
                    staged[key] = (dict(entity), 1)
                elif kind == "update":
                    options = operation[2]
                    if (options["mode"] != UpdateMode.REPLACE
                            or options["match_condition"] != MatchConditions.IfNotModified):
                        raise AssertionError("A conditional replacement is required")
                    if key not in staged:
                        raise ResourceNotFoundError("missing")
                    version = staged[key][1]
                    if options["etag"] != str(version):
                        raise ResourceModifiedError("stale row")
                    staged[key] = (dict(entity), version + 1)
                else:
                    raise AssertionError("Unsupported operation")
            self.rows = staged



class EnterpriseAdmissionTests(unittest.TestCase):
    def setUp(self):
        self.table = FakeAdmissionTable()
        self.coordination = Mock()
        self.admission = EnterpriseAdmission(self.table, self.coordination)
        self.partition = f"admission-{RUN}"

    def test_admit_authorized_derives_worker_id_from_validated_claims_only(self):
        policy = EnterpriseWorkloadPolicy(**WORKER_SETTINGS)
        claims = claims_for(WORKER_SETTINGS)
        workload = policy.authorize_validated_claims(claims)
        self.admission.open(RUN, [workload.worker_id])
        self.admission.admit_authorized(RUN, workload)
        self.assertIn((self.partition, f"worker-{workload.worker_id}"), self.table.rows)
        with self.assertRaises(EnterpriseAdmissionError):
            self.admission.admit_authorized(RUN, workload)  # same identity conflicts; reconcile
        for forged in (WORKER, {"worker_id": WORKER}, SimpleNamespace(worker_id=WORKER)):
            with self.assertRaisesRegex(EnterpriseAdmissionError, "validated workload"):
                self.admission.admit_authorized(RUN, forged)
        with self.assertRaises(EnterpriseWorkloadPolicyError):
            AuthorizedWorkload(object(), "t", "p", "c")
        with self.assertRaises(EnterpriseWorkloadPolicyError):
            policy.authorize_validated_claims({**claims, "roles": ["Other"]})

    def test_registration_is_persistent_and_drain_blocks_new_workers(self):
        self.admission.open(RUN)
        self.admission.admit(RUN, WORKER)
        self.admission.admit(RUN, "c" * 32)
        self.admission.drain(RUN)
        reopened = EnterpriseAdmission(self.table, self.coordination)
        with self.assertRaisesRegex(EnterpriseAdmissionError, "closed"):
            reopened.admit(RUN, "d" * 32)
        with self.assertRaisesRegex(EnterpriseAdmissionError, "closed"):
            reopened.drain(RUN)
        with self.assertRaisesRegex(EnterpriseAdmissionError, "reconcile"):
            reopened.open(RUN)
        self.assertIn((self.partition, f"worker-{WORKER}"), self.table.rows)
        self.assertIn((self.partition, f"worker-{'c' * 32}"), self.table.rows)
        self.assertNotIn((self.partition, f"worker-{'d' * 32}"), self.table.rows)

    def test_registration_and_drain_cannot_both_succeed_from_one_gate_version(self):
        self.admission.open(RUN)
        original_read = self.table.get_entity
        barrier = threading.Barrier(2)
        counter_lock = threading.Lock()
        reads = 0

        def simultaneous_read(*, partition_key, row_key):
            nonlocal reads
            result = original_read(partition_key=partition_key, row_key=row_key)
            if row_key == "gate":
                with counter_lock:
                    reads += 1
                    wait = reads <= 2
                if wait:
                    barrier.wait(timeout=5)
            return result

        def attempt(operation):
            try:
                operation()
            except EnterpriseAdmissionError:
                return False
            return True

        with patch.object(self.table, "get_entity", side_effect=simultaneous_read):
            with ThreadPoolExecutor(max_workers=2) as executor:
                admitted = executor.submit(attempt, lambda: self.admission.admit(RUN, WORKER))
                drained = executor.submit(attempt, lambda: self.admission.drain(RUN))
                results = admitted.result(timeout=10), drained.result(timeout=10)
        self.assertIn(results, ((True, False), (False, True)))
        if not results[1]:
            self.admission.drain(RUN)
        with self.assertRaisesRegex(EnterpriseAdmissionError, "closed"):
            self.admission.admit(RUN, "d" * 32)
        self.assertEqual((self.partition, f"worker-{WORKER}") in self.table.rows, results[0])

    def test_drain_winning_before_registration_rejects_stale_transaction(self):
        self.admission.open(RUN)
        submit = self.table.submit_transaction

        def drain_first(operations):
            self.admission.drain(RUN)
            submit(operations)

        with patch.object(self.table, "submit_transaction", side_effect=drain_first):
            with self.assertRaisesRegex(EnterpriseAdmissionError, "unconfirmed"):
                self.admission.admit(RUN, WORKER)
        self.assertEqual(self.table.rows[(self.partition, "gate")][0]["state"], "draining")
        self.assertNotIn((self.partition, f"worker-{WORKER}"), self.table.rows)

    def test_registration_winning_before_drain_rejects_stale_update(self):
        self.admission.open(RUN)
        update = self.table.update_entity

        def register_first(**kwargs):
            self.admission.admit(RUN, WORKER)
            update(**kwargs)

        with patch.object(self.table, "update_entity", side_effect=register_first):
            with self.assertRaisesRegex(EnterpriseAdmissionError, "unconfirmed"):
                self.admission.drain(RUN)
        self.assertEqual(self.table.rows[(self.partition, "gate")][0]["state"], "open")
        self.assertIn((self.partition, f"worker-{WORKER}"), self.table.rows)
        self.admission.drain(RUN)

    def test_uncertain_registration_is_not_treated_as_success_or_retried(self):
        self.admission.open(RUN)
        submit = self.table.submit_transaction

        def commit_then_fail(operations):
            submit(operations)
            raise AzureError("fictional lost response")

        with patch.object(self.table, "submit_transaction", side_effect=commit_then_fail) as transaction:
            with self.assertRaisesRegex(EnterpriseAdmissionError, "unconfirmed"):
                self.admission.admit(RUN, WORKER)
            transaction.assert_called_once()
        self.assertIn((self.partition, f"worker-{WORKER}"), self.table.rows)
        before = self.table.rows[(self.partition, "gate")]
        with self.assertRaisesRegex(EnterpriseAdmissionError, "unconfirmed"):
            self.admission.admit(RUN, WORKER)
        self.assertEqual(self.table.rows[(self.partition, "gate")], before)

    def test_uncertain_open_and_unverified_drain_do_not_report_success(self):
        with patch.object(self.table, "get_entity", side_effect=AzureError("fictional read failure")):
            with self.assertRaisesRegex(EnterpriseAdmissionError, "reconcile"):
                self.admission.open(RUN)
        with self.assertRaisesRegex(EnterpriseAdmissionError, "reconcile"):
            self.admission.open(RUN)
        with patch.object(self.table, "update_entity"):
            with self.assertRaisesRegex(EnterpriseAdmissionError, "could not be verified"):
                self.admission.drain(RUN)
        self.assertEqual(self.table.rows[(self.partition, "gate")][0]["state"], "open")

    def test_lost_drain_response_keeps_gate_closed_without_claiming_success(self):
        self.admission.open(RUN)
        update = self.table.update_entity

        def commit_then_fail(**kwargs):
            update(**kwargs)
            raise AzureError("fictional lost response")

        with patch.object(self.table, "update_entity", side_effect=commit_then_fail) as drain:
            with self.assertRaisesRegex(EnterpriseAdmissionError, "unconfirmed"):
                self.admission.drain(RUN)
            drain.assert_called_once()
        with self.assertRaisesRegex(EnterpriseAdmissionError, "closed"):
            self.admission.admit(RUN, WORKER)
        self.assertNotIn((self.partition, f"worker-{WORKER}"), self.table.rows)

    def test_lost_worker_readback_does_not_report_success(self):
        self.admission.open(RUN)
        read = self.table.get_entity

        def lose_worker_read(*, partition_key, row_key):
            if row_key.startswith("worker-"):
                raise AzureError("fictional read failure")
            return read(partition_key=partition_key, row_key=row_key)

        with patch.object(self.table, "get_entity", side_effect=lose_worker_read):
            with self.assertRaisesRegex(EnterpriseAdmissionError, "unconfirmed"):
                self.admission.admit(RUN, WORKER)
        self.assertIn((self.partition, f"worker-{WORKER}"), self.table.rows)

    def test_invalid_identifiers_and_gate_records_fail_closed(self):
        for value in (None, "BAD", "A" * 32):
            with self.subTest(value=value), self.assertRaises(EnterpriseAdmissionError):
                self.admission.open(value)
        self.admission.open(RUN)
        with self.assertRaises(EnterpriseAdmissionError):
            self.admission.admit(RUN, "invalid")
        self.table.rows[(self.partition, "gate")][0]["state"] = "invalid"
        with self.assertRaises(EnterpriseAdmissionError):
            self.admission.admit(RUN, WORKER)
        with self.assertRaises(EnterpriseAdmissionError):
            self.admission.drain(RUN)
        with self.assertRaises(ResourceNotFoundError):
            self.table.get_entity(partition_key=self.partition, row_key=f"worker-{WORKER}")

    def test_tables_sdk_builds_conditional_same_partition_batch_offline(self):
        client = TableClient(endpoint="https://fictional.table.core.windows.net",
                             table_name="fictional", credential=AzureSasCredential("fictional"))
        gate = TableEntity({"PartitionKey": self.partition, "RowKey": "gate", "run_id": RUN,
                            "kind": "gate", "state": "open", "revision": "c" * 32, "max_workers": 1,
                            "admitted": 0, "created_by": OPERATOR.operator_id})
        gate._metadata = {"etag": '"fictional-etag"', "timestamp": None}
        assignment = TableEntity({"PartitionKey": self.partition, "RowKey": f"assigned-{WORKER}",
                                  "run_id": RUN, "kind": "assignment", "worker_id": WORKER,
                                  "state": "assigned"})
        assignment._metadata = {"etag": '"assignment-etag"', "timestamp": None}
        worker = TableEntity({"PartitionKey": self.partition, "RowKey": f"worker-{WORKER}",
                              "run_id": RUN, "kind": "worker", "worker_id": WORKER})
        worker._metadata = {"etag": '"worker-etag"', "timestamp": None}
        with patch.object(client, "get_entity", side_effect=[gate, assignment, worker]):
            with patch.object(client, "_batch_send", return_value=[]) as send:
                EnterpriseAdmission(client, self.coordination).admit(RUN, WORKER)
        args = send.call_args.args
        self.assertEqual(args[0], "fictional")
        update, assigned, create = args[1:]
        self.assertEqual((update.method, assigned.method, create.method), ("PUT", "PUT", "POST"))
        self.assertEqual(update.headers["If-Match"], '"fictional-etag"')
        self.assertEqual(assigned.headers["If-Match"], '"assignment-etag"')
        self.assertIn(self.partition, update.url)
        self.assertEqual(json.loads(create.content)["PartitionKey"], self.partition)

    def test_coordinator_check_stops_each_operation_before_mutation(self):
        self.coordination.verify_enterprise_worker.side_effect = ResetError("coordination lost")
        with self.assertRaisesRegex(EnterpriseAdmissionError, "coordinator"):
            self.admission.open(RUN)
        self.assertEqual(self.table.rows, {})
        self.coordination.verify_enterprise_worker.side_effect = None
        self.admission.open(RUN)
        for operation in (lambda: self.admission.admit(RUN, WORKER),
                          lambda: self.admission.drain(RUN)):
            before = {key: (dict(row), version) for key, (row, version) in self.table.rows.items()}
            self.coordination.verify_enterprise_worker.side_effect = [
                None, ResetError("coordination lost")]
            with self.assertRaisesRegex(EnterpriseAdmissionError, "coordinator"):
                operation()
            self.assertEqual(self.table.rows, before)

    def test_coordination_loss_after_write_never_reports_success(self):
        for operation in ("open", "admit", "drain"):
            with self.subTest(operation=operation):
                table = FakeAdmissionTable()
                coordination = Mock()
                admission = EnterpriseAdmission(table, coordination)
                if operation != "open":
                    admission.open(RUN)
                coordination.verify_enterprise_worker.side_effect = (
                    [None, ResetError("coordination lost")] if operation == "open"
                    else [None, None, ResetError("coordination lost")])
                with self.assertRaisesRegex(EnterpriseAdmissionError, "uncertain"):
                    if operation == "open":
                        admission.open(RUN)
                    elif operation == "admit":
                        admission.admit(RUN, WORKER)
                    else:
                        admission.drain(RUN)
                gate = table.rows[(self.partition, "gate")][0]
                if operation == "admit":
                    self.assertIn((self.partition, f"worker-{WORKER}"), table.rows)
                self.assertEqual(gate["state"], "draining" if operation == "drain" else "open")

    def test_existing_run_lock_checks_active_matching_marker(self):
        blob = Mock()
        properties = SimpleNamespace(metadata={})
        blob.get_blob_properties.return_value = properties
        blob.set_blob_metadata.side_effect = lambda value, lease: setattr(properties, "metadata", value)
        lock = CloudRunLock(Mock(), blob)
        admission = EnterpriseAdmission(self.table, lock)
        with self.assertRaisesRegex(EnterpriseAdmissionError, "coordinator"):
            admission.open(RUN)
        with self.assertRaisesRegex(ResetError, "lock retained"):
            with lock:
                lock.begin_enterprise(RUN)
                admission.open(RUN)
                before = dict(self.table.rows)
                with self.assertRaisesRegex(EnterpriseAdmissionError, "coordinator"):
                    admission.admit("d" * 32, WORKER)
                properties.metadata = {"enterprise_run_id": "d" * 32}
                with self.assertRaisesRegex(EnterpriseAdmissionError, "coordinator"):
                    admission.admit(RUN, WORKER)
                self.assertEqual(self.table.rows, before)

    def test_coordinator_is_required(self):
        for coordination in (None, object()):
            with self.subTest(coordination=coordination), self.assertRaises(EnterpriseAdmissionError):
                EnterpriseAdmission(self.table, coordination)

    def test_uncertain_admission_can_be_observed_without_retrying_or_writing(self):
        self.admission.open(RUN)
        submit = self.table.submit_transaction

        def commit_then_fail(operations):
            submit(operations)
            raise AzureError("fictional lost response")

        with patch.object(self.table, "submit_transaction", side_effect=commit_then_fail) as transaction:
            with self.assertRaisesRegex(EnterpriseAdmissionError, "unconfirmed"):
                self.admission.admit(RUN, WORKER)
            before = {key: (dict(row), version) for key, (row, version) in self.table.rows.items()}
            self.coordination.reset_mock()
            self.assertEqual(self.admission.observe_worker(RUN, WORKER),
                             {"worker_id": WORKER, "observation": "recorded"})
            transaction.assert_called_once()
            self.coordination.verify_enterprise_worker.assert_not_called()
            self.assertEqual(self.table.rows, before)

    def test_single_worker_observation_rejects_bad_inputs_records_and_errors(self):
        with patch.object(self.table, "get_entity") as read:
            for run_id, worker_id in (("bad", WORKER), (RUN, "bad")):
                with self.subTest(run_id=run_id, worker_id=worker_id):
                    with self.assertRaises(EnterpriseAdmissionError):
                        self.admission.observe_worker(run_id, worker_id)
            read.assert_not_called()

        self.admission.open(RUN)
        self.admission.admit(RUN, WORKER)
        row = self.table.get_entity(partition_key=self.partition, row_key=f"worker-{WORKER}")
        for invalid in ({**row, "worker_id": "c" * 32},
                        {**row, "worker_id": "c" * 32, "RowKey": f"worker-{'c' * 32}"},
                        {**row, "run_id": "c" * 32}, {**row, "kind": "gate"}):
            entity = TableEntity(invalid)
            entity._metadata = {"etag": "1", "timestamp": None}
            with self.subTest(invalid=invalid), patch.object(self.table, "get_entity", return_value=entity):
                with self.assertRaises(EnterpriseAdmissionError):
                    self.admission.observe_worker(RUN, WORKER)
        with patch.object(self.table, "get_entity", return_value=TableEntity(dict(row))):
            with self.assertRaisesRegex(EnterpriseAdmissionError, "no version"):
                self.admission.observe_worker(RUN, WORKER)
        for error in (ResourceNotFoundError("unknown 404"), AzureError("fictional read failure")):
            with self.subTest(error=type(error).__name__), patch.object(self.table, "get_entity", side_effect=error):
                with self.assertRaisesRegex(EnterpriseAdmissionError, "observation failed"):
                    self.admission.observe_worker(RUN, WORKER)

    def test_single_worker_observation_uses_real_tables_sdk_offline(self):
        self.admission.open(RUN)
        self.admission.admit(RUN, WORKER)
        row = dict(self.table.get_entity(partition_key=self.partition, row_key=f"worker-{WORKER}"))
        row["odata.etag"] = 'W/"fictional"'

        class PointReadTransport(FakeTableTransport):
            def send(self, request, **kwargs):
                self.requests.append(request)
                status, payload, headers = next(self.responses)
                response = FakeTableResponse(request, rows=[], headers=headers)
                response.status_code = status
                response._body = json.dumps(payload).encode("utf-8")
                return response

        def missing(code):
            return (404, {"odata.error": {"code": code, "message": {"value": "fictional"}}},
                    {"x-ms-error-code": code})

        wrong_status = (403, {"odata.error": {"code": "EntityNotFound", "message": {"value": "fictional"}}},
                        {"x-ms-error-code": "EntityNotFound"})
        transport = PointReadTransport([(200, row, {}), missing("EntityNotFound"),
                                        missing("TableNotFound"), missing("ResourceNotFound"), wrong_status])
        client = TableClient("https://example.invalid", "synthetic",
                             credential=AzureSasCredential("sig=fictional"), transport=transport)
        observer = EnterpriseAdmission(client, self.coordination)
        self.assertEqual(observer.observe_worker(RUN, WORKER),
                         {"worker_id": WORKER, "observation": "recorded"})
        self.assertEqual(observer.observe_worker(RUN, WORKER),
                         {"worker_id": WORKER, "observation": "not_observed"})
        for _ in range(3):
            with self.assertRaisesRegex(EnterpriseAdmissionError, "observation failed"):
                observer.observe_worker(RUN, WORKER)
        self.assertEqual(len(transport.requests), 5)
        for request in transport.requests:
            self.assertEqual(request.method, "GET")
            self.assertIn(self.partition, request.url)
            self.assertIn(f"worker-{WORKER}", request.url)

    def test_worker_observation_uses_real_tables_sdk_offline(self):
        self.admission.open(RUN)
        self.admission.admit(RUN, WORKER)
        row = dict(self.table.get_entity(partition_key=self.partition, row_key=f"worker-{WORKER}"))
        row["odata.etag"] = 'W/"fictional"'
        transport = FakeTableTransport([
            ([], {"x-ms-continuation-NextRowKey": "fictional-next"}),
            ([row], {}),
        ])
        client = TableClient("https://example.invalid", "synthetic",
                             credential=AzureSasCredential("sig=fictional"), transport=transport)
        observer = EnterpriseAdmission(client, self.coordination)
        self.coordination.reset_mock()
        first = observer.observe_workers_page(RUN, max_items=5)
        self.assertEqual(first["worker_ids"], [])
        self.assertEqual(first["continuation"]["table_token"],
                         {"PartitionKey": None, "RowKey": "fictional-next"})
        second = observer.observe_workers_page(RUN, max_items=5, continuation=first["continuation"])
        self.assertEqual(second, {"worker_ids": [WORKER], "pages_queried": 1, "continuation": None})
        self.coordination.verify_enterprise_worker.assert_not_called()
        self.assertEqual(len(transport.requests), 2)
        query1, query2 = [parse_qs(urlsplit(request.url).query) for request in transport.requests]
        self.assertEqual(query1["$top"], ["5"])
        self.assertEqual(query1["$filter"], query2["$filter"])
        self.assertIn(self.partition, query1["$filter"][0])
        self.assertIn("worker-", query1["$filter"][0])
        self.assertEqual(query2["NextRowKey"], ["fictional-next"])

    def test_worker_observation_is_read_only_and_rejects_invalid_cursors(self):
        self.admission.open(RUN)
        self.admission.admit(RUN, WORKER)
        row = self.table.get_entity(partition_key=self.partition, row_key=f"worker-{WORKER}")
        before = {key: (dict(value), version) for key, (value, version) in self.table.rows.items()}
        cursor = {"run_id": RUN, "page_size": 5,
                  "table_token": {"PartitionKey": None, "RowKey": "next"}, "last": WORKER}
        with patch.object(self.table, "query_entities") as query:
            for run_id, size, token in (
                    ("d" * 32, 5, cursor), (RUN, 6, cursor), (RUN, True, cursor),
                    (RUN, 5, {**cursor, "table_token": {}}),
                    (RUN, 5, {**cursor, "last": "invalid"})):
                with self.subTest(run_id=run_id, size=size, token=token):
                    with self.assertRaises(EnterpriseAdmissionError):
                        self.admission.observe_workers_page(run_id, max_items=size, continuation=token)
            query.assert_not_called()
        self.coordination.reset_mock()
        with patch.object(self.table, "query_entities", return_value=ItemPaged(
                lambda token: (None, [row]), lambda response: response)):
            result = self.admission.observe_workers_page(RUN, max_items=5)
        self.assertEqual(result["worker_ids"], [WORKER])
        self.assertEqual(self.table.rows, before)
        self.coordination.verify_enterprise_worker.assert_not_called()

    def test_worker_observation_rejects_invalid_or_unordered_records(self):
        self.admission.open(RUN)
        self.admission.admit(RUN, WORKER)
        row = self.table.get_entity(partition_key=self.partition, row_key=f"worker-{WORKER}")
        for invalid in (
                {**row, "worker_id": "c" * 32},
                {**row, "PartitionKey": "other"},
                {**row, "kind": "gate"}):
            entity = TableEntity(invalid)
            entity._metadata = {"etag": "1", "timestamp": None}
            with self.subTest(invalid=invalid):
                with patch.object(self.table, "query_entities", return_value=ItemPaged(
                        lambda token: (None, [entity]), lambda response: response)):
                    with self.assertRaises(EnterpriseAdmissionError):
                        self.admission.observe_workers_page(RUN, max_items=1)
        with patch.object(self.table, "query_entities", return_value=ItemPaged(
                lambda token: (None, [row, row]), lambda response: response)):
            with self.assertRaises(EnterpriseAdmissionError):
                self.admission.observe_workers_page(RUN, max_items=2)

    def test_worker_observation_rejects_repeated_pages_and_missing_versions(self):
        self.admission.open(RUN)
        self.admission.admit(RUN, WORKER)
        row = self.table.get_entity(partition_key=self.partition, row_key=f"worker-{WORKER}")
        token = {"PartitionKey": None, "RowKey": "next"}
        cursor = {"run_id": RUN, "page_size": 1, "table_token": token, "last": WORKER}
        for next_token, page in ((token, []),
                                 ({"PartitionKey": None, "RowKey": "next-2"}, [row])):
            with self.subTest(next_token=next_token):
                with patch.object(self.table, "query_entities", return_value=ItemPaged(
                        lambda current: (next_token, page), lambda response: response)):
                    with self.assertRaises(EnterpriseAdmissionError):
                        self.admission.observe_workers_page(RUN, max_items=1, continuation=cursor)
        unversioned = TableEntity(dict(row))
        with patch.object(self.table, "query_entities", return_value=ItemPaged(
                lambda current: (None, [unversioned]), lambda response: response)):
            with self.assertRaisesRegex(EnterpriseAdmissionError, "no version"):
                self.admission.observe_workers_page(RUN, max_items=1)


class RunBindingTests(unittest.TestCase):
    def setUp(self):
        self.table = FakeAdmissionTable()
        self.admission = _Admission(self.table, Mock())
        self.worker_policy = EnterpriseWorkloadPolicy(**WORKER_SETTINGS)
        self.operator_policy = EnterpriseOperatorPolicy(**OPERATOR_SETTINGS)
        self.worker = self.worker_policy.authorize_validated_claims(claims_for(WORKER_SETTINGS))
        other = {**WORKER_SETTINGS, "principal_id": "c3d4e5f6-3333-4444-8555-666677778888"}
        self.other = EnterpriseWorkloadPolicy(**other).authorize_validated_claims(claims_for(other))

    def rows(self):
        return {key: (dict(row), version) for key, (row, version) in self.table.rows.items()}

    def test_assigned_worker_is_admitted_only_into_its_own_run(self):
        self.admission.create_run(RUN, OPERATOR, [self.worker.worker_id], 1)
        self.admission.create_run(OTHER_RUN, OPERATOR, [self.other.worker_id], 1)
        before = self.rows()
        with self.assertRaisesRegex(EnterpriseAdmissionError, "not assigned"):
            self.admission.admit_authorized(OTHER_RUN, self.worker)
        self.assertEqual(self.rows(), before)
        with self.assertRaises(EnterpriseAdmissionError):  # a run no operator registered
            self.admission.admit_authorized("f" * 32, self.worker)
        self.assertEqual(self.rows(), before)
        self.admission.admit_authorized(RUN, self.worker)
        self.assertEqual(self.admission.observe_worker(RUN, self.worker.worker_id)["observation"], "recorded")
        self.assertNotIn((f"admission-{OTHER_RUN}", f"worker-{self.worker.worker_id}"), self.table.rows)

    def test_unassigned_worker_is_refused_without_writes(self):
        self.admission.create_run(RUN, OPERATOR, [self.other.worker_id], 1)
        before = self.rows()
        with self.assertRaisesRegex(EnterpriseAdmissionError, "not assigned"):
            self.admission.admit_authorized(RUN, self.worker)
        self.assertEqual(self.rows(), before)

    def test_draining_run_refuses_even_assigned_workers(self):
        self.admission.create_run(RUN, OPERATOR, [self.worker.worker_id], 1)
        self.admission.drain(RUN, OPERATOR)
        before = self.rows()
        with self.assertRaisesRegex(EnterpriseAdmissionError, "closed"):
            self.admission.admit_authorized(RUN, self.worker)
        self.assertEqual(self.rows(), before)

    def test_worker_cap_is_enforced_atomically(self):
        self.admission.create_run(RUN, OPERATOR, [self.worker.worker_id, self.other.worker_id], 1)
        self.admission.admit_authorized(RUN, self.worker)
        with self.assertRaisesRegex(EnterpriseAdmissionError, "cap"):
            self.admission.admit_authorized(RUN, self.other)
        self.assertEqual(self.table.rows[(f"admission-{RUN}", "gate")][0]["admitted"], 1)

    def test_workers_cannot_create_or_drain_runs(self):
        for forged in (self.worker, None, WORKER, SimpleNamespace(operator_id="x", worker_id=WORKER)):
            with self.subTest(forged=forged):
                with self.assertRaisesRegex(EnterpriseAdmissionError, "operator"):
                    self.admission.create_run(RUN, forged, [WORKER], 1)
                with self.assertRaisesRegex(EnterpriseAdmissionError, "operator"):
                    self.admission.drain(RUN, forged)
        self.assertEqual(self.table.rows, {})
        with self.assertRaises(EnterpriseWorkloadPolicyError):
            AuthorizedOperator(object(), "t", "p", "c")
        with self.assertRaises(EnterpriseWorkloadPolicyError):
            self.operator_policy.authorize_validated_claims(claims_for(WORKER_SETTINGS))  # worker token
        with self.assertRaises(EnterpriseWorkloadPolicyError):
            self.worker_policy.authorize_validated_claims(claims_for(OPERATOR_SETTINGS))  # operator token
        with self.assertRaises(EnterpriseWorkloadPolicyError):  # right identity, worker role only
            self.operator_policy.authorize_validated_claims(
                {**claims_for(OPERATOR_SETTINGS), "roles": ["Worker.Admit"]})
        with self.assertRaises(EnterpriseAdmissionError):
            self.admission.admit_authorized(RUN, OPERATOR)

    def test_role_separation_is_required_by_configuration(self):
        require_role_separation(self.worker_policy, self.operator_policy)
        for overrides in ({"role": "Worker.Admit"}, {"principal_id": WORKER_SETTINGS["principal_id"]},
                          {"client_id": WORKER_SETTINGS["client_id"]}):
            with self.subTest(overrides=overrides), self.assertRaises(EnterpriseWorkloadPolicyError):
                require_role_separation(self.worker_policy,
                                        EnterpriseOperatorPolicy(**{**OPERATOR_SETTINGS, **overrides}))
        with self.assertRaises(EnterpriseWorkloadPolicyError):
            require_role_separation(self.operator_policy, self.worker_policy)

    def test_run_registration_is_validated_and_immutable(self):
        for workers, cap in (([], 1), ("b" * 32, 1), ([WORKER, WORKER], 1), (["bad"], 1), ([WORKER], 0),
                             ([WORKER], 2), ([WORKER], True), ([OPERATOR.worker_id], 1),
                             (["%032x" % number for number in range(1, 100)], 1)):
            with self.subTest(workers=workers, cap=cap), self.assertRaises(EnterpriseAdmissionError):
                self.admission.create_run(RUN, OPERATOR, workers, cap)
        self.assertEqual(self.table.rows, {})
        self.admission.create_run(RUN, OPERATOR, [WORKER], 1)
        before = self.rows()
        with self.assertRaisesRegex(EnterpriseAdmissionError, "reconcile"):
            self.admission.create_run(RUN, OPERATOR, [WORKER, "c" * 32], 2)  # cannot widen an existing run
        self.assertEqual(self.rows(), before)

    def test_invalid_assignment_or_gate_records_fail_closed(self):
        self.admission.create_run(RUN, OPERATOR, [self.worker.worker_id], 1)
        partition = f"admission-{RUN}"
        for key, field, value in (("gate", "max_workers", 0), ("gate", "admitted", 2), ("gate", "admitted", True),
                                  ("gate", "created_by", ""), (f"assigned-{self.worker.worker_id}", "kind", "gate"),
                                  (f"assigned-{self.worker.worker_id}", "state", "other")):
            with self.subTest(key=key, field=field, value=value):
                row, version = self.table.rows[(partition, key)]
                self.table.rows[(partition, key)] = ({**row, field: value}, version)
                before = self.rows()
                with self.assertRaises(EnterpriseAdmissionError):
                    self.admission.admit_authorized(RUN, self.worker)
                self.assertEqual(self.rows(), before)
                self.table.rows[(partition, key)] = (row, version)

    def test_replay_of_an_admitted_identity_is_still_refused(self):
        self.admission.create_run(RUN, OPERATOR, [self.worker.worker_id, self.other.worker_id], 2)
        self.admission.admit_authorized(RUN, self.worker)
        before = self.rows()
        with self.assertRaisesRegex(EnterpriseAdmissionError, "unconfirmed"):
            self.admission.admit_authorized(RUN, self.worker)
        self.assertEqual(self.rows(), before)


if __name__ == "__main__":
    unittest.main()
