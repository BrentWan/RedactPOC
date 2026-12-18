"""Synthetic-only SQLite checkpoint experiment; never use with real audit data."""

import hashlib
import json
import sqlite3
from collections import Counter
from contextlib import closing

from audit_log import AuditError
from enterprise_audit_delta import DELTA_AUDIT_FIELDS, _read_delta_pages, _validate_link
from enterprise_audit_delta_reader import AuditDeltaResyncRequired


def _validate_revision(revision):
    if isinstance(revision, bool) or not isinstance(revision, int) or revision < 0:
        raise AuditError("A valid expected audit delta revision is required")


class SyntheticAuditDelta:
    def __init__(self, path, audit):
        self.path = path
        self.audit = audit
        binding = {"base": audit.base, "fields": {key: audit.columns[key] for key in DELTA_AUDIT_FIELDS}}
        self._binding = hashlib.sha256(json.dumps(binding, sort_keys=True).encode("utf-8")).hexdigest()
        with closing(self._connect()) as db, db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS audit_delta_checkpoint (
                    id INTEGER PRIMARY KEY CHECK (id = 1),
                    continuation TEXT NOT NULL,
                    revision INTEGER NOT NULL CHECK (revision >= 0),
                    state TEXT NOT NULL CHECK (state IN ('active', 'resync_required')),
                    binding TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS audit_delta_issues (
                    item_id TEXT PRIMARY KEY,
                    document_kind TEXT,
                    email_kind TEXT,
                    CHECK (document_kind IS NOT NULL OR email_kind IS NOT NULL)
                );
            """)
            for table, expected in (
                    ("audit_delta_checkpoint", {"id", "continuation", "revision", "state", "binding"}),
                    ("audit_delta_issues", {"item_id", "document_kind", "email_kind"})):
                columns = {row[1] for row in db.execute(f"PRAGMA table_info({table})")}
                if columns != expected:
                    raise AuditError("The audit delta simulation schema is incompatible; use a new fictional database")

    def _connect(self):
        return sqlite3.connect(self.path, timeout=30)

    def initialize(self, initial_link):
        _validate_link(initial_link)
        with closing(self._connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            if (db.execute("SELECT 1 FROM audit_delta_checkpoint").fetchone() is not None
                    or db.execute("SELECT 1 FROM audit_delta_issues LIMIT 1").fetchone() is not None):
                raise AuditError("The audit delta simulation already contains state")
            db.execute("INSERT INTO audit_delta_checkpoint (id, continuation, revision, state, binding)"
                       " VALUES (1, ?, 0, 'active', ?)",
                       (initial_link, self._binding))

    def _checkpoint(self, db):
        row = db.execute(
            "SELECT continuation, revision, state, binding FROM audit_delta_checkpoint WHERE id = 1").fetchone()
        if row is None:
            raise AuditError("The audit delta simulation is not initialized")
        _validate_link(row[0])
        _validate_revision(row[1])
        if row[2] not in ("active", "resync_required"):
            raise AuditError("The audit delta simulation state is invalid")
        if row[3] != self._binding:
            raise AuditError("The simulation belongs to a different audit list or schema")
        return row[:3]

    @staticmethod
    def _require_active(state):
        if state != "active":
            raise AuditDeltaResyncRequired("The audit delta simulation requires resynchronization")

    def status(self):
        with closing(self._connect()) as db:
            _, revision, state = self._checkpoint(db)
            return state, revision

    def position(self):
        with closing(self._connect()) as db:
            continuation, revision, state = self._checkpoint(db)
            self._require_active(state)
            return continuation, revision

    def apply(self, pages, *, expected_revision):
        _validate_revision(expected_revision)
        expired = False
        with closing(self._connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            checkpoint, revision, state = self._checkpoint(db)
            self._require_active(state)
            if revision != expected_revision:
                raise AuditError("The audit delta simulation has advanced; retry from its current position")
            db.execute("SAVEPOINT delta_changes")

            def observe(item_id, kinds):
                if any(kinds):
                    db.execute(
                        "INSERT INTO audit_delta_issues (item_id, document_kind, email_kind)"
                        " VALUES (?, ?, ?) ON CONFLICT(item_id) DO UPDATE SET"
                        " document_kind = excluded.document_kind, email_kind = excluded.email_kind",
                        (item_id, *kinds),
                    )
                else:
                    db.execute("DELETE FROM audit_delta_issues WHERE item_id = ?", (item_id,))

            try:
                next_checkpoint = _read_delta_pages(self.audit, checkpoint, pages, observe)
            except AuditDeltaResyncRequired:
                db.execute("ROLLBACK TO delta_changes")
                db.execute("RELEASE delta_changes")
                db.execute("UPDATE audit_delta_checkpoint SET state = 'resync_required',"
                           " revision = revision + 1 WHERE id = 1")
                expired = True
            else:
                db.execute("RELEASE delta_changes")
                db.execute("UPDATE audit_delta_checkpoint SET continuation = ?, revision = revision + 1"
                           " WHERE id = 1", (next_checkpoint,))
        if expired:
            raise AuditDeltaResyncRequired("The audit delta simulation requires resynchronization")

    def rebuild(self, initial_link, pages, *, expected_revision):
        _validate_link(initial_link)
        _validate_revision(expected_revision)
        with closing(self._connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            _, revision, state = self._checkpoint(db)
            if revision != expected_revision:
                raise AuditError("The audit delta simulation has advanced; retry from its current position")
            if state != "resync_required":
                raise AuditError("The audit delta simulation does not require resynchronization")
            db.execute("CREATE TEMP TABLE rebuild_seen (item_id TEXT PRIMARY KEY)")
            db.execute("CREATE TEMP TABLE rebuild_issues (item_id TEXT PRIMARY KEY,"
                       " document_kind TEXT, email_kind TEXT)")

            def observe(item_id, kinds):
                db.execute("INSERT OR IGNORE INTO rebuild_seen (item_id) VALUES (?)", (item_id,))
                if any(kinds):
                    db.execute(
                        "INSERT INTO rebuild_issues (item_id, document_kind, email_kind)"
                        " VALUES (?, ?, ?) ON CONFLICT(item_id) DO UPDATE SET"
                        " document_kind = excluded.document_kind, email_kind = excluded.email_kind",
                        (item_id, *kinds))
                else:
                    db.execute("DELETE FROM rebuild_issues WHERE item_id = ?", (item_id,))

            next_checkpoint = _read_delta_pages(self.audit, initial_link, pages, observe)
            missing = db.execute(
                "SELECT 1 FROM audit_delta_issues AS old"
                " WHERE NOT EXISTS (SELECT 1 FROM rebuild_seen AS seen WHERE seen.item_id = old.item_id)"
                " LIMIT 1").fetchone()
            if missing is not None:
                raise AuditError("A previously blocked audit entry was not observed; reconcile")
            db.execute("DELETE FROM audit_delta_issues")
            db.execute("INSERT INTO audit_delta_issues (item_id, document_kind, email_kind)"
                       " SELECT item_id, document_kind, email_kind FROM rebuild_issues")
            db.execute("UPDATE audit_delta_checkpoint SET continuation = ?, state = 'active',"
                       " revision = revision + 1 WHERE id = 1", (next_checkpoint,))

    def summary(self):
        documents = Counter()
        emails = Counter()
        with closing(self._connect()) as db, db:
            db.execute("BEGIN")
            _, _, state = self._checkpoint(db)
            self._require_active(state)
            for document, email, count in db.execute(
                    "SELECT document_kind, email_kind, COUNT(*) FROM audit_delta_issues"
                    " GROUP BY document_kind, email_kind"):
                if document:
                    documents[document] += count
                if email:
                    emails[email] += count
        return {"document_issues": dict(documents), "email_issues": dict(emails)}
