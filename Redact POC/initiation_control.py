"""Claim and finish one SharePoint test or reset control item."""
from urllib.parse import urlsplit

from reset_poc import ResetError, normalized_url, quote


class ControlRequestBlocked(ResetError):
    pass


class InitiationControl:
    def __init__(self, graph, settings):
        self.graph = graph
        site_url = settings["site_url"]
        list_url = settings["redaction_initiation"]["list_url"]
        site = urlsplit(site_url)
        base = normalized_url(site_url)
        target = normalized_url(list_url)
        if target[0] != base[0] or not target[1].startswith(base[1] + "/"):
            raise ResetError("The initiation list must be in the configured site")
        self.site_id = graph.request(f"/sites/{site.netloc}:{site.path}")["id"]
        lists = graph.pages(f"/sites/{self.site_id}/lists?$select=id,displayName,webUrl&$top=100")
        matches = [item for item in lists if normalized_url(item["webUrl"]) == target]
        if len(matches) != 1:
            raise ResetError("The initiation list is missing or ambiguous")
        self.base = f"/sites/{self.site_id}/lists/{quote(matches[0]['id'])}"
        columns = list(graph.pages(self.base + "/columns"))
        self.fields = {}
        for action, key in (("test", "start_test"), ("reset", "reset_redaction_process")):
            display = settings["redaction_initiation"]["column_display_names"][key]
            matches = [column for column in columns
                       if column.get("displayName") == display and not column.get("readOnly")]
            if len(matches) != 1:
                raise ResetError(f"{display} is missing, ambiguous or read-only")
            choice = matches[0].get("choice")
            choices = choice.get("choices") if isinstance(choice, dict) else None
            if (not isinstance(choice, dict)
                    or not isinstance(choices, list)
                    or any(not isinstance(value, str) for value in choices)
                    or not {"Yes", "No", "In Process"}.issubset(choices)
                    or choice.get("allowTextEntry")):
                raise ResetError(f"{display} must be a choice containing Yes, No and In Process")
            self.fields[action] = matches[0]["name"]
        if self.fields["test"] == self.fields["reset"]:
            raise ResetError("Test and reset controls must be distinct")

    def _read(self, item_id):
        item = self.graph.request(self.base + f"/items/{quote(item_id)}?$expand=fields")
        fields = item.get("fields") if isinstance(item, dict) else None
        if (not isinstance(item, dict) or str(item.get("id")) != str(item_id)
                or not isinstance(item.get("eTag"), str)
                or not item["eTag"] or not isinstance(fields, dict)):
            raise ResetError("The initiation item has invalid identity or version")
        values = {action: fields.get(field) for action, field in self.fields.items()}
        if any(not isinstance(value, str) or value not in {"Yes", "No", "In Process"}
               for value in values.values()):
            raise ResetError("The initiation item has an invalid control value")
        return item["eTag"], values

    def claim(self):
        items = list(self.graph.pages(self.base + "/items?$expand=fields&$top=200"))
        if len(items) != 1 or not isinstance(items[0], dict) or not items[0].get("id"):
            raise ResetError("The initiation list must contain exactly one control item")
        item_id = items[0]["id"]
        etag, values = self._read(item_id)
        if "In Process" in values.values():
            return None
        requested = [action for action, value in values.items() if value == "Yes"]
        if not requested:
            return None
        if len(requested) != 1:
            raise ControlRequestBlocked("Test and reset cannot both be requested at the same time")
        action = requested[0]
        field = self.fields[action]
        self.graph.request(self.base + f"/items/{quote(item_id)}/fields", method="PATCH",
                           body={field: "In Process"}, etag=etag)
        claimed_etag, claimed_values = self._read(item_id)
        if (claimed_values[action] != "In Process"
                or any(value != "No" for key, value in claimed_values.items() if key != action)):
            raise ResetError("Control claim could not be verified; reconcile the initiation item")
        return {"item_id": item_id, "etag": claimed_etag, "action": action}

    def finish(self, claim):
        self._end_claim(claim, "No")

    def defer_test(self, claim):
        if claim.get("action") != "test":
            raise ResetError("Only a test run can be deferred")
        self._end_claim(claim, "Yes")

    def _end_claim(self, claim, next_value):
        item_id = claim["item_id"]
        action = claim.get("action")
        if action not in self.fields:
            raise ResetError("The claimed initiation action is invalid")
        etag, values = self._read(item_id)
        if (etag != claim["etag"] or values[action] != "In Process"
                or any(value != "No" for key, value in values.items() if key != action)):
            raise ResetError("The initiation item changed during the test run; reconcile it")
        self.graph.request(self.base + f"/items/{quote(item_id)}/fields", method="PATCH",
                           body={self.fields[action]: next_value}, etag=etag)
        _, values = self._read(item_id)
        if (values[action] != next_value
                or any(value != "No" for key, value in values.items() if key != action)):
            raise ResetError("Control completion could not be verified; reconcile the initiation item")
