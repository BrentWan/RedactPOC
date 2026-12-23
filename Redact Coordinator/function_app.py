"""Fail-closed scaffold for the separate Enterprise coordinator."""

import logging
import threading
import time
from urllib.parse import urlsplit

import azure.functions as func

from admission_identity import authenticate_admission_request
from admission_settings import load_admission_settings
from jwks_fetcher import make_https_fetcher


app = func.FunctionApp(http_auth_level=func.AuthLevel.FUNCTION)
_logger = logging.getLogger("coordinator.admissions")

# Test/override hook. Normally None: authentication is built lazily from the
# ADMISSION_AUTHENTICATION settings, and only when they are present and valid.
ADMISSION_AUTHENTICATION = None
_loaded = {"done": False, "configuration": None}
_load_lock = threading.Lock()


def _load_configuration():
    """Return the validated authentication configuration, or None (disabled). Never raises."""
    with _load_lock:
        if not _loaded["done"]:
            configuration = None
            try:
                settings = load_admission_settings()
                if settings is not None:
                    host = urlsplit(settings.jwks_url).hostname
                    configuration = settings.build(fetcher=make_https_fetcher((host,)), clock=lambda: time.time(),
                                                   logger=_logger)
            except Exception:
                _logger.error("admission_authentication_not_enabled reason=invalid_configuration")
                configuration = None
            _loaded.update(done=True, configuration=configuration)
        return _loaded["configuration"]


def _unavailable():
    return func.HttpResponse("Enterprise admissions are unavailable.", status_code=503)


@app.route(route="admissions", methods=["POST"])
def admissions(req: func.HttpRequest) -> func.HttpResponse:
    configuration = ADMISSION_AUTHENTICATION or _load_configuration()
    if configuration is None:
        return _unavailable()
    try:
        authenticate_admission_request(req.headers.get("authorization"), configuration,
                                       lambda: time.time(), _logger)
    except Exception:
        return func.HttpResponse("Authentication failed.", status_code=401)
    # The authenticated identity is not yet connected to the admission transaction.
    return _unavailable()
