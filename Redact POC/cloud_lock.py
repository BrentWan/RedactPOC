"""Cooperative Azure Blob lease that stays locked after an interrupted run."""
import hashlib
import json
import base64
import re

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

    @classmethod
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
        if "enterprise_run_id" in self._coordination_metadata():
            raise ResetError("An Enterprise run requires reconciliation; no processing started")
        self._active = True
        return self

    def __exit__(self, exc_type, exc_value, traceback):
        try:
            if exc_type is None:
                metadata = self._coordination_metadata()
                if self._enterprise_attempted or "enterprise_run_id" in metadata:
                    raise ResetError("Enterprise run requires reconciliation; lock retained")
                try:
                    self.lease.release()
                except AzureError as error:
                    raise ResetError("Cloud processing lock release is unverified; reconcile before retrying") from error
                self.lease = None
        finally:
            self._active = False
            self._enterprise_ready = False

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
        if self._enterprise_attempted or "enterprise_run_id" in metadata:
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
