"""Fail-closed settings for the Enterprise launcher timer.

The launcher is the ONLY component that may write the Enterprise run marker, create jobs and send work
messages, so it has its own connection prefixes (EnterpriseLauncher*) and can run under a separate
managed identity from the read-only worker. Nothing is enabled unless ENTERPRISE_LAUNCHER_ENABLED is
exactly "true". Errors name the setting, never its value."""

import os
import re
from dataclasses import dataclass

from worker_settings import Connection, WorkerConfigurationError, _connection, _name, _text, flag_enabled

LAUNCHER_FLAG = "ENTERPRISE_LAUNCHER_ENABLED"
EMAIL_FLAG = "ENTERPRISE_LAUNCHER_EMAIL_ENABLED"
MAX_PAGES_LIMIT = 100


class LauncherError(Exception):
    """A launcher failure; ``code`` is a fixed, safe identifier (never a path, id or content)."""

    def __init__(self, code):
        super().__init__(code)
        self.code = code


@dataclass(frozen=True)
class LauncherSettings:
    table: Connection
    table_name: str
    queue: Connection
    queue_name: str
    snapshots: Connection
    snapshot_container: str
    coordination: Connection
    coordination_container: str
    coordination_blob: str
    max_pages: int
    include_email: bool


def launcher_enabled(environ=None):
    return flag_enabled(LAUNCHER_FLAG, environ)


def _pages(environ):
    value = _text(environ, "ENTERPRISE_LAUNCHER_MAX_PAGES", "1")
    if re.fullmatch(r"[0-9]{1,3}", value) is None or not 1 <= int(value) <= MAX_PAGES_LIMIT:
        raise WorkerConfigurationError("Setting ENTERPRISE_LAUNCHER_MAX_PAGES must be a whole number from 1 to 100")
    return int(value)


def load_launcher_settings(environ=None):
    """Validate every setting the launcher needs; raise before any client or network use."""
    environ = os.environ if environ is None else environ
    return LauncherSettings(
        table=_connection(environ, "EnterpriseLauncherStorage", "table"),
        table_name=_name(environ, "ENTERPRISE_JOBS_TABLE_NAME"),
        queue=_connection(environ, "EnterpriseLauncherQueue", "queue"),
        queue_name=_name(environ, "ENTERPRISE_WORK_QUEUE_NAME"),
        snapshots=_connection(environ, "EnterpriseLauncherSnapshots", "blob"),
        snapshot_container=_name(environ, "ENTERPRISE_SNAPSHOT_CONTAINER_NAME"),
        coordination=_connection(environ, "EnterpriseLauncherCoordination", "blob"),
        coordination_container=_name(environ, "ENTERPRISE_COORDINATION_CONTAINER", "redactit-coordination"),
        coordination_blob=_text(environ, "ENTERPRISE_COORDINATION_BLOB", "processing.lock"),
        max_pages=_pages(environ),
        include_email=environ.get(EMAIL_FLAG) == "true")
