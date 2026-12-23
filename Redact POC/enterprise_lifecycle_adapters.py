"""Adapters connecting the lifecycle interfaces to EnterpriseStorage's public API.

Local and unconnected: every transport (Table, Queue, snapshot container, audit
Graph) is injected, so tests use in-memory fakes. Nothing here authorizes
processing, recovery or Enterprise marker release; it only records, reads and
reports what storage and the audit index show.
"""
import json

from azure.core.exceptions import ResourceExistsError, ResourceModifiedError, ResourceNotFoundError
from azure.core import MatchConditions
from azure.data.tables import UpdateMode

from enterprise_audit_delta import AuditDeltaObservation
from enterprise_audit_delta_reader import AuditDeltaReader, AuditDeltaResyncRequired
from enterprise_discovery import DiscoveryError
from enterprise_identity import enterprise_job_id
from enterprise_storage import EnterpriseStorageError

MAX_LEDGER_CHARS = 30000  # keeps a manifest's id list inside one Table string property

# Held jobs whose destination work is finished; every other held status is not.
HELD_TERMINAL = {"uncertain": "uncertain", "to_be_checked": "uncertain", "existing": "skipped"}


def entry_job_id(entry):
    """Job id for a discovery entry {"kind", "source"}; storage re-validates the source."""
    kind, source = entry.get("kind"), entry.get("source")
    if not isinstance(source, dict):
        raise DiscoveryError("The discovery entry is invalid")
    if kind == "document":
        source_id = str(source.get("list_item_id"))
    elif kind == "email":
        source_id = source.get("message_id")
    else:
        raise DiscoveryError("The discovery entry kind is invalid")
    if not isinstance(source_id, str) or not source_id:
        raise DiscoveryError("The discovery entry has no source identity")
    return enterprise_job_id(kind, source_id)


def outcome_state(observed):
    """Map storage's observe_job result to a completion/monitoring state.

    Only a committed completed/held result is terminal. reconciliation, awaiting_*,
    stopped, and held-without-status stay non-terminal so they are never counted complete.
    """
    state, status = observed["state"], observed.get("processing_status")
    if state == "completed":
        return "succeeded" if status == "success" else "held_unverified"
    if state == "held":
        if status in HELD_TERMINAL:
            return HELD_TERMINAL[status]
        return f"held:{status}" if status else "held_unverified"
    return state  # pending, claimed, reconciliation


class EntrySource:
    """Wraps a source of discovery entries as a DiscoveryPlanner source of job ids."""

    def __init__(self, entry_source):
        self._source = entry_source  # list_page(token) -> (entries, next_token or None)
        self.entries = {}

    def list_page(self, token):
        entries, next_token = self._source.list_page(token)
        self.entries = {}  # a page is fully processed before the next is read
        ids = []
        for entry in entries:
            job_id = entry_job_id(entry)
            self.entries.setdefault(job_id, entry)
            ids.append(job_id)
        return ids, next_token


class TableCheckpointStore:
    """Discovery checkpoint kept as one conditionally replaced Table entity."""

    def __init__(self, table, run_id):
        self._table = table
        self._keys = {"PartitionKey": f"checkpoint-{run_id}", "RowKey": "discovery"}

    def _get(self):
        try:
            return self._table.get_entity(partition_key=self._keys["PartitionKey"],
                                          row_key=self._keys["RowKey"])
        except ResourceNotFoundError:
            return None

    def load(self):
        entity = self._get()
        return None if entity is None else json.loads(entity["value"])

    def save(self, checkpoint):
        existing = self._get()
        entity = {**self._keys, "value": json.dumps(checkpoint, sort_keys=True)}
        try:
            if existing is None:
                self._table.create_entity(entity=entity)
                return
            if checkpoint["pages"] < json.loads(existing["value"])["pages"]:
                raise DiscoveryError("The checkpoint would move backwards; reconcile")
            self._table.update_entity(entity=entity, mode=UpdateMode.REPLACE,
                                      etag=existing.metadata["etag"],
                                      match_condition=MatchConditions.IfNotModified)
        except (ResourceExistsError, ResourceModifiedError):
            raise DiscoveryError("The checkpoint changed concurrently; reconcile") from None


class StorageManifestLedger:
    """Durable manifest ledger; recording also stages the manifest's jobs in storage.

    The ledger row is written first, so a crash leaves recorded-but-unstaged ids that
    verification reports as missing rather than staged work nobody is tracking.
    """

    def __init__(self, storage, table, run_id, snapshot_digest, entry_source, max_items=100):
        self._storage = storage
        self._table = table
        self._run_id = run_id
        self._digest = snapshot_digest
        self._entries = entry_source
        self._partition = f"ledger-{run_id}"
        self._max_items = max_items

    def record(self, manifest_key, item_ids, page=0):
        ids = list(item_ids)
        payload = json.dumps(ids)
        if len(payload) > MAX_LEDGER_CHARS:
            raise DiscoveryError("The manifest is too large for one ledger row; use a smaller manifest")
        row = {"PartitionKey": self._partition, "RowKey": manifest_key,
               "item_ids": payload, "page": page}
        try:
            self._table.create_entity(entity=row)
        except ResourceExistsError:
            existing = self._table.get_entity(partition_key=self._partition, row_key=manifest_key)
            if existing["item_ids"] != payload or existing["page"] != page:
                raise DiscoveryError("A recorded manifest differs from its replay; reconcile") from None
        try:
            entries = [self._entries.entries[i] for i in ids]
        except KeyError:
            raise DiscoveryError("A manifest item was not discovered in the current page") from None
        for start in range(0, len(entries), self._max_items):
            self._storage.stage_discovered_batch(
                self._run_id, snapshot_digest=self._digest,
                entries=entries[start:start + self._max_items], max_items=self._max_items)

    def _rows(self):
        return self._table.query_entities("PartitionKey eq @partition",
                                          parameters={"partition": self._partition})

    def item_pages(self):
        owners = {}
        for row in self._rows():
            page = row["page"]
            for item_id in json.loads(row["item_ids"]):
                owners[item_id] = min(owners.get(item_id, page), page)
        return owners

    def discovered_item_ids(self):
        return list(dict.fromkeys(i for row in self._rows() for i in json.loads(row["item_ids"])))


class StorageDispatchQueue:
    """Publishes a manifest's pending jobs through storage; non-pending jobs are never resent."""

    def __init__(self, storage, run_id):
        self._storage = storage
        self._run_id = run_id

    def enqueue(self, manifest_key, payload):
        if payload["run_id"] != self._run_id:
            raise DiscoveryError("The manifest belongs to a different run")
        published = False
        for job_id in payload["item_ids"]:
            if self._storage.observe_job(self._run_id, job_id)["state"] == "pending":
                self._storage.publish(self._run_id, job_id)
                published = True
        return published


class StateAgeTracker:
    """Ages observed states. Storage exposes no change time, so age is since first observation.

    That under-reports true age after a monitor restart, which errs toward "not yet stuck".
    """

    def __init__(self):
        self._seen = {}

    def observe(self, item_id, state, now):
        previous = self._seen.get(item_id)
        if previous is None or previous[0] != state:
            self._seen[item_id] = (state, now)
        return self._seen[item_id][1]


class StorageOutcomes:
    """Reads job states for the discovered ids from storage."""

    def __init__(self, storage, run_id):
        self._storage = storage
        self._run_id = run_id

    def states(self, job_ids):
        """Yield (job_id, state); a job with no record is omitted so it reports as missing."""
        for job_id in job_ids:
            try:
                yield job_id, outcome_state(self._storage.observe_job(self._run_id, job_id))
            except ResourceNotFoundError:
                continue
            except EnterpriseStorageError:
                yield job_id, "invalid_record"  # never terminal

    def monitoring_items(self, job_ids, tracker, now):
        return [{"item_id": job_id, "state": state,
                 "updated_at": tracker.observe(job_id, state, now)}
                for job_id, state in self.states(job_ids)]


class AuditIndexSync:
    """Resynchronizes the protected audit index through the delta reader/observation.

    A 410 rebuilds from a full enumeration; the old index is replaced only if the rebuild
    succeeds. Any other failure leaves the prior index, and the error is recorded so
    callers can treat the audit state as unproven.
    """

    def __init__(self, audit, reader=None, observation_factory=AuditDeltaObservation):
        self._audit = audit
        self._reader = reader or AuditDeltaReader(audit)
        self._factory = observation_factory
        self._observation = None
        self._link = None
        self.resyncs = 0
        self.last_error = None

    def _read(self, observation, link):
        last = {}

        def pages():
            for entry in self._reader.pages(link):
                last["response"] = entry[1]
                yield entry

        observation.apply(pages())
        return last["response"]["@odata.deltaLink"]

    def _rebuild(self):
        observation = self._factory(self._audit, self._reader.initial_link)
        link = self._read(observation, self._reader.initial_link)
        self._observation, self._link = observation, link

    def sync(self):
        try:
            if self._observation is None:
                self._rebuild()
            else:
                try:
                    self._link = self._read(self._observation, self._link)
                except AuditDeltaResyncRequired:
                    self.resyncs += 1
                    self._rebuild()
            self.last_error = None
        except Exception as error:
            self.last_error = type(error).__name__
            raise

    def blockers(self):
        """Issue counts from the last good sync, or None when no sync has succeeded."""
        if self._observation is None:
            return None
        summary = self._observation.summary()
        return {"document_issues": summary["document_issues"],
                "email_issues": summary["email_issues"]}

    @property
    def clear(self):
        blockers = self.blockers()
        return (blockers is not None and self.last_error is None
                and not blockers["document_issues"] and not blockers["email_issues"])
