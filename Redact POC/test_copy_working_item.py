import unittest
import threading
import time
from concurrent.futures import ThreadPoolExecutor

from copy_working_item import copy_item, ensure_folder_path
from reset_poc import ResetError


def file(item_id, drive, parent, etag="v1", hash_value="hash"):
    return {"id": item_id, "name": "same.txt", "eTag": etag, "size": 20,
            "file": {"hashes": {"quickXorHash": hash_value}},
            "parentReference": {"driveId": drive, "id": parent}}


class FakeGraph:
    def __init__(self):
        self.source = file("source", "source-drive", "source-parent")
        self.destination = file("target", "target-drive", "target-parent")
        self.reads = 0

    def request(self, path):
        if "/items/source?" in path:
            self.reads += 1
            return self.source.copy()
        if "/items/target?" in path:
            return self.destination.copy()
        raise AssertionError(path)


class FakeApi:
    def __init__(self, graph, change_source=False):
        self.graph = graph
        self.started = False
        self.change_source = change_source

    def start(self, *args):
        self.started = True
        return "monitor"

    def wait(self, location):
        if self.change_source:
            self.graph.source["eTag"] = "v2"
        return "target"


class CopyTests(unittest.TestCase):
    def setUp(self):
        self.graph = FakeGraph()
        self.api = FakeApi(self.graph)

    def copy(self):
        return copy_item(self.graph, self.api, "source-drive", "source", "v1",
                         "target-drive", "target-parent", "same.txt")

    def test_verifies_destination_and_keeps_source(self):
        self.assertEqual(self.copy(), "target")
        self.assertEqual(self.graph.reads, 2)

    def test_source_change_after_copy_is_not_success(self):
        self.api.change_source = True
        with self.assertRaisesRegex(ResetError, "changed during copy"):
            self.copy()

    def test_bad_hash_or_wrong_destination_is_not_success(self):
        self.graph.destination["file"]["hashes"]["quickXorHash"] = "different"
        with self.assertRaisesRegex(ResetError, "verification failed"):
            self.copy()
        self.graph.destination = file("target", "target-drive", "other-folder")
        with self.assertRaisesRegex(ResetError, "verification failed"):
            self.copy()

    def test_missing_hash_stops_before_copy(self):
        self.graph.source["file"] = {}
        with self.assertRaisesRegex(ResetError, "hash is unavailable"):
            self.copy()
        self.assertFalse(self.api.started)

    def test_preserves_nested_folder_path_and_rejects_file_conflicts(self):
        class FolderGraph:
            def __init__(self):
                self.created = []

            def request(self, path, method="GET", body=None):
                if method == "GET":
                    return {"id": "root-id"}
                self.created.append(body["name"])
                return {"id": body["name"], "name": body["name"], "folder": {}}

            def pages(self, path):
                if "/items/root-id/" in path:
                    return iter([{"id": "existing", "name": "First", "folder": {}}])
                return iter([])

        graph = FolderGraph()
        self.assertEqual(ensure_folder_path(graph, "drive", ("First", "Second")), "Second")
        self.assertEqual(graph.created, ["Second"])
        graph.pages = lambda path: iter([{"id": "file", "name": "First", "file": {}}])
        with self.assertRaisesRegex(ResetError, "conflicts"):
            ensure_folder_path(graph, "drive", ("First",))

    def test_concurrent_items_create_the_same_folder_only_once(self):
        class FolderGraph:
            def __init__(self):
                self.folder = None
                self.creations = 0

            def request(self, path, method="GET", body=None):
                if method == "GET":
                    return {"id": "root"}
                self.creations += 1
                self.folder = {"id": "shared", "name": body["name"], "folder": {}}
                return self.folder

            def pages(self, path):
                time.sleep(0.01)
                return iter([self.folder] if self.folder else [])

        graph = FolderGraph()
        barrier = threading.Barrier(4)

        def resolve(_):
            barrier.wait(timeout=5)
            return ensure_folder_path(graph, "drive", ("Shared",))

        with ThreadPoolExecutor(max_workers=4) as executor:
            self.assertEqual(list(executor.map(resolve, range(4))), ["shared"] * 4)
        self.assertEqual(graph.creations, 1)


if __name__ == "__main__":
    unittest.main()
