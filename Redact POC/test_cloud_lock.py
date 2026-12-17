import unittest
from types import SimpleNamespace
from unittest.mock import Mock

from azure.core.exceptions import AzureError, ResourceExistsError

from cloud_lock import CloudRunLock
from reset_poc import ResetError


class CloudRunLockTests(unittest.TestCase):
    def setUp(self):
        self.container = Mock()
        self.blob = Mock()
        self.lease = self.blob.acquire_lease.return_value
        self.lock = CloudRunLock(self.container, self.blob)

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


if __name__ == "__main__":
    unittest.main()
