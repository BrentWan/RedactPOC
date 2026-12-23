import unittest

from enterprise_discovery import (
    DiscoveryError, DiscoveryPlanner, InMemoryCheckpointStore,
    InMemoryLedger, InMemoryManifestQueue,
)


class FakeSource:
    def __init__(self, pages):
        self.pages = pages
        self.calls = []

    def list_page(self, token):
        self.calls.append(token)
        index = int(token or 0)
        nxt = index + 1
        return self.pages[index], (str(nxt) if nxt < len(self.pages) else None)


def make(pages, size=2, checkpoints=None, queue=None, ledger=None):
    source = FakeSource(pages)
    cps = checkpoints or InMemoryCheckpointStore()
    q = queue or InMemoryManifestQueue()
    led = ledger or InMemoryLedger()
    return DiscoveryPlanner("run1", source, q, led, cps, size), source, q, led, cps


PAGES = [["a", "b", "c"], ["d", "e"], ["f"]]


class DiscoveryTests(unittest.TestCase):
    def test_full_run_enqueues_everything(self):
        planner, _, q, led, _ = make(PAGES)
        cp = planner.run()
        self.assertTrue(cp["complete"])
        self.assertEqual(cp["discovered"], 6)
        self.assertEqual(sorted(led.discovered_item_ids()), list("abcdef"))
        self.assertEqual(len(q.manifests), cp["manifests"])

    def test_resume_after_partial_run_does_not_rescan(self):
        planner, source, q, led, cps = make(PAGES)
        planner.run(max_pages=1)
        planner2, source2, _, _, _ = make(PAGES, checkpoints=cps, queue=q, ledger=led)
        cp = planner2.run()
        self.assertEqual(source2.calls, ["1", "2"])
        self.assertEqual(cp["discovered"], 6)

    def test_crash_before_checkpoint_is_idempotent(self):
        planner, _, q, led, cps = make(PAGES)
        planner.run(max_pages=1)
        cps.value = None  # simulate lost checkpoint save
        planner2, _, _, _, _ = make(PAGES, checkpoints=cps, queue=q, ledger=led)
        planner2.run()
        flat = [i for m in q.manifests.values() for i in m["item_ids"]]
        self.assertEqual(sorted(flat), list("abcdef"))

    def test_in_page_duplicates_dropped(self):
        planner, _, _, led, _ = make([["a", "a", "b"]])
        planner.run()
        self.assertEqual(led.discovered_item_ids(), ["a", "b"])

    def test_cross_page_duplicates_are_dropped_once_and_reported(self):
        planner, _, q, led, cps = make([["a", "b"], ["b", "c"], ["a"]])
        cp = planner.run()
        self.assertEqual(sorted(led.discovered_item_ids()), ["a", "b", "c"])
        self.assertEqual((cp["cross_page_duplicates"], cp["duplicate_sample"]), (2, ["b", "a"]))
        self.assertEqual(cp["discovered"], 3)
        cps.value = None  # lost checkpoint: replaying the same pages is not new duplication
        planner2, _, _, _, _ = make([["a", "b"], ["b", "c"], ["a"]], checkpoints=cps, queue=q, ledger=led)
        cp = planner2.run()
        self.assertEqual((cp["discovered"], cp["cross_page_duplicates"]), (3, 2))

    def test_wrong_run_checkpoint_rejected(self):
        planner, _, _, _, cps = make(PAGES)
        planner.run(max_pages=1)
        cps.value = cps.value.replace("run1", "other")
        with self.assertRaises(DiscoveryError):
            planner.run()


if __name__ == "__main__":
    unittest.main()
