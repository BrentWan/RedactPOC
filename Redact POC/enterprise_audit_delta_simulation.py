"""Synthetic-only SQLite checkpoint experiment; never use with real audit data."""

import hashlib
import json
import sqlite3
from collections import Counter
from contextlib import closing

from audit_log import AuditError
from enterprise_audit_delta import DELTA_AUDIT_FIELDS, _read_delta_pages, _validate_link
from enterprise_audit_delta_reader import AuditDeltaResyncRequired


DOCUMENT_GLOBAL_KINDS = ("invalid_audit_resolution", "invalid_audit_outcome",
                         "unidentified_unresolved_audit")
EMAIL_GLOBAL_KINDS = ("invalid_audit_outcome", "ambiguous_email_audit",
                      "unidentified_unresolved_audit")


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
                    state TEXT NOT NULL CHECK (state IN ('initializing', 'active', 'resync_required')),
                    binding TEXT NOT NULL,
                    initial_link TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS audit_delta_issues (
                    item_id TEXT PRIMARY KEY,
                    document_kind TEXT,
                    document_source INTEGER,
                    email_kind TEXT,
                    email_source TEXT,
                    CHECK (document_kind IS NOT NULL OR email_kind IS NOT NULL),
                    CHECK (document_kind IS NULL OR document_kind IN
                        ('unresolved_document_audit', 'invalid_audit_resolution',
                         'invalid_audit_outcome', 'unidentified_unresolved_audit')),
                    CHECK (email_kind IS NULL OR email_kind IN
                        ('unresolved_email_audit', 'invalid_audit_outcome',
                         'ambiguous_email_audit', 'unidentified_unresolved_audit')),
                    CHECK ((document_kind IS 'unresolved_document_audit') = (document_source IS NOT NULL)),
                    CHECK ((email_kind IS 'unresolved_email_audit') = (email_source IS NOT NULL))
                );
            """)
            for table, expected in (
                    ("audit_delta_checkpoint", {"id", "continuation", "revision", "state", "binding",
                                                "initial_link"}),
                    ("audit_delta_issues", {"item_id", "document_kind", "document_source",
                                            "email_kind", "email_source"})):
                columns = {row[1] for row in db.execute(f"PRAGMA table_info({table})")}
                if columns != expected:
                    raise AuditError("The audit delta simulation schema is incompatible; use a new fictional database")
            schema = db.execute(
                "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'audit_delta_checkpoint'"
            ).fetchone()
            if schema is None or "'initializing'" not in schema[0]:
                raise AuditError("The audit delta simulation schema is incompatible; use a new fictional database")
            db.execute("CREATE INDEX IF NOT EXISTS audit_delta_document_source"
                       " ON audit_delta_issues (document_kind, document_source)")
            db.execute("CREATE INDEX IF NOT EXISTS audit_delta_email_source"
                       " ON audit_delta_issues (email_kind, email_source)")

    def _connect(self):
        return sqlite3.connect(self.path, timeout=30)

    def initialize(self, initial_link):
        _validate_link(initial_link)
        with closing(self._connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            if (db.execute("SELECT 1 FROM audit_delta_checkpoint").fetchone() is not None
                    or db.execute("SELECT 1 FROM audit_delta_issues LIMIT 1").fetchone() is not None):
                raise AuditError("The audit delta simulation already contains state")
            db.execute("INSERT INTO audit_delta_checkpoint"
                       " (id, continuation, revision, state, binding, initial_link)"
                       " VALUES (1, ?, 0, 'initializing', ?, ?)",
                       (initial_link, self._binding, initial_link))

    def _checkpoint(self, db):
        row = db.execute(
            "SELECT continuation, revision, state, binding, initial_link"
            " FROM audit_delta_checkpoint WHERE id = 1").fetchone()
        if row is None:
            raise AuditError("The audit delta simulation is not initialized")
        _validate_link(row[0])
        _validate_revision(row[1])
        if row[2] not in ("initializing", "active", "resync_required"):
            raise AuditError("The audit delta simulation state is invalid")
        if row[3] != self._binding:
            raise AuditError("The simulation belongs to a different audit list or schema")
        _validate_link(row[4])
        if row[2] == "initializing" and row[0] != row[4]:
            raise AuditError("The initial enumeration checkpoint is inconsistent")
        return row[0], row[1], row[2], row[4]

    @staticmethod
    def _require_checkpoint(state):
        if state == "resync_required":
            raise AuditDeltaResyncRequired("The audit delta simulation requires resynchronization")

    @classmethod
    def _require_active(cls, state):
        cls._require_checkpoint(state)
        if state != "active":
            raise AuditError("The initial enumeration is incomplete")

    def status(self):
        with closing(self._connect()) as db:
            _, revision, state, _ = self._checkpoint(db)
            return state, revision

    def position(self):
        with closing(self._connect()) as db:
            continuation, revision, state, _ = self._checkpoint(db)
            self._require_checkpoint(state)
            return continuation, revision

    @staticmethod
    def _write_issue(db, item_id, issues, *, rebuild=False):
        table = "rebuild_issues" if rebuild else "audit_delta_issues"
        document, email = issues
        if not document and not email:
            db.execute(f"DELETE FROM {table} WHERE item_id = ?", (item_id,))
            return
        if ((document and document["kind"] not in (*DOCUMENT_GLOBAL_KINDS, "unresolved_document_audit"))
                or (email and email["kind"] not in (*EMAIL_GLOBAL_KINDS, "unresolved_email_audit"))):
            raise AuditError("The audit issue kind is not supported by the simulation")
        db.execute(
            f"INSERT INTO {table} (item_id, document_kind, document_source, email_kind, email_source)"
            " VALUES (?, ?, ?, ?, ?) ON CONFLICT(item_id) DO UPDATE SET"
            " document_kind = excluded.document_kind, document_source = excluded.document_source,"
            " email_kind = excluded.email_kind, email_source = excluded.email_source",
            (item_id, document["kind"] if document else None,
             document.get("main_server_id") if document else None,
             email["kind"] if email else None, email.get("message_id") if email else None))

    def apply(self, pages, *, expected_revision):
        _validate_revision(expected_revision)
        expired = False
        with closing(self._connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            checkpoint, revision, state, _ = self._checkpoint(db)
            self._require_checkpoint(state)
            if revision != expected_revision:
                raise AuditError("The audit delta simulation has advanced; retry from its current position")
            db.execute("SAVEPOINT delta_changes")

            def observe(item_id, issues):
                self._write_issue(db, item_id, issues)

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
                db.execute("UPDATE audit_delta_checkpoint SET continuation = ?, state = 'active',"
                           " revision = revision + 1"
                           " WHERE id = 1", (next_checkpoint,))
        if expired:
            raise AuditDeltaResyncRequired("The audit delta simulation requires resynchronization")

    def rebuild(self, initial_link, pages, *, expected_revision):
        _validate_link(initial_link)
        _validate_revision(expected_revision)
        with closing(self._connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            _, revision, state, expected_initial = self._checkpoint(db)
            if revision != expected_revision:
                raise AuditError("The audit delta simulation has advanced; retry from its current position")
            if state != "resync_required":
                raise AuditError("The audit delta simulation does not require resynchronization")
            if initial_link != expected_initial:
                raise AuditError("The rebuild must start from the initial enumeration")
            db.execute("CREATE TEMP TABLE rebuild_seen (item_id TEXT PRIMARY KEY)")
            db.execute("CREATE TEMP TABLE rebuild_issues (item_id TEXT PRIMARY KEY,"
                       " document_kind TEXT, document_source INTEGER, email_kind TEXT, email_source TEXT)")

            def observe(item_id, issues):
                db.execute("INSERT OR IGNORE INTO rebuild_seen (item_id) VALUES (?)", (item_id,))
                self._write_issue(db, item_id, issues, rebuild=True)

            next_checkpoint = _read_delta_pages(self.audit, initial_link, pages, observe)
            missing = db.execute(
                "SELECT 1 FROM audit_delta_issues AS old"
                " WHERE NOT EXISTS (SELECT 1 FROM rebuild_seen AS seen WHERE seen.item_id = old.item_id)"
                " LIMIT 1").fetchone()
            if missing is not None:
                raise AuditError("A previously blocked audit entry was not observed; reconcile")
            db.execute("DELETE FROM audit_delta_issues")
            db.execute("INSERT INTO audit_delta_issues"
                       " (item_id, document_kind, document_source, email_kind, email_source)"
                       " SELECT item_id, document_kind, document_source, email_kind, email_source"
                       " FROM rebuild_issues")
            db.execute("UPDATE audit_delta_checkpoint SET continuation = ?, state = 'active',"
                       " revision = revision + 1 WHERE id = 1", (next_checkpoint,))

    def observe_document_blockers(self, source_item_id):
        if (isinstance(source_item_id, bool) or not isinstance(source_item_id, int)
                or not 1 <= source_item_id <= 2 ** 53):
            raise AuditError("A valid Main Server ID is required")
        return self._observe_blockers("document", source_item_id)

    def observe_email_blockers(self, message_id):
        if not isinstance(message_id, str) or not message_id or message_id != message_id.strip():
            raise AuditError("A valid source message ID is required")
        return self._observe_blockers("email", message_id)

    def _observe_blockers(self, source_type, source_id):
        kind_column, source_column, source_kind, global_kinds = {
            "document": ("document_kind", "document_source", "unresolved_document_audit", DOCUMENT_GLOBAL_KINDS),
            "email": ("email_kind", "email_source", "unresolved_email_audit", EMAIL_GLOBAL_KINDS),
        }[source_type]
        with closing(self._connect()) as db, db:
            db.execute("BEGIN")
            _, _, state, _ = self._checkpoint(db)
            self._require_active(state)
            source_blocked = db.execute(
                f"SELECT 1 FROM audit_delta_issues WHERE {kind_column} = ? AND {source_column} = ? LIMIT 1",
                (source_kind, source_id)).fetchone() is not None
            global_blocked = db.execute(
                f"SELECT 1 FROM audit_delta_issues WHERE {kind_column} IN (?, ?, ?) LIMIT 1",
                global_kinds).fetchone() is not None
        return {"source_blocked": source_blocked, "global_blocked": global_blocked}

    def summary(self):
        documents = Counter()
        emails = Counter()
        with closing(self._connect()) as db, db:
            db.execute("BEGIN")
            _, _, state, _ = self._checkpoint(db)
            self._require_active(state)
            for document, email, count in db.execute(
                    "SELECT document_kind, email_kind, COUNT(*) FROM audit_delta_issues"
                    " GROUP BY document_kind, email_kind"):
                if document:
                    documents[document] += count
                if email:
                    emails[email] += count
        return {"document_issues": dict(documents), "email_issues": dict(emails)}
