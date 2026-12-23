import subprocess
import sqlite3
import sys
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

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

    def test_initial_enumeration_is_not_reported_until_complete(self):
        self.assertEqual(self.simulation.status(), ("initializing", 0))
        with self.assertRaisesRegex(AuditError, "initial enumeration"):
            self.simulation.summary()
        incomplete = [("initial", page([record("1", MessageID="message")], next_link="more"))]
        with self.assertRaises(AuditError):
            self.apply(self.simulation, incomplete)
        reopened = SyntheticAuditDelta(self.path, self.audit)
        self.assertEqual(reopened.status(), ("initializing", 0))
        with self.assertRaisesRegex(AuditError, "initial enumeration"):
            reopened.summary()
        self.apply(reopened, [
            ("initial", page([record("1", MessageID="message")], next_link="more")),
            ("more", page([], delta_link="checkpoint")),
        ])
        self.assertEqual(reopened.status(), ("active", 1))
        self.assertEqual(reopened.summary()["email_issues"], {"unresolved_email_audit": 1})

    def test_expiry_during_initial_enumeration_requires_rebuild(self):
        def expired():
            yield "initial", page([record("1", MessageID="message")], next_link="more")
            raise AuditDeltaResyncRequired("fictional expiry")

        with self.assertRaises(AuditDeltaResyncRequired):
            self.simulation.apply(expired(), expected_revision=0)
        reopened = SyntheticAuditDelta(self.path, self.audit)
        self.assertEqual(reopened.status(), ("resync_required", 1))
        with self.assertRaises(AuditDeltaResyncRequired):
            reopened.summary()
        reopened.rebuild("initial", [("initial", page([record("2", MessageID="message")],
                                                  delta_link="checkpoint"))], expected_revision=1)
        self.assertEqual(reopened.status(), ("active", 2))
        self.assertEqual(reopened.summary()["email_issues"], {"unresolved_email_audit": 1})

    def test_rebuild_refuses_a_different_starting_link(self):
        self.apply(self.simulation, [("initial", page([], delta_link="later-checkpoint"))])

        def expired():
            raise AuditDeltaResyncRequired("fictional expiry")
            yield

        with self.assertRaises(AuditDeltaResyncRequired):
            self.simulation.apply(expired(), expected_revision=1)
        reopened = SyntheticAuditDelta(self.path, self.audit)
        consumed = []

        def pages():
            consumed.append(True)
            yield "later-checkpoint", page([], delta_link="new-checkpoint")

        with self.assertRaisesRegex(AuditError, "initial enumeration"):
            reopened.rebuild("later-checkpoint", pages(), expected_revision=2)
        self.assertEqual(consumed, [])
        self.assertEqual(reopened.status(), ("resync_required", 2))
        with self.assertRaises(AuditDeltaResyncRequired):
            reopened.summary()
        reopened.rebuild("initial", [("initial", page([], delta_link="new-checkpoint"))],
                         expected_revision=2)
        self.assertEqual(reopened.status(), ("active", 3))

    def test_initial_checkpoint_must_match_saved_initial_link(self):
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("UPDATE audit_delta_checkpoint SET continuation = 'later-checkpoint'")
        with self.assertRaisesRegex(AuditError, "initial enumeration checkpoint"):
            self.simulation.position()
        with self.assertRaisesRegex(AuditError, "initial enumeration checkpoint"):
            self.simulation.apply([("later-checkpoint", page([], delta_link="next"))], expected_revision=0)

    def test_source_blocker_observations_follow_atomic_delta_updates(self):
        with self.assertRaises(AuditError):
            self.simulation.observe_document_blockers(42)
        document = lambda source: {"Filename": "file",
                                   "ProcessingNotes": f"Main Server list item ID: {source}\npending"}
        self.apply(self.simulation, [("initial", page([
            record("1", **document(42)), record("2", **document(42)), record("3", **document(43)),
            record("4", MessageID="message-1"), record("5", Outcome="invalid"),
        ], delta_link="checkpoint"))])
        reopened = SyntheticAuditDelta(self.path, self.audit)
        self.assertEqual(reopened.observe_document_blockers(42), {"source_blocked": True, "global_blocked": True})
        self.assertEqual(reopened.observe_document_blockers(99), {"source_blocked": False, "global_blocked": True})
        self.assertEqual(reopened.observe_email_blockers("message-1"), {"source_blocked": True, "global_blocked": True})
        self.apply(reopened, [("checkpoint", page([record("1", Outcome="Success")], delta_link="checkpoint-2"))])
        self.assertTrue(reopened.observe_document_blockers(42)["source_blocked"])
        self.apply(reopened, [("checkpoint-2", page([
            record("2", **document(43)), record("4", MessageID="message-2"),
            record("5", Outcome="Success"),
        ], delta_link="next"))])
        self.assertEqual(reopened.observe_document_blockers(42), {"source_blocked": False, "global_blocked": False})
        self.assertEqual(reopened.observe_document_blockers(43), {"source_blocked": True, "global_blocked": False})
        self.assertEqual(reopened.observe_email_blockers("message-1"), {"source_blocked": False, "global_blocked": False})
        self.assertEqual(reopened.observe_email_blockers("message-2"), {"source_blocked": True, "global_blocked": False})

    def test_source_observations_reject_invalid_ids_and_unknown_issue_kinds(self):
        self.apply(self.simulation, [("initial", page([], delta_link="checkpoint"))])
        for value in (True, 0, -1, "42", 2 ** 53 + 1):
            with self.subTest(value=value), self.assertRaises(AuditError):
                self.simulation.observe_document_blockers(value)
        for value in (None, "", " message "):
            with self.subTest(value=value), self.assertRaises(AuditError):
                self.simulation.observe_email_blockers(value)
        with patch.object(self.audit, "_document_audit_issue",
                          return_value={"kind": "new_unknown_kind", "audit_item_id": "1"}):
            with self.assertRaisesRegex(AuditError, "not supported"):
                self.apply(self.simulation, [("checkpoint", page([record("1")], delta_link="next"))])
        self.assertEqual(self.simulation.position(), ("checkpoint", 1))

    def test_source_observations_remain_fail_closed_during_recovery(self):
        self.apply(self.simulation, [("initial", page([record("1", MessageID="message")],
                                                       delta_link="checkpoint"))])
        _, revision = self.simulation.position()
        with self.assertRaises(AuditError):
            self.simulation.apply([("checkpoint", page([record("1", Outcome="Success")], next_link="more"))],
                                  expected_revision=revision)
        self.assertTrue(self.simulation.observe_email_blockers("message")["source_blocked"])

        def expired():
            raise AuditDeltaResyncRequired("fictional expiry")
            yield

        with self.assertRaises(AuditDeltaResyncRequired):
            self.simulation.apply(expired(), expected_revision=revision)
        with self.assertRaises(AuditDeltaResyncRequired):
            self.simulation.observe_email_blockers("message")
        self.simulation.rebuild("initial", [("initial", page([record("1", MessageID="message")],
                                                             delta_link="new"))],
                                expected_revision=revision + 1)
        self.assertTrue(self.simulation.observe_email_blockers("message")["source_blocked"])

    def test_source_observations_match_existing_per_item_checks(self):
        examples = (
            {"Outcome": "invalid"},
            {"Filename": "file", "ProcessingNotes": "missing identity"},
            {"MessageID": " bad "},
            {"Filename": "file", "ProcessingNotes": "Main Server list item ID: 42\npending"},
            {"MessageID": "message"},
            {"Outcome": "Success"},
        )
        link = "initial"
        for index, fields in enumerate(examples):
            entry = record("1", **fields)
            next_link = f"checkpoint-{index}"
            self.apply(self.simulation, [(link, page([entry], delta_link=next_link))])
            self.audit.graph.items = {"1": entry["fields"]}
            for source_id in (42, 99):
                with self.subTest(fields=fields, source_id=source_id):
                    try:
                        self.audit.ensure_document_clear(source_id)
                    except AuditError:
                        blocked = True
                    else:
                        blocked = False
                    observed = self.simulation.observe_document_blockers(source_id)
                    self.assertEqual(observed["source_blocked"] or observed["global_blocked"], blocked)
            for message_id in ("message", "other"):
                with self.subTest(fields=fields, message_id=message_id):
                    try:
                        self.audit.ensure_email_clear(message_id)
                    except AuditError:
                        blocked = True
                    else:
                        blocked = False
                    observed = self.simulation.observe_email_blockers(message_id)
                    self.assertEqual(observed["source_blocked"] or observed["global_blocked"], blocked)
            link = next_link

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

    def test_repeated_next_links_roll_back_blockers_and_checkpoint(self):
        self.apply(self.simulation, [("initial", page([record("1", MessageID="message")],
                                                       delta_link="checkpoint"))])
        before = self.simulation.summary()
        position = self.simulation.position()
        for links in (("checkpoint",), ("checkpoint", "more")):
            consumed = []

            def pages():
                for index, link in enumerate(links):
                    consumed.append(link)
                    next_link = links[index + 1] if index + 1 < len(links) else "checkpoint"
                    yield link, page([record("1", Outcome="Success")], next_link=next_link)
                consumed.append("unexpected")
                yield "checkpoint", page([], delta_link="later")

            with self.subTest(links=links), self.assertRaisesRegex(AuditError, "repeats"):
                self.simulation.apply(pages(), expected_revision=position[1])
            reopened = SyntheticAuditDelta(self.path, self.audit)
            self.assertEqual(consumed, list(links))
            self.assertEqual(reopened.position(), position)
            self.assertEqual(reopened.summary(), before)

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
        incomplete = [("initial", page([record("2", Outcome="invalid")], next_link="more"))]
        missing = [("initial", page([record("2", Outcome="invalid")], delta_link="new"))]
        deleted = [("initial", page([{"id": "1", "deleted": {}}], delta_link="new"))]
        for pages in (incomplete, missing, deleted):
            with self.subTest(pages=pages), self.assertRaises(AuditError):
                self.simulation.rebuild("initial", pages, expected_revision=revision)
            self.assertEqual(self.simulation.status(), ("resync_required", revision))
        with self.assertRaises(AuditError):
            self.simulation.rebuild(
                "initial", [("initial", page([], delta_link="new"))], expected_revision=revision - 1)
        self.simulation.rebuild("initial", [
            ("initial", page([record("1", MessageID="message")], next_link="more")),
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

    def test_previous_matching_column_schema_is_refused_without_modifying_state(self):
        old_path = Path(self.directory.name) / "previous.sqlite"
        with closing(sqlite3.connect(old_path)) as db, db:
            db.execute("CREATE TABLE audit_delta_checkpoint"
                       " (id INTEGER PRIMARY KEY, continuation TEXT NOT NULL, revision INTEGER NOT NULL,"
                       " state TEXT NOT NULL CHECK (state IN ('initializing', 'active', 'resync_required')),"
                       " binding TEXT NOT NULL)")
            db.execute("CREATE TABLE audit_delta_issues"
                       " (item_id TEXT PRIMARY KEY, document_kind TEXT, email_kind TEXT)")
            db.execute("INSERT INTO audit_delta_checkpoint VALUES (1, 'fictional-old', 2, 'active', 'binding')")
            db.execute("INSERT INTO audit_delta_issues VALUES ('fictional-id', NULL, 'unresolved_email_audit')")
        with self.assertRaisesRegex(AuditError, "schema is incompatible"):
            SyntheticAuditDelta(old_path, self.audit)
        with closing(sqlite3.connect(old_path)) as db:
            self.assertEqual(db.execute("SELECT continuation, revision, state FROM audit_delta_checkpoint").fetchone(),
                             ("fictional-old", 2, "active"))
            self.assertEqual(db.execute("SELECT item_id, email_kind FROM audit_delta_issues").fetchone(),
                             ("fictional-id", "unresolved_email_audit"))

    def test_previous_issue_schema_is_refused_without_modifying_state(self):
        old_path = Path(self.directory.name) / "previous-issues.sqlite"
        with closing(sqlite3.connect(old_path)) as db, db:
            db.execute("CREATE TABLE audit_delta_checkpoint"
                       " (id INTEGER PRIMARY KEY, continuation TEXT NOT NULL, revision INTEGER NOT NULL,"
                       " state TEXT NOT NULL CHECK (state IN ('initializing', 'active', 'resync_required')),"
                       " binding TEXT NOT NULL, initial_link TEXT NOT NULL)")
            db.execute("CREATE TABLE audit_delta_issues"
                       " (item_id TEXT PRIMARY KEY, document_kind TEXT, email_kind TEXT)")
            db.execute("INSERT INTO audit_delta_checkpoint VALUES"
                       " (1, 'fictional-checkpoint', 2, 'active', 'binding', 'fictional-initial')")
            db.execute("INSERT INTO audit_delta_issues VALUES ('fictional-id', NULL, 'unresolved_email_audit')")
        with self.assertRaisesRegex(AuditError, "schema is incompatible"):
            SyntheticAuditDelta(old_path, self.audit)
        with closing(sqlite3.connect(old_path)) as db:
            self.assertEqual(db.execute("SELECT continuation, revision FROM audit_delta_checkpoint").fetchone(),
                             ("fictional-checkpoint", 2))
            self.assertEqual(db.execute("SELECT item_id, email_kind FROM audit_delta_issues").fetchone(),
                             ("fictional-id", "unresolved_email_audit"))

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
    yield 'initial', page([record('1', Outcome='Success')], next_link='more')
    os._exit(17)
simulation.rebuild('initial', pages(), expected_revision=simulation.status()[1])
"""
        child = subprocess.run([sys.executable, "-c", code, str(self.path)],
                               cwd=Path(__file__).parent, check=False)
        self.assertEqual(child.returncode, 17)
        reopened = SyntheticAuditDelta(self.path, self.audit)
        self.assertEqual(reopened.status(), ("resync_required", revision + 1))
        with self.assertRaises(AuditDeltaResyncRequired):
            reopened.summary()
        reopened.rebuild("initial", [("initial", page([record("1", MessageID="message")],
                                                  delta_link="new"))],
                         expected_revision=revision + 1)
        self.assertEqual(reopened.summary()["email_issues"], {"unresolved_email_audit": 1})


if __name__ == "__main__":
    unittest.main()
