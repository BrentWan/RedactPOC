"""Fail-closed scaffold for the separate Enterprise coordinator."""

import azure.functions as func


app = func.FunctionApp(http_auth_level=func.AuthLevel.FUNCTION)


@app.route(route="admissions", methods=["POST"])
def admissions(req: func.HttpRequest) -> func.HttpResponse:
    return func.HttpResponse("Enterprise admissions are unavailable.", status_code=503)
