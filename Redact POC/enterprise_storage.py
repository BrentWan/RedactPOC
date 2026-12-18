"""Azure Storage primitives for Enterprise runs; not connected to the runner."""

import hashlib
import json
import re
import uuid
from dataclasses import dataclass

from azure.core import MatchConditions
from azure.core.exceptions import ResourceExistsError, ResourceModifiedError
from azure.data.tables import UpdateMode

from enterprise_identity import enterprise_job_id


class EnterpriseStorageError(Exception):
    pass


@dataclass(frozen=True)
class EnterpriseClaim:
    run_id: str
    job_id: str
    token: str
    kind: str
    source: dict
    snapshot_digest: str


def _run_id(value):
    if not isinstance(value, str) or re.fullmatch(r"[0-9a-f]{32}", value) is None:
        raise EnterpriseStorageError("Run ID must be a lowercase UUID hex string")
    return value


def _digest(value):
    if not isinstance(value, str) or re.fullmatch(r"[0-9a-f]{64}", value) is None:
        raise EnterpriseStorageError("A valid SHA-256 digest is required")
    return value


def _json(value):
    try:
        return json.dumps(value, sort_keys=True, ensure_ascii=False, allow_nan=False)
    except (TypeError, ValueError) as error:
        raise EnterpriseStorageError("The value must be valid JSON") from error


def _job_keys(run_id, job_id):
    return f"{_run_id(run_id)}-{_digest(job_id)[:2]}", job_id


def decode_work_message(content):
    def unique_object(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise ValueError("Duplicate message field")
            result[key] = value
        return result

    if not isinstance(content, str):
        raise EnterpriseStorageError("The work message is invalid")
    try:
        message = json.loads(content, object_pairs_hook=unique_object)
    except ValueError as error:
        raise EnterpriseStorageError("The work message is invalid") from error
    if not isinstance(message, dict) or set(message) != {"run_id", "job_id"}:
        raise EnterpriseStorageError("The work message is invalid")
    _job_keys(message["run_id"], message["job_id"])
    return message["run_id"], message["job_id"]


def _source(kind, source):
    if not isinstance(source, dict) or kind not in ("document", "email"):
        raise EnterpriseStorageError("The source metadata is invalid")
    required = (("drive_item_id", "name", "content_etag", "list_etag")
                if kind == "document" else ("message_id", "change_key", "folder_id"))
    if any(not isinstance(source.get(key), str) or not source[key].strip() for key in required):
        raise EnterpriseStorageError("The source metadata is incomplete")
    folders = source.get("folders")
    if (not isinstance(folders, (tuple, list))
            or any(not isinstance(folder, str) or not folder.strip() for folder in folders)):
        raise EnterpriseStorageError("The source folders are invalid")
    if kind == "document":
        identity = source.get("list_item_id")
        if isinstance(identity, bool) or not isinstance(identity, int) or identity < 1:
            raise EnterpriseStorageError("The document identity is invalid")
        source_id = str(identity)
    else:
        source_id = source["message_id"]
    return source_id, {**source, "folders": tuple(folders)}


class EnterpriseStorage:
    def __init__(self, table, queue, snapshot_container):
        self.table = table
        self.queue = queue
        self.snapshot_container = snapshot_container

    def write_snapshot(self, run_id, value):
        _run_id(run_id)
        if not isinstance(value, dict) or set(value) != {"rules", "lists"}:
            raise EnterpriseStorageError("The run snapshot must contain rules and lists")
        payload = _json(value).encode("utf-8")
        digest = hashlib.sha256(payload).hexdigest()
        blob = self.snapshot_container.get_blob_client(f"{run_id}.json")
        try:
            blob.upload_blob(payload, overwrite=False)
        except ResourceExistsError:
            pass
        actual = blob.download_blob().readall()
        if actual != payload:
            raise EnterpriseStorageError("The existing run snapshot does not match; reconcile")
        return digest

    def read_snapshot(self, run_id, expected_digest):
        _run_id(run_id)
        _digest(expected_digest)
        blob = self.snapshot_container.get_blob_client(f"{run_id}.json")
        payload = blob.download_blob().readall()
        if hashlib.sha256(payload).hexdigest() != expected_digest:
            raise EnterpriseStorageError("The run snapshot failed integrity verification")
        try:
            value = json.loads(payload)
        except (ValueError, UnicodeDecodeError) as error:
            raise EnterpriseStorageError("The run snapshot is not valid JSON") from error
        if not isinstance(value, dict) or set(value) != {"rules", "lists"}:
            raise EnterpriseStorageError("The run snapshot has an invalid shape")
        return value

    def create_job(self, run_id, kind, source_id, source, snapshot_digest):
        _run_id(run_id)
        _digest(snapshot_digest)
        actual_id, normalised = _source(kind, source)
        if not isinstance(source_id, str) or source_id != actual_id:
            raise EnterpriseStorageError("The source identity does not match")
        payload = _json(normalised)
        if len(payload.encode("utf-16-le")) > 60000:
            raise EnterpriseStorageError("The source metadata is too large for a table entity")
        job_id = enterprise_job_id(kind, source_id)
        partition, row = _job_keys(run_id, job_id)
        entity = {"PartitionKey": partition, "RowKey": row, "run_id": run_id,
                  "kind": kind, "source": payload, "snapshot_digest": snapshot_digest,
                  "state": "pending", "claim_token": ""}
        try:
            self.table.create_entity(entity=entity)
        except ResourceExistsError:
            for attempt in range(3):
                actual = self.table.get_entity(partition_key=partition, row_key=row)
                self._validate_entity(actual, run_id, job_id)
                if all(actual.get(key) == entity[key]
                       for key in ("run_id", "kind", "source", "snapshot_digest")):
                    return job_id
                if actual["state"] == "reconciliation":
                    break
                updated = dict(actual)
                updated.update(state="reconciliation", claim_token="", prior_state=actual["state"])
                try:
                    self._replace(actual, updated)
                    break
                except ResourceModifiedError:
                    if attempt == 2:
                        raise EnterpriseStorageError(
                            "Conflicting job changed repeatedly; stop and reconcile") from None
            raise EnterpriseStorageError("Conflicting job metadata; stop and reconcile") from None
        return job_id

    def publish(self, run_id, job_id):
        partition, row = _job_keys(run_id, job_id)
        entity = self.table.get_entity(partition_key=partition, row_key=row)
        self._validate_entity(entity, run_id, job_id)
        if entity["state"] != "pending":
            raise EnterpriseStorageError("Only pending jobs can be published")
        self._enqueue(run_id, job_id)

    def republish_pending(self, run_id):
        """Resend pending jobs; the returned send count is not a completion count."""
        _run_id(run_id)
        published = 0
        for shard in range(256):
            partition = f"{run_id}-{shard:02x}"
            entities = self.table.query_entities(
                "PartitionKey eq @partition and state eq @state",
                parameters={"partition": partition, "state": "pending"})
            for entity in entities:
                job_id = entity.get("RowKey")
                self._validate_entity(entity, run_id, job_id)
                if entity["state"] != "pending":
                    continue
                self._enqueue(run_id, job_id)
                published += 1
        return published

    def _enqueue(self, run_id, job_id):
        self.queue.send_message(_json({"run_id": run_id, "job_id": job_id}), time_to_live=-1)

    def claim(self, run_id, job_id):
        partition, row = _job_keys(run_id, job_id)
        entity = self.table.get_entity(partition_key=partition, row_key=row)
        self._validate_entity(entity, run_id, job_id)
        if entity["state"] != "pending":
            return None
        try:
            source = json.loads(entity["source"])
        except (ValueError, TypeError) as error:
            raise EnterpriseStorageError("Source metadata is invalid; reconcile") from error
        source_id, source = _source(entity["kind"], source)
        if enterprise_job_id(entity["kind"], source_id) != job_id:
            raise EnterpriseStorageError("Source identity does not match the job; reconcile")
        token = uuid.uuid4().hex
        updated = dict(entity)
        updated.update(state="claimed", claim_token=token)
        try:
            self._replace(entity, updated)
        except ResourceModifiedError:
            return None
        return EnterpriseClaim(run_id, job_id, token, entity["kind"], source, entity["snapshot_digest"])

    def finish(self, claim, outcome, *, processing_status=None):
        if outcome not in ("completed", "held"):
            raise EnterpriseStorageError("The outcome must be completed or held")
        if (processing_status is not None
                and (not isinstance(processing_status, str)
                     or re.fullmatch(r"[a-z][a-z_]{0,79}", processing_status) is None)):
            raise EnterpriseStorageError("The processing status is invalid")
        partition, row = _job_keys(claim.run_id, claim.job_id)
        entity = self.table.get_entity(partition_key=partition, row_key=row)
        self._validate_entity(entity, claim.run_id, claim.job_id)
        if entity["state"] != "claimed" or entity["claim_token"] != claim.token:
            raise EnterpriseStorageError("The claim is no longer valid; reconcile")
        updated = dict(entity)
        updated.update(state=outcome, claim_token="")
        if processing_status is not None:
            updated["processing_status"] = processing_status
        try:
            self._replace(entity, updated)
        except ResourceModifiedError as error:
            raise EnterpriseStorageError("The job changed before completion; reconcile") from error

    def verify_finished(self, run_id, job_id, *, outcome, processing_status):
        if (outcome not in ("completed", "held") or not isinstance(processing_status, str)
                or re.fullmatch(r"[a-z][a-z_]{0,79}", processing_status) is None
                or (outcome == "completed") != (processing_status == "success")):
            raise EnterpriseStorageError("The expected job result is invalid")
        partition, row = _job_keys(run_id, job_id)
        entity = self.table.get_entity(partition_key=partition, row_key=row)
        self._validate_entity(entity, run_id, job_id)
        if entity["state"] != outcome or entity.get("processing_status") != processing_status:
            raise EnterpriseStorageError("The job result could not be verified; reconcile")

    def observe_job(self, run_id, job_id):
        """Read the recorded state without authorizing any recovery action."""
        partition, row = _job_keys(run_id, job_id)
        entity = self.table.get_entity(partition_key=partition, row_key=row)
        self._validate_entity(entity, run_id, job_id)
        state = entity["state"]
        status = None
        if state in ("completed", "held") and "processing_status" in entity:
            status = entity["processing_status"]
            if (not isinstance(status, str) or re.fullmatch(r"[a-z][a-z_]{0,79}", status) is None
                    or (state == "completed") != (status == "success")):
                raise EnterpriseStorageError("The recorded job result is invalid; reconcile")
        return {"state": state, "processing_status": status}

    @staticmethod
    def _validate_entity(entity, run_id, job_id):
        partition, row = _job_keys(run_id, job_id)
        if (entity.get("PartitionKey") != partition or entity.get("RowKey") != row
                or entity.get("run_id") != run_id or entity.get("kind") not in ("document", "email")
                or entity.get("state") not in ("pending", "claimed", "completed", "held", "reconciliation")
                or not isinstance(entity.get("source"), str)
                or not isinstance(entity.get("claim_token"), str)):
            raise EnterpriseStorageError("The job record is invalid; reconcile")
        token = entity["claim_token"]
        if ((entity["state"] == "claimed" and re.fullmatch(r"[0-9a-f]{32}", token) is None)
                or (entity["state"] != "claimed" and token != "")):
            raise EnterpriseStorageError("The job claim is invalid; reconcile")
        _digest(entity.get("snapshot_digest"))
        metadata = getattr(entity, "metadata", None)
        if not isinstance(metadata, dict) or not isinstance(metadata.get("etag"), str) or not metadata["etag"]:
            raise EnterpriseStorageError("The job record has no version; reconcile")

    def _replace(self, existing, updated):
        self.table.update_entity(entity=updated, mode=UpdateMode.REPLACE,
                                 etag=existing.metadata["etag"],
                                 match_condition=MatchConditions.IfNotModified)
