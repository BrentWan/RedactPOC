"""Opt-in tests against a dedicated, local Azurite Table instance."""

import os
import re
import threading
import unittest
import uuid
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import Mock, patch

from azure.core.exceptions import AzureError, ResourceNotFoundError
from azure.data.tables import TableErrorCode, TableServiceClient

from enterprise_admission import EnterpriseAdmissionError
from test_enterprise_admission import EnterpriseAdmission


PORT = os.environ.get("AZURITE_TABLE_TEST_PORT")


class FirstGateReadBarrier:
    def __init__(self, table, barrier):
        self.table = table
        self.barrier = barrier
        self.waited = False

    def get_entity(self, *, partition_key, row_key):
        entity = self.table.get_entity(partition_key=partition_key, row_key=row_key)
        if row_key == "gate" and not self.waited:
            self.waited = True
            self.barrier.wait(timeout=10)
        return entity

    def __getattr__(self, name):
        return getattr(self.table, name)


@unittest.skipUnless(PORT is not None, "Set AZURITE_TABLE_TEST_PORT for a dedicated local Azurite instance")
class AzuriteAdmissionTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        port = PORT or ""
        if re.fullmatch(r"[1-9][0-9]{0,4}", port) is None or not 1024 <= int(port) <= 65535:
            raise ValueError("AZURITE_TABLE_TEST_PORT must be a local port between 1024 and 65535")
        credential = TableServiceClient.from_connection_string("UseDevelopmentStorage=true").credential
        cls.service = TableServiceClient(
            endpoint=f"http://127.0.0.1:{port}/devstoreaccount1", credential=credential,
            retry_total=0, connection_timeout=5, read_timeout=5)

    @classmethod
    def tearDownClass(cls):
        cls.service.close()

    def setUp(self):
        self.table_name = f"redacttest{uuid.uuid4().hex}"
        self.table = self.service.create_table(table_name=self.table_name)
        self.addCleanup(self.table.delete_table)
        self.run_id = uuid.uuid4().hex
        self.worker_id = uuid.uuid4().hex
        self.admission = EnterpriseAdmission(self.table, Mock())
        self.admission.open(self.run_id, [self.worker_id])

    def assert_conflict(self, error):
        self.assertIsInstance(error.__cause__, AzureError)
        self.assertIn(getattr(error.__cause__, "status_code", None), (409, 412))

    def test_registration_is_recorded_and_draining_closes_admissions(self):
        self.admission.admit(self.run_id, self.worker_id)
        self.assertEqual(self.admission.observe_worker(self.run_id, self.worker_id),
                         {"worker_id": self.worker_id, "observation": "recorded"})
        self.admission.drain(self.run_id)
        with self.assertRaisesRegex(EnterpriseAdmissionError, "closed"):
            self.admission.admit(self.run_id, uuid.uuid4().hex)

    def test_duplicate_worker_transaction_does_not_update_gate(self):
        self.admission.admit(self.run_id, self.worker_id)
        partition = f"admission-{self.run_id}"
        before = self.table.get_entity(partition_key=partition, row_key="gate")
        with self.assertRaisesRegex(EnterpriseAdmissionError, "unconfirmed") as raised:
            self.admission.admit(self.run_id, self.worker_id)
        self.assert_conflict(raised.exception)
        after = self.table.get_entity(partition_key=partition, row_key="gate")
        self.assertEqual(after["revision"], before["revision"])
        self.assertEqual(after.metadata["etag"], before.metadata["etag"])

    def test_drain_rejects_an_admission_from_an_old_gate_version(self):
        submit = self.table.submit_transaction

        def drain_before_submit(operations):
            self.admission.drain(self.run_id)
            return submit(operations)

        with patch.object(self.table, "submit_transaction", side_effect=drain_before_submit):
            with self.assertRaisesRegex(EnterpriseAdmissionError, "unconfirmed") as raised:
                self.admission.admit(self.run_id, self.worker_id)
        self.assert_conflict(raised.exception)
        with self.assertRaises(ResourceNotFoundError):
            self.table.get_entity(partition_key=f"admission-{self.run_id}",
                                  row_key=f"worker-{self.worker_id}")

    def test_admission_rejects_a_drain_from_an_old_gate_version(self):
        update = self.table.update_entity

        def admit_before_update(**kwargs):
            self.admission.admit(self.run_id, self.worker_id)
            return update(**kwargs)

        with patch.object(self.table, "update_entity", side_effect=admit_before_update):
            with self.assertRaisesRegex(EnterpriseAdmissionError, "unconfirmed") as raised:
                self.admission.drain(self.run_id)
        self.assert_conflict(raised.exception)
        self.assertEqual(self.admission.observe_worker(self.run_id, self.worker_id)["observation"], "recorded")
        self.admission.drain(self.run_id)

    def test_lost_response_after_committed_admission_remains_uncertain(self):
        submit = self.table.submit_transaction

        def commit_then_fail(operations):
            submit(operations)
            raise AzureError("fictional lost response")

        with patch.object(self.table, "submit_transaction", side_effect=commit_then_fail) as transaction:
            with self.assertRaisesRegex(EnterpriseAdmissionError, "unconfirmed"):
                self.admission.admit(self.run_id, self.worker_id)
            transaction.assert_called_once()
        self.assertEqual(self.admission.observe_worker(self.run_id, self.worker_id)["observation"], "recorded")

    def test_ambiguous_missing_record_is_not_treated_as_confirmed_absence(self):
        with self.assertRaisesRegex(EnterpriseAdmissionError, "observation failed") as raised:
            self.admission.observe_worker(self.run_id, self.worker_id)
        cause = raised.exception.__cause__
        if not isinstance(cause, ResourceNotFoundError):
            self.fail("Expected the SDK's not-found error")
        self.assertEqual(cause.status_code, 404)
        self.assertEqual(getattr(cause, "error_code", None), TableErrorCode.resource_not_found)

    def test_concurrent_admission_and_drain_from_same_version_conflict(self):
        barrier = threading.Barrier(2)
        first = EnterpriseAdmission(
            FirstGateReadBarrier(self.service.get_table_client(self.table_name), barrier), Mock())
        second = EnterpriseAdmission(
            FirstGateReadBarrier(self.service.get_table_client(self.table_name), barrier), Mock())

        def attempt(operation):
            try:
                operation()
            except EnterpriseAdmissionError as error:
                self.assertIn("unconfirmed", str(error))
                self.assert_conflict(error)
                return False
            return True

        with ThreadPoolExecutor(max_workers=2) as executor:
            admitted = executor.submit(attempt, lambda: first.admit(self.run_id, self.worker_id))
            drained = executor.submit(attempt, lambda: second.drain(self.run_id))
            results = admitted.result(timeout=20), drained.result(timeout=20)
        self.assertIn(results, ((True, False), (False, True)))
        if not results[1]:
            self.admission.drain(self.run_id)
        with self.assertRaisesRegex(EnterpriseAdmissionError, "closed"):
            self.admission.admit(self.run_id, uuid.uuid4().hex)
        if results[0]:
            self.assertEqual(self.admission.observe_worker(self.run_id, self.worker_id)["observation"], "recorded")
        else:
            with self.assertRaises(ResourceNotFoundError):
                self.table.get_entity(partition_key=f"admission-{self.run_id}",
                                      row_key=f"worker-{self.worker_id}")


if __name__ == "__main__":
    unittest.main()
