"""Unconnected admission-gate experiment; not authorization for live work."""

import re
import uuid

from azure.core import MatchConditions
from azure.core.exceptions import AzureError, ResourceNotFoundError
from azure.data.tables import TableErrorCode, UpdateMode

from enterprise_storage import EnterpriseStorageError, _table_continuation
from reset_poc import ResetError
from enterprise_workload_policy import AuthorizedWorkload


class EnterpriseAdmissionError(Exception):
    pass


def _identity(value):
    if not isinstance(value, str) or re.fullmatch(r"[0-9a-f]{32}", value) is None:
        raise EnterpriseAdmissionError("A lowercase UUID hex identifier is required")
    return value


def _partition(run_id):
    return f"admission-{_identity(run_id)}"


def _etag(entity):
    metadata = getattr(entity, "metadata", None)
    if not isinstance(metadata, dict) or not isinstance(metadata.get("etag"), str) or not metadata["etag"]:
        raise EnterpriseAdmissionError("The admission record has no version; reconcile")
    return metadata["etag"]


def _worker_id(entity, partition, run_id):
    worker_id = _identity(entity.get("worker_id"))
    if (entity.get("PartitionKey") != partition or entity.get("RowKey") != f"worker-{worker_id}"
            or entity.get("run_id") != run_id or entity.get("kind") != "worker"):
        raise EnterpriseAdmissionError("The worker record is invalid; reconcile")
    _etag(entity)
    return worker_id


class EnterpriseAdmission:
    def __init__(self, table, coordination):
        if not callable(getattr(coordination, "verify_enterprise_worker", None)):
            raise EnterpriseAdmissionError("An Enterprise coordinator is required")
        self.table = table
        self.coordination = coordination

    def _verify_coordinator(self, run_id, *, after_write=False):
        try:
            self.coordination.verify_enterprise_worker(run_id)
        except ResetError as error:
            message = ("The coordinator check failed after a write; outcome uncertain; reconcile"
                       if after_write else "The coordinator check failed; reconcile")
            raise EnterpriseAdmissionError(message) from error

    def _gate(self, run_id):
        partition = _partition(run_id)
        entity = self.table.get_entity(partition_key=partition, row_key="gate")
        if (entity.get("PartitionKey") != partition or entity.get("RowKey") != "gate"
                or entity.get("run_id") != run_id or entity.get("kind") != "gate"
                or entity.get("state") not in ("open", "draining")):
            raise EnterpriseAdmissionError("The admission gate is invalid; reconcile")
        _identity(entity.get("revision"))
        _etag(entity)
        return entity

    def open(self, run_id):
        partition = _partition(run_id)
        self._verify_coordinator(run_id)
        revision = uuid.uuid4().hex
        gate = {"PartitionKey": partition, "RowKey": "gate", "run_id": run_id,
                "kind": "gate", "state": "open", "revision": revision}
        try:
            self.table.create_entity(entity=gate)
            actual = self._gate(run_id)
        except AzureError as error:
            raise EnterpriseAdmissionError("The admission gate could not be established; reconcile") from error
        if actual["state"] != "open" or actual["revision"] != revision:
            raise EnterpriseAdmissionError("The admission gate could not be verified; reconcile")
        self._verify_coordinator(run_id, after_write=True)

    def admit(self, run_id, worker_id):
        partition = _partition(run_id)
        _identity(worker_id)
        self._verify_coordinator(run_id)
        try:
            gate = self._gate(run_id)
            if gate["state"] != "open":
                raise EnterpriseAdmissionError("Admissions are closed; reconcile")
            updated = dict(gate)
            updated["revision"] = uuid.uuid4().hex
            worker = {"PartitionKey": partition, "RowKey": f"worker-{worker_id}",
                      "run_id": run_id, "kind": "worker", "worker_id": worker_id}
            self._verify_coordinator(run_id)
            self.table.submit_transaction([
                ("update", updated, {"mode": UpdateMode.REPLACE, "etag": _etag(gate),
                                     "match_condition": MatchConditions.IfNotModified}),
                ("create", worker),
            ])
            actual = self.table.get_entity(partition_key=partition, row_key=worker["RowKey"])
        except AzureError as error:
            raise EnterpriseAdmissionError("Worker admission is unconfirmed; reconcile") from error
        if any(actual.get(key) != value for key, value in worker.items()):
            raise EnterpriseAdmissionError("Worker admission could not be verified; reconcile")
        _etag(actual)
        self._verify_coordinator(run_id, after_write=True)

    def admit_authorized(self, run_id, workload):
        """Admit a workload proven by validated claims; the worker ID is derived, not supplied.

        The derived ID is stable, so a second admission of the same identity in a run
        conflicts and needs reconciliation rather than silently re-admitting.
        """
        if not isinstance(workload, AuthorizedWorkload):
            raise EnterpriseAdmissionError("A validated workload identity is required")
        self.admit(run_id, workload.worker_id)

    def drain(self, run_id):
        _identity(run_id)
        self._verify_coordinator(run_id)
        try:
            gate = self._gate(run_id)
            if gate["state"] != "open":
                raise EnterpriseAdmissionError("Admissions are already closed; reconcile")
            updated = dict(gate)
            updated.update(state="draining", revision=uuid.uuid4().hex)
            self._verify_coordinator(run_id)
            self.table.update_entity(entity=updated, mode=UpdateMode.REPLACE,
                                     etag=_etag(gate), match_condition=MatchConditions.IfNotModified)
            actual = self._gate(run_id)
        except AzureError as error:
            raise EnterpriseAdmissionError("Admission drain is unconfirmed; reconcile") from error
        if actual["state"] != "draining" or actual["revision"] != updated["revision"]:
            raise EnterpriseAdmissionError("The admission drain could not be verified; reconcile")
        self._verify_coordinator(run_id, after_write=True)

    def observe_worker(self, run_id, worker_id):
        """Inspect one attempt record, not authorization or safe recovery."""
        partition = _partition(run_id)
        _identity(worker_id)
        try:
            entity = self.table.get_entity(partition_key=partition, row_key=f"worker-{worker_id}")
        except ResourceNotFoundError as error:
            if (error.status_code == 404
                    and getattr(error, "error_code", None) == TableErrorCode.entity_not_found):
                return {"worker_id": worker_id, "observation": "not_observed"}
            raise EnterpriseAdmissionError("Worker observation failed; reconcile") from error
        except AzureError as error:
            raise EnterpriseAdmissionError("Worker observation failed; reconcile") from error
        if _worker_id(entity, partition, run_id) != worker_id:
            raise EnterpriseAdmissionError("The worker record is invalid; reconcile")
        return {"worker_id": worker_id, "observation": "recorded"}

    def observe_workers_page(self, run_id, *, max_items, continuation=None):
        """List recorded attempts for investigation, not authorization or recovery."""
        partition = _partition(run_id)
        if isinstance(max_items, bool) or not isinstance(max_items, int) or not 1 <= max_items <= 1000:
            raise EnterpriseAdmissionError("A page limit between 1 and 1000 is required")
        token, last = None, None
        if continuation is not None:
            if (not isinstance(continuation, dict)
                    or set(continuation) != {"run_id", "page_size", "table_token", "last"}
                    or continuation["run_id"] != run_id
                    or isinstance(continuation["page_size"], bool)
                    or not isinstance(continuation["page_size"], int)
                    or continuation["page_size"] != max_items):
                raise EnterpriseAdmissionError("Invalid worker observation continuation")
            try:
                token = _table_continuation(continuation["table_token"])
            except EnterpriseStorageError as error:
                raise EnterpriseAdmissionError("Invalid worker observation continuation") from error
            last = continuation["last"]
            if token is None:
                raise EnterpriseAdmissionError("Invalid worker observation continuation")
            if last is not None:
                _identity(last)
        pages = self.table.query_entities(
            "PartitionKey eq @partition and RowKey ge @start and RowKey lt @end",
            parameters={"partition": partition, "start": "worker-", "end": "worker."},
            results_per_page=max_items).by_page(continuation_token=token)
        try:
            page = next(pages)
        except StopIteration as error:
            raise EnterpriseAdmissionError("Table query returned no page; reconcile") from error
        try:
            next_token = _table_continuation(pages.continuation_token)
        except EnterpriseStorageError as error:
            raise EnterpriseAdmissionError("Invalid worker observation continuation") from error
        if next_token is not None and next_token == token:
            raise EnterpriseAdmissionError("Table continuation did not advance; reconcile")
        workers = []
        seen_last = last or ""
        for entity in page:
            if len(workers) >= max_items:
                raise EnterpriseAdmissionError("Table page exceeded the requested limit; reconcile")
            worker_id = _worker_id(entity, partition, run_id)
            if worker_id <= seen_last:
                raise EnterpriseAdmissionError("The worker record is invalid; reconcile")
            workers.append(worker_id)
            seen_last = worker_id
        next_cursor = None if next_token is None else {
            "run_id": run_id, "page_size": max_items, "table_token": next_token, "last": seen_last or None}
        return {"worker_ids": workers, "pages_queried": 1, "continuation": next_cursor}
