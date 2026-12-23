"""Claim and finish one SharePoint test or reset control item."""
import math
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
        display = settings["redaction_initiation"]["column_display_names"].get(
            "processing_mode", "Processing Mode")
        matches = [column for column in columns
                   if column.get("displayName") == display and not column.get("readOnly")]
        if len(matches) != 1:
            raise ResetError(f"{display} is missing, ambiguous or read-only")
        choice = matches[0].get("choice")
        choices = choice.get("choices") if isinstance(choice, dict) else None
        allowed_choices = {"Sequential", "Parallel"}
        if (not isinstance(choice, dict) or not isinstance(choices, list)
                or any(not isinstance(value, str) for value in choices)
                or not allowed_choices.issubset(choices)
                or len(choices) != len(set(choices))
                or any(value not in allowed_choices and value.casefold() != "enterprise"
                       for value in choices)
                or sum(value.casefold() == "enterprise" for value in choices) > 1
                or choice.get("allowTextEntry")
                or choice.get("displayAs") == "checkBoxes"):
            raise ResetError(f"{display} must be a single choice containing Sequential and Parallel"
                             " with an optional Enterprise choice")
        self.mode_field = matches[0]["name"]
        if self.mode_field in self.fields.values():
            raise ResetError("Processing mode and action controls must be distinct")
        names = settings["redaction_initiation"]["column_display_names"]
        self.batch_display = names.get("batch_size", "Batch Size")
        self.retry_display = names.get("retry_uncertain", "Retry Uncertain")

    def _test_controls(self, fields, *, allow_retry_in_process=False, allow_blank_size=False):
        columns = list(self.graph.pages(self.base + "/columns"))
        batch = [column for column in columns if column.get("displayName") == self.batch_display]
        retry = [column for column in columns if column.get("displayName") == self.retry_display]
        if not batch and not retry:
            return None
        if (len(batch) != 1 or len(retry) != 1
                or batch[0].get("readOnly") or retry[0].get("readOnly")):
            raise ControlRequestBlocked("Batch Size and Retry Uncertain must both be present, unique and writable")
        batch, retry = batch[0], retry[0]
        number = batch.get("number")
        choice = retry.get("choice")
        choices = choice.get("choices") if isinstance(choice, dict) else None
        if not isinstance(number, dict):
            raise ControlRequestBlocked("Batch Size must be a Number column")
        if (not isinstance(choice, dict) or not isinstance(choices, list)
                or any(not isinstance(value, str) for value in choices)
                or set(choices) not in ({"Yes", "No"}, {"Yes", "No", "In Process"})
                or len(choices) != len(set(choices))
                or choice.get("allowTextEntry") or choice.get("displayAs") == "checkBoxes"):
            raise ControlRequestBlocked("Retry Uncertain must be a single Yes/No/In Process choice")
        batch_name, retry_name = batch.get("name"), retry.get("name")
        if (not isinstance(batch_name, str) or not batch_name
                or not isinstance(retry_name, str) or not retry_name
                or len({batch_name, retry_name, self.mode_field, *self.fields.values()}) != 5):
            raise ControlRequestBlocked("Batch Size and Retry Uncertain must have distinct internal names")
        self.retry_field = retry_name
        self.retry_choices = choices
        size = fields.get(batch_name)
        uncertain = fields.get(retry_name)
        allowed = {"Yes", "No", "In Process"} if allow_retry_in_process else {"Yes", "No"}
        if not isinstance(uncertain, str) or uncertain not in allowed:
            raise ControlRequestBlocked("Retry Uncertain must be Yes, No or a verified In Process retry")
        retry = uncertain in {"Yes", "In Process"}
        if (retry or allow_blank_size) and (size is None or size == ""):
            return size, retry
        if (isinstance(size, bool) or not isinstance(size, (int, float))
                or (isinstance(size, float) and not math.isfinite(size))
                or not 1 <= size <= 2 ** 53 or int(size) != size):
            raise ControlRequestBlocked("Batch Size must be a positive whole number")
        return int(size), retry

    def _verify_test_controls(self, fields, expected, message, *, allow_retry_in_process=False,
                              allow_blank_size=False):
        try:
            controls = self._test_controls(fields, allow_retry_in_process=allow_retry_in_process,
                                           allow_blank_size=allow_blank_size)
        except ControlRequestBlocked as exc:
            raise ResetError(message) from exc
        if controls != expected:
            raise ResetError(message)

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
        return item["eTag"], values, fields.get(self.mode_field), fields

    def claim(self, *, supports_test_controls=False, resume_retry=False, allow_enterprise=False):
        """Claim a request; configured controls require a supporting runner.

        allow_enterprise is the Enterprise launcher's opt-in: it claims ONLY an Enterprise test (any other
        item state returns None untouched) and never a reset or retry. Without it Enterprise stays blocked.

        For configured tests the returned dict includes immutable int/bool snapshots.
        Deferral retains list values; a later claim takes a fresh snapshot.
        """
        items = list(self.graph.pages(self.base + "/items?$expand=fields&$top=200"))
        if len(items) != 1 or not isinstance(items[0], dict) or not items[0].get("id"):
            raise ResetError("The initiation list must contain exactly one control item")
        item_id = items[0]["id"]
        etag, values, mode, fields = self._read(item_id)
        enterprise = isinstance(mode, str) and mode.casefold() == "enterprise"
        if allow_enterprise and (not enterprise or values["reset"] != "No"):
            return None
        retry_columns = [column for column in self.graph.pages(self.base + "/columns")
                         if column.get("displayName") == self.retry_display]
        retry_value = (fields.get(retry_columns[0].get("name"))
                       if len(retry_columns) == 1 else None)
        if values["reset"] == "In Process":
            return None
        if values["reset"] == "No" and (
                len(retry_columns) > 1 or (len(retry_columns) == 1
                                          and retry_value not in ("Yes", "No", "In Process"))):
            raise ControlRequestBlocked("Retry Uncertain is ambiguous or has an invalid value")
        if values["reset"] == "Yes" and any(
                isinstance(column.get("name"), str)
                and fields.get(column["name"]) in ("Yes", "In Process")
                for column in retry_columns):
            raise ControlRequestBlocked("Reset and retry cannot both be requested at the same time")
        resuming = resume_retry is True and retry_value == "In Process"
        if (values["test"] == "In Process" and not resuming) or (
                retry_value == "In Process" and not resuming):
            return None
        requested = [action for action, value in values.items() if value == "Yes"]
        retry_requested = retry_value == "Yes" or resuming
        if not requested and not retry_requested:
            return None
        if len(requested) > 1:
            raise ControlRequestBlocked("Test and reset cannot both be requested at the same time")
        action = requested[0] if requested else "test"
        if resuming and (values["reset"] != "No" or values["test"] not in {"No", "In Process"}):
            raise ControlRequestBlocked("Retry continuation conflicts with another request")
        if action == "test" and enterprise and not allow_enterprise:
            raise ControlRequestBlocked("Enterprise processing is not available yet; no items were processed")
        if allow_enterprise and (retry_requested or action != "test"):
            raise ControlRequestBlocked("Enterprise runs do not support retry or reset requests")
        if action == "test" and not enterprise and (not isinstance(mode, str)
                                                    or mode not in {"Sequential", "Parallel"}):
            raise ControlRequestBlocked("Processing Mode must be set to Sequential or Parallel")
        controls = self._test_controls(fields, allow_retry_in_process=resuming) if action == "test" else None
        if controls is not None and supports_test_controls is not True:
            raise ControlRequestBlocked(
                "Configured test controls require a runner that supports normal batch coordination")
        if retry_requested:
            if controls is None or controls[1] is not True or "In Process" not in self.retry_choices:
                raise ControlRequestBlocked("Retry Uncertain must include the In Process choice before retrying")
            start_claimed = values["test"] in ({"In Process"} if resuming else {"Yes"})
            if resuming:
                return {"item_id": item_id, "etag": etag, "action": "test", "mode": mode,
                        "batch_size": controls[0], "retry_uncertain": True,
                        "retry_start_test": start_claimed}
            update = {self.retry_field: "In Process"}
            if start_claimed:
                update[self.fields["test"]] = "In Process"
            self.graph.request(self.base + f"/items/{quote(item_id)}/fields", method="PATCH",
                               body=update, etag=etag)
            claimed_etag, claimed_values, claimed_mode, claimed_fields = self._read(item_id)
            if (claimed_values["test"] != ("In Process" if start_claimed else "No")
                    or claimed_values["reset"] != "No" or claimed_mode != mode
                    or claimed_fields.get(self.retry_field) != "In Process"):
                raise ResetError("Retry claim could not be verified; reconcile the initiation item")
            self._verify_test_controls(claimed_fields, controls,
                                       "Retry claim could not be verified; reconcile the initiation item",
                                       allow_retry_in_process=True)
            return {"item_id": item_id, "etag": claimed_etag, "action": "test", "mode": mode,
                    "batch_size": controls[0], "retry_uncertain": True,
                    "retry_start_test": start_claimed}
        field = self.fields[action]
        self.graph.request(self.base + f"/items/{quote(item_id)}/fields", method="PATCH",
                           body={field: "In Process"}, etag=etag)
        claimed_etag, claimed_values, claimed_mode, claimed_fields = self._read(item_id)
        if (claimed_values[action] != "In Process"
                or any(value != "No" for key, value in claimed_values.items() if key != action)
                or (action == "test" and claimed_mode != mode)):
            raise ResetError("Control claim could not be verified; reconcile the initiation item")
        if action == "test":
            self._verify_test_controls(claimed_fields, controls,
                                       "Control claim could not be verified; reconcile the initiation item")
        claim = {"item_id": item_id, "etag": claimed_etag, "action": action}
        if action == "test":
            claim["mode"] = mode
            if enterprise:
                claim["enterprise"] = True
            if controls is not None:
                claim["batch_size"], claim["retry_uncertain"] = controls
        return claim

    def finish(self, claim, *, allow_enterprise=False):
        self._end_claim(claim, "No", allow_enterprise)

    def defer_test(self, claim, *, allow_enterprise=False):
        if claim.get("action") != "test":
            raise ResetError("Only a test run can be deferred")
        self._end_claim(claim, "Yes", allow_enterprise)

    def _end_claim(self, claim, next_value, allow_enterprise=False):
        item_id = claim["item_id"]
        action = claim.get("action")
        if action not in self.fields:
            raise ResetError("The claimed initiation action is invalid")
        enterprise = claim.get("enterprise") is True
        if enterprise != (allow_enterprise is True) or (
                enterprise and (action != "test" or claim.get("retry_uncertain") is True)):
            raise ResetError("The claim cannot be ended by this runner; reconcile it")
        etag, values, mode, fields = self._read(item_id)
        if action == "test" and claim.get("retry_uncertain") is True:
            start_claimed = claim.get("retry_start_test")
            if (type(start_claimed) is not bool or etag != claim["etag"]
                    or values["test"] != ("In Process" if start_claimed else "No")
                    or values["reset"] != "No" or mode != claim.get("mode")):
                raise ResetError("The initiation item changed during the retry; reconcile it")
            controls = (claim["batch_size"], True)
            self._verify_test_controls(fields, controls, "The retry controls changed; reconcile",
                                       allow_retry_in_process=True)
            if fields.get(self.retry_field) != "In Process":
                raise ResetError("The retry controls changed; reconcile")
            if next_value == "Yes":
                return
            update = {self.retry_field: "No"}
            if start_claimed:
                update[self.fields["test"]] = "No"
            self.graph.request(self.base + f"/items/{quote(item_id)}/fields", method="PATCH",
                               body=update, etag=etag)
            _, actual, actual_mode, actual_fields = self._read(item_id)
            if (actual["test"] != "No" or actual["reset"] != "No" or actual_mode != mode
                    or actual_fields.get(self.retry_field) != "No"):
                raise ResetError("Retry completion could not be verified; reconcile")
            self._verify_test_controls(actual_fields, (claim["batch_size"], False),
                                       "Retry completion could not be verified; reconcile",
                                       allow_blank_size=True)
            return
        if (etag != claim["etag"] or values[action] != "In Process"
                or any(value != "No" for key, value in values.items() if key != action)
                or (action == "test" and (not isinstance(mode, str)
                                          or (mode not in {"Sequential", "Parallel"}
                                              and not (enterprise and mode.casefold() == "enterprise"))
                                          or mode != claim.get("mode")))):
            raise ResetError("The initiation item changed during the test run; reconcile it")
        if action == "test":
            if ("batch_size" in claim) != ("retry_uncertain" in claim):
                raise ResetError("The claimed initiation controls are invalid")
            if ("batch_size" in claim
                    and (type(claim["retry_uncertain"]) is not bool
                         or not ((type(claim["batch_size"]) is int and claim["batch_size"] > 0)
                                 or (claim["retry_uncertain"] is True
                                     and (claim["batch_size"] is None or claim["batch_size"] == ""))))):
                raise ResetError("The claimed initiation controls are invalid")
            controls = ((claim["batch_size"], claim["retry_uncertain"])
                        if "batch_size" in claim else None)
            self._verify_test_controls(fields, controls,
                                       "The initiation item changed during the test run; reconcile it")
        self.graph.request(self.base + f"/items/{quote(item_id)}/fields", method="PATCH",
                           body={self.fields[action]: next_value}, etag=etag)
        _, values, mode, fields = self._read(item_id)
        if (values[action] != next_value
                or any(value != "No" for key, value in values.items() if key != action)
                or (action == "test" and mode != claim["mode"])):
            raise ResetError("Control completion could not be verified; reconcile the initiation item")
        if action == "test":
            self._verify_test_controls(fields, controls,
                                       "Control completion could not be verified; reconcile the initiation item")
