"""Fail-closed Enterprise worker: one queue message per invocation, plus an optional stale-claim sweeper.

Both entry points do nothing safe unless explicitly enabled (see README.txt). Nothing here calls
SharePoint, a mailbox or Azure OpenAI before the gate, message and settings have all validated."""

import logging

import azure.functions as func

from worker_handler import handle_work_message, run_sweeper
from launcher_handler import run_launcher

app = func.FunctionApp()
_logger = logging.getLogger("enterprise.worker")
_cache = None


def _worker_runtime(settings):
    from worker_runtime import RuntimeCache, build_worker_runtime

    global _cache
    if _cache is None:
        _cache = RuntimeCache()
    return _cache.get(lambda: build_worker_runtime(settings))


def _sweeper_runtime(settings):
    from worker_runtime import build_sweeper_runtime

    return build_sweeper_runtime(settings)


def _launcher_runtime(settings):
    from launcher_runtime import build_launcher_runtime

    return build_launcher_runtime(settings)


@app.queue_trigger(arg_name="message", queue_name="%ENTERPRISE_WORK_QUEUE_NAME%", connection="EnterpriseQueue")
def enterprise_work(message: func.QueueMessage) -> None:
    # Raising leaves the message for retry (then the poison queue); returning lets the host delete it.
    try:
        result = handle_work_message(message.get_body(), build_runtime=_worker_runtime)
    except Exception as error:
        _logger.error("enterprise_work_failed message_id=%s error=%s", message.id, type(error).__name__)
        raise
    _logger.info("enterprise_work_done message_id=%s status=%s", message.id, result["status"])


@app.timer_trigger(arg_name="timer", schedule="0 */5 * * * *", run_on_startup=False, use_monitor=True)
def enterprise_sweeper(timer: func.TimerRequest) -> None:
    try:
        run_sweeper(build_runtime=_sweeper_runtime)
    except Exception as error:
        _logger.error("enterprise_sweeper_failed error=%s", type(error).__name__)
        raise


@app.timer_trigger(arg_name="timer", schedule="0 * * * * *", run_on_startup=False, use_monitor=True)
def enterprise_launcher(timer: func.TimerRequest) -> None:
    # Disabled unless ENTERPRISE_LAUNCHER_ENABLED is exactly "true"; also set
    # AzureWebJobs.enterprise_launcher.Disabled=true to stop the host scheduling it at all.
    try:
        result = run_launcher(build_runtime=_launcher_runtime)
    except Exception as error:
        _logger.error("enterprise_launcher_failed error=%s code=%s", type(error).__name__,
                      getattr(error, "code", "none"))
        raise
    _logger.info("enterprise_launcher_done status=%s", result["status"])
