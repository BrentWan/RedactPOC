"""Fail-closed settings for the Enterprise worker Function App.

Nothing is enabled unless ENTERPRISE_WORKER_ENABLED (or ENTERPRISE_SWEEPER_ENABLED) is exactly
"true". Errors name the setting, never its value."""

import os
import re
from dataclasses import dataclass
from urllib.parse import urlsplit

from enterprise_heartbeat import HeartbeatConfig

WORKER_FLAG = "ENTERPRISE_WORKER_ENABLED"
SWEEPER_FLAG = "ENTERPRISE_SWEEPER_ENABLED"
SHAREPOINT_SETTINGS_FILE = "sharepoint-settings.json"
MAX_MESSAGE_CHARS = 512  # a valid work message is under 200 characters


class WorkerConfigurationError(Exception):
    pass


def flag_enabled(flag, environ=None):
    environ = os.environ if environ is None else environ
    return environ.get(flag) == "true"


@dataclass(frozen=True)
class Connection:
    """Identity-based storage connection: <PREFIX>__<kind>ServiceUri, __credential, __clientId."""
    uri: str
    client_id: str


@dataclass(frozen=True)
class StorageSettings:
    table: Connection
    table_name: str
    coordination: Connection
    coordination_container: str
    coordination_blob: str
    heartbeat: HeartbeatConfig


@dataclass(frozen=True)
class WorkerSettings:
    storage: StorageSettings
    snapshots: Connection
    snapshot_container: str


def _text(environ, name, default=None):
    value = environ.get(name, default)
    if not isinstance(value, str) or not value.strip() or value != value.strip():
        raise WorkerConfigurationError(f"Setting {name} is missing or invalid")
    return value


def _name(environ, name, default=None):
    value = _text(environ, name, default)
    if re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{2,62}", value) is None:
        raise WorkerConfigurationError(f"Setting {name} is missing or invalid")
    return value


def _seconds(environ, name, default=None):
    value = _text(environ, name, default)
    if re.fullmatch(r"[0-9]{1,6}", value) is None or int(value) < 1:
        raise WorkerConfigurationError(f"Setting {name} must be a whole number of seconds")
    return int(value)


def _connection(environ, prefix, kind):
    uri = _text(environ, f"{prefix}__{kind}ServiceUri")
    parts = urlsplit(uri)
    if parts.scheme != "https" or not parts.hostname or parts.username or parts.password or parts.query:
        raise WorkerConfigurationError(f"Setting {prefix}__{kind}ServiceUri must be an https URI")
    if environ.get(f"{prefix}__credential") != "managedidentity":
        raise WorkerConfigurationError(f"Setting {prefix}__credential must be managedidentity")
    return Connection(uri, _text(environ, f"{prefix}__clientId"))


def load_storage_settings(environ=None):
    environ = os.environ if environ is None else environ
    try:
        heartbeat = HeartbeatConfig.derive(
            interval_seconds=_seconds(environ, "ENTERPRISE_HEARTBEAT_INTERVAL_SECONDS"),
            lease_seconds=_seconds(environ, "ENTERPRISE_HEARTBEAT_LEASE_SECONDS"),
            max_external_write_seconds=_seconds(environ, "ENTERPRISE_MAX_EXTERNAL_WRITE_SECONDS"),
            skew_seconds=_seconds(environ, "ENTERPRISE_CLOCK_SKEW_SECONDS", "30"))
    except ValueError as error:
        raise WorkerConfigurationError("The heartbeat settings are inconsistent") from error
    return StorageSettings(
        table=_connection(environ, "EnterpriseStorage", "table"),
        table_name=_name(environ, "ENTERPRISE_JOBS_TABLE_NAME"),
        coordination=_connection(environ, "EnterpriseCoordination", "blob"),
        coordination_container=_name(environ, "ENTERPRISE_COORDINATION_CONTAINER", "redactit-coordination"),
        coordination_blob=_text(environ, "ENTERPRISE_COORDINATION_BLOB", "processing.lock"),
        heartbeat=heartbeat)


def load_worker_settings(environ=None):
    """Validate every setting the worker needs; raise before any client or network use."""
    environ = os.environ if environ is None else environ
    storage = load_storage_settings(environ)
    settings = WorkerSettings(
        storage=storage,
        snapshots=_connection(environ, "EnterpriseSnapshots", "blob"),
        snapshot_container=_name(environ, "ENTERPRISE_SNAPSHOT_CONTAINER_NAME"))
    _text(environ, "APRYSE_LICENSE_KEY")
    return settings


def load_sweeper_run_id(environ=None):
    environ = os.environ if environ is None else environ
    value = _text(environ, "ENTERPRISE_SWEEPER_RUN_ID")
    if re.fullmatch(r"[0-9a-f]{32}", value) is None:
        raise WorkerConfigurationError("Setting ENTERPRISE_SWEEPER_RUN_ID must be a lowercase UUID hex string")
    return value
