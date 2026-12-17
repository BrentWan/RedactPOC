"""Check explicitly configured sensitivity-label requirements on working copies."""
from uuid import UUID

from reset_poc import ResetError, is_working_library, quote


def _label_id(value):
    if not isinstance(value, str) or not value:
        raise ResetError("A valid required sensitivity label ID is needed")
    try:
        return str(UUID(value))
    except ValueError as error:
        raise ResetError("A valid required sensitivity label ID is needed") from error


def label_checks_disabled(policy):
    return isinstance(policy, dict) and set(policy) == {"skip_checks"} and policy["skip_checks"] is True


def validate_label_policy(policy):
    if policy is None:
        return
    if label_checks_disabled(policy):
        return
    if not isinstance(policy, dict) or type(policy.get("required")) is not bool:
        raise ResetError("Sensitivity label policy must explicitly state whether a label is required")
    if policy["required"]:
        _label_id(policy.get("label_id"))


def _label_ids(graph, drive, item_id):
    if not isinstance(item_id, str) or not item_id:
        raise ResetError("A file ID is required for sensitivity label checks")
    response = graph.request(f"/drives/{quote(drive)}/items/{quote(item_id)}/extractSensitivityLabels",
                             method="POST")
    if not isinstance(response, dict):
        raise ResetError("Sensitivity label extraction returned an invalid response")
    container = response.get("value", response)
    if not isinstance(container, dict) or not isinstance(container.get("labels"), list):
        raise ResetError("Sensitivity label extraction returned an invalid response")
    labels = set()
    for label in container["labels"]:
        if not isinstance(label, dict):
            raise ResetError("Sensitivity label extraction returned invalid label details")
        try:
            labels.add(_label_id(label.get("sensitivityLabelId")))
        except ResetError as error:
            raise ResetError("Sensitivity label extraction returned invalid label details") from error
    return labels


def source_label_ids(graph, libraries, item_id):
    return _label_ids(graph, libraries["main_server"]["drive_id"], item_id)


def working_label_ids(graph, libraries, library_key, item_id):
    if not is_working_library(library_key, libraries):
        raise ResetError("Sensitivity labels may only be checked on working copies")
    drive = libraries[library_key]["drive_id"]
    if drive == libraries["main_server"]["drive_id"]:
        raise ResetError("Working-copy label checks cannot target Main Server")
    return _label_ids(graph, drive, item_id)


def check_working_label(graph, libraries, library_key, item_id, policy):
    if not is_working_library(library_key, libraries):
        raise ResetError("Sensitivity labels may only be checked on working copies")
    if not isinstance(item_id, str) or not item_id:
        raise ResetError("Working copy ID is required for sensitivity label checks")
    validate_label_policy(policy)
    if policy is None:
        return {"status": "policy_not_configured"}
    if label_checks_disabled(policy):
        return {"status": "checks_disabled"}
    if not policy["required"]:
        return {"status": "not_required"}
    required = _label_id(policy.get("label_id"))
    labels = working_label_ids(graph, libraries, library_key, item_id)
    if required in labels:
        return {"status": "required_label_present", "label_id": required}
    if labels:
        return {"status": "existing_label_conflict", "label_id": required}
    return {"status": "required_label_missing", "label_id": required}
