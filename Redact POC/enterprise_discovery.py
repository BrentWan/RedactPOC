"""Local durable discovery and dispatch planner for the Enterprise run lifecycle.

Pages are read from an injected source, split into deterministic manifests and
enqueued idempotently; a checkpoint is saved only after a whole page is
enqueued, so a crash at any point resumes safely (re-enqueue is a no-op).
No cloud calls: source, queue, ledger and checkpoint store are injected.
"""
import hashlib
import json


class DiscoveryError(Exception):
    pass


def manifest_id(run_id, item_ids):
    digest = hashlib.sha256(
        json.dumps([run_id, sorted(item_ids)]).encode("utf-8")
    ).hexdigest()
    return f"{run_id}-{digest[:24]}"


class InMemoryCheckpointStore:
    def __init__(self):
        self.value = None

    def load(self):
        return None if self.value is None else json.loads(self.value)

    def save(self, checkpoint):
        self.value = json.dumps(checkpoint, sort_keys=True)


class InMemoryManifestQueue:
    """Fake queue: enqueue returns False when the manifest already exists."""

    def __init__(self):
        self.manifests = {}

    def enqueue(self, manifest_key, payload):
        if manifest_key in self.manifests:
            return False
        self.manifests[manifest_key] = payload
        return True


class InMemoryLedger:
    """Durable-record fake of discovered item ids per manifest."""

    def __init__(self):
        self.entries = {}

    def record(self, manifest_key, item_ids):
        self.entries[manifest_key] = list(item_ids)

    def discovered_item_ids(self):
        return [i for ids in self.entries.values() for i in ids]


class DiscoveryPlanner:
    def __init__(self, run_id, source, queue, ledger, checkpoints, manifest_size=100):
        if not run_id:
            raise DiscoveryError("run_id is required")
        if manifest_size < 1:
            raise DiscoveryError("manifest_size must be at least 1")
        self.run_id = run_id
        self.source = source  # list_page(token) -> (item_ids, next_token or None)
        self.queue = queue
        self.ledger = ledger
        self.checkpoints = checkpoints
        self.manifest_size = manifest_size

    def _initial(self):
        return {"run_id": self.run_id, "next_token": None, "pages": 0,
                "discovered": 0, "manifests": 0, "complete": False}

    def run(self, max_pages=None):
        """Process up to max_pages pages; returns the saved checkpoint."""
        cp = self.checkpoints.load() or self._initial()
        if cp["run_id"] != self.run_id:
            raise DiscoveryError("checkpoint belongs to a different run")
        done = 0
        while not cp["complete"] and (max_pages is None or done < max_pages):
            items, next_token = self.source.list_page(cp["next_token"])
            ids = [str(i) for i in items]
            unique = list(dict.fromkeys(ids))  # drop in-page duplicates, keep order
            for start in range(0, len(unique), self.manifest_size):
                chunk = unique[start:start + self.manifest_size]
                key = manifest_id(self.run_id, chunk)
                self.ledger.record(key, chunk)  # ledger first: never enqueue untracked work
                self.queue.enqueue(key, {"run_id": self.run_id, "item_ids": chunk})
            cp = dict(cp)
            cp["pages"] += 1
            cp["discovered"] += len(unique)
            cp["manifests"] += -(-len(unique) // self.manifest_size)
            cp["next_token"] = next_token
            cp["complete"] = next_token is None
            self.checkpoints.save(cp)
            done += 1
        return cp
