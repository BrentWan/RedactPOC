import subprocess
import sqlite3
import sys
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path

from audit_log import AuditError, AuditLog
from enterprise_audit_delta import AuditDeltaObservation
from enterprise_audit_delta_reader import AuditDeltaResyncRequired
from enterprise_audit_delta_simulation import SyntheticAuditDelta
from test_audit_log import FakeGraph, SETTINGS
from test_enterprise_audit_delta import page, record


class SyntheticAuditDeltaTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.path = Path(self.directory.name) / "fictional-audit.sqlite"
        self.audit = AuditLog(FakeGraph(), SETTINGS)
        self.simulation = SyntheticAuditDelta(self.path, self.audit)
        self.simulation.initialize("initial")

    def apply(self, simulation, pages):
        _, revision = simulation.position()
        simulation.apply(pages, expected_revision=revision)

    def test_completed_batch_and_checkpoint_survive_reopening(self):
        self.apply(self.simulation, [
            ("initial", page([record("1", MessageID="message")], next_link="page-2")),
            ("page-2", page([record("2", Outcome="invalid")], delta_link="checkpoint")),
        ])
        reopened = SyntheticAuditDelta(self.path, self.audit)
        self.assertEqual(reopened.summary(), {
            "document_issues": {"invalid_audit_outcome": 1},
            "email_issues": {"unresolved_email_audit": 1, "invalid_audit_outcome": 1},
        })
        with self.assertRaises(AuditError):
            reopened.initialize("initial")
        with self.assertRaises(AuditError):
            self.apply(reopened, [("initial", page([], delta_link="wrong"))])
        self.apply(reopened, [("checkpoint", page([record("1", Outcome="Success")], delta_link="next"))])
        self.assertEqual(reopened.summary()["email_issues"], {"invalid_audit_outcome": 1})

    def test_partial_or_invalid_batch_rolls_back_changes_and_checkpoint(self):
        self.apply(self.simulation, [("initial", page([record("1", MessageID="message")],
                                                       delta_link="checkpoint"))])
        before = self.simulation.summary()
        for bad in (
                [("checkpoint", page([record("1", Outcome="Success")], next_link="missing"))],
                [("checkpoint", page([record("1", Outcome="Success")], next_link="more")),
                 ("more", page([{"id": "1", "deleted": {}}], delta_link="next"))]):
            with self.subTest(bad=bad), self.assertRaises(AuditError):
                self.apply(self.simulation, bad)
            self.assertEqual(SyntheticAuditDelta(self.path, self.audit).summary(), before)
        self.apply(self.simulation, [("checkpoint", page([], delta_link="next"))])

    def test_abrupt_process_exit_rolls_back_uncommitted_page(self):
        self.apply(self.simulation, [("initial", page([record("1", MessageID="message")],
                                                       delta_link="checkpoint"))])
        code = """
import os, sys
from audit_log import AuditLog
from enterprise_audit_delta_simulation import SyntheticAuditDelta
from test_audit_log import FakeGraph, SETTINGS
from test_enterprise_audit_delta import page, record
simulation = SyntheticAuditDelta(sys.argv[1], AuditLog(FakeGraph(), SETTINGS))
def pages():
    yield 'checkpoint', page([record('1', Outcome='Success')], next_link='more')
    os._exit(17)
simulation.apply(pages(), expected_revision=simulation.position()[1])
"""
        child = subprocess.run([sys.executable, "-c", code, str(self.path)],
                               cwd=Path(__file__).parent, check=False)
        self.assertEqual(child.returncode, 17)
        reopened = SyntheticAuditDelta(self.path, self.audit)
        self.assertEqual(reopened.summary()["email_issues"], {"unresolved_email_audit": 1})
        self.apply(reopened, [("checkpoint", page([], delta_link="next"))])

    def test_concurrent_batches_cannot_both_advance_same_checkpoint(self):
        barrier = threading.Barrier(2)

        def attempt(number):
            simulation = SyntheticAuditDelta(self.path, self.audit)
            _, revision = simulation.position()
            barrier.wait(timeout=10)
            try:
                simulation.apply([("initial", page([record(str(number), MessageID="message")],
                                                    delta_link="initial"))], expected_revision=revision)
            except AuditError:
                return False
            return True

        with ThreadPoolExecutor(max_workers=2) as executor:
            results = list(executor.map(attempt, (1, 2)))
        self.assertEqual(sorted(results), [False, True])
        self.assertEqual(self.simulation.summary()["email_issues"], {"unresolved_email_audit": 1})

    def test_uninitialized_simulation_does_not_assume_empty_state(self):
        path = Path(self.directory.name) / "uninitialized.sqlite"
        simulation = SyntheticAuditDelta(path, self.audit)
        with self.assertRaises(AuditError):
            simulation.summary()
        with self.assertRaises(AuditError):
            simulation.position()
        with self.assertRaises(AuditError):
            simulation.apply([("initial", page([], delta_link="next"))], expected_revision=0)

    def test_simulation_matches_in_memory_observation_with_repeated_items(self):
        memory = AuditDeltaObservation(self.audit, "initial")
        batches = (
            [("initial", page([record("1", MessageID="message"), record("2", Outcome="invalid")],
                              next_link="more")),
             ("more", page([record("1", Outcome="Success"), record("2", MessageID="other")],
                           delta_link="checkpoint"))],
            [("checkpoint", page([record("1", Filename="file",
                                         ProcessingNotes="Main Server list item ID: 42\npending"),
                                  record("2", Outcome="Success")], delta_link="next"))],
        )
        for batch in batches:
            memory.apply(batch)
            self.apply(self.simulation, batch)
            self.assertEqual(self.simulation.summary(), memory.summary())

    def test_stale_revision_cannot_replay_an_unchanged_continuation(self):
        _, revision = self.simulation.position()
        self.simulation.apply([("initial", page([], delta_link="initial"))], expected_revision=revision)
        with self.assertRaises(AuditError):
            self.simulation.apply([("initial", page([record("1", MessageID="message")],
                                                      delta_link="initial"))], expected_revision=revision)
        self.assertEqual(self.simulation.summary()["email_issues"], {})

    def test_expired_checkpoint_persists_fail_closed_state_after_partial_updates(self):
        self.apply(self.simulation, [("initial", page([record("1", MessageID="message")],
                                                       delta_link="checkpoint"))])
        _, revision = self.simulation.position()

        def expired():
            yield "checkpoint", page([record("1", Outcome="Success")], next_link="more")
            raise AuditDeltaResyncRequired("fictional expiry")

        with self.assertRaises(AuditDeltaResyncRequired):
            self.simulation.apply(expired(), expected_revision=revision)
        reopened = SyntheticAuditDelta(self.path, self.audit)
        self.assertEqual(reopened.status(), ("resync_required", revision + 1))
        with self.assertRaises(AuditDeltaResyncRequired):
            reopened.position()
        with self.assertRaises(AuditDeltaResyncRequired):
            reopened.summary()
        with self.assertRaises(AuditDeltaResyncRequired):
            reopened.apply([("checkpoint", page([], delta_link="next"))],
                           expected_revision=revision + 1)

    def test_rebuild_requires_all_previously_blocked_items_and_commits_atomically(self):
        self.apply(self.simulation, [("initial", page([record("1", MessageID="message")],
                                                       delta_link="checkpoint"))])
        _, revision = self.simulation.position()

        def expired():
            raise AuditDeltaResyncRequired("fictional expiry")
            yield

        with self.assertRaises(AuditDeltaResyncRequired):
            self.simulation.apply(expired(), expected_revision=revision)
        state, revision = self.simulation.status()
        self.assertEqual(state, "resync_required")
        incomplete = [("fresh", page([record("2", Outcome="invalid")], next_link="more"))]
        missing = [("fresh", page([record("2", Outcome="invalid")], delta_link="new"))]
        deleted = [("fresh", page([{"id": "1", "deleted": {}}], delta_link="new"))]
        for pages in (incomplete, missing, deleted):
            with self.subTest(pages=pages), self.assertRaises(AuditError):
                self.simulation.rebuild("fresh", pages, expected_revision=revision)
            self.assertEqual(self.simulation.status(), ("resync_required", revision))
        with self.assertRaises(AuditError):
            self.simulation.rebuild(
                "fresh", [("fresh", page([], delta_link="new"))], expected_revision=revision - 1)
        self.simulation.rebuild("fresh", [
            ("fresh", page([record("1", MessageID="message")], next_link="more")),
            ("more", page([record("1", Outcome="Success"), record("2", Outcome="invalid")],
                          delta_link="new")),
        ], expected_revision=revision)
        self.assertEqual(self.simulation.status(), ("active", revision + 1))
        self.assertEqual(self.simulation.position(), ("new", revision + 1))
        self.assertEqual(self.simulation.summary(), {
            "document_issues": {"invalid_audit_outcome": 1},
            "email_issues": {"invalid_audit_outcome": 1},
        })
        self.apply(self.simulation, [("new", page([], delta_link="next"))])

    def test_checkpoint_cannot_be_used_with_a_different_audit_list_or_field_mapping(self):
        for variant in ("list", "fields"):
            with self.subTest(variant=variant):
                other = AuditLog(FakeGraph(), SETTINGS)
                if variant == "list":
                    other.base += "-other"
                else:
                    other.columns["outcome"] = "DifferentOutcome"
                reopened = SyntheticAuditDelta(self.path, other)
                with self.assertRaisesRegex(AuditError, "different audit list or schema"):
                    reopened.position()
                with self.assertRaises(AuditError):
                    reopened.apply([("initial", page([], delta_link="next"))], expected_revision=0)
        self.assertEqual(self.simulation.position(), ("initial", 0))

    def test_old_simulation_schema_is_refused_without_deleting_saved_state(self):
        old_path = Path(self.directory.name) / "old.sqlite"
        with closing(sqlite3.connect(old_path)) as db, db:
            db.execute("CREATE TABLE audit_delta_checkpoint"
                       " (id INTEGER PRIMARY KEY, continuation TEXT NOT NULL, revision INTEGER NOT NULL)")
            db.execute("INSERT INTO audit_delta_checkpoint VALUES (1, 'fictional-old', 2)")
        with self.assertRaisesRegex(AuditError, "schema is incompatible"):
            SyntheticAuditDelta(old_path, self.audit)
        with closing(sqlite3.connect(old_path)) as db, db:
            self.assertEqual(db.execute("SELECT continuation, revision FROM audit_delta_checkpoint").fetchone(),
                             ("fictional-old", 2))

    def test_interrupted_rebuild_stays_in_resynchronization_state(self):
        self.apply(self.simulation, [("initial", page([record("1", MessageID="message")],
                                                       delta_link="checkpoint"))])
        _, revision = self.simulation.position()

        def expired():
            raise AuditDeltaResyncRequired("fictional expiry")
            yield

        with self.assertRaises(AuditDeltaResyncRequired):
            self.simulation.apply(expired(), expected_revision=revision)
        code = """
import os, sys
from audit_log import AuditLog
from enterprise_audit_delta_simulation import SyntheticAuditDelta
from test_audit_log import FakeGraph, SETTINGS
from test_enterprise_audit_delta import page, record
simulation = SyntheticAuditDelta(sys.argv[1], AuditLog(FakeGraph(), SETTINGS))
def pages():
    yield 'fresh', page([record('1', Outcome='Success')], next_link='more')
    os._exit(17)
simulation.rebuild('fresh', pages(), expected_revision=simulation.status()[1])
"""
        child = subprocess.run([sys.executable, "-c", code, str(self.path)],
                               cwd=Path(__file__).parent, check=False)
        self.assertEqual(child.returncode, 17)
        reopened = SyntheticAuditDelta(self.path, self.audit)
        self.assertEqual(reopened.status(), ("resync_required", revision + 1))
        with self.assertRaises(AuditDeltaResyncRequired):
            reopened.summary()
        reopened.rebuild("fresh", [("fresh", page([record("1", MessageID="message")],
                                                  delta_link="new"))],
                         expected_revision=revision + 1)
        self.assertEqual(reopened.summary()["email_issues"], {"unresolved_email_audit": 1})


if __name__ == "__main__":
    unittest.main()
