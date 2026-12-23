"""Enterprise audit creation that survives an ambiguous POST without a second item.

The Enterprise reference ``E{run}_{job}`` is deterministic and the Run Reference column enforces
unique values, so the service itself rejects a second create for the same job (HTTP 400/409). This
subclass only changes how the outcome of the single POST is read:

* Definite conflict (400/409 and the reference exists): never adopted. The existing item is
  classified (pending, final, ambiguous, unreadable) and ``EnterpriseAuditConflict`` is raised; the
  job must be reconciled, because the existing item may belong to a fenced-out holder.
* Ambiguous failure (5xx, 408, 429, a network error): the item may have been created. The reference
  is looked up; exactly one item whose fields equal what this create would have written, with no
  outcome, is adopted. No item re-raises the original error; anything else raises.
* Any other failure re-raises unchanged.

Residual race (needs live Graph validation): SharePoint unique-value enforcement is relied on, not
proven atomic here, and adoption cannot tell this holder's lost-response POST from an identical POST
by an earlier fenced-out holder. Guard fencing, ETag-conditional patches, the verifier's
one-audit-item rule and the audit-index blockers are what contain that."""

import re
import urllib.parse

from audit_log import AuditError, AuditLog
from reset_poc import ResetError

_STATUS = re.compile(r"HTTP (\d{3})")
CONFLICT_MESSAGE = "Enterprise audit already exists; reconcile before retrying"


class EnterpriseAuditConflict(AuditError):
    def __init__(self, state):
        super().__init__(f"{CONFLICT_MESSAGE} ({state})")
        self.state = state


def _status(error):
    match = _STATUS.search(str(error))
    return int(match.group(1)) if match else None


class EnterpriseAuditLog(AuditLog):
    def _reference_items(self, reference):
        field = self.columns["run_reference"]
        query = urllib.parse.urlencode({"$expand": "fields",
                                        "$filter": f"fields/{field} eq '{reference}'"})
        return list(self.graph.pages(self.base + "/items?" + query))

    def _classify_existing(self, reference):
        try:
            items = self._reference_items(reference)
            if not items:
                return None
            if len(items) > 1:
                return "ambiguous"
            fields = items[0].get("fields") if isinstance(items[0], dict) else None
            if not isinstance(fields, dict):
                return "unreadable"
            return "final" if fields.get(self.columns["outcome"]) not in (None, "") else "pending"
        except (ResetError, AuditError):
            return "unreadable"

    def _adopt(self, reference, fields):
        items = self._reference_items(reference)
        if len(items) != 1 or not isinstance(items[0], dict) or not items[0].get("id"):
            return None
        item_id = str(items[0]["id"])
        version, actual = self._read_item(item_id)
        if (any(actual.get(key) != value for key, value in fields.items())
                or actual.get(self.columns["outcome"]) not in (None, "")):
            return None
        self.versions[item_id] = version
        self.snapshots[item_id] = {**fields, self.columns["outcome"]: actual.get(self.columns["outcome"])}
        return item_id

    def _create(self, reference, values):
        try:
            return super()._create(reference, values)
        except ResetError as error:
            status = _status(error)
            if status in (400, 409):
                state = self._classify_existing(reference)
                if state is None:
                    raise
                raise EnterpriseAuditConflict(state) from error
            if status is not None and 400 <= status < 500 and status not in (408, 429):
                raise
            ambiguous = error
        fields = self._values({"run_reference": reference, **values})
        try:
            item_id = self._adopt(reference, fields)
        except (ResetError, AuditError) as lookup_error:
            raise ambiguous from lookup_error
        if item_id is None:
            raise ambiguous
        return item_id
