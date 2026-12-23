"""Adapters connecting the lifecycle interfaces to EnterpriseStorage's public API.

Local and unconnected: every transport (Table, Queue, snapshot container, audit
Graph) is injected, so tests use in-memory fakes. Nothing here authorizes
processing, recovery or Enterprise marker release; it only records, reads and
reports what storage and the audit index show. Checkpoints, the manifest ledger
and job listings all go through storage; adapters write no partitions themselves.
"""
from azure.core.exceptions import ResourceNotFoundError

from enterprise_audit_delta import AuditDeltaObservation
from enterprise_audit_delta_reader import AuditDeltaReader, AuditDeltaResyncRequired
from enterprise_discovery import DiscoveryError
from enterprise_identity import enterprise_job_id
from enterprise_storage import EnterpriseStorageError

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
    """Map a storage job observation or listing summary to a completion/monitoring state.

    Only a committed completed/held result is terminal. reconciliation, awaiting_*,
    stopped, held-without-status and a terminal row with an in-flight write intent stay
    non-terminal so they are never counted complete.
    """
    state, status = observed["state"], observed.get("processing_status")
    if state in ("completed", "held") and observed.get("intent") == "in_flight":
        return "held_unverified"
    if state == "completed":
        return "succeeded" if status == "success" else "held_unverified"
    if state == "held":
        if status in HELD_TERMINAL:
            return HELD_TERMINAL[status]
        return f"held:{status}" if status else "held_unverified"
    return state  # pending, claimed, reconciliation, invalid_record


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
    """Discovery checkpoint held in storage, written only if unchanged since it was loaded."""

    def __init__(self, storage, run_id, name="discovery"):
        self._storage = storage
        self._run_id = run_id
        self._name = name
        self._version = None
        self._loaded = False

    def load(self):
        try:
            record = self._storage.read_checkpoint(self._run_id, self._name)
        except EnterpriseStorageError as error:
            raise DiscoveryError(str(error)) from None
        self._loaded = True
        self._version = None if record is None else record.version
        return None if record is None else record.value

    def save(self, checkpoint):
        if not self._loaded:
            self.load()
        try:
            record = self._storage.write_checkpoint(
                self._run_id, self._name, checkpoint, progress=checkpoint["pages"],
                expected_version=self._version)
        except EnterpriseStorageError as error:
            raise DiscoveryError(str(error)) from None
        self._version = record.version


class StorageManifestLedger:
    """Durable manifest ledger; recording also stages the manifest's jobs in storage.

    The ledger row is written first, so a crash leaves recorded-but-unstaged ids that
    verification reports as missing rather than staged work nobody is tracking.
    """

    def __init__(self, storage, run_id, snapshot_digest, entry_source, max_items=100):
        self._storage = storage
        self._run_id = run_id
        self._digest = snapshot_digest
        self._entries = entry_source
        self._max_items = max_items

    def record(self, manifest_key, item_ids, page=0):
        ids = list(item_ids)
        try:
            self._storage.record_ledger_entry(self._run_id, manifest_key, ids, page)
        except EnterpriseStorageError as error:
            raise DiscoveryError(str(error)) from None
        try:
            entries = [self._entries.entries[i] for i in ids]
        except KeyError:
            raise DiscoveryError("A manifest item was not discovered in the current page") from None
        for start in range(0, len(entries), self._max_items):
            self._storage.stage_discovered_batch(
                self._run_id, snapshot_digest=self._digest,
                entries=entries[start:start + self._max_items], max_items=self._max_items,
                discovery_page=page)

    def first_pages(self, item_ids):
        """Map of the given ids already staged -> their discovery page, by point reads.

        Memory is bounded by the ids asked about (one page), not by the run. A staged job with no
        page fails closed: it predates page tracking and cannot be classified."""
        pages = {}
        for item_id in item_ids:
            try:
                page = self._storage.read_discovery_page(self._run_id, item_id)
            except EnterpriseStorageError as error:
                raise DiscoveryError(str(error)) from None
            if page is not None:
                pages[item_id] = page
        return pages

    def item_pages(self):
        """Map of item id -> earliest page; holds every id, so discovery is its only bulk user."""
        owners = {}
        for entry in self._storage.iter_ledger_entries(self._run_id):
            for item_id in entry.item_ids:
                owners[item_id] = min(owners.get(item_id, entry.page), entry.page)
        return owners

    def iter_item_ids(self, prefix=""):
        """Stream recorded ids, optionally only those starting with prefix, holding none."""
        for entry in self._storage.iter_ledger_entries(self._run_id):
            for item_id in entry.item_ids:
                if item_id.startswith(prefix):
                    yield item_id

    def discovered_item_ids(self):
        return list(dict.fromkeys(self.iter_item_ids()))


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


class StorageOutcomes:
    """Reads job states from storage, by point read or by streaming the paged job listing."""

    def __init__(self, storage, run_id, page_size=500):
        self._storage = storage
        self._run_id = run_id
        self._page_size = page_size

    def states(self, job_ids):
        """Yield (job_id, state); a job with no record is omitted so it reports as missing."""
        for job_id in job_ids:
            try:
                yield job_id, outcome_state(self._storage.observe_job(self._run_id, job_id))
            except ResourceNotFoundError:
                continue
            except EnterpriseStorageError:
                yield job_id, "invalid_record"  # never terminal

    def listing(self, first_shard=0, end_shard=256):
        """Stream (job_id, state, summary); one Table page is in memory at a time."""
        for job in self._storage.iter_jobs(self._run_id, page_size=self._page_size,
                                           first_shard=first_shard, end_shard=end_shard):
            yield job["job_id"], outcome_state(job), job

    def monitoring_items(self):
        """Stream monitoring items aged from storage change times; an unknown time ages as infinite."""
        for job_id, state, job in self.listing():
            changed = job["changed_at"]
            yield {"item_id": job_id, "state": state,
                   "updated_at": float("-inf") if changed is None else changed.timestamp()}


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
