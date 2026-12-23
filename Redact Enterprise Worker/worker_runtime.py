"""Builds the Enterprise worker's clients from validated settings. Imported only when enabled.

Every Azure client uses a user-assigned managed identity; there are no keys, SAS tokens or connection
strings. Runtime pieces are cached for a bounded time so Graph tokens are refreshed."""

import os
import threading
import time
from dataclasses import dataclass
from pathlib import Path

from enterprise_worker import EnterpriseWorkerError

RUNTIME_MAX_AGE_SECONDS = 1800  # Graph tokens last about an hour; rebuild well before expiry
_DEPLOYMENT_DIR = Path(__file__).resolve().parent


class MarkerCoordination:
    """Read-only worker view of the Enterprise marker; unlike CloudRunLock it takes no lease.

    verify_enterprise_worker passes only while the coordination blob names exactly this run and no
    batch marker is present. Any read failure propagates and the caller treats it as fenced out."""

    def __init__(self, blob):
        self._blob = blob

    def verify_enterprise_worker(self, run_id):
        metadata = self._blob.get_blob_properties().metadata or {}
        if (metadata.get("enterprise_run_id") != run_id
                or any(key.startswith("batch_") for key in metadata)):
            raise EnterpriseWorkerError("Enterprise worker is not authorized for this run; reconcile")


@dataclass(frozen=True)
class WorkerRuntime:
    storage: object
    coordination: object
    process_document: object
    process_email: object
    heartbeat: object


def _credential(connection):
    from azure.identity import ManagedIdentityCredential

    return ManagedIdentityCredential(client_id=connection.client_id)


def _container(connection, name):
    from azure.storage.blob import BlobServiceClient

    return BlobServiceClient(account_url=connection.uri, credential=_credential(connection)).get_container_client(name)


def build_storage(settings, snapshot_container=None):
    """Table access only (no queue client: the worker never sends); snapshots only when supplied."""
    from azure.data.tables import TableClient

    from enterprise_storage import EnterpriseStorage

    table = TableClient(endpoint=settings.table.uri, table_name=settings.table_name,
                        credential=_credential(settings.table))
    return EnterpriseStorage(table, None, snapshot_container)


def build_coordination(settings):
    container = _container(settings.coordination, settings.coordination_container)
    return MarkerCoordination(container.get_blob_client(settings.coordination_blob))


def build_sweeper_runtime(settings):
    return build_storage(settings), build_coordination(settings)


def build_worker_runtime(settings, environ=None):
    """Resolve SharePoint context and return a WorkerRuntime. Called only after settings validate."""
    environ = os.environ if environ is None else environ
    from enterprise_processors import EnterpriseProcessors
    from reset_poc import Graph, resolve_libraries, find_columns
    from sharepoint_reader import get_token, load_settings
    from working_inventory import existing_copies, working_columns

    path = _DEPLOYMENT_DIR / "sharepoint-settings.json"
    if not path.is_file() or path.is_symlink():
        raise EnterpriseWorkerError("The SharePoint settings file is missing")
    sharepoint = load_settings(str(path))
    if sharepoint.get("auth", {}).get("method") != "managed_identity":
        raise EnterpriseWorkerError("Enterprise workers require managed identity")
    if sharepoint.get("dynamic_destinations") is True:
        raise EnterpriseWorkerError("Dynamic destinations are not supported by the Enterprise worker")
    ai_variable = sharepoint.get("ai", {}).get("api_key_env_var")
    if not isinstance(ai_variable, str) or not ai_variable or not environ.get(ai_variable):
        raise EnterpriseWorkerError("The AI credential setting is missing")

    storage_settings = settings.storage
    storage = build_storage(storage_settings, _container(settings.snapshots, settings.snapshot_container))
    graph = Graph(get_token(sharepoint["auth"]))
    site_id, libraries = resolve_libraries(graph, sharepoint, registry_checked=True)
    source_columns = find_columns(graph, site_id, libraries["main_server"], sharepoint)
    columns = working_columns(graph, site_id, libraries, sharepoint)
    existing_documents, _ = existing_copies(graph, libraries, columns)
    processors = EnterpriseProcessors(graph, sharepoint, site_id, libraries, source_columns, columns,
                                      existing_documents)
    return WorkerRuntime(storage, build_coordination(storage_settings), processors.document,
                         processors.email, storage_settings.heartbeat)


class RuntimeCache:
    def __init__(self, clock=time.monotonic, max_age=RUNTIME_MAX_AGE_SECONDS):
        self._clock, self._max_age = clock, max_age
        self._lock = threading.Lock()
        self._built = None

    def get(self, factory):
        with self._lock:
            if self._built is None or self._clock() - self._built[0] >= self._max_age:
                self._built = None  # a failed rebuild must not fall back to a stale runtime
                self._built = (self._clock(), factory())
            return self._built[1]
