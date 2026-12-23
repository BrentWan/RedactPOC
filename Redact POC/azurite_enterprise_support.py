"""Shared setup for opt-in Enterprise tests against a dedicated, local Azurite instance.

Set AZURITE_TABLE_TEST_PORT (required) and AZURITE_QUEUE_TEST_PORT (optional) to ports of a
loopback-only Azurite using the public development account. Fictional data only."""

import os
import re
import threading
import unittest
import uuid

from azure.data.tables import TableServiceClient
from azure.storage.queue import QueueServiceClient

from enterprise_identity import enterprise_job_id
from enterprise_storage import EnterpriseStorage
from run_poc import snapshot
from test_enterprise_storage import FakeContainer
from test_run_poc import FakeReader

TABLE_PORT = os.environ.get("AZURITE_TABLE_TEST_PORT")
QUEUE_PORT = os.environ.get("AZURITE_QUEUE_TEST_PORT")
SKIP_REASON = "Set AZURITE_TABLE_TEST_PORT for a dedicated local Azurite instance"


def _port(value):
    if re.fullmatch(r"[1-9][0-9]{0,4}", value or "") is None or not 1024 <= int(value) <= 65535:
        raise ValueError("Azurite test ports must be local ports between 1024 and 65535")
    return int(value)


def document_source(item_id):
    return {"list_item_id": item_id, "drive_item_id": f"drive-{item_id}", "name": "fictional.txt",
            "content_etag": "v1", "list_etag": "v2", "folders": ("synthetic",)}


class FirstReadBarrier:
    """Wrap a table so each calling thread's first job read waits for the other thread."""

    def __init__(self, table, barrier):
        self.table = table
        self.barrier = barrier
        self.seen = threading.local()

    def get_entity(self, *, partition_key, row_key):
        entity = self.table.get_entity(partition_key=partition_key, row_key=row_key)
        if not getattr(self.seen, "waited", False):
            self.seen.waited = True
            self.barrier.wait(timeout=10)
        return entity

    def __getattr__(self, name):
        return getattr(self.table, name)


@unittest.skipUnless(TABLE_PORT is not None, SKIP_REASON)
class AzuriteEnterpriseCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        credential = TableServiceClient.from_connection_string("UseDevelopmentStorage=true").credential
        cls.service = TableServiceClient(
            endpoint=f"http://127.0.0.1:{_port(TABLE_PORT)}/devstoreaccount1", credential=credential,
            retry_total=0, connection_timeout=5, read_timeout=5)
        cls.queue_service = None
        if QUEUE_PORT is not None:
            queue_credential = QueueServiceClient.from_connection_string(
                "UseDevelopmentStorage=true").credential
            cls.queue_service = QueueServiceClient(
                account_url=f"http://127.0.0.1:{_port(QUEUE_PORT)}/devstoreaccount1",
                credential=queue_credential)

    @classmethod
    def tearDownClass(cls):
        cls.service.close()
        if cls.queue_service is not None:
            cls.queue_service.close()

    def setUp(self):
        self.table_name = f"redacttest{uuid.uuid4().hex}"
        self.table = self.service.create_table(table_name=self.table_name)
        self.addCleanup(self.table.delete_table)
        self.queue = None
        if self.queue_service is not None:
            self.queue = self.queue_service.create_queue(f"redacttest{uuid.uuid4().hex}")
            self.addCleanup(self.queue.delete_queue)
        self.run_id = uuid.uuid4().hex
        self.container = FakeContainer()  # snapshots are blobs; only Table and Queue are emulated here
        self.store = self.make_store(self.table)
        self.digest = self.store.write_snapshot(self.run_id, snapshot(FakeReader())[3])
        self.next_item = 100

    def make_store(self, table):
        return EnterpriseStorage(table, self.queue, self.container)

    def other_store(self, barrier=None):
        table = self.service.get_table_client(self.table_name)
        return self.make_store(table if barrier is None else FirstReadBarrier(table, barrier))

    def add_job(self):
        self.next_item += 1
        source = document_source(self.next_item)
        return self.store.create_job(self.run_id, "document", str(self.next_item), source, self.digest)

    def job_id_for(self, item_id):
        return enterprise_job_id("document", str(item_id))

    def row(self, job_id):
        return self.table.get_entity(partition_key=f"{self.run_id}-{job_id[:2]}", row_key=job_id)
