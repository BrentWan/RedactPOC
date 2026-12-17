import copy
import unittest

from destination_libraries import _MARKER, provision_destinations, validate_predefined_destinations
from reset_poc import ResetError
from test_run_poc import RULES


SITE = "https://example.invalid/sites/test"
SETTINGS = {"site_url": SITE, "to_be_checked": {"column_display_names": {
    "processing_notes": "Processing Notes", "main_server_id": "Main Server ID",
    "source_message_id": "Source Message ID", "source_filepath": "Src_Filepath"}}}


def column(name, display, kind=None):
    value = {"name": name, "displayName": display, "hidden": False,
             "readOnly": False, "required": False}
    if kind:
        value[kind] = {"allowMultipleLines": True} if kind == "text" else {"displayAs": "number"}
    return value


BUILTIN = [column("FileLeafRef", "Name"), column("Title", "Title", "text"),
           column("_ExtendedDescription", "Description", "text"), column("ContentType", "Content Type")]
TRACKING = [column("Notes", "Processing Notes", "text"), column("SourceID", "Main Server ID", "number"),
            column("MessageID", "Source Message ID", "text"), column("Path", "Src_Filepath", "text")]


class FakeLock:
    def __init__(self):
        self.registry = []
        self.history = []

    def destination_registry(self, _site):
        return copy.deepcopy(self.registry)

    def set_destination_registry(self, _site, entries):
        self.registry = copy.deepcopy(entries)
        self.history.append(copy.deepcopy(entries))


class FakeRest:
    def __init__(self):
        self.states = {"template": {"ParserDisabled": True, "HasUniqueRoleAssignments": False}}

    def read(self, identity):
        return self.states[identity]

    def disable_parser(self, identity):
        self.states[identity] = {"ParserDisabled": True, "HasUniqueRoleAssignments": False}


class FakeGraph:
    def __init__(self):
        self.lists = []
        self.columns = {"template": copy.deepcopy(BUILTIN + TRACKING)}
        self.created = []

    def pages(self, path):
        if path.endswith("/columns"):
            identity = path.split("/lists/")[1].split("/")[0]
            return iter(copy.deepcopy(self.columns[identity]))
        if "/lists?$select=" in path:
            return iter(copy.deepcopy(self.lists))
        raise AssertionError(path)

    def request(self, path, method="GET", body=None, etag=None):
        if method == "POST":
            identity = "new-" + str(len(self.created) + 1)
            self.created.append(copy.deepcopy(body))
            self.lists.append({"id": identity, "displayName": body["displayName"],
                               "description": body["description"], "webUrl": SITE + "/" + identity})
            self.columns[identity] = copy.deepcopy(BUILTIN + TRACKING)
            return {"id": identity}
        identity = path.split("/lists/")[1].split("/")[0].split("?")[0]
        if path.endswith("/drive"):
            return {"id": "drive-" + identity}
        return next(copy.deepcopy(item) for item in self.lists if item["id"] == identity)


def base_libraries():
    return {"main_server": {"drive_id": "source-drive"}, "to_be_checked": {"list_id": "template",
                                                                            "drive_id": "template-drive"}}


class DestinationLibraryTests(unittest.TestCase):
    def setUp(self):
        self.graph = FakeGraph()
        self.rest = FakeRest()
        self.lock = FakeLock()
        self.rules = [{**RULES[2], "Matched Destination": "Medical Review"}]

    def provision(self, rules=None):
        return provision_destinations(self.graph, self.rest, self.lock, "site", base_libraries(),
                                      SETTINGS, self.rules if rules is None else rules)

    def test_create_reserves_before_creation_and_tracks_after_verification(self):
        libraries = self.provision()
        self.assertIn("library:medical review", libraries)
        self.assertEqual([step[0]["state"] for step in self.lock.history],
                         ["creating", "provisioning", "ready"])
        self.assertEqual(self.graph.created[0]["description"], _MARKER)
        self.assertEqual(self.graph.created[0]["list"]["template"], "documentLibrary")
        self.assertEqual(len(self.graph.created[0]["columns"]), 4)

    def test_tracked_library_is_inventoried_after_rule_is_removed(self):
        self.provision()
        self.assertIn("library:medical review", self.provision(rules=[]))
        self.assertEqual(len(self.graph.created), 1)

    def test_same_named_untracked_library_is_not_adopted(self):
        self.graph.lists.append({"id": "other", "displayName": "Medical Review",
                                 "description": "", "webUrl": SITE + "/other"})
        with self.assertRaisesRegex(ResetError, "untracked"):
            self.provision()
        self.assertEqual(self.lock.registry, [])
        self.assertEqual(self.graph.created, [])

    def test_untracked_marker_and_incomplete_creation_stop_before_new_work(self):
        self.graph.lists.append({"id": "orphan", "displayName": "Orphan",
                                 "description": _MARKER, "webUrl": SITE + "/orphan"})
        with self.assertRaisesRegex(ResetError, "registry and marked"):
            self.provision()
        self.assertEqual(self.graph.created, [])
        self.graph.lists.clear()
        self.lock.registry = [{"name": "Medical Review", "list_id": None, "state": "creating"}]
        with self.assertRaisesRegex(ResetError, "incomplete"):
            self.provision()
        self.assertEqual(self.graph.created, [])

    def test_template_mismatch_stops_before_creation(self):
        self.rest.states["template"]["HasUniqueRoleAssignments"] = True
        with self.assertRaisesRegex(ResetError, "template"):
            self.provision()
        self.assertEqual(self.lock.registry, [])
        self.assertEqual(self.graph.created, [])

    def test_configuration_failure_leaves_library_unready(self):
        def fail(_identity):
            raise ResetError("parser denied")
        self.rest.disable_parser = fail
        with self.assertRaisesRegex(ResetError, "parser denied"):
            self.provision()
        self.assertEqual(self.lock.registry[0]["state"], "provisioning")
        with self.assertRaisesRegex(ResetError, "incomplete"):
            self.provision()

    def test_existing_destination_with_changed_access_is_not_used(self):
        self.provision()
        self.rest.states["new-1"]["HasUniqueRoleAssignments"] = True
        with self.assertRaisesRegex(ResetError, "inherited access"):
            self.provision(rules=[])
        self.assertEqual(len(self.graph.created), 1)

    def test_untracked_writable_template_column_blocks_creation(self):
        self.graph.columns["template"].append(column("Extra", "Additional Metadata", "text"))
        with self.assertRaisesRegex(ResetError, "additional writable columns"):
            self.provision()
        self.assertEqual(self.graph.created, [])

    def test_selected_destination_must_be_a_predefined_choice(self):
        class ChoiceGraph:
            allow_fill_in = False
            options = ["Processed", "To be Checked", "Uncertain", "Medical Review"]
            def pages(self, path):
                if path.endswith("/columns"):
                    return iter([{"displayName": field, "choice": {
                        "allowTextEntry": self.allow_fill_in, "choices": self.options}}
                        for field in ("Matched Destination", "Other Destination")])
                return iter([{"id": "rules", "webUrl": SITE + "/Lists/Rules"}])
        graph = ChoiceGraph()
        settings = {**SETTINGS, "redaction_rules": {"list_url": SITE + "/Lists/Rules"}}
        validate_predefined_destinations(graph, "site", settings, self.rules)
        graph.options = ["Processed", "To be Checked", "Uncertain"]
        with self.assertRaisesRegex(ResetError, "not a predefined"):
            validate_predefined_destinations(graph, "site", settings, self.rules)
        graph.allow_fill_in = True
        with self.assertRaisesRegex(ResetError, "without fill-in"):
            validate_predefined_destinations(graph, "site", settings, self.rules)


if __name__ == "__main__":
    unittest.main()
