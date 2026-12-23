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
        self.pages = {}

    def record(self, manifest_key, item_ids, page=0):
        self.entries[manifest_key] = list(item_ids)
        self.pages[manifest_key] = page

    def item_pages(self):
        """Map of item id -> index of the earliest page whose manifest recorded it."""
        owners = {}
        for key, ids in self.entries.items():
            for item_id in ids:
                owners[item_id] = min(owners.get(item_id, self.pages[key]), self.pages[key])
        return owners

    def first_pages(self, item_ids):
        wanted = set(item_ids)
        owners = {}
        for key, ids in self.entries.items():
            for item_id in ids:
                if item_id in wanted:
                    owners[item_id] = min(owners.get(item_id, self.pages[key]), self.pages[key])
        return owners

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
                "discovered": 0, "manifests": 0, "complete": False,
                "cross_page_duplicates": 0, "duplicate_sample": []}

    def run(self, max_pages=None):
        """Process up to max_pages pages; returns the saved checkpoint."""
        cp = self.checkpoints.load() or self._initial()
        if cp["run_id"] != self.run_id:
            raise DiscoveryError("checkpoint belongs to a different run")
        done = 0
        first_pages = getattr(self.ledger, "first_pages", None)
        legacy_owners = None if first_pages is not None else self.ledger.item_pages()
        while not cp["complete"] and (max_pages is None or done < max_pages):
            items, next_token = self.source.list_page(cp["next_token"])
            ids = [str(i) for i in items]
            page_index = cp["pages"]
            unique = []
            duplicates = []
            page_ids = list(dict.fromkeys(ids))  # drop in-page duplicates, keep order
            owners = first_pages(page_ids) if first_pages is not None else legacy_owners
            for item_id in page_ids:
                owner = owners.get(item_id)
                if owner is None or owner == page_index:  # same page: a replay, not a duplicate
                    unique.append(item_id)
                elif owner < page_index:
                    duplicates.append(item_id)  # first page wins; never dispatched twice
                else:
                    raise DiscoveryError("ledger holds an item from a later page; reconcile")
            for start in range(0, len(unique), self.manifest_size):
                chunk = unique[start:start + self.manifest_size]
                key = manifest_id(self.run_id, chunk)
                self.ledger.record(key, chunk, page_index)  # ledger first: never enqueue untracked work
                if legacy_owners is not None:
                    legacy_owners.update(dict.fromkeys(chunk, page_index))
                self.queue.enqueue(key, {"run_id": self.run_id, "item_ids": chunk})
            cp = dict(cp)
            cp["pages"] += 1
            cp["discovered"] += len(unique)
            cp["manifests"] += -(-len(unique) // self.manifest_size)
            cp["cross_page_duplicates"] = cp.get("cross_page_duplicates", 0) + len(duplicates)
            cp["duplicate_sample"] = (cp.get("duplicate_sample", []) + duplicates)[:20]
            cp["next_token"] = next_token
            cp["complete"] = next_token is None
            self.checkpoints.save(cp)
            done += 1
        return cp
