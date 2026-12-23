"""Builds the Enterprise launcher's clients from validated settings. Imported only when enabled.

Unlike the worker (read-only marker view), the launcher WRITES: jobs table, work queue, snapshot blob and
the Enterprise run marker. Every client uses a user-assigned managed identity; there are no keys, SAS
tokens or connection strings. Run the launcher under its own identity (see README.txt for the roles)."""

import os
import re
from pathlib import Path

from azure.core.exceptions import AzureError

from launcher_settings import LauncherError

_DEPLOYMENT_DIR = Path(__file__).resolve().parent
RUN_ID = re.compile(r"[0-9a-f]{32}")


def _credential(connection):
    from azure.identity import ManagedIdentityCredential

    return ManagedIdentityCredential(client_id=connection.client_id)


def _container(connection, name):
    from azure.storage.blob import BlobServiceClient

    return BlobServiceClient(account_url=connection.uri, credential=_credential(connection)).get_container_client(name)


class MarkerGate:
    """Reads and writes the Enterprise run marker on the shared coordination blob.

    Writing reuses the POC's CloudRunLock.begin_enterprise, so the marker, lease and verification are
    exactly what the POC and the worker already understand. A clean Enterprise start intentionally keeps
    the infinite lease (the POC batch runner stays blocked until an operator reconciles and releases)."""

    def __init__(self, container, blob_name):
        self._container = container
        self._blob_name = blob_name

    def _blob(self):
        return self._container.get_blob_client(self._blob_name)

    def active_run(self):
        """Run id named by the marker, or None. A batch marker or invalid value is an error (fail closed)."""
        try:
            metadata = self._blob().get_blob_properties().metadata or {}
        except AzureError as error:
            if getattr(error, "status_code", None) == 404:
                return None
            raise LauncherError("marker_unreadable") from None
        if any(key.startswith("batch_") for key in metadata):
            raise LauncherError("batch_marker_present")
        run_id = metadata.get("enterprise_run_id")
        if run_id is None:
            return None
        if not isinstance(run_id, str) or RUN_ID.fullmatch(run_id) is None:
            raise LauncherError("marker_invalid")
        return run_id

    def begin(self, run_id, prepare):
        """Take the lock, run ``prepare`` (snapshot, launch record), then write the marker.

        A busy lock raises LauncherError("lock_busy") before anything is written. A failure in
        ``prepare`` releases the lock (no marker yet). A failure after the marker write is attempted keeps
        the lock, as the POC does, and is never retried here."""
        from cloud_lock import CloudRunLock
        from reset_poc import ResetError

        lock = CloudRunLock(self._container, self._blob())
        try:
            lock.__enter__()
        except (ResetError, AzureError):
            raise LauncherError("lock_busy") from None
        try:
            prepare()
        except BaseException:
            try:
                lock.lease.release()
                lock.lease = None
            except AzureError:
                pass  # lock retained; an operator reconciles
            raise
        lock.begin_enterprise(run_id)
        try:
            lock.__exit__(None, None, None)
        except ResetError:
            pass  # expected: an active Enterprise marker retains the lock by design
        if self.active_run() != run_id:
            raise LauncherError("marker_unverified")


class LauncherRuntime:
    """Lazily built pieces: storage and marker are cheap; Graph, InitiationControl and sources are
    created only when a tick actually needs them."""

    def __init__(self, settings, storage, marker, sharepoint, *, graph_factory, reader_factory):
        self.settings = settings
        self.storage = storage
        self.marker = marker
        self.sharepoint = sharepoint
        self._graph_factory = graph_factory
        self._reader_factory = reader_factory
        self._graph = None

    def graph(self):
        if self._graph is None:
            self._graph = self._graph_factory()
        return self._graph

    def control(self):
        from initiation_control import InitiationControl

        return InitiationControl(self.graph(), self.sharepoint)

    def take_snapshot(self):
        """Freeze rules and reference lists: returns (snapshot value, digest)."""
        from destination_libraries import rule_library_names
        from run_poc import snapshot

        rules, _, digest, value = snapshot(self._reader_factory(self.sharepoint))
        if rule_library_names(rules):
            raise LauncherError("rule_libraries_unsupported")
        return value, digest

    def entry_source(self, limit):
        from launcher_sources import SharePointEntrySource
        from reset_poc import find_columns, resolve_libraries

        graph = self.graph()
        site_id, libraries = resolve_libraries(graph, self.sharepoint)
        columns = find_columns(graph, site_id, libraries["main_server"], self.sharepoint)
        return SharePointEntrySource(graph, self.sharepoint, libraries["main_server"], columns,
                                     include_email=self.settings.include_email, limit=limit)


def build_launcher_runtime(settings, environ=None):
    """Create the clients and load SharePoint settings; no SharePoint call is made here."""
    environ = os.environ if environ is None else environ
    from azure.data.tables import TableClient
    from azure.storage.queue import QueueClient, TextBase64EncodePolicy

    from enterprise_storage import EnterpriseStorage
    from reset_poc import Graph
    from sharepoint_reader import Reader, get_token, load_settings

    path = _DEPLOYMENT_DIR / "sharepoint-settings.json"
    if not path.is_file() or path.is_symlink():
        raise LauncherError("sharepoint_settings_missing")
    sharepoint = load_settings(str(path))
    if sharepoint.get("auth", {}).get("method") != "managed_identity":
        raise LauncherError("managed_identity_required")
    if sharepoint.get("dynamic_destinations") is True:
        raise LauncherError("dynamic_destinations_unsupported")
    table = TableClient(endpoint=settings.table.uri, table_name=settings.table_name,
                        credential=_credential(settings.table))
    # The queue trigger decodes base64 by default (host.json sets no messageEncoding), so encode here.
    queue = QueueClient(account_url=settings.queue.uri, queue_name=settings.queue_name,
                        credential=_credential(settings.queue), message_encode_policy=TextBase64EncodePolicy())
    snapshots = _container(settings.snapshots, settings.snapshot_container)
    storage = EnterpriseStorage(table, queue, snapshots)
    marker = MarkerGate(_container(settings.coordination, settings.coordination_container),
                        settings.coordination_blob)
    return LauncherRuntime(settings, storage, marker, sharepoint,
                           graph_factory=lambda: Graph(get_token(sharepoint["auth"])),
                           reader_factory=Reader)
