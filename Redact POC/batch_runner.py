"""Run one guarded test batch over the configured document and email sources."""
import logging
import json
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
from retry_documents import discover_uncertain_documents, retry_document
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


def _cohort_binding(control, claim, site_id):
    item_id = claim.get("item_id")
    size = claim.get("batch_size")
    retry = claim.get("retry_uncertain")
    if (not isinstance(site_id, str) or not site_id
            or not isinstance(control.base, str) or not control.base
            or not isinstance(item_id, str) or not item_id
            or type(retry) is not bool
            or not ((type(size) is int and 1 <= size <= 2 ** 53)
                    or (retry and size in (None, "")))
            or claim.get("mode") not in {"Sequential", "Parallel"}):
        raise ResetError("Batch control or site binding is invalid")
    binding = {"site": site_id, "control": control.base, "item": item_id,
               "mode": claim["mode"], "size": size, "retry": retry}
    if retry:
        start_claimed = claim.get("retry_start_test", False)
        if type(start_claimed) is not bool:
            raise ResetError("Retry start control binding is invalid")
        binding["retry_start_test"] = start_claimed
    return binding


def _new_cohort(binding, document_sources, email_sources, existing_documents):
    if binding["retry"]:
        jobs = [["document", item["list_item_id"]] for item in document_sources]
    elif binding["mode"] == "Parallel":
        available = [item for item in document_sources if item["list_item_id"] not in existing_documents]
        jobs = []
        for document, email in zip_longest(available, email_sources):
            if document is not None:
                jobs.append(["document", document["list_item_id"]])
            if email is not None:
                jobs.append(["email", email["message_id"]])
    else:
        available = [item for item in document_sources if item["list_item_id"] not in existing_documents]
        jobs = ([["document", item["list_item_id"]] for item in available]
                + [["email", item["message_id"]] for item in email_sources])
    payload = {"version": 1, "binding": binding,
               "jobs": jobs if binding["retry"] else jobs[:binding["size"]]}
    return json.dumps(payload, ensure_ascii=True, separators=(",", ":"), sort_keys=True).encode("utf-8")


def _read_cohort(data, binding):
    def unique_object(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise ValueError("duplicate key")
            result[key] = value
        return result

    try:
        payload = json.loads(data, object_pairs_hook=unique_object)
    except (ValueError, UnicodeDecodeError, TypeError) as error:
        raise ResetError("Saved batch cohort is invalid; reconcile") from error
    if (not isinstance(payload, dict) or set(payload) != {"version", "binding", "jobs"}
            or type(payload["version"]) is not int or payload["version"] != 1
            or payload["binding"] != binding or not isinstance(payload["jobs"], list)
            or (not binding["retry"] and len(payload["jobs"]) > binding["size"])):
        raise ResetError("Saved batch cohort or control binding changed; reconcile")
    seen = set()
    for job in payload["jobs"]:
        if (not isinstance(job, list) or len(job) != 2 or job[0] not in ("document", "email")
                or (binding["retry"] and job[0] != "document")
                or (job[0] == "document" and (type(job[1]) is not int or not 1 <= job[1] <= 2 ** 53))
                or (job[0] == "email" and
                    (not isinstance(job[1], str) or not job[1] or job[1] != job[1].strip()))):
            raise ResetError("Saved batch cohort has an invalid source identity; reconcile")
        key = (job[0], job[1])
        if key in seen:
            raise ResetError("Saved batch cohort has duplicate source identities; reconcile")
        seen.add(key)
    return payload["jobs"]


def _remaining_cohort(jobs, cursor, documents_found, emails_found, existing_documents, *, retry=False):
    if type(cursor) is not int or not 0 <= cursor <= len(jobs):
        raise ResetError("Saved batch progress is invalid; reconcile")
    available = {("document", item["list_item_id"]): item for item in documents_found
                 if retry or item["list_item_id"] not in existing_documents}
    available.update({("email", item["message_id"]): item for item in emails_found})
    result = []
    for kind, identity in jobs[cursor:]:
        source = available.get((kind, identity))
        if source is None:
            raise ResetError("A selected batch source is no longer eligible; reconcile")
        result.append((kind, source))
    return result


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
                        existing_documents, started, *, selected_jobs=None, retry_run_id=None):
    counts = Counter()
    jobs = deque()
    if selected_jobs is not None:
        jobs.extend(selected_jobs)
    else:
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
                if retry_run_id is not None:
                    result = retry_document(
                        graph, copy_api, downloader, uploader, audit, site_id, libraries,
                        source_columns, columns, settings, rules, lists, source,
                        existing_documents, retry_run_id)
                else:
                    audit.ensure_document_clear(source["list_item_id"])
                    result = process_document_chain(
                        graph, copy_api, downloader, uploader, audit, site_id, libraries,
                        source_columns, columns, settings, rules, lists, source, existing_documents)
            else:
                if retry_run_id is not None:
                    raise ResetError("A retry cohort cannot contain email")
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
        result = {"status": "deferred", "counts": dict(counts)}
    else:
        result = {"status": "finished", "counts": dict(counts)}
    if selected_jobs is not None:
        result["attempted"] = processed
    return result


def _run_selected_sequential(graph, settings, site_id, libraries, source_columns, columns,
                             rules, lists, audit, jobs, existing_documents, started, *, retry_run_id=None):
    copy_api = CopyApi(graph, settings["site_url"])
    downloader = WorkingDownload(graph, settings["site_url"])
    uploader = NewFileUpload(graph, settings["site_url"])
    mime = MailMime(graph, settings)
    counts = Counter()
    attempted = 0
    for kind, source in jobs:
        if time.monotonic() - started >= BATCH_START_BUDGET_SECONDS:
            if not attempted:
                raise ResetError("Batch preparation exceeded the processing time budget; investigate")
            return {"status": "deferred", "counts": dict(counts), "attempted": attempted}
        if kind == "document":
            if retry_run_id is not None:
                result = retry_document(
                    graph, copy_api, downloader, uploader, audit, site_id, libraries,
                    source_columns, columns, settings, rules, lists, source, existing_documents, retry_run_id)
            else:
                audit.ensure_document_clear(source["list_item_id"])
                result = process_document_chain(
                    graph, copy_api, downloader, uploader, audit, site_id, libraries,
                    source_columns, columns, settings, rules, lists, source, existing_documents)
        else:
            if retry_run_id is not None:
                raise ResetError("A retry cohort cannot contain email")
            audit.ensure_email_clear(source["message_id"], allow_previous=True)
            result = process_email(graph, copy_api, downloader, uploader, mime, audit, site_id,
                                   libraries, columns, settings, rules, lists, source)
        if not isinstance(result.get("status"), str) or not result["status"]:
            raise ResetError(f"{kind.capitalize()} processing returned an invalid status")
        counts[kind + "_" + result["status"]] += 1
        attempted += 1
    return {"status": "finished", "counts": dict(counts), "attempted": attempted}


def run_batch(graph, settings, lock):
    started = time.monotonic()
    logger.info("RedactIT batch phase: acquire cloud lock")
    lock.allow_batch_resume()
    with lock:
        saved_batch = lock.batch_state()
        logger.info("RedactIT batch phase: claim initiation control")
        control = InitiationControl(graph, settings)
        try:
            claim = control.claim(supports_test_controls=True, resume_retry=saved_batch is not None)
        except ControlRequestBlocked as error:
            return {"status": "blocked", "reason": str(error)}
        if claim is None:
            if saved_batch is not None:
                raise ResetError("A batch is pending without a test request; reconcile")
            return {"status": "not_requested"}
        if claim.get("action") == "reset":
            if saved_batch is not None:
                raise ResetError("A batch is pending; reconcile it before resetting")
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
        audit = AuditLog(graph, settings, processing_mode=claim["mode"])
        retry = claim.get("retry_uncertain") is True
        if retry:
            document_sources = discover_uncertain_documents(
                graph, libraries["main_server"], source_columns, existing_documents, audit)
            email_sources = []
        else:
            document_sources = list(documents(graph, libraries["main_server"], source_columns))
            email_sources = list(messages(graph, settings))
        if (len({item["list_item_id"] for item in document_sources}) != len(document_sources)
                or len({item["message_id"] for item in email_sources}) != len(email_sources)):
            raise ResetError("Source discovery returned duplicate identities")
        logger.info("RedactIT batch phase: validate audit and processing prerequisites")
        if not retry:
            _completed_emails(audit, lock.reset_boundary(audit.base))
            blocker = _document_audit_blocker(audit, document_sources, existing_documents)
            if blocker:
                if saved_batch is not None:
                    raise ResetError(blocker + " Pending batch requires reconciliation.")
                control.finish(claim)
                return {"status": "blocked", "reason": blocker}
        content_rules = any(_norm(rule.get("Applies to")) == "file or content" for rule in rules)
        open_documents = [item for item in document_sources
                          if (retry or item["list_item_id"] not in existing_documents)
                          and not folder_decision(rules, item["folders"], lists)[0]]
        open_emails = [item for item in email_sources
                       if not folder_decision(rules, item["folders"], lists)[0]]
        if not content_rules and open_documents:
            raise ResetError("The document runner requires at least one supported content rule")
        if content_rules and (open_documents or open_emails):
            pricing_for(settings)
            if not os.environ.get(settings["ai"]["api_key_env_var"]):
                raise ResetError("The configured AI credential is unavailable; no items were processed")
        if "batch_size" in claim:
            binding = _cohort_binding(control, claim, site_id)
            if saved_batch is None:
                data = _new_cohort(binding, document_sources, email_sources, existing_documents)
                jobs = _read_cohort(data, binding)
                if not jobs:
                    control.finish(claim)
                    return {"status": "finished", "counts": {}}
                saved_batch = lock.begin_batch(data)
            else:
                jobs = _read_cohort(saved_batch["data"], binding)
            selected = _remaining_cohort(
                jobs, saved_batch["cursor"], document_sources, email_sources, existing_documents, retry=retry)
            retry_run_id = saved_batch["run_id"] if retry else None
            if parallel:
                result = _run_parallel_items(
                    graph, settings, site_id, libraries, source_columns, columns, rules, lists,
                    audit, [], [], existing_documents, started, selected_jobs=selected,
                    retry_run_id=retry_run_id)
            else:
                result = _run_selected_sequential(
                    graph, settings, site_id, libraries, source_columns, columns, rules, lists,
                    audit, selected, existing_documents, started, retry_run_id=retry_run_id)
            attempted = result.pop("attempted")
            if (result.get("status") not in {"finished", "deferred"}
                    or type(attempted) is not int or not 0 <= attempted <= len(selected)
                    or (result["status"] == "finished" and attempted != len(selected))
                    or (result["status"] == "deferred" and attempted == len(selected))):
                raise ResetError("Batch progress is inconsistent; reconcile")
            cursor = saved_batch["cursor"] + attempted
            lock.advance_batch(saved_batch["run_id"], cursor)
            if result["status"] == "deferred":
                control.defer_test(claim)
            else:
                control.finish(claim)
                lock.finish_batch(saved_batch["run_id"], cursor)
            return result
        if saved_batch is not None:
            raise ResetError("A pending batch no longer matches the test controls; reconcile")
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
