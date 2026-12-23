"""Azure Storage primitives for Enterprise runs; not connected to the runner."""

import hashlib
import json
import re
import uuid
from copy import deepcopy
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

from azure.core import MatchConditions
from azure.core.exceptions import ResourceExistsError, ResourceModifiedError, ResourceNotFoundError
from azure.data.tables import UpdateMode

from enterprise_identity import enterprise_job_id
from run_poc import restore_snapshot


class EnterpriseStorageError(Exception):
    pass


class ClaimNotCurrentError(EnterpriseStorageError):
    """The job no longer shows this exact claim (token and fence); the holder must stop."""


@dataclass(frozen=True)
class EnterpriseClaim:
    run_id: str
    job_id: str
    token: str
    kind: str
    source: dict
    snapshot_digest: str
    fence: int = 0
    # Optional write guard attached by the worker; effects call guard.check() immediately before writing.
    guard: object = field(default=None, compare=False, repr=False)


RECONCILIATION_REASONS = ("metadata_conflict", "processor_failure", "snapshot_failure",
                          "intent_failure", "interrupted_claim", "uncertain_write",
                          "finish_failure")
QUARANTINE_REASONS = ("processor_failure", "snapshot_failure", "intent_failure", "finish_failure")
RESOLVABLE_STATUSES = {
    "success", "stopped", "existing", "uncertain", "to_be_checked",
    "awaiting_cost_reconciliation", "awaiting_email_review",
    "awaiting_mailbox_update", "awaiting_final_verification",
    "awaiting_label_policy", "awaiting_label_review", "awaiting_label_assignment",
}
INTENT_STATES = ("", "in_flight", "committed")
JOB_STATES = ("pending", "claimed", "completed", "held", "reconciliation")
MAX_PAGE_SIZE = 1000
CHANGED_AT_FORMAT = "%Y-%m-%dT%H:%M:%S.%fZ"
MAX_RECORD_CHARS = 30000  # keeps a checkpoint or ledger payload inside one Table string property
MAX_LEASE_SECONDS = 7 * 24 * 60 * 60
HEARTBEAT_ATTEMPTS = 3


@dataclass(frozen=True)
class StoredRecord:
    """A checkpoint read with the version a conditional write must present."""
    value: dict
    version: str


@dataclass(frozen=True)
class LedgerEntry:
    key: str
    item_ids: tuple
    page: int


@dataclass(frozen=True)
class ReconciliationEvidence:
    """Verified destination state, produced only by an independent read of SharePoint/mailbox/audit."""
    run_id: str
    job_id: str
    intent_id: str
    fence: int
    destination: str  # "absent" proves no write landed; "complete" proves the write finished
    processing_status: str | None
    verified_by: str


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


def _record_name(value):
    if not isinstance(value, str) or re.fullmatch(r"[A-Za-z0-9._-]{1,200}", value) is None:
        raise EnterpriseStorageError("A valid record name is required")
    return value


def _page_size(value):
    if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= MAX_PAGE_SIZE:
        raise EnterpriseStorageError("A page limit between 1 and 1000 is required")
    return value


def _shard_range(first_shard, end_shard):
    if (any(isinstance(value, bool) or not isinstance(value, int) for value in (first_shard, end_shard))
            or not 0 <= first_shard < end_shard <= 256):
        raise EnterpriseStorageError("A valid shard range within 0 and 256 is required")


def _parse_changed_at(value):
    try:
        if not isinstance(value, str):
            raise ValueError
        return datetime.strptime(value, CHANGED_AT_FORMAT).replace(tzinfo=timezone.utc)
    except ValueError:
        raise EnterpriseStorageError("The job change time is invalid; reconcile") from None


def _table_continuation(value):
    if value is None:
        return None
    if (not isinstance(value, dict) or set(value) != {"PartitionKey", "RowKey"}
            or any(item is not None and not isinstance(item, str) for item in value.values())
            or not any(value.values())):
        raise EnterpriseStorageError("Invalid Table continuation; reconcile")
    return dict(value)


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


def _source_payload(source):
    payload = _json(source)
    if len(payload.encode("utf-16-le")) > 60000:
        raise EnterpriseStorageError("The source metadata is too large for a table entity")
    return payload


class EnterpriseStorage:
    def __init__(self, table, queue, snapshot_container, clock=None):
        self.table = table
        self.queue = queue
        self.snapshot_container = snapshot_container
        self._clock = clock or (lambda: datetime.now(timezone.utc))

    def utcnow(self):
        """The injected storage clock as an aware UTC datetime."""
        value = self._clock()
        if not isinstance(value, datetime) or value.tzinfo is None:
            raise EnterpriseStorageError("The storage clock must return a timezone-aware datetime")
        return value.astimezone(timezone.utc)

    def _now(self):
        return self.utcnow().strftime(CHANGED_AT_FORMAT)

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

    def create_job(self, run_id, kind, source_id, source, snapshot_digest, discovery_page=None):
        _run_id(run_id)
        _digest(snapshot_digest)
        if discovery_page is not None and (isinstance(discovery_page, bool)
                                           or not isinstance(discovery_page, int) or discovery_page < 0):
            raise EnterpriseStorageError("The discovery page must be a non-negative integer")
        actual_id, normalised = _source(kind, source)
        if not isinstance(source_id, str) or source_id != actual_id:
            raise EnterpriseStorageError("The source identity does not match")
        payload = _source_payload(normalised)
        job_id = enterprise_job_id(kind, source_id)
        partition, row = _job_keys(run_id, job_id)
        entity = {"PartitionKey": partition, "RowKey": row, "run_id": run_id,
                  "kind": kind, "source": payload, "snapshot_digest": snapshot_digest,
                  "state": "pending", "claim_token": "", "changed_at": self._now()}
        if discovery_page is not None:
            entity["discovery_page"] = discovery_page  # first page that listed the job; not compared on replay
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
                updated.update(state="reconciliation", claim_token="", prior_state=actual["state"],
                               reconciliation_reason="metadata_conflict")
                try:
                    self._replace(actual, updated)
                    break
                except ResourceModifiedError:
                    if attempt == 2:
                        raise EnterpriseStorageError(
                            "Conflicting job changed repeatedly; stop and reconcile") from None
            raise EnterpriseStorageError("Conflicting job metadata; stop and reconcile") from None
        return job_id

    def read_discovery_page(self, run_id, job_id):
        """Page that first listed the job, or None when no record exists; a record without one fails closed."""
        partition, row = _job_keys(run_id, job_id)
        try:
            entity = self.table.get_entity(partition_key=partition, row_key=row)
        except ResourceNotFoundError:
            return None
        self._validate_entity(entity, run_id, job_id)
        page = entity.get("discovery_page")
        if isinstance(page, bool) or not isinstance(page, int) or page < 0:
            raise EnterpriseStorageError("The job has no recorded discovery page; reconcile")
        return page

    def stage_discovered_batch(self, run_id, *, snapshot_digest, entries, max_items, discovery_page=None):
        """Stage a bounded set of supplied sources without publishing or declaring discovery complete."""
        _run_id(run_id)
        _digest(snapshot_digest)
        if (isinstance(max_items, bool) or not isinstance(max_items, int) or not 1 <= max_items <= 1000
                or not isinstance(entries, (list, tuple)) or len(entries) > max_items):
            raise EnterpriseStorageError("A bounded discovery batch of at most 1000 items is required")
        prepared = []
        seen = set()
        for entry in entries:
            if not isinstance(entry, dict) or set(entry) != {"kind", "source"}:
                raise EnterpriseStorageError("The discovery entry is invalid")
            kind = entry["kind"]
            source_id, normalised = _source(kind, entry["source"])
            identity = (kind, source_id)
            if identity in seen:
                raise EnterpriseStorageError("The discovery batch contains duplicate identities")
            seen.add(identity)
            captured = deepcopy(normalised)
            _source_payload(captured)
            prepared.append((kind, source_id, captured))
        restore_snapshot(self.read_snapshot(run_id, snapshot_digest))
        for kind, source_id, source in prepared:
            self.create_job(run_id, kind, source_id, source, snapshot_digest, discovery_page)
        return {"observed": len(prepared)}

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

    def republish_pending_batch(self, run_id, *, max_messages, max_partitions, continuation=None):
        """Bound one rescan; its continuation does not establish run completeness."""
        _run_id(run_id)
        if (isinstance(max_messages, bool) or not isinstance(max_messages, int) or max_messages < 1
                or isinstance(max_partitions, bool) or not isinstance(max_partitions, int)
                or not 1 <= max_partitions <= 256):
            raise EnterpriseStorageError("Positive message and partition limits are required")
        shard, after = 0, None
        if continuation is not None:
            if (not isinstance(continuation, dict)
                    or set(continuation) != {"run_id", "shard", "after"}
                    or continuation["run_id"] != run_id):
                raise EnterpriseStorageError("Invalid republication continuation")
            shard, after = continuation["shard"], continuation["after"]
            if isinstance(shard, bool) or not isinstance(shard, int) or not 0 <= shard < 256:
                raise EnterpriseStorageError("Invalid republication continuation")
            if after is not None:
                _digest(after)
                if after[:2] != f"{shard:02x}":
                    raise EnterpriseStorageError("Invalid republication continuation")

        published = 0
        partitions = 0
        while shard < 256 and partitions < max_partitions:
            partition = f"{run_id}-{shard:02x}"
            last = after or ""
            entities = self.table.query_entities(
                "PartitionKey eq @partition and state eq @state and RowKey gt @after",
                parameters={"partition": partition, "state": "pending", "after": last},
                results_per_page=min(max_messages, 1000))
            partitions += 1
            for entity in entities:
                job_id = entity.get("RowKey")
                if entity.get("PartitionKey") != partition:
                    raise EnterpriseStorageError("Unexpected republication partition; reconcile")
                self._validate_entity(entity, run_id, job_id)
                if job_id <= last:
                    raise EnterpriseStorageError("Invalid republication ordering; reconcile")
                last = job_id
                if entity["state"] != "pending":
                    continue
                self._enqueue(run_id, job_id)
                published += 1
                if published == max_messages:
                    return {"published": published, "partitions_queried": partitions,
                            "continuation": {"run_id": run_id, "shard": shard, "after": job_id}}
            shard += 1
            after = None
        next_cursor = None if shard == 256 else {"run_id": run_id, "shard": shard, "after": None}
        return {"published": published, "partitions_queried": partitions, "continuation": next_cursor}

    def republish_pending_page(self, run_id, *, max_messages, continuation=None):
        """Process at most one Table service page; a cursor is not proof of completion."""
        ready, next_cursor = self._read_job_page(run_id, "pending", max_messages, continuation)
        for job_id in ready:
            self._enqueue(run_id, job_id)
        return {"published": len(ready), "pages_queried": 1, "continuation": next_cursor}

    def observe_investigation_page(self, run_id, *, state, max_items, continuation=None):
        """List references for investigation, not authorization or completion."""
        if state not in ("claimed", "held", "reconciliation"):
            raise EnterpriseStorageError("An investigable job state is required")
        job_ids, next_cursor = self._read_job_page(run_id, state, max_items, continuation)
        return {"job_ids": job_ids, "pages_queried": 1, "continuation": next_cursor}

    def _read_job_page(self, run_id, state, page_size, continuation):
        _run_id(run_id)
        if (isinstance(page_size, bool) or not isinstance(page_size, int)
                or not 1 <= page_size <= 1000):
            raise EnterpriseStorageError("A page limit between 1 and 1000 is required")
        shard, token, last = 0, None, None
        if continuation is not None:
            keys = {"run_id", "shard", "table_token", "last", "page_size"}
            if state != "pending":
                keys.add("state")
            if (not isinstance(continuation, dict)
                    or set(continuation) != keys
                    or continuation["run_id"] != run_id or isinstance(continuation["page_size"], bool)
                    or not isinstance(continuation["page_size"], int)
                    or continuation["page_size"] != page_size
                    or (state != "pending" and continuation["state"] != state)):
                raise EnterpriseStorageError("Invalid page continuation")
            shard, token, last = continuation["shard"], _table_continuation(continuation["table_token"]), \
                continuation["last"]
            if isinstance(shard, bool) or not isinstance(shard, int) or not 0 <= shard < 256:
                raise EnterpriseStorageError("Invalid page continuation")
            if last is not None:
                _digest(last)
                if last[:2] != f"{shard:02x}":
                    raise EnterpriseStorageError("Invalid page continuation")
            if token is None and last is not None:
                raise EnterpriseStorageError("Invalid page continuation")

        partition = f"{run_id}-{shard:02x}"
        pages = self.table.query_entities(
            "PartitionKey eq @partition and state eq @state",
            parameters={"partition": partition, "state": state},
            results_per_page=page_size).by_page(continuation_token=token)
        try:
            page = next(pages)
        except StopIteration as error:
            raise EnterpriseStorageError("Table query returned no page; reconcile") from error
        next_token = _table_continuation(pages.continuation_token)
        if next_token is not None and next_token == token:
            raise EnterpriseStorageError("Table continuation did not advance; reconcile")
        ready = []
        seen_last = last or ""
        count = 0
        for entity in page:
            count += 1
            if count > page_size:
                raise EnterpriseStorageError("Table page exceeded the requested limit; reconcile")
            job_id = entity.get("RowKey")
            if entity.get("PartitionKey") != partition:
                raise EnterpriseStorageError("Unexpected job page partition; reconcile")
            self._validate_entity(entity, run_id, job_id)
            if job_id <= seen_last:
                raise EnterpriseStorageError("Invalid job page ordering; reconcile")
            seen_last = job_id
            if entity["state"] == state:
                ready.append(job_id)
        if next_token is None:
            shard += 1
            seen_last = ""
        next_cursor = None if shard == 256 else {
            "run_id": run_id, "shard": shard, "table_token": next_token,
            "last": seen_last or None, "page_size": page_size}
        if next_cursor is not None and state != "pending":
            next_cursor["state"] = state
        return ready, next_cursor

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
        fence = self._fence(entity) + 1
        updated.update(state="claimed", claim_token=token, fence=fence, intent="", intent_id="")
        try:
            self._replace(entity, updated)
        except ResourceModifiedError:
            return None
        return EnterpriseClaim(run_id, job_id, token, entity["kind"], source, entity["snapshot_digest"],
                               fence)

    def begin_write_intent(self, claim):
        """Durably record, before any external write, that this fenced claim may have written."""
        partition, row = _job_keys(claim.run_id, claim.job_id)
        entity = self.table.get_entity(partition_key=partition, row_key=row)
        self._validate_entity(entity, claim.run_id, claim.job_id)
        if (entity["state"] != "claimed" or entity["claim_token"] != claim.token
                or self._fence(entity) != claim.fence or entity.get("intent", "") != ""):
            raise EnterpriseStorageError("The claim is no longer valid; reconcile")
        intent_id = uuid.uuid4().hex
        updated = dict(entity)
        updated.update(intent="in_flight", intent_id=intent_id)
        try:
            self._replace(entity, updated)
        except ResourceModifiedError as error:
            raise EnterpriseStorageError("The job changed before write intent; reconcile") from error
        return intent_id

    def verify_claim_current(self, claim):
        """Re-read the job and raise unless this exact claim (token and fence) still holds it.

        This narrows, but cannot close, the window between the check and an external write."""
        partition, row = _job_keys(claim.run_id, claim.job_id)
        entity = self.table.get_entity(partition_key=partition, row_key=row)
        self._validate_entity(entity, claim.run_id, claim.job_id)
        if (entity["state"] != "claimed" or entity["claim_token"] != claim.token
                or self._fence(entity) != claim.fence):
            raise ClaimNotCurrentError("The claim is no longer valid; reconcile")

    @staticmethod
    def _heartbeat_keys(run_id, job_id):
        return f"heartbeat-{_run_id(run_id)}-{_digest(job_id)[:2]}", job_id

    @staticmethod
    def _heartbeat_record(entity):
        try:
            fence, seq = entity["fence"], entity["seq"]
            if (any(isinstance(value, bool) or not isinstance(value, int) or value < 0
                    for value in (fence, seq))
                    or re.fullmatch(r"[0-9a-f]{32}", entity["token"]) is None):
                raise ValueError
            return {"fence": fence, "seq": seq, "token": entity["token"],
                    "beat_at": _parse_changed_at(entity["beat_at"]),
                    "lease_until": _parse_changed_at(entity["lease_until"])}
        except (KeyError, TypeError, ValueError):
            raise EnterpriseStorageError("The heartbeat record is invalid; reconcile") from None
        except EnterpriseStorageError:
            raise EnterpriseStorageError("The heartbeat record is invalid; reconcile") from None

    def record_heartbeat(self, claim, *, lease_seconds):
        """Record that this fence-current claim holder is alive, in a row apart from the job.

        The job row is only read, so a heartbeat can never make a worker's own conditional job write
        fail. The fence is checked first and the heartbeat is replaced only if unchanged since it was
        read; a newer fence in the heartbeat row also stops the writer. The two rows cannot be updated
        atomically, so a heartbeat may land just after a fence: it then reports a holder that was alive
        a moment ago, which can only delay a sweep, never cause one."""
        if (isinstance(lease_seconds, bool) or not isinstance(lease_seconds, (int, float))
                or not 0 < lease_seconds <= MAX_LEASE_SECONDS):
            raise EnterpriseStorageError("A valid lease length is required")
        self.verify_claim_current(claim)
        partition, row = self._heartbeat_keys(claim.run_id, claim.job_id)
        for _ in range(HEARTBEAT_ATTEMPTS):
            beat_at = self.utcnow()
            try:
                existing = self.table.get_entity(partition_key=partition, row_key=row)
            except ResourceNotFoundError:
                existing = None
            seq = 1
            if existing is not None:
                previous = self._heartbeat_record(existing)
                if previous["fence"] > claim.fence:
                    raise ClaimNotCurrentError("A newer claim holds the job; stop")
                if previous["fence"] == claim.fence and previous["token"] == claim.token:
                    seq = previous["seq"] + 1
                    beat_at = max(beat_at, previous["beat_at"])  # never move a holder's heartbeat back
            entity = {"PartitionKey": partition, "RowKey": row, "token": claim.token, "fence": claim.fence,
                      "seq": seq, "beat_at": beat_at.strftime(CHANGED_AT_FORMAT),
                      "lease_until": (beat_at + timedelta(seconds=lease_seconds)).strftime(
                          CHANGED_AT_FORMAT)}
            try:
                if existing is None:
                    self.table.create_entity(entity=entity)
                else:
                    self.table.update_entity(entity=entity, mode=UpdateMode.REPLACE,
                                             etag=existing.metadata["etag"],
                                             match_condition=MatchConditions.IfNotModified)
            except (ResourceExistsError, ResourceModifiedError):
                continue
            return {"beat_at": beat_at, "seq": seq}
        raise EnterpriseStorageError("The heartbeat changed concurrently; reconcile")

    def read_liveness_evidence(self, run_id, job_id):
        """Read-only evidence for the lease probe: the job's state and change time plus its heartbeat.

        Neither field proves a holder stopped; a missing heartbeat is reported as None."""
        partition, row = _job_keys(run_id, job_id)
        entity = self.table.get_entity(partition_key=partition, row_key=row)
        self._validate_entity(entity, run_id, job_id)
        changed = entity.get("changed_at")
        heartbeat = None
        hb_partition, hb_row = self._heartbeat_keys(run_id, job_id)
        try:
            heartbeat = self._heartbeat_record(
                self.table.get_entity(partition_key=hb_partition, row_key=hb_row))
        except ResourceNotFoundError:
            pass
        return {"state": entity["state"], "fence": self._fence(entity),
                "changed_at": None if changed is None else _parse_changed_at(changed),
                "heartbeat": heartbeat}

    def quarantine_uncertain_claim(self, run_id, job_id, *, reason="interrupted_claim",
                                   quiet_seconds=None):
        """Fence out a claim whose holder is unproven; it blocks retry but never releases the job.

        ``quiet_seconds`` records a quiet period: an "absent" resolution is refused until it elapses,
        bounding a fenced-out holder's last in-flight write."""
        if reason not in ("interrupted_claim", "uncertain_write"):
            raise EnterpriseStorageError("The quarantine reason is invalid")
        if quiet_seconds is not None and (isinstance(quiet_seconds, bool)
                                          or not isinstance(quiet_seconds, (int, float))
                                          or not 0 < quiet_seconds <= 7 * 24 * 60 * 60):
            raise EnterpriseStorageError("The quiet period is invalid")
        partition, row = _job_keys(run_id, job_id)
        entity = self.table.get_entity(partition_key=partition, row_key=row)
        self._validate_entity(entity, run_id, job_id)
        if entity["state"] != "claimed":
            raise EnterpriseStorageError("Only a claimed job can be quarantined; reconcile")
        updated = dict(entity)
        updated.update(state="reconciliation", claim_token="", prior_state="claimed",
                       reconciliation_reason=reason, fence=self._fence(entity) + 1)
        if quiet_seconds is not None:
            fenced_at = self._clock().astimezone(timezone.utc)
            updated["quiet_until"] = (fenced_at + timedelta(seconds=quiet_seconds)).strftime(
                CHANGED_AT_FORMAT)
        try:
            self._replace(entity, updated)
        except ResourceModifiedError as error:
            raise EnterpriseStorageError("The job changed before quarantine; reconcile") from error
        actual = self.table.get_entity(partition_key=partition, row_key=row)
        self._validate_entity(actual, run_id, job_id)
        if actual["state"] != "reconciliation" or actual.get("reconciliation_reason") != reason:
            raise EnterpriseStorageError("The quarantine could not be verified; reconcile")

    def resolve_reconciliation(self, evidence):
        """Apply verified destination evidence; any mismatch leaves the job blocked."""
        if not isinstance(evidence, ReconciliationEvidence):
            raise EnterpriseStorageError("Verified reconciliation evidence is required")
        partition, row = _job_keys(evidence.run_id, evidence.job_id)
        entity = self.table.get_entity(partition_key=partition, row_key=row)
        self._validate_entity(entity, evidence.run_id, evidence.job_id)
        reason = entity.get("reconciliation_reason")
        if (entity["state"] != "reconciliation" or reason == "metadata_conflict"
                or reason not in RECONCILIATION_REASONS):
            raise EnterpriseStorageError("The job cannot be resolved by destination evidence")
        if (evidence.fence != self._fence(entity) or evidence.intent_id != entity.get("intent_id", "")
                or not isinstance(evidence.verified_by, str) or not evidence.verified_by.strip()):
            raise EnterpriseStorageError("The evidence does not match the job; reconcile")
        updated = dict(entity)
        if evidence.destination == "absent":
            if evidence.processing_status is not None:
                raise EnterpriseStorageError("Absent destination evidence cannot carry a result")
            quiet_until = entity.get("quiet_until")
            if quiet_until is not None and (
                    not isinstance(quiet_until, str)
                    or self._now() < _parse_changed_at(quiet_until).strftime(CHANGED_AT_FORMAT)):
                raise EnterpriseStorageError("The quiet period has not elapsed; stay blocked")
            updated.update(state="pending", claim_token="", intent="", intent_id="",
                           fence=self._fence(entity) + 1, reconciled_by=evidence.verified_by)
            updated.pop("prior_state", None)
            updated.pop("reconciliation_reason", None)
            updated.pop("quiet_until", None)
            expected = "pending"
        elif evidence.destination == "complete":
            status = evidence.processing_status
            if (not isinstance(status, str) or re.fullmatch(r"[a-z][a-z_]{0,79}", status) is None
                    or status not in RESOLVABLE_STATUSES):
                raise EnterpriseStorageError("The evidence processing status is invalid")
            expected = "completed" if status == "success" else "held"
            updated.update(state=expected, claim_token="", intent="committed", processing_status=status,
                           fence=self._fence(entity) + 1, reconciled_by=evidence.verified_by)
        else:
            raise EnterpriseStorageError("The destination evidence is not conclusive; stay blocked")
        try:
            self._replace(entity, updated)
        except ResourceModifiedError as error:
            raise EnterpriseStorageError("The job changed during reconciliation; reconcile") from error
        actual = self.table.get_entity(partition_key=partition, row_key=row)
        self._validate_entity(actual, evidence.run_id, evidence.job_id)
        if actual["state"] != expected:
            raise EnterpriseStorageError("The reconciliation could not be verified; reconcile")
        return expected

    def verify_run_reconciled(self, run_id, *, expected_job_count):
        """Necessary, not sufficient, evidence for releasing an Enterprise marker; raises if unverified."""
        _run_id(run_id)
        if isinstance(expected_job_count, bool) or not isinstance(expected_job_count, int) \
                or expected_job_count < 1:
            raise EnterpriseStorageError("A positive expected job count is required")
        total = 0
        for shard in range(256):
            partition = f"{run_id}-{shard:02x}"
            seen = set()
            for entity in self.table.query_entities(
                    "PartitionKey eq @partition", parameters={"partition": partition}):
                if entity.get("PartitionKey") != partition:
                    raise EnterpriseStorageError("The inventory returned an unexpected partition; reconcile")
                job_id = entity.get("RowKey")
                self._validate_entity(entity, run_id, job_id)
                if job_id in seen:
                    raise EnterpriseStorageError("Duplicate job in inventory; reconcile")
                seen.add(job_id)
                total += 1
                if entity["state"] not in ("completed", "held"):
                    raise EnterpriseStorageError(
                        f"A {entity['state']} job blocks marker release; reconcile")
                if (entity.get("intent", "") == "in_flight" or self._terminal_status(entity) is None):
                    raise EnterpriseStorageError("A terminal job lacks a verified commit; reconcile")
        if total != expected_job_count:
            raise EnterpriseStorageError("The job inventory does not match the expected count; reconcile")
        return {"verified_jobs": total}

    @staticmethod
    def _fence(entity):
        return entity.get("fence", 0)

    def finish(self, claim, outcome, *, processing_status=None):
        if outcome not in ("completed", "held"):
            raise EnterpriseStorageError("The outcome must be completed or held")
        if (processing_status is not None
                and (not isinstance(processing_status, str)
                     or re.fullmatch(r"[a-z][a-z_]{0,79}", processing_status) is None
                     or (outcome == "completed") != (processing_status == "success"))):
            raise EnterpriseStorageError("The processing status is invalid")
        partition, row = _job_keys(claim.run_id, claim.job_id)
        entity = self.table.get_entity(partition_key=partition, row_key=row)
        self._validate_entity(entity, claim.run_id, claim.job_id)
        if (entity["state"] != "claimed" or entity["claim_token"] != claim.token
                or self._fence(entity) != claim.fence):
            raise EnterpriseStorageError("The claim is no longer valid; reconcile")
        updated = dict(entity)
        updated.update(state=outcome, claim_token="")
        if entity.get("intent", "") == "in_flight":
            updated["intent"] = "committed"
        if processing_status is not None:
            updated["processing_status"] = processing_status
        try:
            self._replace(entity, updated)
        except ResourceModifiedError as error:
            raise EnterpriseStorageError("The job changed before completion; reconcile") from error

    def quarantine_failed_claim(self, claim, *, reason="processor_failure"):
        if reason not in QUARANTINE_REASONS:
            raise EnterpriseStorageError("The quarantine reason is invalid")
        partition, row = _job_keys(claim.run_id, claim.job_id)
        entity = self.table.get_entity(partition_key=partition, row_key=row)
        self._validate_entity(entity, claim.run_id, claim.job_id)
        if (entity["state"] != "claimed" or entity["claim_token"] != claim.token
                or self._fence(entity) != claim.fence):
            raise EnterpriseStorageError("The claim is no longer valid; reconcile")
        updated = dict(entity)
        updated.update(state="reconciliation", claim_token="", prior_state="claimed",
                       reconciliation_reason=reason, fence=self._fence(entity) + 1)
        try:
            self._replace(entity, updated)
        except ResourceModifiedError as error:
            raise EnterpriseStorageError("The job changed before quarantine; reconcile") from error
        actual = self.table.get_entity(partition_key=partition, row_key=row)
        self._validate_entity(actual, claim.run_id, claim.job_id)
        if (actual["state"] != "reconciliation" or actual.get("prior_state") != "claimed"
                or actual.get("reconciliation_reason") != reason):
            raise EnterpriseStorageError("The quarantine could not be verified; reconcile")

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
        result = {"state": entity["state"], "processing_status": self._terminal_status(entity)}
        if entity["state"] == "reconciliation":
            prior = entity.get("prior_state")
            reason = entity.get("reconciliation_reason")
            if (prior not in (None, "pending", "claimed", "completed", "held")
                    or reason not in (None, *RECONCILIATION_REASONS)
                    or (reason in ("processor_failure", "snapshot_failure", "intent_failure",
                                   "interrupted_claim", "uncertain_write", "finish_failure")
                        and prior not in (None, "claimed"))):
                raise EnterpriseStorageError("The reconciliation details are invalid; reconcile")
            result["reconciliation"] = {"prior_state": prior, "reason": reason}
        return result

    def read_job_descriptor(self, run_id, job_id):
        """Read what a destination verifier needs to look for; read-only and not a recovery authorization."""
        partition, row = _job_keys(run_id, job_id)
        entity = self.table.get_entity(partition_key=partition, row_key=row)
        self._validate_entity(entity, run_id, job_id)
        try:
            source = json.loads(entity["source"])
        except (ValueError, TypeError) as error:
            raise EnterpriseStorageError("Source metadata is invalid; reconcile") from error
        source_id, source = _source(entity["kind"], source)
        if enterprise_job_id(entity["kind"], source_id) != job_id:
            raise EnterpriseStorageError("Source identity does not match the job; reconcile")
        return {"kind": entity["kind"], "source": source, "state": entity["state"],
                "intent": entity.get("intent", ""), "intent_id": entity.get("intent_id", ""),
                "fence": self._fence(entity), "reason": entity.get("reconciliation_reason"),
                "quiet_until": entity.get("quiet_until")}

    def verify_settled(self, run_id, job_id):
        """Return a terminal result only when it is committed; otherwise raise (never an ack proof for others)."""
        partition, row = _job_keys(run_id, job_id)
        entity = self.table.get_entity(partition_key=partition, row_key=row)
        self._validate_entity(entity, run_id, job_id)
        status = self._terminal_status(entity) if entity["state"] in ("completed", "held") else None
        if status is None or entity.get("intent", "") == "in_flight":
            raise EnterpriseStorageError("The job is not settled; reconcile")
        return {"state": entity["state"], "processing_status": status}

    def observe_run_inventory(self, run_id):
        """Count observed job states without authorizing completion or recovery."""
        _run_id(run_id)
        counts = {"pending": 0, "claimed": 0, "completed": 0, "held": 0, "reconciliation": 0}
        missing_status = 0
        for shard in range(256):
            partition = f"{run_id}-{shard:02x}"
            seen = set()
            entities = self.table.query_entities(
                "PartitionKey eq @partition", parameters={"partition": partition})
            for entity in entities:
                if entity.get("PartitionKey") != partition:
                    raise EnterpriseStorageError("The inventory returned an unexpected partition; reconcile")
                job_id = entity.get("RowKey")
                self._validate_entity(entity, run_id, job_id)
                if job_id in seen:
                    raise EnterpriseStorageError("Duplicate job in inventory; reconcile")
                seen.add(job_id)
                status = self._terminal_status(entity)
                state = entity["state"]
                counts[state] += 1
                if state in ("completed", "held") and status is None:
                    missing_status += 1
        return {"state_counts": counts, "terminal_without_processing_status": missing_status}

    def list_jobs_page(self, run_id, *, page_size, state=None, first_shard=0, end_shard=256,
                       continuation=None):
        """List at most one Table service page of job summaries; read-only, never a completion proof.

        Pages follow shard order then RowKey order inside shards [first_shard, end_shard), so callers
        can split a run across workers by shard range. A page may be empty while a continuation
        remains; a record that fails validation is reported as state "invalid_record", never terminal.
        """
        _run_id(run_id)
        _page_size(page_size)
        _shard_range(first_shard, end_shard)
        if state is not None and state not in JOB_STATES:
            raise EnterpriseStorageError("A valid job state filter is required")
        shard, token, last = first_shard, None, None
        if continuation is not None:
            if (not isinstance(continuation, dict)
                    or set(continuation) != {"run_id", "state", "first_shard", "end_shard", "page_size",
                                             "shard", "table_token", "last"}
                    or continuation["run_id"] != run_id or continuation["state"] != state
                    or continuation["first_shard"] != first_shard or continuation["end_shard"] != end_shard
                    or isinstance(continuation["page_size"], bool)
                    or continuation["page_size"] != page_size):
                raise EnterpriseStorageError("Invalid page continuation")
            shard, token, last = continuation["shard"], _table_continuation(continuation["table_token"]), \
                continuation["last"]
            if isinstance(shard, bool) or not isinstance(shard, int) or not first_shard <= shard < end_shard:
                raise EnterpriseStorageError("Invalid page continuation")
            if last is not None:
                _digest(last)
                if last[:2] != f"{shard:02x}" or token is None:
                    raise EnterpriseStorageError("Invalid page continuation")

        partition = f"{run_id}-{shard:02x}"
        query = "PartitionKey eq @partition"
        parameters = {"partition": partition}
        if state is not None:
            query += " and state eq @state"
            parameters["state"] = state
        pages = self.table.query_entities(
            query, parameters=parameters, results_per_page=page_size).by_page(continuation_token=token)
        try:
            page = next(pages)
        except StopIteration as error:
            raise EnterpriseStorageError("Table query returned no page; reconcile") from error
        next_token = _table_continuation(pages.continuation_token)
        if next_token is not None and next_token == token:
            raise EnterpriseStorageError("Table continuation did not advance; reconcile")
        jobs = []
        seen_last = last or ""
        for entity in page:
            if len(jobs) >= page_size:
                raise EnterpriseStorageError("Table page exceeded the requested limit; reconcile")
            job_id = entity.get("RowKey")
            if entity.get("PartitionKey") != partition or not isinstance(job_id, str):
                raise EnterpriseStorageError("Unexpected job page partition; reconcile")
            if job_id <= seen_last:
                raise EnterpriseStorageError("Invalid job page ordering; reconcile")
            seen_last = job_id
            jobs.append(self._job_summary(entity, run_id, job_id))
        if next_token is None:
            shard += 1
            seen_last = ""
        next_cursor = None if shard == end_shard else {
            "run_id": run_id, "state": state, "first_shard": first_shard, "end_shard": end_shard,
            "page_size": page_size, "shard": shard, "table_token": next_token,
            "last": seen_last or None}
        return {"jobs": jobs, "pages_queried": 1, "continuation": next_cursor}

    def iter_jobs(self, run_id, *, page_size=500, state=None, first_shard=0, end_shard=256):
        """Stream job summaries one service page at a time; memory is bounded by page_size."""
        cursor = None
        while True:
            result = self.list_jobs_page(run_id, page_size=page_size, state=state,
                                         first_shard=first_shard, end_shard=end_shard,
                                         continuation=cursor)
            yield from result["jobs"]
            cursor = result["continuation"]
            if cursor is None:
                return

    def count_jobs(self, run_id, *, state=None, first_shard=0, end_shard=256, page_size=500):
        """Tally observed states by streaming; counts are observations, not completion proof."""
        counts = {name: 0 for name in JOB_STATES}
        counts["invalid_record"] = 0
        total = 0
        for job in self.iter_jobs(run_id, page_size=page_size, state=state,
                                  first_shard=first_shard, end_shard=end_shard):
            counts[job["state"]] += 1
            total += 1
        return {"total": total, "state_counts": counts}

    def _job_summary(self, entity, run_id, job_id):
        try:
            self._validate_entity(entity, run_id, job_id)
            status = self._terminal_status(entity)
        except EnterpriseStorageError:
            return {"job_id": job_id, "state": "invalid_record", "processing_status": None,
                    "intent": "", "reconciliation_reason": None, "fence": 0, "changed_at": None}
        changed = entity.get("changed_at")
        if changed is not None:
            changed = _parse_changed_at(changed)
        else:  # rows written before change times were recorded fall back to the service timestamp
            stamp = entity.metadata.get("timestamp")
            changed = stamp.astimezone(timezone.utc) if isinstance(stamp, datetime) and stamp.tzinfo else None
        return {"job_id": job_id, "state": entity["state"], "processing_status": status,
                "intent": entity.get("intent", ""),
                "reconciliation_reason": entity.get("reconciliation_reason"),
                "fence": self._fence(entity), "changed_at": changed}

    def read_checkpoint(self, run_id, name):
        """Read a checkpoint and the version a conditional write must present; None if absent."""
        _run_id(run_id)
        _record_name(name)
        try:
            entity = self.table.get_entity(partition_key=f"checkpoint-{run_id}", row_key=name)
        except ResourceNotFoundError:
            return None
        return self._checkpoint_record(entity)

    def write_checkpoint(self, run_id, name, value, *, progress, expected_version=None):
        """Conditionally write a checkpoint: create-only without a version, else replace-if-unchanged.

        Progress is a monotonic non-negative integer; a write that moves it backwards is rejected.
        """
        _run_id(run_id)
        _record_name(name)
        if isinstance(progress, bool) or not isinstance(progress, int) or progress < 0:
            raise EnterpriseStorageError("A non-negative checkpoint progress is required")
        payload = _json(value)
        if not isinstance(value, dict) or len(payload) > MAX_RECORD_CHARS:
            raise EnterpriseStorageError("The checkpoint must be a JSON object that fits one record")
        entity = {"PartitionKey": f"checkpoint-{run_id}", "RowKey": name, "value": payload,
                  "progress": progress, "changed_at": self._now()}
        try:
            if expected_version is None:
                self.table.create_entity(entity=entity)
            else:
                try:
                    existing = self.table.get_entity(partition_key=entity["PartitionKey"], row_key=name)
                except ResourceNotFoundError:
                    raise EnterpriseStorageError("The checkpoint disappeared; reconcile") from None
                if existing.metadata["etag"] != expected_version:
                    raise ResourceModifiedError("stale checkpoint version")
                if progress < existing.get("progress", 0):
                    raise EnterpriseStorageError("The checkpoint would move backwards; reconcile")
                self.table.update_entity(entity=entity, mode=UpdateMode.REPLACE, etag=expected_version,
                                         match_condition=MatchConditions.IfNotModified)
        except (ResourceExistsError, ResourceModifiedError):
            raise EnterpriseStorageError("The checkpoint changed concurrently; reconcile") from None
        written = self.read_checkpoint(run_id, name)
        if written is None or written.value != json.loads(payload):
            raise EnterpriseStorageError("The checkpoint could not be verified; reconcile")
        return written

    @staticmethod
    def _checkpoint_record(entity):
        try:
            value = json.loads(entity["value"])
            version = entity.metadata["etag"]
        except (KeyError, TypeError, ValueError, AttributeError):
            raise EnterpriseStorageError("The checkpoint record is invalid; reconcile") from None
        if not isinstance(value, dict) or not isinstance(version, str) or not version:
            raise EnterpriseStorageError("The checkpoint record is invalid; reconcile")
        return StoredRecord(value, version)

    def record_ledger_entry(self, run_id, key, item_ids, page=0):
        """Create-only ledger row; an identical replay is a no-op, a differing one fails closed."""
        _run_id(run_id)
        _record_name(key)
        if isinstance(page, bool) or not isinstance(page, int) or page < 0:
            raise EnterpriseStorageError("A non-negative ledger page is required")
        ids = list(item_ids)
        for item_id in ids:
            _digest(item_id)
        payload = json.dumps(ids)
        if len(payload) > MAX_RECORD_CHARS:
            raise EnterpriseStorageError("The manifest is too large for one ledger row")
        partition = f"ledger-{run_id}"
        row = {"PartitionKey": partition, "RowKey": key, "item_ids": payload, "page": page,
               "changed_at": self._now()}
        try:
            self.table.create_entity(entity=row)
        except ResourceExistsError:
            existing = self.table.get_entity(partition_key=partition, row_key=key)
            if existing.get("item_ids") != payload or existing.get("page") != page:
                raise EnterpriseStorageError("A recorded manifest differs from its replay; reconcile") \
                    from None

    def iter_ledger_entries(self, run_id, *, page_size=100):
        """Stream ledger rows lazily; memory is bounded by one service page."""
        _run_id(run_id)
        _page_size(page_size)
        partition = f"ledger-{run_id}"
        for row in self.table.query_entities(
                "PartitionKey eq @partition", parameters={"partition": partition},
                results_per_page=page_size):
            try:
                ids = tuple(json.loads(row["item_ids"]))
                page = row["page"]
                key = row["RowKey"]
            except (KeyError, TypeError, ValueError):
                raise EnterpriseStorageError("A ledger record is invalid; reconcile") from None
            if (row.get("PartitionKey") != partition or isinstance(page, bool)
                    or not isinstance(page, int) or not isinstance(key, str)
                    or any(not isinstance(item, str) for item in ids)):
                raise EnterpriseStorageError("A ledger record is invalid; reconcile")
            yield LedgerEntry(key, ids, page)

    @staticmethod
    def _terminal_status(entity):
        state = entity["state"]
        status = None
        if state in ("completed", "held") and "processing_status" in entity:
            status = entity["processing_status"]
            if (not isinstance(status, str) or re.fullmatch(r"[a-z][a-z_]{0,79}", status) is None
                    or (state == "completed") != (status == "success")):
                raise EnterpriseStorageError("The recorded job result is invalid; reconcile")
        return status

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
        fence = entity.get("fence", 0)
        if (isinstance(fence, bool) or not isinstance(fence, int) or fence < 0
                or entity.get("intent", "") not in INTENT_STATES
                or not isinstance(entity.get("intent_id", ""), str)
                or (entity.get("intent", "") != "") != (entity.get("intent_id", "") != "")
                or (entity["state"] == "pending" and entity.get("intent", "") != "")):
            raise EnterpriseStorageError("The job write intent is invalid; reconcile")
        if "changed_at" in entity:
            _parse_changed_at(entity["changed_at"])
        page = entity.get("discovery_page")
        if "discovery_page" in entity and (isinstance(page, bool) or not isinstance(page, int) or page < 0):
            raise EnterpriseStorageError("The job discovery page is invalid; reconcile")
        metadata = getattr(entity, "metadata", None)
        if not isinstance(metadata, dict) or not isinstance(metadata.get("etag"), str) or not metadata["etag"]:
            raise EnterpriseStorageError("The job record has no version; reconcile")

    def _replace(self, existing, updated):
        updated["changed_at"] = self._now()
        self.table.update_entity(entity=updated, mode=UpdateMode.REPLACE,
                                 etag=existing.metadata["etag"],
                                 match_condition=MatchConditions.IfNotModified)
