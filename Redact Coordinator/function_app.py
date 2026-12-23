"""Fail-closed scaffold for the separate Enterprise coordinator."""

import time

import azure.functions as func

from worker_identity import WorkerAuthenticationError, bearer_token, validate_worker_token


app = func.FunctionApp(http_auth_level=func.AuthLevel.FUNCTION)

# Set only by validated configuration (policy and signing-key source) once the
# ingress, identity and storage boundary are independently verified.
ADMISSION_AUTHENTICATION = None


def _unavailable():
    return func.HttpResponse("Enterprise admissions are unavailable.", status_code=503)


@app.route(route="admissions", methods=["POST"])
def admissions(req: func.HttpRequest) -> func.HttpResponse:
    configuration = ADMISSION_AUTHENTICATION
    if configuration is None:
        return _unavailable()
    try:
        validate_worker_token(bearer_token(req.headers.get("authorization")), configuration["policy"],
                              configuration["key_set"], time.time())
    except (WorkerAuthenticationError, KeyError, TypeError):
        return func.HttpResponse("Authentication failed.", status_code=401)
    # The authenticated identity is not yet connected to the admission transaction.
    return _unavailable()