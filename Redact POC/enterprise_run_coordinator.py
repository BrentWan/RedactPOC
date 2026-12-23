"""Run coordinator wiring discovery, dispatch, monitoring and completion verification.

Local only; storage, tables, queue and audit are injected. A verification result is
evidence for an operator, never an authorization to release the Enterprise marker.
"""
from azure.core.exceptions import ResourceNotFoundError

from enterprise_completion import verify_completion
from enterprise_discovery import DiscoveryPlanner
from enterprise_lifecycle_adapters import (
    EntrySource, StateAgeTracker, StorageDispatchQueue, StorageManifestLedger,
    StorageOutcomes, TableCheckpointStore,
)
from enterprise_monitoring import status_summary
from enterprise_storage import EnterpriseStorageError


class RunCoordinator:
    def __init__(self, storage, table, run_id, snapshot_digest, entry_source, *,
                 manifest_size=100, audit_sync=None, clock, stuck_after_seconds):
        self.storage = storage
        self.run_id = run_id
        self.audit_sync = audit_sync
        self._clock = clock
        self._stuck_after = stuck_after_seconds
        self.checkpoints = TableCheckpointStore(table, run_id)
        self.entries = EntrySource(entry_source)
        self.ledger = StorageManifestLedger(storage, table, run_id, snapshot_digest,
                                            self.entries, max_items=manifest_size)
        self.outcomes = StorageOutcomes(storage, run_id)
        self.tracker = StateAgeTracker()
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
        items = self.outcomes.monitoring_items(self.ledger.discovered_item_ids(),
                                               self.tracker, self._clock())
        return status_summary(items, self._clock(), self._stuck_after)

    def verify(self):
        """Combine ledger/outcome reconciliation, inventory, discovery and audit evidence."""
        checkpoint = self.checkpoints.load()
        discovered = self.ledger.discovered_item_ids()
        report = verify_completion(discovered, self.outcomes.states(discovered))
        problems = []
        if checkpoint is None or not checkpoint["complete"]:
            problems.append("discovery is not recorded as complete")
        elif checkpoint["discovered"] != len(discovered):
            problems.append("the checkpoint count differs from the ledger")
        if not report.verified_complete:
            problems.append("job outcomes are not all verified terminal")

        inventory = self.storage.observe_run_inventory(self.run_id)
        total = sum(inventory["state_counts"].values())
        if total != len(discovered):
            problems.append("the storage inventory differs from the ledger")
        if inventory["terminal_without_processing_status"]:
            problems.append("a terminal job lacks a processing status")

        reconciled = None
        if discovered:
            try:
                reconciled = self.storage.verify_run_reconciled(
                    self.run_id, expected_job_count=len(discovered))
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
            "inventory": inventory,
            "reconciled": reconciled,
            "audit": audit,
            "cross_page_duplicates": (checkpoint or {}).get("cross_page_duplicates", 0),
            "authorizes_marker_release": False,
        }
