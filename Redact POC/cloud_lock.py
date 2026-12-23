"""Cooperative Azure Blob lease that stays locked after an interrupted run."""
import hashlib
import json
import base64
import re
import uuid

from azure.core import MatchConditions
from azure.core.exceptions import AzureError, ResourceExistsError

from reset_poc import ResetError
from rules_engine import _norm


class CloudRunLock:
    def __init__(self, container, blob):
        self.container = container
        self.blob = blob
        self.lease = None
        self._active = False
        self._enterprise_attempted = False
        self._enterprise_ready = False
        self._batch_resume_allowed = False
        self._batch_write_uncertain = False
        self._enterprise_recovery_allowed = False
    def from_connection_string(cls, connection_string):
        if not isinstance(connection_string, str) or not connection_string.strip():
            raise ResetError("Azure storage connection is not configured")
        try:
            from azure.storage.blob import BlobServiceClient
        except ImportError as error:
            raise ResetError("Azure Blob Storage library is required for cloud coordination") from error
        try:
            service = BlobServiceClient.from_connection_string(connection_string)
            container = service.get_container_client("redactit-coordination")
            return cls(container, container.get_blob_client("processing.lock"))
        except (AzureError, ValueError) as error:
            raise ResetError("Azure storage coordination could not be configured") from error

    def __enter__(self):
        if self.lease is not None:
            raise ResetError("The cloud processing lock is already held or requires reconciliation")
        try:
            try:
                self.container.create_container()
            except ResourceExistsError:
                pass
            try:
                self.blob.upload_blob(b"", overwrite=False)
            except ResourceExistsError:
                pass
            self.lease = self.blob.acquire_lease(lease_duration=-1)
        except AzureError as error:
            raise ResetError("Cloud processing lock is unavailable; reconcile before retrying") from error
        metadata = self._coordination_metadata()
        if "enterprise_run_id" in metadata and not self._enterprise_recovery_allowed:
            raise ResetError("An Enterprise run requires reconciliation; no processing started")
        if "enterprise_run_id" in metadata and any(key.startswith("batch_") for key in metadata):
            raise ResetError("Enterprise and batch coordination conflict; reconcile")
        if any(key.startswith("batch_") for key in metadata) and not self._batch_resume_allowed:
            try:
                self.lease.release()
            except AzureError as error:
                raise ResetError("Pending batch lock release is unverified; reconcile") from error
            self.lease = None
            raise ResetError("A batch is pending; resume or reconcile it before other operations")
        self._active = True
        return self

    def __exit__(self, exc_type, exc_value, traceback):
        try:
            if exc_type is None:
                metadata = self._coordination_metadata()
                if self._enterprise_attempted or "enterprise_run_id" in metadata:
                    raise ResetError("Enterprise run requires reconciliation; lock retained")
                if self._batch_write_uncertain:
                    raise ResetError("Batch coordination is unverified; lock retained")
                try:
                    self.lease.release()
                except AzureError as error:
                    raise ResetError("Cloud processing lock release is unverified; reconcile before retrying") from error
                self.lease = None
        finally:
            self._active = False
            self._enterprise_ready = False
            self._enterprise_recovery_allowed = False
            self._batch_resume_allowed = False

    def allow_enterprise_recovery(self):
        if self.lease is not None:
            raise ResetError("Enterprise recovery must be authorized before acquiring the cloud lock")
        self._enterprise_recovery_allowed = True

    def release_enterprise(self, storage, *, run_id, expected_job_count):
        """The only way to clear the Enterprise marker: verified reconciliation and job count first."""
        if not self._active:
            raise ResetError("The cloud processing lock is required for Enterprise coordination")
        if not isinstance(run_id, str) or re.fullmatch(r"[0-9a-f]{32}", run_id) is None:
            raise ResetError("A valid Enterprise run ID is required")
        if not self._enterprise_recovery_allowed and not self._enterprise_ready:
            raise ResetError("Enterprise recovery was not authorized; marker retained")
        if self.enterprise_run() != run_id:
            raise ResetError("The Enterprise marker belongs to another run; marker retained")
        self._enterprise_ready = True  # marker matched under the exclusive lease
        from enterprise_worker import release_enterprise_marker
        return release_enterprise_marker(storage, run_id=run_id, expected_job_count=expected_job_count,
                                         coordination=self, clear_marker=self._clear_enterprise_marker)

    def _clear_enterprise_marker(self, run_id):
        metadata = self._coordination_metadata()
        if metadata.get("enterprise_run_id") != run_id or any(key.startswith("batch_") for key in metadata):
            raise ResetError("Enterprise coordination changed; marker retained")
        del metadata["enterprise_run_id"]
        try:
            self.blob.set_blob_metadata(metadata, lease=self.lease)
        except AzureError as error:
            raise ResetError("Enterprise marker could not be cleared; reconcile before retrying") from error
        if "enterprise_run_id" in self._coordination_metadata():
            raise ResetError("Enterprise marker clearing could not be verified; reconcile")
        self._enterprise_attempted = False
        self._enterprise_ready = False

    def allow_batch_resume(self):
        if self.lease is not None:
            raise ResetError("Batch resume must be authorized before acquiring the cloud lock")
        self._batch_resume_allowed = True

    def _coordination_metadata(self):
        if self.lease is None:
            raise ResetError("The cloud processing lock is required for coordination")
        try:
            metadata = self.blob.get_blob_properties(lease=self.lease).metadata
        except AzureError as error:
            raise ResetError("Cloud coordination state could not be read; reconcile before retrying") from error
        if metadata is None:
            return {}
        if not isinstance(metadata, dict):
            raise ResetError("Cloud coordination state is invalid; reconcile before retrying")
        return dict(metadata)

    def enterprise_run(self):
        if not self._active:
            raise ResetError("The cloud processing lock is required for Enterprise coordination")
        metadata = self._coordination_metadata()
        if "enterprise_run_id" not in metadata:
            return None
        run_id = metadata["enterprise_run_id"]
        if not isinstance(run_id, str) or re.fullmatch(r"[0-9a-f]{32}", run_id) is None:
            raise ResetError("Enterprise coordination state is invalid; reconcile before retrying")
        return run_id

    def begin_enterprise(self, run_id):
        if not self._active:
            raise ResetError("The cloud processing lock is required for Enterprise coordination")
        if not isinstance(run_id, str) or re.fullmatch(r"[0-9a-f]{32}", run_id) is None:
            raise ResetError("A valid Enterprise run ID is required")
        metadata = self._coordination_metadata()
        if (self._enterprise_attempted or "enterprise_run_id" in metadata
                or any(key.startswith("batch_") for key in metadata)):
            raise ResetError("Enterprise coordination is already active; reconcile before continuing")
        metadata["enterprise_run_id"] = run_id
        self._enterprise_attempted = True
        try:
            self.blob.set_blob_metadata(metadata, lease=self.lease)
        except AzureError as error:
            raise ResetError("Enterprise coordination could not be saved; reconcile before retrying") from error
        if self.enterprise_run() != run_id:
            raise ResetError("Enterprise coordination could not be verified; reconcile before retrying")
        self._enterprise_ready = True

    def verify_enterprise_worker(self, run_id):
        if not self._active:
            raise ResetError("The cloud processing lock is required for Enterprise workers")
        if not self._enterprise_ready or self.enterprise_run() != run_id:
            raise ResetError("Enterprise worker is not authorized for this run; reconcile")

    @staticmethod
    def _batch_marker(metadata):
        keys = {"batch_run_id", "batch_digest", "batch_cursor"}
        present = {key for key in metadata if key.startswith("batch_")}
        if not present:
            return None
        if present != keys:
            raise ResetError("Batch coordination metadata is incomplete; reconcile")
        run_id, digest, cursor = (metadata[key] for key in
                                  ("batch_run_id", "batch_digest", "batch_cursor"))
        if (not isinstance(run_id, str) or re.fullmatch(r"[0-9a-f]{32}", run_id) is None
                or not isinstance(digest, str) or re.fullmatch(r"[0-9a-f]{64}", digest) is None
                or not isinstance(cursor, str) or not cursor.isascii() or not cursor.isdecimal()
                or len(cursor) > 16 or int(cursor) > 2 ** 53):
            raise ResetError("Batch coordination metadata is invalid; reconcile")
        return run_id, digest, int(cursor)

    def batch_state(self):
        if not self._active or not self._batch_resume_allowed:
            raise ResetError("The cloud lock and explicit batch authorization are required")
        marker = self._batch_marker(self._coordination_metadata())
        if marker is None:
            return None
        run_id, digest, cursor = marker
        blob = self.container.get_blob_client(f"batch-{run_id}.json")
        try:
            properties = blob.get_blob_properties()
            etag = getattr(properties, "etag", None)
            if not isinstance(etag, str) or not etag:
                raise ResetError("Batch cohort version is invalid; reconcile")
            data = blob.download_blob(etag=etag, match_condition=MatchConditions.IfNotModified).readall()
        except AzureError as error:
            raise ResetError("Batch cohort could not be read; reconcile") from error
        if not isinstance(data, bytes) or hashlib.sha256(data).hexdigest() != digest:
            raise ResetError("Batch cohort does not match its saved digest; reconcile")
        return {"run_id": run_id, "cursor": cursor, "data": data, "etag": etag}

    def begin_batch(self, data):
        if not self._active or not self._batch_resume_allowed:
            raise ResetError("The cloud lock and explicit batch authorization are required")
        if not isinstance(data, bytes) or not data:
            raise ResetError("Batch cohort data must be non-empty bytes")
        metadata = self._coordination_metadata()
        if self._batch_marker(metadata) is not None or "enterprise_run_id" in metadata:
            raise ResetError("Another coordinated run is active; reconcile")
        run_id = uuid.uuid4().hex
        digest = hashlib.sha256(data).hexdigest()
        blob = self.container.get_blob_client(f"batch-{run_id}.json")
        self._batch_write_uncertain = True
        try:
            blob.upload_blob(data, overwrite=False)
            properties = blob.get_blob_properties()
            etag = getattr(properties, "etag", None)
            if not isinstance(etag, str) or not etag:
                raise ResetError("Batch cohort version is invalid; reconcile")
            actual = blob.download_blob(etag=etag, match_condition=MatchConditions.IfNotModified).readall()
            if actual != data:
                raise ResetError("Batch cohort could not be verified; reconcile")
            metadata.update(batch_run_id=run_id, batch_digest=digest, batch_cursor="0")
            self.blob.set_blob_metadata(metadata, lease=self.lease)
        except AzureError as error:
            raise ResetError("Batch cohort could not be saved; reconcile") from error
        state = self.batch_state()
        if state is None or state["run_id"] != run_id or state["cursor"] != 0 or state["data"] != data:
            raise ResetError("Batch cohort could not be verified; reconcile")
        self._batch_write_uncertain = False
        return state

    def advance_batch(self, run_id, cursor):
        if isinstance(cursor, bool) or not isinstance(cursor, int) or cursor < 0:
            raise ResetError("Batch cursor is invalid")
        state = self.batch_state()
        if state is None or state["run_id"] != run_id or cursor < state["cursor"]:
            raise ResetError("Batch cursor or run identity changed; reconcile")
        metadata = self._coordination_metadata()
        if self._batch_marker(metadata) != (run_id, hashlib.sha256(state["data"]).hexdigest(), state["cursor"]):
            raise ResetError("Batch coordination changed; reconcile")
        metadata["batch_cursor"] = str(cursor)
        self._batch_write_uncertain = True
        try:
            self.blob.set_blob_metadata(metadata, lease=self.lease)
        except AzureError as error:
            raise ResetError("Batch progress could not be saved; reconcile") from error
        actual = self.batch_state()
        if actual is None or actual["run_id"] != run_id or actual["cursor"] != cursor:
            raise ResetError("Batch progress could not be verified; reconcile")
        self._batch_write_uncertain = False

    def finish_batch(self, run_id, expected_cursor):
        state = self.batch_state()
        if (state is None or state["run_id"] != run_id
                or state["cursor"] != expected_cursor):
            raise ResetError("Batch completion does not match saved progress; reconcile")
        metadata = self._coordination_metadata()
        if self._batch_marker(metadata) != (run_id, hashlib.sha256(state["data"]).hexdigest(), expected_cursor):
            raise ResetError("Batch coordination changed; reconcile")
        self._batch_write_uncertain = True
        try:
            blob = self.container.get_blob_client(f"batch-{run_id}.json")
            blob.delete_blob(etag=state["etag"], match_condition=MatchConditions.IfNotModified)
            if blob.exists():
                raise ResetError("Batch cohort deletion could not be verified; reconcile")
            for key in ("batch_run_id", "batch_digest", "batch_cursor"):
                del metadata[key]
            self.blob.set_blob_metadata(metadata, lease=self.lease)
        except AzureError as error:
            raise ResetError("Batch completion could not be saved; reconcile") from error
        if self._batch_marker(self._coordination_metadata()) is not None:
            raise ResetError("Batch completion could not be verified; reconcile")
        self._batch_write_uncertain = False

    def reset_boundary(self, audit_base):
        if not self._active:
            raise ResetError("The cloud lock is required to read the reset boundary")
        try:
            metadata = self.blob.get_blob_properties(lease=self.lease).metadata or {}
        except AzureError as error:
            raise ResetError("The reset boundary could not be read") from error
        marker = metadata.get("reset_audit_list")
        limit = metadata.get("reset_audit_highwater")
        if marker is None and limit is None:
            return None
        expected = hashlib.sha256(audit_base.encode("utf-8")).hexdigest()
        if (marker != expected or not isinstance(limit, str)
                or not limit.isascii() or not limit.isdecimal()):
            raise ResetError("The reset boundary is invalid or belongs to a different audit list")
        return int(limit)

    def set_reset_boundary(self, audit_base, highwater):
        if (not self._active or isinstance(highwater, bool)
                or not isinstance(highwater, int) or highwater < 0):
            raise ResetError("The cloud lock and a valid audit boundary are required")
        try:
            metadata = dict(self.blob.get_blob_properties(lease=self.lease).metadata or {})
            metadata["reset_audit_list"] = hashlib.sha256(audit_base.encode("utf-8")).hexdigest()
            metadata["reset_audit_highwater"] = str(highwater)
            self.blob.set_blob_metadata(metadata, lease=self.lease)
        except AzureError as error:
            raise ResetError("The reset boundary could not be saved") from error
        if self.reset_boundary(audit_base) != highwater:
            raise ResetError("The reset boundary could not be verified")

    @staticmethod
    def _decode_destination_registry(site_id, encoded):
        try:
            raw = base64.b64decode(encoded, validate=True)
            data = json.loads(raw.decode("utf-8"))
        except (ValueError, TypeError, UnicodeDecodeError) as error:
            raise ResetError("The destination registry is invalid; reconcile before continuing") from error
        if not isinstance(data, dict) or set(data) != {"site", "libraries"} or data["site"] != site_id:
            raise ResetError("The destination registry belongs to another site or is invalid")
        libraries = data["libraries"]
        if not isinstance(libraries, list):
            raise ResetError("The destination registry is invalid")
        names, ids = set(), set()
        for item in libraries:
            if (not isinstance(item, dict) or set(item) != {"name", "list_id", "state"}
                    or not isinstance(item["name"], str) or not item["name"].strip()
                    or item["name"] != item["name"].strip()
                    or not isinstance(item["state"], str)
                    or item["state"] not in {"creating", "provisioning", "ready"}
                    or (item["state"] == "creating" and item["list_id"] is not None)
                    or (item["state"] in {"provisioning", "ready"} and
                        (not isinstance(item["list_id"], str) or not item["list_id"]))):
                raise ResetError("The destination registry contains an invalid entry")
            name = _norm(item["name"])
            list_id = item["list_id"].casefold() if item["list_id"] is not None else None
            if name in names or (list_id is not None and list_id in ids):
                raise ResetError("The destination registry contains duplicate entries")
            names.add(name)
            if item["list_id"] is not None:
                ids.add(list_id)
        return libraries

    def destination_registry(self, site_id):
        if not self._active or not isinstance(site_id, str) or not site_id:
            raise ResetError("The cloud lock and site identity are required for destination tracking")
        try:
            metadata = self.blob.get_blob_properties(lease=self.lease).metadata or {}
        except AzureError as error:
            raise ResetError("The destination registry could not be read") from error
        encoded = metadata.get("destination_registry")
        return [] if encoded is None else self._decode_destination_registry(site_id, encoded)

    def set_destination_registry(self, site_id, libraries):
        if not self._active or not isinstance(site_id, str) or not site_id:
            raise ResetError("The cloud lock and site identity are required for destination tracking")
        try:
            encoded = base64.b64encode(json.dumps(
                {"site": site_id, "libraries": libraries}, ensure_ascii=True,
                separators=(",", ":"), sort_keys=True).encode("utf-8")).decode("ascii")
        except (TypeError, ValueError) as error:
            raise ResetError("The destination registry is invalid") from error
        if len(encoded) > 6000:
            raise ResetError("The destination registry has reached its safe storage limit")
        self._decode_destination_registry(site_id, encoded)
        previous = self.destination_registry(site_id)
        existing = {_norm(item["name"]): item for item in previous}
        proposed = {_norm(item["name"]): item for item in libraries}
        if not existing.keys() <= proposed.keys():
            raise ResetError("Tracked destinations cannot be removed")
        for name, old in existing.items():
            new = proposed[name]
            if old == new:
                continue
            reserving = old["state"] == "creating" and new["state"] == "provisioning"
            completing = (old["state"] == "provisioning" and new["state"] == "ready"
                          and old["list_id"] == new["list_id"])
            if old["name"] != new["name"] or not (reserving or completing):
                raise ResetError("Tracked destination identity cannot be changed")
        added = [item for name, item in proposed.items() if name not in existing]
        if len(added) > 1 or any(item["state"] != "creating" for item in added):
            raise ResetError("A destination must be reserved before it is created")
        if added and any(item["state"] != "ready" for item in previous):
            raise ResetError("An incomplete destination must be reconciled first")
        try:
            metadata = dict(self.blob.get_blob_properties(lease=self.lease).metadata or {})
            metadata["destination_registry"] = encoded
            self.blob.set_blob_metadata(metadata, lease=self.lease)
        except AzureError as error:
            raise ResetError("The destination registry could not be saved") from error
        if self.destination_registry(site_id) != libraries:
            raise ResetError("The destination registry could not be verified")
