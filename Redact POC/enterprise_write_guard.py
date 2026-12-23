"""Fence re-check immediately before an Enterprise external write; not connected to live systems.

The fence number only protects Table writes. SharePoint, mailbox and audit effects happen outside
the Table, so every effect is routed through ``WriteGuard.check()``, which re-reads the job record
and refuses when this claim has been fenced out. The check narrows the window; it cannot close the
gap between the check and the destination applying the write. The sweeper/verifier quiet period
bounds that remaining window, and deterministic destination names (conflictBehavior=fail,
ETag-conditional mailbox PATCH, reference-keyed audit) make a late duplicate reject or converge."""

from threading import Lock


class FencedOutError(Exception):
    """This holder no longer owns the job; no further external write may be made."""


class WriteGuard:
    def __init__(self, storage, claim, coordination=None):
        self._storage = storage
        self._claim = claim
        self._coordination = coordination
        self._lock = Lock()
        self._tombstoned = False

    @property
    def tombstoned(self):
        return self._tombstoned

    def tombstone(self):
        """Permanently refuse further effects from this holder (fenced, failed or finished)."""
        with self._lock:
            self._tombstoned = True

    def check(self):
        with self._lock:
            if self._tombstoned:
                raise FencedOutError("This holder is fenced out; the write is refused")
            try:
                if self._coordination is not None:
                    self._coordination.verify_enterprise_worker(self._claim.run_id)
                self._storage.verify_claim_current(self._claim)
            except Exception as error:
                self._tombstoned = True
                raise FencedOutError("The claim could not be confirmed; the write is refused") from error


class GuardedGraph:
    """Wraps a Graph client so every non-GET request re-checks the guard first."""

    def __init__(self, graph, guard):
        self._graph = graph
        self._guard = guard

    def request(self, path, method="GET", body=None, etag=None):
        if method.upper() != "GET":
            self._guard.check()
        return self._graph.request(path, method=method, body=body, etag=etag)

    def __getattr__(self, name):
        return getattr(self._graph, name)


class GuardedCopyApi:
    def __init__(self, api, guard):
        self._api = api
        self._guard = guard

    def start(self, *args, **kwargs):
        self._guard.check()
        return self._api.start(*args, **kwargs)

    def __getattr__(self, name):
        return getattr(self._api, name)


class GuardedUploader:
    def __init__(self, uploader, guard):
        self._uploader = uploader
        self._guard = guard

    def upload(self, *args, **kwargs):
        self._guard.check()
        return self._uploader.upload(*args, **kwargs)

    def __getattr__(self, name):
        return getattr(self._uploader, name)
