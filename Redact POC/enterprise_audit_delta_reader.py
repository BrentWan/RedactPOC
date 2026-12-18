"""Unconnected, read-only Graph delta page reader; never authorizes processing."""

import urllib.error
import urllib.parse

from audit_log import AuditError
from enterprise_audit_delta import _validate_link
from reset_poc import ResetError
from sharepoint_reader import GRAPH


class AuditDeltaResyncRequired(AuditError):
    pass


class AuditDeltaReader:
    def __init__(self, audit):
        self._graph = audit.graph
        self._path = urllib.parse.urlsplit(GRAPH + audit.base + "/items/delta").path
        self.initial_link = GRAPH + audit.base + "/items/delta?$expand=fields"
        self._check_link(self.initial_link)

    def _check_link(self, link):
        _validate_link(link)
        if any(character.isspace() or ord(character) < 32 or ord(character) == 127
               for character in link) or "\\" in link:
            raise AuditError("The audit delta link is invalid")
        try:
            parsed = urllib.parse.urlsplit(link)
        except ValueError:
            raise AuditError("The audit delta link is invalid") from None
        if (parsed.scheme != "https" or parsed.netloc.lower() != "graph.microsoft.com"
                or parsed.path != self._path or parsed.fragment):
            raise AuditError("The audit delta link is outside the configured list")

    def pages(self, start_link):
        link = start_link
        seen = set()
        while True:
            self._check_link(link)
            if link in seen:
                raise AuditError("The audit delta page sequence repeats")
            seen.add(link)
            try:
                response = self._graph.request(link, allow_redirects=False)
            except ResetError as error:
                cause = error.__cause__
                if isinstance(cause, urllib.error.HTTPError):
                    if cause.code == 410:
                        raise AuditDeltaResyncRequired(
                            "The audit delta checkpoint expired; a full resynchronization is required") from None
                    raise AuditError(f"The audit delta read failed with HTTP {cause.code}") from None
                raise AuditError("The audit delta read failed; retry or reconcile") from None
            if not isinstance(response, dict) or not isinstance(response.get("value"), list):
                raise AuditError("The audit delta page is invalid")
            has_next = "@odata.nextLink" in response
            has_delta = "@odata.deltaLink" in response
            if has_next == has_delta:
                raise AuditError("The audit delta continuation is invalid")
            continuation = response["@odata.nextLink" if has_next else "@odata.deltaLink"]
            self._check_link(continuation)
            yield link, response
            if has_delta:
                return
            link = continuation
