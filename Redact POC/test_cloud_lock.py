import unittest
import json
from types import SimpleNamespace
from unittest.mock import Mock

from azure.core import MatchConditions
from azure.core.credentials import AzureSasCredential
from azure.core.exceptions import AzureError, ResourceExistsError
from azure.core.pipeline.transport import HttpResponse, HttpTransport
from azure.core.utils import CaseInsensitiveDict
from azure.storage.blob import BlobClient

from cloud_lock import CloudRunLock
from reset_poc import ResetError


class MemoryCohort:
    def __init__(self):
        self.data = None
        self.etag = '"cohort-1"'

    def upload_blob(self, data, *, overwrite):
        if self.data is not None or overwrite:
            raise AzureError("unexpected overwrite")
        self.data = data

    def get_blob_properties(self):
        if self.data is None:
            raise AzureError("missing")
        return SimpleNamespace(etag=self.etag)

    def download_blob(self, *, etag, match_condition):
        if etag != self.etag or match_condition != MatchConditions.IfNotModified:
            raise AzureError("stale")
        return SimpleNamespace(readall=lambda: self.data)

    def delete_blob(self, *, etag, match_condition):
        if etag != self.etag or match_condition != MatchConditions.IfNotModified:
            raise AzureError("stale")
        self.data = None

    def exists(self):
        return self.data is not None


class BlobResponse(HttpResponse):
    def __init__(self, request, status, body=b"", headers=None):
        super().__init__(request, None)
        self.status_code = status
        self.headers = CaseInsensitiveDict(headers or {})
        self.content_type = self.headers.get("Content-Type", "application/octet-stream")
        self._body = body

    def body(self):
        return self._body

    def stream_download(self, pipeline, **kwargs):
        response = self

        class Stream:
            content_length = len(response._body)

            def __init__(self):
                self.response = response

            def __iter__(self):
                yield response._body

        return Stream()


class BlobTransport(HttpTransport):
    def __init__(self):
        self.data = None
        self.requests = []

    def send(self, request, **kwargs):
        self.requests.append(request)
        headers = {"ETag": '"v1"', "Last-Modified": "Mon, 21 Dec 2026 12:00:00 GMT",
                   "x-ms-blob-type": "BlockBlob"}
        if request.method == "PUT":
            self.data = request.body
            return BlobResponse(request, 201, headers=headers)
        if request.method == "HEAD":
            if self.data is None:
                return BlobResponse(request, 404, headers={"x-ms-error-code": "BlobNotFound"})
            return BlobResponse(request, 200, headers={**headers, "Content-Length": str(len(self.data))})
        if request.method == "GET":
            if request.headers.get("If-Match") != '"v1"':
                raise AssertionError("Cohort download must be conditional")
            return BlobResponse(request, 206, body=self.data,
                                headers={**headers, "Content-Length": str(len(self.data)),
                                         "Content-Range": f"bytes 0-{len(self.data) - 1}/{len(self.data)}"})
        if request.method == "DELETE":
            if request.headers.get("If-Match") != '"v1"':
                raise AssertionError("Cohort deletion must be conditional")
            self.data = None
            return BlobResponse(request, 202)
        raise AssertionError(request.method)

    def open(self):
        pass

    def close(self):
        pass

    def __exit__(self, *args):
        self.close()


class CloudRunLockTests(unittest.TestCase):
    def setUp(self):
        self.container = Mock()
        self.blob = Mock()
        self.lease = self.blob.acquire_lease.return_value
        self.blob.get_blob_properties.return_value = SimpleNamespace(metadata={})
        self.lock = CloudRunLock(self.container, self.blob)

    def _batch_fixture(self):
        properties = SimpleNamespace(metadata={"other": "keep"})
        self.blob.get_blob_properties.return_value = properties
        self.blob.set_blob_metadata.side_effect = lambda value, lease: setattr(properties, "metadata", value)
        cohort = MemoryCohort()
        self.container.get_blob_client.return_value = cohort
        return properties, cohort

    def test_batch_cohort_survives_deferral_and_handles_50000_items(self):
        properties, cohort = self._batch_fixture()
        payload = json.dumps([["document", i] for i in range(1, 50001)]).encode()
        self.lock.allow_batch_resume()
        with self.lock:
            state = self.lock.begin_batch(payload)
            self.lock.advance_batch(state["run_id"], 25000)
        self.assertEqual(properties.metadata["batch_cursor"], "25000")
        self.assertEqual(cohort.data, payload)

        resumed = CloudRunLock(self.container, self.blob)
        resumed.allow_batch_resume()
        with resumed:
            state = resumed.batch_state()
            self.assertEqual((state["cursor"], state["data"]), (25000, payload))
            resumed.advance_batch(state["run_id"], 50000)
            resumed.finish_batch(state["run_id"], 50000)
        self.assertIsNone(cohort.data)
        self.assertEqual(properties.metadata, {"other": "keep"})

    def test_batch_cohort_uses_conditional_blob_sdk_reads_and_delete(self):
        self._batch_fixture()
        transport = BlobTransport()
        client = BlobClient("https://fictional.blob.core.windows.net", "container", "batch.json",
                            credential=AzureSasCredential("sig=fictional"),
                            transport=transport, retry_total=0)
        self.container.get_blob_client.return_value = client
        self.lock.allow_batch_resume()
        with self.lock:
            state = self.lock.begin_batch(b"cohort")
            self.lock.advance_batch(state["run_id"], 1)
            self.lock.finish_batch(state["run_id"], 1)
        self.assertIsNone(transport.data)
        self.assertTrue(any(request.method == "GET" for request in transport.requests))
        self.assertTrue(any(request.method == "DELETE" for request in transport.requests))

    def test_pending_batch_blocks_other_lock_users_without_stranding_lease(self):
        properties, _ = self._batch_fixture()
        self.lock.allow_batch_resume()
        with self.lock:
            self.lock.begin_batch(b"cohort")
        self.lease.release.reset_mock()
        other = CloudRunLock(self.container, self.blob)
        with self.assertRaisesRegex(ResetError, "batch is pending"):
            with other:
                self.fail("An unrelated operation must not start")
        self.lease.release.assert_called_once()
        self.assertIn("batch_run_id", properties.metadata)

    def test_corrupted_or_incomplete_batch_state_retains_lock(self):
        properties, cohort = self._batch_fixture()
        self.lock.allow_batch_resume()
        with self.lock:
            self.lock.begin_batch(b"cohort")
        self.lease.release.reset_mock()
        cohort.data = b"changed"
        resumed = CloudRunLock(self.container, self.blob)
        resumed.allow_batch_resume()
        with self.assertRaisesRegex(ResetError, "digest"):
            with resumed:
                resumed.batch_state()
        self.lease.release.assert_not_called()
        del properties.metadata["batch_digest"]
        other = CloudRunLock(self.container, self.blob)
        other.allow_batch_resume()
        with self.assertRaisesRegex(ResetError, "incomplete"):
            with other:
                other.batch_state()

    def test_uncertain_progress_write_retains_lock_even_if_caught(self):
        properties, _ = self._batch_fixture()
        self.lock.allow_batch_resume()
        with self.assertRaisesRegex(ResetError, "unverified"):
            with self.lock:
                state = self.lock.begin_batch(b"cohort")

                def write_then_fail(value, lease):
                    properties.metadata = value
                    raise AzureError("response lost")

                self.blob.set_blob_metadata.side_effect = write_then_fail
                with self.assertRaisesRegex(ResetError, "could not be saved"):
                    self.lock.advance_batch(state["run_id"], 1)
        self.lease.release.assert_not_called()

    def test_invalid_or_reversed_batch_progress_is_rejected(self):
        self._batch_fixture()
        self.lock.allow_batch_resume()
        with self.lock:
            state = self.lock.begin_batch(b"cohort")
            self.lock.advance_batch(state["run_id"], 2)
            for value in (True, -1, 1):
                with self.subTest(cursor=value), self.assertRaises(ResetError):
                    self.lock.advance_batch(state["run_id"], value)
            with self.assertRaisesRegex(ResetError, "identity"):
                self.lock.advance_batch("b" * 32, 3)

    def test_existing_lock_blob_is_leased_and_released_after_success(self):
        self.container.create_container.side_effect = ResourceExistsError("exists")
        self.blob.upload_blob.side_effect = ResourceExistsError("exists")
        with self.lock:
            self.lease.release.assert_not_called()
        self.blob.acquire_lease.assert_called_once_with(lease_duration=-1)
        self.lease.release.assert_called_once()

    def test_failed_or_interrupted_run_retains_lease(self):
        with self.assertRaisesRegex(RuntimeError, "failed"):
            with self.lock:
                raise RuntimeError("failed")
        self.lease.release.assert_not_called()

    def test_unavailable_lease_stops_processing(self):
        self.blob.acquire_lease.side_effect = AzureError("service error")
        with self.assertRaisesRegex(ResetError, "lock is unavailable"):
            with self.lock:
                self.fail("Processing must not start")

    def test_release_failure_is_explicit(self):
        self.lease.release.side_effect = AzureError("service error")
        with self.assertRaisesRegex(ResetError, "release is unverified"):
            with self.lock:
                pass

    def test_enterprise_marker_persists_and_retains_lease_on_clean_exit(self):
        properties = SimpleNamespace(metadata={"other": "keep"})
        self.blob.get_blob_properties.return_value = properties
        self.blob.set_blob_metadata.side_effect = lambda value, lease: setattr(properties, "metadata", value)
        run_id = "a" * 32
        with self.assertRaisesRegex(ResetError, "Enterprise.*lock retained"):
            with self.lock:
                self.lock.begin_enterprise(run_id)
                self.assertEqual(self.lock.enterprise_run(), run_id)
        self.assertEqual(properties.metadata, {"other": "keep", "enterprise_run_id": run_id})
        self.lease.release.assert_not_called()

    def test_existing_or_malformed_enterprise_marker_blocks_new_runs(self):
        for marker in ("a" * 32, "", "invalid"):
            with self.subTest(marker=marker):
                blob = Mock()
                blob.get_blob_properties.return_value = SimpleNamespace(
                    metadata={"enterprise_run_id": marker})
                lock = CloudRunLock(Mock(), blob)
                with self.assertRaisesRegex(ResetError, "Enterprise.*reconcil"):
                    with lock:
                        self.fail("No processing should start")
                blob.acquire_lease.return_value.release.assert_not_called()
                with self.assertRaisesRegex(ResetError, "lock"):
                    lock.reset_boundary("/audit")
                with self.assertRaisesRegex(ResetError, "lock"):
                    lock.destination_registry("site")

    def test_unverified_enterprise_write_still_retains_lease_when_error_is_caught(self):
        properties = SimpleNamespace(metadata={})
        self.blob.get_blob_properties.return_value = properties

        def write_then_fail(value, lease):
            properties.metadata = value
            raise AzureError("response lost")

        self.blob.set_blob_metadata.side_effect = write_then_fail
        with self.assertRaisesRegex(ResetError, "Enterprise.*lock retained"):
            with self.lock:
                with self.assertRaisesRegex(ResetError, "could not be saved"):
                    self.lock.begin_enterprise("b" * 32)
        self.lease.release.assert_not_called()

    def test_enterprise_write_failure_without_a_visible_marker_also_retains_lease(self):
        self.blob.set_blob_metadata.side_effect = AzureError("response lost")
        with self.assertRaisesRegex(ResetError, "Enterprise.*lock retained"):
            with self.lock:
                with self.assertRaisesRegex(ResetError, "could not be saved"):
                    self.lock.begin_enterprise("b" * 32)
        self.lease.release.assert_not_called()

    def test_enterprise_marker_cannot_be_replaced_by_another_run(self):
        properties = SimpleNamespace(metadata={})
        self.blob.get_blob_properties.return_value = properties
        self.blob.set_blob_metadata.side_effect = lambda value, lease: setattr(properties, "metadata", value)
        with self.assertRaisesRegex(ResetError, "Enterprise.*lock retained"):
            with self.lock:
                self.lock.begin_enterprise("a" * 32)
                with self.assertRaisesRegex(ResetError, "already active"):
                    self.lock.begin_enterprise("b" * 32)
        self.assertEqual(properties.metadata["enterprise_run_id"], "a" * 32)
        self.blob.set_blob_metadata.assert_called_once()

    def test_worker_authorization_requires_matching_verified_run_and_active_lease(self):
        properties = SimpleNamespace(metadata={})
        self.blob.get_blob_properties.return_value = properties
        self.blob.set_blob_metadata.side_effect = lambda value, lease: setattr(properties, "metadata", value)
        with self.assertRaisesRegex(ResetError, "lock"):
            self.lock.verify_enterprise_worker("a" * 32)
        with self.assertRaisesRegex(ResetError, "Enterprise.*lock retained"):
            with self.lock:
                with self.assertRaisesRegex(ResetError, "not authorized"):
                    self.lock.verify_enterprise_worker("a" * 32)
                self.lock.begin_enterprise("a" * 32)
                self.lock.verify_enterprise_worker("a" * 32)
                self.blob.get_blob_properties.assert_called_with(lease=self.lease)
                with self.assertRaisesRegex(ResetError, "not authorized"):
                    self.lock.verify_enterprise_worker("b" * 32)
        with self.assertRaisesRegex(ResetError, "lock"):
            self.lock.verify_enterprise_worker("a" * 32)

    def test_unverified_marker_write_never_authorizes_a_worker(self):
        properties = SimpleNamespace(metadata={})
        self.blob.get_blob_properties.return_value = properties

        def write_then_fail(value, lease):
            properties.metadata = value
            raise AzureError("response lost")

        self.blob.set_blob_metadata.side_effect = write_then_fail
        with self.assertRaisesRegex(ResetError, "Enterprise.*lock retained"):
            with self.lock:
                with self.assertRaises(ResetError):
                    self.lock.begin_enterprise("a" * 32)
                with self.assertRaisesRegex(ResetError, "not authorized"):
                    self.lock.verify_enterprise_worker("a" * 32)

    def test_invalid_enterprise_start_is_rejected_without_writing(self):
        with self.assertRaisesRegex(ResetError, "lock"):
            self.lock.begin_enterprise("a" * 32)
        with self.lock:
            for value in ("invalid", "A" * 32, None):
                with self.subTest(value=value), self.assertRaises(ResetError):
                    self.lock.begin_enterprise(value)
            self.blob.set_blob_metadata.assert_not_called()
        with self.assertRaisesRegex(ResetError, "lock"):
            self.lock.begin_enterprise("a" * 32)

    def test_unreadable_coordination_state_never_releases_the_lease(self):
        self.blob.get_blob_properties.side_effect = AzureError("unavailable")
        with self.assertRaisesRegex(ResetError, "coordination.*read"):
            with self.lock:
                self.fail("No processing should start")
        self.lease.release.assert_not_called()

    def test_unreadable_coordination_on_exit_retains_the_lease(self):
        self.blob.get_blob_properties.side_effect = [
            SimpleNamespace(metadata={}), AzureError("unavailable")]
        with self.assertRaisesRegex(ResetError, "coordination.*read"):
            with self.lock:
                pass
        self.lease.release.assert_not_called()

    def test_reset_boundary_is_durable_and_bound_to_audit_list(self):
        properties = SimpleNamespace(metadata={"other": "keep"})
        self.blob.get_blob_properties.return_value = properties
        self.blob.set_blob_metadata.side_effect = lambda value, lease: setattr(properties, "metadata", value)
        with self.lock:
            self.assertIsNone(self.lock.reset_boundary("/audit"))
            self.lock.set_reset_boundary("/audit", 12)
            self.assertEqual(self.lock.reset_boundary("/audit"), 12)
            self.assertEqual(properties.metadata["other"], "keep")
            with self.assertRaisesRegex(ResetError, "different audit list"):
                self.lock.reset_boundary("/other")
        self.blob.set_blob_metadata.assert_called_once()

    def test_incomplete_reset_boundary_fails_closed(self):
        self.blob.get_blob_properties.return_value = SimpleNamespace(
            metadata={"reset_audit_highwater": "12"})
        with self.assertRaisesRegex(ResetError, "invalid"):
            with self.lock:
                self.lock.reset_boundary("/audit")
        self.lease.release.assert_not_called()

    def test_destination_registry_is_durable_and_site_bound(self):
        properties = SimpleNamespace(metadata={"other": "keep"})
        self.blob.get_blob_properties.return_value = properties
        self.blob.set_blob_metadata.side_effect = lambda value, lease: setattr(properties, "metadata", value)
        entries = [{"name": "Review", "list_id": "id-1", "state": "ready"}]
        with self.lock:
            self.assertEqual(self.lock.destination_registry("site"), [])
            self.lock.set_destination_registry("site", [
                {"name": "Review", "list_id": None, "state": "creating"}])
            self.lock.set_destination_registry("site", [
                {"name": "Review", "list_id": "id-1", "state": "provisioning"}])
            self.lock.set_destination_registry("site", entries)
            self.assertEqual(self.lock.destination_registry("site"), entries)
            self.assertEqual(properties.metadata["other"], "keep")
            with self.assertRaisesRegex(ResetError, "another site"):
                self.lock.destination_registry("another-site")
            with self.assertRaisesRegex(ResetError, "cannot be removed"):
                self.lock.set_destination_registry("site", [])
            with self.assertRaisesRegex(ResetError, "cannot be changed"):
                self.lock.set_destination_registry("site", [
                    {"name": "Review", "list_id": "id-2", "state": "ready"}])

    def test_invalid_destination_registry_is_not_written(self):
        properties = SimpleNamespace(metadata={})
        self.blob.get_blob_properties.return_value = properties
        entries = [{"name": "Review", "list_id": "id-1", "state": "ready"},
                   {"name": "review", "list_id": "id-2", "state": "ready"}]
        with self.lock:
            with self.assertRaisesRegex(ResetError, "duplicate"):
                self.lock.set_destination_registry("site", entries)
            self.blob.set_blob_metadata.assert_not_called()

    def test_corrupt_destination_registry_fails_closed(self):
        self.blob.get_blob_properties.return_value = SimpleNamespace(
            metadata={"destination_registry": "invalid!"})
        with self.assertRaisesRegex(ResetError, "registry is invalid"):
            with self.lock:
                self.lock.destination_registry("site")
        self.lease.release.assert_not_called()

    def test_unfinished_reservation_blocks_another_destination(self):
        properties = SimpleNamespace(metadata={})
        self.blob.get_blob_properties.return_value = properties
        self.blob.set_blob_metadata.side_effect = lambda value, lease: setattr(properties, "metadata", value)
        first = {"name": "First", "list_id": None, "state": "creating"}
        second = {"name": "Second", "list_id": None, "state": "creating"}
        with self.lock:
            self.lock.set_destination_registry("site", [first])
            with self.assertRaisesRegex(ResetError, "incomplete"):
                self.lock.set_destination_registry("site", [first, second])
            self.assertEqual(self.lock.destination_registry("site"), [first])

    def _marker_fixture(self, run_id="a" * 32):
        properties = SimpleNamespace(metadata={"other": "keep", "enterprise_run_id": run_id})
        self.blob.get_blob_properties.return_value = properties
        self.blob.set_blob_metadata.side_effect = lambda value, lease: setattr(properties, "metadata", value)
        return properties

    def test_marker_release_requires_authorized_recovery_and_matching_run(self):
        properties = self._marker_fixture()
        storage = Mock()
        with self.assertRaisesRegex(ResetError, "lock"):
            self.lock.release_enterprise(storage, run_id="a" * 32, expected_job_count=1)
        with self.assertRaisesRegex(ResetError, "requires reconciliation"):
            with self.lock:
                pass
        other = CloudRunLock(Mock(), self.blob)
        other.allow_enterprise_recovery()
        with self.assertRaisesRegex(ResetError, "Enterprise.*lock retained"):
            with other:
                with self.assertRaisesRegex(ResetError, "another run"):
                    other.release_enterprise(storage, run_id="b" * 32, expected_job_count=1)
        storage.verify_run_reconciled.assert_not_called()
        self.assertEqual(properties.metadata["enterprise_run_id"], "a" * 32)
        unauthorized = CloudRunLock(Mock(), Mock())
        with self.assertRaisesRegex(ResetError, "lock"):
            unauthorized.allow_enterprise_recovery()
            unauthorized.release_enterprise(storage, run_id="a" * 32, expected_job_count=1)

    def test_marker_clears_only_after_verified_reconciliation(self):
        properties = self._marker_fixture()
        storage = Mock()
        storage.verify_run_reconciled.side_effect = [RuntimeError("job blocked")]
        self.lock.allow_enterprise_recovery()
        with self.assertRaisesRegex(ResetError, "Enterprise.*lock retained"):
            with self.lock:
                with self.assertRaisesRegex(RuntimeError, "job blocked"):
                    self.lock.release_enterprise(storage, run_id="a" * 32, expected_job_count=2)
        self.assertEqual(properties.metadata["enterprise_run_id"], "a" * 32)
        self.blob.set_blob_metadata.assert_not_called()
        self.lease.release.assert_not_called()

        storage.verify_run_reconciled.side_effect = None
        storage.verify_run_reconciled.return_value = {"verified_jobs": 2}
        lock = CloudRunLock(Mock(), self.blob)
        lock.allow_enterprise_recovery()
        with lock:
            result = lock.release_enterprise(storage, run_id="a" * 32, expected_job_count=2)
        self.assertEqual(result, {"status": "marker_cleared", "verified_jobs": 2})
        self.assertEqual(properties.metadata, {"other": "keep"})
        storage.verify_run_reconciled.assert_called_with("a" * 32, expected_job_count=2)
        self.lease.release.assert_called_once()

    def test_marker_clear_failure_or_unverified_clear_retains_lease(self):
        storage = Mock()
        storage.verify_run_reconciled.return_value = {"verified_jobs": 1}
        properties = self._marker_fixture()
        self.blob.set_blob_metadata.side_effect = AzureError("lost")
        self.lock.allow_enterprise_recovery()
        with self.assertRaisesRegex(ResetError, "Enterprise.*lock retained"):
            with self.lock:
                with self.assertRaisesRegex(ResetError, "could not be cleared"):
                    self.lock.release_enterprise(storage, run_id="a" * 32, expected_job_count=1)
        self.lease.release.assert_not_called()
        self.assertIn("enterprise_run_id", properties.metadata)

    def test_non_enterprise_modes_are_unchanged_by_recovery_authorization(self):
        self.lock.allow_enterprise_recovery()
        with self.lock:
            pass
        self.lease.release.assert_called_once()
        self.assertFalse(self.lock._enterprise_recovery_allowed)


if __name__ == "__main__":
    unittest.main()
