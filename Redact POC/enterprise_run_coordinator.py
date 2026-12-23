"""Run coordinator wiring discovery, dispatch, monitoring and completion verification.

Local only; storage, queue and audit are injected. A verification result is
evidence for an operator, never an authorization to release the Enterprise marker.
Status and verification stream storage's paged job listing, so memory is bounded by
a Table page (status) or by one job-id prefix bucket (verification), not by run size.
"""
from itertools import product

from azure.core.exceptions import ResourceNotFoundError

from enterprise_completion import CompletionReport, accumulate_completion
from enterprise_discovery import DiscoveryPlanner
from enterprise_lifecycle_adapters import (
    EntrySource, StorageDispatchQueue, StorageManifestLedger, StorageOutcomes,
    TableCheckpointStore,
)
from enterprise_monitoring import status_summary
from enterprise_storage import EnterpriseStorageError

HEX = "0123456789abcdef"
INVENTORY_STATES = ("pending", "claimed", "completed", "held", "reconciliation")


def _bucket_shards(prefix):
    """Shards (first two job-id hex digits) covered by an id prefix of 0-2 hex digits."""
    if not prefix:
        return 0, 256
    if len(prefix) == 1:
        return int(prefix, 16) * 16, int(prefix, 16) * 16 + 16
    return int(prefix, 16), int(prefix, 16) + 1


class RunCoordinator:
    def __init__(self, storage, table, run_id, snapshot_digest, entry_source, *,
                 manifest_size=100, audit_sync=None, clock, stuck_after_seconds,
                 bucket_digits=1, page_size=500, max_listed=1000):
        """table is accepted for compatibility; every table access goes through storage."""
        if bucket_digits not in (0, 1, 2):
            raise ValueError("bucket_digits must be 0, 1 or 2")
        self.storage = storage
        self.run_id = run_id
        self.audit_sync = audit_sync
        self._clock = clock
        self._stuck_after = stuck_after_seconds
        self._bucket_digits = bucket_digits
        self._max_listed = max_listed
        self.checkpoints = TableCheckpointStore(storage, run_id)
        self.entries = EntrySource(entry_source)
        self.ledger = StorageManifestLedger(storage, run_id, snapshot_digest,
                                            self.entries, max_items=manifest_size)
        self.outcomes = StorageOutcomes(storage, run_id, page_size=page_size)
        self.planner = DiscoveryPlanner(run_id, self.entries, StorageDispatchQueue(storage, run_id),
                                        self.ledger, self.checkpoints, manifest_size)

    def discover(self, max_pages=None):
        """Discover, stage and dispatch; resumable and replay-safe."""
        return self.planner.run(max_pages)

    def republish(self, max_messages, max_partitions, continuation=None):
        """Resend pending jobs whose queue message may be lost; duplicates are harmless."""
        return self.storage.republish_pending_batch(
            self.run_id, max_messages=max_messages, max_partitions=max_partitions,
            continuation=continuation)

    def status(self):
        """One streaming pass; stuck age comes from storage change times, never from observation."""
        return status_summary(self.outcomes.monitoring_items(), self._clock(), self._stuck_after,
                              max_listed=self._max_listed)

    def verify(self):
        """Stream ledger and job listing bucket by bucket; combine with discovery and audit evidence."""
        checkpoint = self.checkpoints.load()
        report = CompletionReport(max_listed=self._max_listed)
        inventory = {name: 0 for name in INVENTORY_STATES}
        counters = {"terminal_without_status": 0, "invalid": 0}

        def tally(stream):
            for job_id, state, job in stream:
                if state == "invalid_record":
                    counters["invalid"] += 1
                else:
                    inventory[job["state"]] += 1
                    if job["state"] in ("completed", "held") and job["processing_status"] is None:
                        counters["terminal_without_status"] += 1
                yield job_id, state

        for digits in product(HEX, repeat=self._bucket_digits):
            prefix = "".join(digits)
            first, end = _bucket_shards(prefix)
            accumulate_completion(report, self.ledger.iter_item_ids(prefix),
                                  tally(self.outcomes.listing(first, end)))
        discovered = report.discovered
        invalid = counters["invalid"]

        problems = []
        if checkpoint is None or not checkpoint["complete"]:
            problems.append("discovery is not recorded as complete")
        elif checkpoint["discovered"] != discovered:
            problems.append("the checkpoint count differs from the ledger")
        if not report.verified_complete:
            problems.append("job outcomes are not all verified terminal")
        if sum(inventory.values()) + invalid != discovered:
            problems.append("the storage inventory differs from the ledger")
        if invalid:
            problems.append("a job record is invalid")
        if counters["terminal_without_status"]:
            problems.append("a terminal job lacks a processing status")

        reconciled = None
        if discovered and report.verified_complete and not invalid:
            try:
                reconciled = self.storage.verify_run_reconciled(
                    self.run_id, expected_job_count=discovered)
            except (EnterpriseStorageError, ResourceNotFoundError) as error:
                problems.append(f"run reconciliation unproven: {error}")

        audit = None
        if self.audit_sync is not None:
            audit = self.audit_sync.blockers()
            if not self.audit_sync.clear:
                problems.append("the audit index is unsynchronized or has blockers")

        return {
            "verified_complete": not problems,
            "problems": problems,
            "report": report.to_dict(),
            "inventory": {"state_counts": inventory,
                          "terminal_without_processing_status": counters["terminal_without_status"],
                          "invalid_records": invalid},
            "reconciled": reconciled,
            "audit": audit,
            "cross_page_duplicates": (checkpoint or {}).get("cross_page_duplicates", 0),
            "authorizes_marker_release": False,
        }
