"""Prepare a fresh, secret-free Azure Functions deployment directory."""
import argparse
import json
import shutil
import tempfile
from pathlib import Path


PROJECT = Path(__file__).resolve().parent
POC = PROJECT.parent / "Redact POC"
MODULES = (
    "audit_log.py", "batch_runner.py", "cloud_lock.py", "connected_sources.py",
    "copy_working_item.py", "destination_libraries.py", "enterprise_identity.py", "estimate_ai_cost.py", "evaluate_staged_document.py",
    "excel_link_assessment.py", "extract_content.py", "http_retry.py", "initiation_control.py", "pdf_document.py",
    "powerpoint_document.py", "prepare_redacted_document.py",
    "process_ai_document.py", "queue_ai_document.py", "redact_email.py",
    "redact_working_copy.py", "reset_poc.py", "retry_documents.py", "route_held_document.py",
    "rules_engine.py", "run_document.py", "run_email.py", "run_poc.py",
    "save_redacted_document.py", "sensitivity_label_check.py", "sharepoint_reader.py",
    "stage_documents.py", "word_cid_image.py", "word_image_assessment.py", "word_name_context.py",
    "word_shapes.py",
    "working_inventory.py", "working_metadata.py",
)
MARKER = ".redactit-generated"
MARKER_CONTENT = "RedactIT VS Code deployment staging directory\n"


def build(destination, settings_path=None):
    destination = Path(destination)
    sources = [POC / name for name in MODULES]
    sources += [PROJECT / name for name in ("function_app.py", "host.json", "requirements.txt")]
    for source in sources:
        if not source.is_file() or source.is_symlink():
            raise ValueError(f"Required source is missing or is a link: {source.name}")
    settings_path = Path(settings_path) if settings_path is not None else POC / "sharepoint-settings.json"
    if not settings_path.is_file() or settings_path.is_symlink():
        raise ValueError("SharePoint settings are missing or are a link")
    settings = json.loads(settings_path.read_text(encoding="utf-8"))
    settings["auth"] = {"method": "managed_identity"}
    destination.mkdir(parents=True, exist_ok=False)
    for source in sources:
        shutil.copyfile(source, destination / source.name)
    (destination / "sharepoint-settings.json").write_text(
        json.dumps(settings, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return destination


def refresh_vscode(destination):
    destination = Path(destination)
    expected = set(MODULES) | {"function_app.py", "host.json", "requirements.txt",
                                "sharepoint-settings.json", MARKER}
    if destination.exists() or destination.is_symlink():
        if destination.is_symlink() or destination.is_junction() or not destination.is_dir():
            raise ValueError("VS Code deployment destination must be a regular directory")
        marker = destination / MARKER
        if (marker.is_symlink() or not marker.is_file()
                or marker.read_text(encoding="utf-8") != MARKER_CONTENT):
            raise ValueError("VS Code deployment directory is not marked as generated")
        for item in destination.iterdir():
            if item.name not in expected or item.is_symlink() or not item.is_file():
                raise ValueError("VS Code deployment directory contains an unexpected item")
    with tempfile.TemporaryDirectory(prefix="redactit-build-") as directory:
        generated = build(Path(directory) / "deployment")
        destination.mkdir(parents=True, exist_ok=True)
        (destination / MARKER).write_text(MARKER_CONTENT, encoding="utf-8")
        for source in generated.iterdir():
            shutil.copyfile(source, destination / source.name)
    return destination


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("destination", nargs="?", help="New deployment directory")
    parser.add_argument("--refresh-vscode", action="store_true", help="Refresh local VS Code staging")
    parser.add_argument("--settings", help="Explicit environment-specific settings file")
    args = parser.parse_args()
    if bool(args.destination) == args.refresh_vscode:
        parser.error("Specify either a new deployment directory or --refresh-vscode")
    if args.refresh_vscode and args.settings:
        parser.error("--settings cannot be used with --refresh-vscode")
    if args.refresh_vscode:
        result = refresh_vscode(PROJECT / "deploy-vscode")
    else:
        result = build(args.destination, settings_path=args.settings)
    print(f"Prepared deployment: {result}")
