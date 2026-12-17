"""Deployment status and explicitly enabled test-run timer."""
import json
import logging
import os
import re
from urllib.parse import urlsplit

import azure.functions as func


app = func.FunctionApp(http_auth_level=func.AuthLevel.FUNCTION)


@app.route(route="status", methods=["GET"])
def status(req: func.HttpRequest) -> func.HttpResponse:
    enabled = os.environ.get("REDACT_PROCESSING_ENABLED", "false").strip().casefold()
    processing = {"false": "disabled", "true": "enabled"}.get(enabled, "misconfigured")
    return func.HttpResponse(
        json.dumps({"service": "RedactIT", "processing": processing}),
        status_code=200,
        mimetype="application/json",
    )


def _check_sharepoint(graph, settings):
    from reset_poc import ResetError, normalized_url, quote

    site = urlsplit(settings["site_url"])
    site_id = graph.request(f"/sites/{site.netloc}:{site.path}")["id"]
    lists = list(graph.pages(f"/sites/{site_id}/lists?$select=id,displayName,webUrl&$top=100"))
    keys = ("former_residents", "former_staff", "closed_services",
            "existing_residents", "existing_staff", "existing_services", "redaction_runs",
            "redaction_rules", "redaction_initiation", "main_server", "processing",
            "processed", "to_be_checked", "uncertain", "ai_to_review")
    site_url = normalized_url(settings["site_url"])
    for key in keys:
        target = normalized_url(settings[key].get("list_url") or settings[key]["library_url"])
        if target[0] != site_url[0] or not target[1].startswith(site_url[1] + "/"):
            raise ResetError("Configured list is outside the site")
        matches = [item for item in lists if normalized_url(item["webUrl"]) == target]
        if len(matches) != 1 or not matches[0].get("id"):
            raise ResetError("A configured list is missing or ambiguous")
        response = graph.request(f"/sites/{site_id}/lists/{quote(matches[0]['id'])}"
                                 "/items?$select=id&$top=1")
        if not isinstance(response.get("value"), list):
            raise ResetError("A configured list returned an invalid response")


def _check_mailbox(graph, settings):
    from reset_poc import ResetError, mailbox_folder_paths, quote

    base, folders = mailbox_folder_paths(graph, settings)
    roots = [folder for folder, path in folders if not path]
    if len(roots) != 1:
        raise ResetError("Mailbox root folder is missing or ambiguous")
    response = graph.request(f"{base}/mailFolders/{quote(roots[0])}/messages?$select=id&$top=1")
    if not isinstance(response.get("value"), list):
        raise ResetError("Mailbox returned an invalid response")


def _check_storage(connection):
    from azure.storage.blob import BlobServiceClient

    if not connection:
        raise ValueError("Azure storage connection is missing")
    with BlobServiceClient.from_connection_string(connection) as service:
        service.get_account_information()


def _check_rules_and_references(settings):
    from run_poc import snapshot
    from sharepoint_reader import Reader

    snapshot(Reader(settings))


def _safe_error_code(error):
    from run_poc import PocError
    from sharepoint_reader import SharePointError

    text = str(error)
    if isinstance(error, SharePointError) and text.startswith("redaction_rules: columns not found:"):
        return "missing_rule_columns"
    if isinstance(error, PocError) and text.startswith("Rule ") and " has an unsupported matched action:" in text:
        return "unsupported_matched_action"
    if (isinstance(error, PocError) and text.startswith("Rule ")
            and (" has invalid redaction choices" in text or " has unexpected redaction choices" in text
                 or " has invalid review choices" in text)):
        return "invalid_rule_choices"
    match = re.search(r"\bHTTP \d{3}\b", text)
    return match.group() if match else type(error).__name__


def _diagnostics():
    from azure.core.exceptions import AzureError
    from reset_poc import Graph, ResetError
    from run_poc import PocError
    from sharepoint_reader import SharePointError, get_token, load_settings

    caught = (AzureError, ResetError, SharePointError, PocError, OSError, KeyError, ValueError)

    def failure(error):
        return {"status": "failed", "error": _safe_error_code(error)}

    results = {"identity": {"status": "not_checked"}, "sharepoint": {"status": "not_checked"},
               "mailbox": {"status": "not_checked"}, "storage": {"status": "not_checked"},
               "ai_credential": {"status": "not_checked"},
               "apryse_license": {"status": "not_checked"},
               "rules_and_references": {"status": "not_checked"}}
    try:
        settings = load_settings()
        if settings["auth"].get("method") != "managed_identity":
            raise ResetError("Managed identity is required")
        graph = Graph(get_token(settings["auth"]))
        results["identity"] = {"status": "ok"}
    except caught as error:
        results["identity"] = failure(error)
        settings = None
    if settings is not None:
        for name, check in (("sharepoint", _check_sharepoint), ("mailbox", _check_mailbox)):
            try:
                check(graph, settings)
                results[name] = {"status": "ok"}
            except caught as error:
                results[name] = failure(error)
        try:
            _check_rules_and_references(settings)
            results["rules_and_references"] = {"status": "ok"}
        except caught as error:
            results["rules_and_references"] = failure(error)
        try:
            variable = settings["ai"]["api_key_env_var"]
            if not isinstance(variable, str) or not variable:
                raise ValueError("AI credential setting is invalid")
            results["ai_credential"] = {"status": "configured" if os.environ.get(variable) else "missing"}
        except caught as error:
            results["ai_credential"] = failure(error)
    apryse_key = (os.environ.get("APRYSE_LICENSE_KEY")
                  or os.environ.get("apryse_license_key"))
    results["apryse_license"] = {
        "status": "configured" if apryse_key else "missing",
    }
    try:
        _check_storage(os.environ.get("AzureWebJobsStorage"))
        results["storage"] = {"status": "ok"}
    except caught as error:
        results["storage"] = failure(error)
    return results


@app.route(route="diagnostics", methods=["GET"])
def diagnostics(req: func.HttpRequest) -> func.HttpResponse:
    results = _diagnostics()
    ready = all(value["status"] in {"ok", "configured"} for value in results.values())
    return func.HttpResponse(json.dumps(results), status_code=200 if ready else 503,
                             mimetype="application/json")


@app.timer_trigger(schedule="0 * * * * *", arg_name="timer",
                   run_on_startup=False, use_monitor=True)
def run_test(timer: func.TimerRequest) -> None:
    enabled = os.environ.get("REDACT_PROCESSING_ENABLED", "false").strip().casefold()
    if enabled == "false":
        return
    if enabled != "true":
        raise ValueError("REDACT_PROCESSING_ENABLED must be true or false")

    from audit_log import AuditError
    from batch_runner import run_batch
    from cloud_lock import CloudRunLock
    from estimate_ai_cost import CostError
    from reset_poc import Graph, ResetError
    from run_poc import PocError
    from sharepoint_reader import SharePointError, get_token, load_settings

    try:
        settings = load_settings()
        if settings["auth"].get("method") != "managed_identity":
            raise ResetError("Azure test runs require managed identity")
        connection = os.environ.get("AzureWebJobsStorage")
        lock = CloudRunLock.from_connection_string(connection)
        graph = Graph(get_token(settings["auth"]))
        result = run_batch(graph, settings, lock)
    except (AuditError, CostError, PocError, ResetError, SharePointError, OSError, KeyError, ValueError) as error:
        logging.error("RedactIT test run failed (%s); investigate the control item, audit and cloud lock.",
                      _safe_error_code(error))
        raise RuntimeError("RedactIT test run failed; reconciliation is required") from None
    if result["status"] == "finished":
        logging.info("RedactIT test run finished; review item audit outcomes.")
    elif result["status"] == "deferred":
        logging.info("RedactIT test run deferred remaining items to a later invocation.")
    elif result["status"] == "reset_finished":
        logging.info("RedactIT reset finished; pending or failed audits still require reconciliation.")
    elif result["status"] == "blocked":
        logging.error("RedactIT control request blocked: %s", result["reason"])
