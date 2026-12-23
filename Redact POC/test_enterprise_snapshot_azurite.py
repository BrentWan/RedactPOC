"""Opt-in tests of the Enterprise run snapshot against a real, loopback-only Azurite Blob service.

Set AZURITE_BLOB_TEST_PORT to the blob port of a dedicated local Azurite using the public
development account (and install azure-storage-blob). Otherwise these tests skip. Fictional data only."""

import copy
import hashlib
import json
import os
import re
import threading
import unittest
import uuid

try:
    from azure.core.exceptions import ResourceExistsError, ResourceNotFoundError
    from azure.storage.blob import BlobServiceClient
except ImportError:  # azure-storage-blob is optional for the offline suite
    BlobServiceClient = None

from enterprise_storage import EnterpriseStorage, EnterpriseStorageError
from run_poc import restore_snapshot, snapshot
from test_run_poc import FakeReader

BLOB_PORT = os.environ.get("AZURITE_BLOB_TEST_PORT")
SKIP_REASON = "Set AZURITE_BLOB_TEST_PORT (and install azure-storage-blob) for a dedicated local Azurite"
ACCOUNT_URL_TEMPLATE = "http://127.0.0.1:{}/devstoreaccount1"


def _port(value):
    if re.fullmatch(r"[1-9][0-9]{0,4}", value or "") is None or not 1024 <= int(value) <= 65535:
        raise ValueError("Azurite test ports must be local ports between 1024 and 65535")
    return int(value)


class EditedReader(FakeReader):
    """The same fictional lists after an administrator edits them mid-run."""

    def read_list(self, name):
        rows = copy.deepcopy(super().read_list(name))
        if name == "former_staff":
            rows.append({"Staff Name": "Added Later"})
        return rows


@unittest.skipUnless(BLOB_PORT is not None and BlobServiceClient is not None, SKIP_REASON)
class AzuriteSnapshotCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        credential = BlobServiceClient.from_connection_string("UseDevelopmentStorage=true").credential
        cls.service = BlobServiceClient(
            ACCOUNT_URL_TEMPLATE.format(_port(BLOB_PORT)), credential=credential,
            retry_total=0, connection_timeout=5, read_timeout=10)

    @classmethod
    def tearDownClass(cls):
        cls.service.close()

    def setUp(self):
        self.container = self.service.create_container(f"redacttest{uuid.uuid4().hex}")
        self.addCleanup(self.container.delete_container)
        self.store = EnterpriseStorage(None, None, self.container)
        self.run_id = uuid.uuid4().hex
        _, _, self.poc_digest, self.value = snapshot(FakeReader())

    def blob(self, run_id=None):
        return self.container.get_blob_client(f"{run_id or self.run_id}.json")

    def overwrite_raw(self, payload, run_id=None):
        self.blob(run_id).upload_blob(payload, overwrite=True)

    def test_write_creates_blob_and_digest_matches_content_hash(self):
        digest = self.store.write_snapshot(self.run_id, self.value)
        payload = self.blob().download_blob().readall()
        self.assertEqual(digest, hashlib.sha256(payload).hexdigest())
        self.assertEqual(digest, self.poc_digest)
        self.assertEqual(json.loads(payload), self.value)

    def test_rewrite_of_identical_snapshot_is_idempotent_and_does_not_touch_blob(self):
        first = self.store.write_snapshot(self.run_id, self.value)
        before = self.blob().get_blob_properties()
        second = self.store.write_snapshot(self.run_id, copy.deepcopy(self.value))
        after = self.blob().get_blob_properties()
        self.assertEqual(first, second)
        self.assertEqual((before.etag, before.last_modified), (after.etag, after.last_modified))

    def test_different_snapshot_for_same_run_is_refused_and_original_survives(self):
        digest = self.store.write_snapshot(self.run_id, self.value)
        before = self.blob().get_blob_properties().etag
        changed = copy.deepcopy(self.value)
        changed["rules"] = changed["rules"][:-1]
        with self.assertRaisesRegex(EnterpriseStorageError, "does not match"):
            self.store.write_snapshot(self.run_id, changed)
        self.assertEqual(self.blob().get_blob_properties().etag, before)
        self.assertEqual(self.store.read_snapshot(self.run_id, digest), self.value)

    def test_service_enforces_create_if_absent_with_if_none_match(self):
        self.store.write_snapshot(self.run_id, self.value)
        before = self.blob().get_blob_properties().etag
        with self.assertRaises(ResourceExistsError) as caught:
            self.blob().upload_blob(b"{}", overwrite=False)
        self.assertEqual(caught.exception.status_code, 409)
        self.assertEqual(self.blob().get_blob_properties().etag, before)

    def test_concurrent_identical_writers_converge_on_one_blob(self):
        count = 8
        barrier = threading.Barrier(count)
        results, errors = [], []

        def writer():
            store = EnterpriseStorage(None, None, self.service.get_container_client(self.container.container_name))
            barrier.wait(timeout=10)
            try:
                results.append(store.write_snapshot(self.run_id, copy.deepcopy(self.value)))
            except Exception as error:  # reported below
                errors.append(error)

        threads = [threading.Thread(target=writer) for _ in range(count)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=30)
        self.assertEqual(errors, [])
        self.assertEqual(set(results), {self.poc_digest})
        self.assertEqual(len(results), count)
        self.assertEqual(len(list(self.container.list_blobs())), 1)

    def test_concurrent_conflicting_writers_have_exactly_one_winner(self):
        variants = []
        for index in range(6):
            value = copy.deepcopy(self.value)
            value["lists"]["former staff list"] = sorted({*value["lists"]["former staff list"],
                                                          f"candidate {index}"})
            variants.append(value)
        barrier = threading.Barrier(len(variants))
        outcomes = []

        def writer(value):
            store = EnterpriseStorage(None, None, self.service.get_container_client(self.container.container_name))
            barrier.wait(timeout=10)
            try:
                outcomes.append(("ok", store.write_snapshot(self.run_id, value)))
            except EnterpriseStorageError as error:
                outcomes.append(("conflict", str(error)))

        threads = [threading.Thread(target=writer, args=(value,)) for value in variants]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=30)
        winners = [digest for kind, digest in outcomes if kind == "ok"]
        self.assertEqual(len(outcomes), len(variants))
        self.assertEqual(len(winners), 1, outcomes)
        stored = self.blob().download_blob().readall()
        self.assertEqual(hashlib.sha256(stored).hexdigest(), winners[0])

    def test_read_verifies_the_content_hash(self):
        digest = self.store.write_snapshot(self.run_id, self.value)
        self.assertEqual(self.store.read_snapshot(self.run_id, digest), self.value)
        with self.assertRaisesRegex(EnterpriseStorageError, "integrity"):
            self.store.read_snapshot(self.run_id, "0" * 64)

    def test_missing_snapshot_is_not_silently_empty(self):
        with self.assertRaises(ResourceNotFoundError):
            self.store.read_snapshot(self.run_id, "0" * 64)

    def test_rules_stay_frozen_when_lists_and_rules_are_edited_later(self):
        digest = self.store.write_snapshot(self.run_id, self.value)
        edited_reader = EditedReader()
        edited_reader.rules = edited_reader.rules[:-1]
        _, _, edited_digest, edited_value = snapshot(edited_reader)
        self.assertNotEqual(edited_digest, digest)

        later_run = uuid.uuid4().hex
        later_digest = self.store.write_snapshot(later_run, edited_value)
        self.assertEqual(later_digest, edited_digest)

        # The running run still reads the original; the next run sees the edits.
        frozen_rules, frozen_lists = restore_snapshot(self.store.read_snapshot(self.run_id, digest))
        later_rules, later_lists = restore_snapshot(self.store.read_snapshot(later_run, later_digest))
        self.assertEqual(len(frozen_rules), len(self.value["rules"]))
        self.assertEqual(len(later_rules), len(frozen_rules) - 1)
        self.assertNotIn("added later", frozen_lists["former staff list"])
        self.assertIn("added later", later_lists["former staff list"])
        with self.assertRaisesRegex(EnterpriseStorageError, "does not match"):
            self.store.write_snapshot(self.run_id, edited_value)

    def test_tampered_blob_is_detected_on_read_and_on_rewrite(self):
        digest = self.store.write_snapshot(self.run_id, self.value)
        tampered = copy.deepcopy(self.value)
        tampered["rules"] = tampered["rules"][:-1]
        self.overwrite_raw(json.dumps(tampered, sort_keys=True, ensure_ascii=False).encode("utf-8"))
        with self.assertRaisesRegex(EnterpriseStorageError, "integrity"):
            self.store.read_snapshot(self.run_id, digest)
        with self.assertRaisesRegex(EnterpriseStorageError, "does not match"):
            self.store.write_snapshot(self.run_id, self.value)

    def test_single_byte_and_truncation_tampering_are_detected(self):
        digest = self.store.write_snapshot(self.run_id, self.value)
        payload = self.blob().download_blob().readall()
        for altered in (payload[:-1], payload + b" ", bytes([payload[0] ^ 1]) + payload[1:], b""):
            with self.subTest(length=len(altered)):
                self.overwrite_raw(altered)
                with self.assertRaisesRegex(EnterpriseStorageError, "integrity"):
                    self.store.read_snapshot(self.run_id, digest)

    def test_matching_digest_but_wrong_content_type_or_shape_is_still_rejected(self):
        for payload, message in ((b"not json", "not valid JSON"), (b'{"rules": []}', "invalid shape"),
                                 (b"[]", "invalid shape")):
            with self.subTest(payload=payload):
                run_id = uuid.uuid4().hex
                self.overwrite_raw(payload, run_id)
                with self.assertRaisesRegex(EnterpriseStorageError, message):
                    self.store.read_snapshot(run_id, hashlib.sha256(payload).hexdigest())

    def test_restored_snapshot_round_trips_through_the_real_blob(self):
        digest = self.store.write_snapshot(self.run_id, self.value)
        original = restore_snapshot(self.value)
        restored = restore_snapshot(self.store.read_snapshot(self.run_id, digest))
        self.assertEqual(restored[1], original[1])


if __name__ == "__main__":
    unittest.main()
