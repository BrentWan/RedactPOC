"""Prepare a fresh, secret-free Enterprise worker deployment directory.

Copies only the modules the worker imports; never .env, tests, caches or credentials. The apryse
index is referenced in requirements.txt by URL only; it carries no key."""

import argparse
import json
import shutil
from pathlib import Path


PROJECT = Path(__file__).resolve().parent
POC = PROJECT.parent / "Redact POC"
POC_MODULES = (
    "audit_log.py", "cloud_lock.py", "connected_sources.py", "copy_working_item.py",
    "destination_libraries.py", "enterprise_audit_create.py", "enterprise_audit_delta.py",
    "enterprise_audit_delta_reader.py", "enterprise_completion.py", "enterprise_discovery.py",
    "enterprise_heartbeat.py", "enterprise_identity.py", "enterprise_lease_probe.py",
    "enterprise_lifecycle_adapters.py", "enterprise_monitoring.py",
    "enterprise_processors.py", "enterprise_run_coordinator.py", "enterprise_storage.py",
    "enterprise_sweeper.py", "enterprise_worker.py",
    "enterprise_write_guard.py", "estimate_ai_cost.py", "evaluate_staged_document.py",
    "excel_link_assessment.py", "extract_content.py", "http_retry.py", "initiation_control.py",
    "pdf_document.py",
    "powerpoint_document.py", "prepare_redacted_document.py", "process_ai_document.py",
    "queue_ai_document.py", "redact_email.py", "redact_working_copy.py", "reset_poc.py",
    "route_held_document.py", "rules_engine.py", "run_document.py", "run_email.py", "run_poc.py",
    "save_redacted_document.py", "sensitivity_label_check.py", "sharepoint_reader.py",
    "stage_documents.py", "word_cid_image.py", "word_image_assessment.py", "word_name_context.py",
    "word_shapes.py", "working_inventory.py", "working_metadata.py",
)
PROJECT_FILES = ("function_app.py", "worker_handler.py", "worker_runtime.py", "worker_settings.py",
                 "launcher_handler.py", "launcher_runtime.py", "launcher_settings.py", "launcher_sources.py",
                 "host.json", "requirements.txt")
SETTINGS_NAME = "sharepoint-settings.json"


def _contains_secret_key(value):
    if isinstance(value, dict):
        return any("secret" in str(key).casefold() or _contains_secret_key(item) for key, item in value.items())
    if isinstance(value, list):
        return any(_contains_secret_key(item) for item in value)
    return False


def _checked(source):
    if not source.is_file() or source.is_symlink():
        raise ValueError(f"Required source is missing or is a link: {source.name}")
    return source


def build(destination, settings_path=None):
    """Create a new deployment directory. Without settings_path the app fails closed (no SharePoint file)."""
    destination = Path(destination)
    sources = [_checked(POC / name) for name in POC_MODULES] + [_checked(PROJECT / name) for name in PROJECT_FILES]
    settings = None
    if settings_path is not None:
        settings = json.loads(_checked(Path(settings_path)).read_text(encoding="utf-8"))
        if not isinstance(settings, dict):
            raise ValueError("SharePoint settings must be a JSON object")
        settings["auth"] = {"method": "managed_identity"}
        if _contains_secret_key(settings):
            raise ValueError("SharePoint settings must not contain secrets")
    destination.mkdir(parents=True, exist_ok=False)
    for source in sources:
        shutil.copyfile(source, destination / source.name)
    if settings is not None:
        (destination / SETTINGS_NAME).write_text(
            json.dumps(settings, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return destination


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("destination", help="New deployment directory")
    parser.add_argument("--settings", help="Explicit environment-specific SharePoint settings file")
    args = parser.parse_args()
    print(f"Prepared Enterprise worker deployment: {build(args.destination, args.settings)}")
