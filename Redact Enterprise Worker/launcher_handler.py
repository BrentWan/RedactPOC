"""Gate and one tick of the Enterprise launcher; no Azure imports.

A tick either continues the run named by the Enterprise marker (bounded discovery, resumed from the
durable checkpoint) or, when no run is active, claims an Enterprise test request from the SharePoint
'Redaction Initiation' item and starts a run. The item stays In Process until discovery is complete and
is then set back to No, so it can never relaunch. Every failure after the claim leaves the item In
Process and raises (fail closed): nothing is retried or released automatically. Results and logs carry
fixed status/error codes only."""

import logging
import time
import uuid

from enterprise_run_coordinator import RunCoordinator
from enterprise_storage import EnterpriseStorageError
from initiation_control import ControlRequestBlocked
from launcher_settings import LauncherError, launcher_enabled, load_launcher_settings

LAUNCH_RECORD = "launch"
_logger = logging.getLogger("enterprise.launcher")
_CLAIM_KEYS = {"item_id", "etag", "action", "mode", "enterprise", "batch_size", "retry_uncertain"}


def _launch_value(run_id, digest, claim):
    if claim.get("enterprise") is not True or claim.get("action") != "test" or set(claim) - _CLAIM_KEYS:
        raise LauncherError("claim_invalid")
    return {"run_id": run_id, "snapshot_digest": digest, "claim": dict(claim),
            "batch_limit": claim.get("batch_size"), "finished": False}


def _read_launch(storage, run_id):
    record = storage.read_checkpoint(run_id, LAUNCH_RECORD)
    if record is None:
        return None
    value = record.value
    if (value.get("run_id") != run_id or not isinstance(value.get("claim"), dict)
            or not isinstance(value.get("snapshot_digest"), str) or type(value.get("finished")) is not bool
            or value["claim"].get("enterprise") is not True):
        raise LauncherError("launch_record_invalid")
    return record


def run_launcher(*, build_runtime, environ=None, new_run_id=lambda: uuid.uuid4().hex, clock=time.time):
    """Run one timer tick. ``build_runtime(settings)`` is called only after the gate and settings validate."""
    if not launcher_enabled(environ):
        return {"status": "disabled"}
    settings = load_launcher_settings(environ)
    runtime = build_runtime(settings)
    try:
        run_id = runtime.marker.active_run()
        if run_id is not None:
            return _continue(runtime, settings, run_id, clock)
        control = runtime.control()
        try:
            claim = control.claim(supports_test_controls=True, allow_enterprise=True)
        except ControlRequestBlocked:
            return {"status": "blocked"}
        if claim is None:
            return {"status": "not_requested"}
        return _start(runtime, settings, control, claim, new_run_id(), clock)
    except EnterpriseStorageError:
        raise LauncherError("storage_rejected") from None


def _start(runtime, settings, control, claim, run_id, clock):
    storage = runtime.storage
    state = {}

    def prepare():
        value, digest = runtime.take_snapshot()
        if storage.write_snapshot(run_id, value) != digest:
            raise LauncherError("snapshot_digest_mismatch")
        state["launch"] = _launch_value(run_id, digest, claim)
        storage.write_checkpoint(run_id, LAUNCH_RECORD, state["launch"], progress=0)

    try:
        runtime.marker.begin(run_id, prepare)
    except LauncherError as error:
        if error.code != "lock_busy":
            raise
        # Nothing was written: give the request back so the next tick retries it.
        control.defer_test(claim, allow_enterprise=True)
        return {"status": "deferred"}
    _logger.info("enterprise_launch_started")
    return _discover(runtime, settings, control, run_id, clock)


def _continue(runtime, settings, run_id, clock):
    record = _read_launch(runtime.storage, run_id)
    if record is None:
        return {"status": "foreign_run"}  # a marker this launcher did not start; never touched
    if record.value["finished"]:
        return {"status": "run_active"}
    return _discover(runtime, settings, None, run_id, clock)


def _discover(runtime, settings, control, run_id, clock):
    storage = runtime.storage
    record = _read_launch(storage, run_id)
    if record is None:
        raise LauncherError("launch_record_missing")
    launch = record.value
    coordinator = RunCoordinator(
        storage, None, run_id, launch["snapshot_digest"], runtime.entry_source(launch["batch_limit"]),
        clock=clock, stuck_after_seconds=3600)
    checkpoint = coordinator.discover(max_pages=settings.max_pages)
    if not checkpoint["complete"]:
        return {"status": "discovering", "pages": checkpoint["pages"], "discovered": checkpoint["discovered"]}
    (control or runtime.control()).finish(launch["claim"], allow_enterprise=True)
    storage.write_checkpoint(run_id, LAUNCH_RECORD, {**launch, "finished": True}, progress=1,
                             expected_version=record.version)
    _logger.info("enterprise_launch_complete discovered=%d", checkpoint["discovered"])
    return {"status": "discovery_complete", "discovered": checkpoint["discovered"]}
