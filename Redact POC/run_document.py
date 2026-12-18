"""Preview or process one explicitly selected development document."""
import argparse
import sys
from contextlib import nullcontext
from pathlib import Path

from audit_log import AuditError, AuditLog
from connected_sources import documents
from copy_working_item import CopyApi
from estimate_ai_cost import CostError, pricing_for
from evaluate_staged_document import WorkingDownload
from process_ai_document import process_ai_document
from queue_ai_document import queue_ai_document
from reset_poc import Graph, ResetError, find_columns, resolve_libraries
from rules_engine import _norm
from run_poc import PocError, folder_decision, snapshot
from save_redacted_document import NewFileUpload
from sensitivity_label_check import label_checks_disabled
from sharepoint_reader import Reader, SharePointError, get_token, load_env_file, load_settings
from stage_documents import stage_document
from working_inventory import existing_copies, working_columns


LOCK_PATH = Path(__file__).resolve().parent / ".processing.lock"


class LocalRunLock:
    def __init__(self, path=LOCK_PATH):
        self.path = path
        self.handle = None

    def __enter__(self):
        try:
            import msvcrt
        except ImportError as error:
            raise ResetError("The local processing lock requires Windows; "
                             "cloud processing needs a distributed lock") from error
        self.handle = self.path.open("a+b")
        try:
            self.handle.seek(0)
            msvcrt.locking(self.handle.fileno(), msvcrt.LK_NBLCK, 1)
        except OSError as error:
            self.handle.close()
            self.handle = None
            raise ResetError("Another local document run holds the processing lock") from error
        return self

    def __exit__(self, *_):
        import msvcrt

        try:
            self.handle.seek(0)
            msvcrt.locking(self.handle.fileno(), msvcrt.LK_UNLCK, 1)
        finally:
            self.handle.close()
            self.handle = None


def process_document_chain(graph, copy_api, downloader, uploader, audit, site_id, libraries,
                           source_columns, working_fields, settings, rules, lists,
                           source, existing_documents):
    staged = stage_document(graph, copy_api, audit, site_id, libraries, source_columns,
                            working_fields, rules, lists, source, existing_documents)
    if staged["status"] != "staged":
        return staged
    queued = queue_ai_document(graph, copy_api, downloader, audit, site_id, libraries,
                               source_columns, working_fields, settings, rules, lists, source, staged)
    if queued["status"] != "queued_for_ai":
        return queued
    result = process_ai_document(graph, copy_api, downloader, audit, site_id, libraries,
                                 source_columns, working_fields, settings, rules, lists, source, queued,
                                 uploader=uploader, label_policy=settings.get("label_policy"))
    return {**result, "run_reference": queued["run_reference"], "audit_item_id": queued["audit_item_id"]}


def find_source(graph, library, columns, source_id):
    matches = [item for item in documents(graph, library, columns) if item["list_item_id"] == source_id]
    if len(matches) != 1:
        raise ResetError("The selected Main Server ID is missing, ambiguous or not marked 'not yet'")
    return matches[0]


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source-id", required=True, type=int, help="Main Server list-item ID")
    parser.add_argument("--apply", action="store_true", help="prompt to process the selected document")
    args = parser.parse_args(argv)
    if args.source_id < 1:
        parser.error("--source-id must be a positive Main Server list-item ID")
    try:
        load_env_file()
        settings = load_settings()
        with LocalRunLock() if args.apply else nullcontext():
            graph = Graph(get_token(settings["auth"]))
            site_id, libraries = resolve_libraries(graph, settings)
            source_columns = find_columns(graph, site_id, libraries["main_server"], settings)
            working_fields = working_columns(graph, site_id, libraries, settings)
            existing_documents, _ = existing_copies(graph, libraries, working_fields)
            source = find_source(graph, libraries["main_server"], source_columns, args.source_id)
            rules, lists, digest, _ = snapshot(Reader(settings))
            folder_outcome, _ = folder_decision(rules, source["folders"], lists)
            if not folder_outcome and source["list_item_id"] not in existing_documents:
                if not any(_norm(rule.get("Applies to")) == "file or content" for rule in rules):
                    raise ResetError("This document runner requires at least one supported content rule")
                pricing_for(settings)
            audit = AuditLog(graph, settings, processing_mode="Manual")
            audit.ensure_document_clear(source["list_item_id"])
            print(f"Selected Main Server list-item ID: {args.source_id}")
            print(f"Rule snapshot SHA-256: {digest}")
            if label_checks_disabled(settings.get("label_policy")):
                print("POC mode: label preservation is not checked or applied.")
            else:
                print("Completed output requires the configured label policy and final verification.")
            if not args.apply:
                print("Preview only; no document content was downloaded and no changes were made.")
                return 0
            print("Processing can create/delete working copies, update source metadata and audit entries,")
            print("send document content to the configured AI service and incur charges.")
            print("The local lock does not stop other machines or applications.")
            try:
                confirmation = input("Type PROCESS to process this one development document: ")
            except EOFError as error:
                raise ResetError("Confirmation unavailable; no processing started") from error
            if confirmation != "PROCESS":
                print("Confirmation did not match; no processing started.")
                return 1
            result = process_document_chain(
                graph, CopyApi(graph, settings["site_url"]), WorkingDownload(graph, settings["site_url"]),
                NewFileUpload(graph, settings["site_url"]), audit, site_id, libraries,
                source_columns, working_fields, settings, rules, lists, source, existing_documents)
            print(f"Outcome: {result['status']}")
            if result.get("run_reference"):
                print(f"Audit reference: {result['run_reference']}")
            if result["status"].startswith("awaiting_"):
                print("Processing remains pending; inspect the audit and working copies before retrying.")
                return 1
            return 0
    except (ResetError, AuditError, PocError, CostError, SharePointError, OSError, KeyError, ValueError) as error:
        print(f"Document run stopped: {error}", file=sys.stderr)
        print("If processing had started, reconcile the source, working copies and audit before retrying.",
              file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
