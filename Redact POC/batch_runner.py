"""Run one guarded test batch over the configured document and email sources."""
import logging
import os
import threading
import time
from collections import Counter, deque
from concurrent.futures import FIRST_COMPLETED, CancelledError, ThreadPoolExecutor, wait
from itertools import zip_longest

from audit_log import OUTCOMES, AuditLog
from connected_sources import documents, messages
from copy_working_item import CopyApi
from destination_libraries import (SharePointLibrarySettings, check_destination_markers,
                                   provision_destinations, rule_library_names,
                                   validate_predefined_destinations)
from estimate_ai_cost import pricing_for
from evaluate_staged_document import WorkingDownload
from initiation_control import ControlRequestBlocked, InitiationControl
from reset_poc import (WORKING_LIBRARIES, ResetError, apply_reset, find_columns,
                       inventory, resolve_libraries)
from rules_engine import _norm
from run_document import process_document_chain
from run_email import MailMime, process_email
from run_poc import folder_decision, snapshot
from save_redacted_document import NewFileUpload
from sharepoint_reader import Reader
from working_inventory import existing_copies, working_columns


logger = logging.getLogger(__name__)

BATCH_START_BUDGET_SECONDS = 15 * 60
PARALLEL_WORKERS = 4


def _audit_item_number(item):
    value = item.get("id")
    if not isinstance(value, str) or not value.isascii() or not value.isdecimal() or int(value) < 1:
        raise ResetError("An audit entry has an invalid list item ID")
    return int(value)


def _audit_highwater(audit):
    highwater = 0
    for item in audit.graph.pages(audit.base + "/items?$expand=fields&$top=200"):
        if not isinstance(item, dict) or not isinstance(item.get("fields"), dict):
            raise ResetError("An audit entry is incomplete; reconcile before resetting")
        highwater = max(highwater, _audit_item_number(item))
    return highwater


def _document_audit_blocker(audit, sources, existing_documents):
    eligible = {source["list_item_id"] for source in sources
                if source["list_item_id"] not in existing_documents}
    for issue in audit.unresolved_document_audits():
        kind = issue.get("kind")
        if kind == "unresolved_document_audit" and issue.get("main_server_id") not in eligible:
            continue
        item_id = issue.get("audit_item_id")
        identifier = (f" {item_id}" if isinstance(item_id, str)
                      and item_id.isascii() and item_id.isdecimal() else "")
        return f"Unresolved or invalid audit item{identifier}; no items were processed."
    return None


def _completed_emails(audit, boundary=None):
    completed = set()
    for item in audit.graph.pages(audit.base + "/items?$expand=fields&$top=200"):
        if not isinstance(item, dict) or not isinstance(item.get("fields"), dict):
            raise ResetError("An audit entry is incomplete; reconcile before processing")
        if boundary is not None and _audit_item_number(item) <= boundary:
            continue
        fields = item["fields"]
        outcome = fields.get(audit.columns["outcome"])
        message_id = fields.get(audit.columns["message_id"])
        if outcome not in (None, "") and (not isinstance(outcome, str) or outcome not in OUTCOMES):
            raise ResetError("An audit entry has an invalid outcome")
        if outcome in {"Success", "To Be Checked", "Stopped", "Uncertain"}:
            if message_id not in (None, ""):
                if not isinstance(message_id, str) or not message_id.strip() or message_id != message_id.strip():
                    raise ResetError("A completed email audit has an invalid identity")
                completed.add(message_id)
    return completed


def _run_reset(graph, settings, lock):
    audit = AuditLog(graph, settings)
    lock.reset_boundary(audit.base)
    _audit_highwater(audit)
    if settings.get("dynamic_destinations") is True:
        site_id, libraries = resolve_libraries(graph, settings, registry_checked=True)
        dynamic = _destinations(graph, settings, lock, site_id, libraries, [])
        plan = inventory(graph, settings, dynamic_libraries=dynamic)
    else:
        plan = inventory(graph, settings)
    counts = apply_reset(graph, plan)
    if settings.get("dynamic_destinations") is True:
        site_id, libraries = resolve_libraries(graph, settings, registry_checked=True)
        after = _destinations(graph, settings, lock, site_id, libraries, [])
        if after != dynamic:
            raise ResetError("Destination scope changed during reset; reconcile before continuing")
        remaining = inventory(graph, settings, dynamic_libraries=after)
    else:
        remaining = inventory(graph, settings)
    keys = (*WORKING_LIBRARIES, *sorted(key for key in remaining["files"] if key.startswith("library:")))
    if (set(plan["files"]) != set(remaining["files"])
            or any(remaining["files"][key] or remaining["folders"][key] for key in keys)
            or remaining["messages"]
            or {item["id"] for item in remaining["source"]} != {item["id"] for item in plan["source"]}):
        raise ResetError(f"Reset changes applied, but the final scope changed. Results: {counts}. Review.")
    lock.set_reset_boundary(audit.base, _audit_highwater(audit))
    return counts


def _destinations(graph, settings, lock, site_id, libraries, rules):
    registry = lock.destination_registry(site_id)
    if any(entry["state"] != "ready" for entry in registry):
        raise ResetError("An incomplete library creation requires reconciliation")
    check_destination_markers(graph, site_id, registry)
    names = rule_library_names(rules)
    if names:
        validate_predefined_destinations(graph, site_id, settings, rules)
    if not registry and not names:
        return {}
    if settings["auth"].get("method") != "managed_identity":
        raise ResetError("Dynamic destinations require managed identity")
    rest = SharePointLibrarySettings(settings["site_url"])
    provision_destinations(graph, rest, lock, site_id, libraries, settings, rules)
    return {key: value for key, value in libraries.items() if key.startswith("library:")}


def _run_parallel_items(graph, settings, site_id, libraries, source_columns, columns,
                        rules, lists, audit, document_sources, email_sources,
                        existing_documents, started):
    counts = Counter()
    jobs = deque()
    for document, email in zip_longest(document_sources, email_sources):
        if document is not None:
            if document["list_item_id"] in existing_documents:
                counts["existing_document"] += 1
            else:
                jobs.append(("document", document))
        if email is not None:
            jobs.append(("email", email))

    stop = threading.Event()
    scheduling_lock = threading.Lock()

    def process(kind, source):
        with scheduling_lock:
            if stop.is_set():
                return None
        try:
            copy_api = CopyApi(graph, settings["site_url"])
            downloader = WorkingDownload(graph, settings["site_url"])
            uploader = NewFileUpload(graph, settings["site_url"])
            if kind == "document":
                audit.ensure_document_clear(source["list_item_id"])
                result = process_document_chain(
                    graph, copy_api, downloader, uploader, audit, site_id, libraries,
                    source_columns, columns, settings, rules, lists, source, existing_documents)
            else:
                audit.ensure_email_clear(source["message_id"], allow_previous=True)
                mime = MailMime(graph, settings)
                result = process_email(graph, copy_api, downloader, uploader, mime, audit, site_id,
                                       libraries, columns, settings, rules, lists, source)
            if not isinstance(result.get("status"), str) or not result["status"]:
                raise ResetError(f"{kind.capitalize()} processing returned an invalid status")
            return kind + "_" + result["status"]
        except BaseException:
            with scheduling_lock:
                stop.set()
            raise

    failure = None
    processed = 0
    deadline_reached = False
    pending = set()
    with ThreadPoolExecutor(max_workers=PARALLEL_WORKERS, thread_name_prefix="redact-item") as executor:
        while jobs or pending:
            while jobs and len(pending) < PARALLEL_WORKERS:
                with scheduling_lock:
                    if stop.is_set():
                        break
                    if time.monotonic() - started >= BATCH_START_BUDGET_SECONDS:
                        deadline_reached = True
                        break
                    kind, source = jobs.popleft()
                    pending.add(executor.submit(process, kind, source))
            if not pending:
                break
            completed, pending = wait(pending, return_when=FIRST_COMPLETED)
            for future in completed:
                try:
                    status = future.result()
                except CancelledError:
                    continue
                except Exception as error:
                    if failure is None:
                        failure = error
                    else:
                        logger.error("An additional parallel item failed (%s); "
                                     "reconcile all in-flight items.", type(error).__name__)
                else:
                    if status is not None:
                        counts[status] += 1
                        processed += 1
            if stop.is_set():
                for future in pending:
                    future.cancel()
    if failure is not None:
        raise failure
    if deadline_reached and jobs:
        if not processed:
            raise ResetError("Batch preparation exceeded the processing time budget; investigate")
        return {"status": "deferred", "counts": dict(counts)}
    return {"status": "finished", "counts": dict(counts)}


def run_batch(graph, settings, lock):
    started = time.monotonic()
    logger.info("RedactIT batch phase: acquire cloud lock")
    with lock:
        logger.info("RedactIT batch phase: claim initiation control")
        control = InitiationControl(graph, settings)
        try:
            claim = control.claim()
        except ControlRequestBlocked as error:
            return {"status": "blocked", "reason": str(error)}
        if claim is None:
            return {"status": "not_requested"}
        if claim.get("action") == "reset":
            logger.info("RedactIT batch phase: reset")
            counts = _run_reset(graph, settings, lock)
            control.finish(claim)
            return {"status": "reset_finished", "counts": counts}
        if claim.get("action") != "test":
            raise ResetError("Unsupported initiation action; no processing started")
        if not isinstance(claim.get("mode"), str) or claim["mode"] not in {"Sequential", "Parallel"}:
            raise ResetError("The claimed processing mode is invalid")
        parallel = claim["mode"] == "Parallel"

        logger.info("RedactIT batch phase: validate libraries and columns")
        site_id, libraries = resolve_libraries(graph, settings, registry_checked=True)
        source_columns = find_columns(graph, site_id, libraries["main_server"], settings)
        columns = working_columns(graph, site_id, libraries, settings)
        logger.info("RedactIT batch phase: validate rules and reference lists")
        rules, lists, _, _ = snapshot(Reader(settings))
        if settings.get("dynamic_destinations") is True:
            logger.info("RedactIT batch phase: verify destination libraries")
            if _destinations(graph, settings, lock, site_id, libraries, rules):
                columns = working_columns(graph, site_id, libraries, settings)
        elif rule_library_names(rules):
            raise ResetError("Rule-selected libraries require dynamic destination tracking")
        logger.info("RedactIT batch phase: inventory working copies")
        existing_documents, _ = existing_copies(graph, libraries, columns)
        logger.info("RedactIT batch phase: discover eligible sources")
        document_sources = list(documents(graph, libraries["main_server"], source_columns))
        email_sources = list(messages(graph, settings))
        if (len({item["list_item_id"] for item in document_sources}) != len(document_sources)
                or len({item["message_id"] for item in email_sources}) != len(email_sources)):
            raise ResetError("Source discovery returned duplicate identities")
        logger.info("RedactIT batch phase: validate audit and processing prerequisites")
        audit = AuditLog(graph, settings, processing_mode=claim["mode"])
        _completed_emails(audit, lock.reset_boundary(audit.base))
        blocker = _document_audit_blocker(audit, document_sources, existing_documents)
        if blocker:
            control.finish(claim)
            return {"status": "blocked", "reason": blocker}
        content_rules = any(_norm(rule.get("Applies to")) == "file or content" for rule in rules)
        open_documents = [item for item in document_sources
                          if item["list_item_id"] not in existing_documents
                          and not folder_decision(rules, item["folders"], lists)[0]]
        open_emails = [item for item in email_sources
                       if not folder_decision(rules, item["folders"], lists)[0]]
        if not content_rules and open_documents:
            raise ResetError("The document runner requires at least one supported content rule")
        if content_rules and (open_documents or open_emails):
            pricing_for(settings)
            if not os.environ.get(settings["ai"]["api_key_env_var"]):
                raise ResetError("The configured AI credential is unavailable; no items were processed")
        if parallel:
            logger.info("RedactIT batch phase: process up to four documents or emails")
            result = _run_parallel_items(
                graph, settings, site_id, libraries, source_columns, columns, rules, lists,
                audit, document_sources, email_sources, existing_documents, started)
            if result["status"] == "deferred":
                control.defer_test(claim)
                logger.info("RedactIT batch phase: deferred remaining items to a later invocation")
            else:
                control.finish(claim)
            return result
        copy_api = CopyApi(graph, settings["site_url"])
        downloader = WorkingDownload(graph, settings["site_url"])
        uploader = NewFileUpload(graph, settings["site_url"])
        mime = MailMime(graph, settings)
        counts = Counter()
        processed_any = False

        def defer_if_needed():
            if time.monotonic() - started < BATCH_START_BUDGET_SECONDS:
                return False
            if not processed_any:
                raise ResetError("Batch preparation exceeded the processing time budget; investigate")
            control.defer_test(claim)
            logger.info("RedactIT batch phase: deferred remaining items to a later invocation")
            return True

        logger.info("RedactIT batch phase: process documents")
        for source in document_sources:
            identity = source["list_item_id"]
            if identity in existing_documents:
                counts["existing_document"] += 1
                continue
            if defer_if_needed():
                return {"status": "deferred", "counts": dict(counts)}
            audit.ensure_document_clear(identity)
            result = process_document_chain(
                graph, copy_api, downloader, uploader, audit, site_id, libraries,
                source_columns, columns, settings, rules, lists, source, existing_documents)
            if not isinstance(result.get("status"), str) or not result["status"]:
                raise ResetError("Document processing returned an invalid status")
            counts["document_" + result["status"]] += 1
            processed_any = True
        logger.info("RedactIT batch phase: process emails")
        for source in email_sources:
            identity = source["message_id"]
            if defer_if_needed():
                return {"status": "deferred", "counts": dict(counts)}
            audit.ensure_email_clear(identity, allow_previous=True)
            result = process_email(graph, copy_api, downloader, uploader, mime, audit, site_id,
                                   libraries, columns, settings, rules, lists, source)
            if not isinstance(result.get("status"), str) or not result["status"]:
                raise ResetError("Email processing returned an invalid status")
            counts["email_" + result["status"]] += 1
            processed_any = True
        logger.info("RedactIT batch phase: finish initiation control")
        control.finish(claim)
        return {"status": "finished", "counts": dict(counts)}
