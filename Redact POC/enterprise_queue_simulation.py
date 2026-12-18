"""Synthetic-only local prototype; not a production queue or processing path."""

import json
import math
import sqlite3
import time
import uuid
from contextlib import closing
from dataclasses import dataclass


class SimulationError(Exception):
    pass


@dataclass(frozen=True)
class Claim:
    job_id: int
    run_id: str
    kind: str
    source_id: str
    source_version: str
    token: str
    expires_at: float


class SyntheticQueue:
    def __init__(self, path, *, clock=time.time):
        self.path = path
        self.clock = clock
        with closing(self._connect()) as db, db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS runs (
                    id TEXT PRIMARY KEY,
                    snapshot TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS jobs (
                    id INTEGER PRIMARY KEY,
                    run_id TEXT NOT NULL REFERENCES runs(id),
                    kind TEXT NOT NULL CHECK (kind IN ('document', 'email')),
                    source_id TEXT NOT NULL,
                    source_version TEXT NOT NULL,
                    state TEXT NOT NULL CHECK (
                        state IN ('pending', 'claimed', 'completed', 'held', 'reconciliation')
                    ),
                    token TEXT,
                    expires_at REAL,
                    UNIQUE (run_id, kind, source_id)
                );
                CREATE INDEX IF NOT EXISTS pending_jobs ON jobs(run_id, state, id);
            """)

    def _connect(self):
        db = sqlite3.connect(self.path, timeout=30)
        db.execute("PRAGMA foreign_keys = ON")
        return db

    def create_run(self, run_id, *, rules, reference_lists):
        if not isinstance(run_id, str) or not run_id.strip():
            raise SimulationError("A run ID is required")
        try:
            snapshot = json.dumps({"rules": rules, "reference_lists": reference_lists},
                                  sort_keys=True, allow_nan=False)
        except (TypeError, ValueError) as error:
            raise SimulationError("The synthetic snapshot must be valid JSON") from error
        with closing(self._connect()) as db, db:
            try:
                db.execute("INSERT INTO runs (id, snapshot) VALUES (?, ?)", (run_id, snapshot))
            except sqlite3.IntegrityError as error:
                raise SimulationError("The run already exists") from error

    def snapshot(self, run_id):
        with closing(self._connect()) as db:
            row = db.execute("SELECT snapshot FROM runs WHERE id = ?", (run_id,)).fetchone()
        if row is None:
            raise SimulationError("The run does not exist")
        return json.loads(row[0])

    def add_job(self, run_id, kind, source_id, source_version):
        if (kind not in ("document", "email")
                or not isinstance(source_id, str) or not source_id.strip()
                or not isinstance(source_version, str) or not source_version.strip()):
            raise SimulationError("A valid source kind, ID and version are required")
        version_changed = False
        with closing(self._connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            if db.execute("SELECT 1 FROM runs WHERE id = ?", (run_id,)).fetchone() is None:
                raise SimulationError("The run does not exist")
            existing = db.execute(
                "SELECT source_version FROM jobs WHERE run_id = ? AND kind = ? AND source_id = ?",
                (run_id, kind, source_id),
            ).fetchone()
            if existing is not None:
                if existing[0] != source_version:
                    db.execute(
                        "UPDATE jobs SET state = 'reconciliation', token = NULL, expires_at = NULL"
                        " WHERE run_id = ? AND kind = ? AND source_id = ?"
                        " AND state IN ('pending', 'claimed')",
                        (run_id, kind, source_id),
                    )
                    version_changed = True
            else:
                db.execute(
                    "INSERT INTO jobs (run_id, kind, source_id, source_version, state)"
                    " VALUES (?, ?, ?, ?, 'pending')",
                    (run_id, kind, source_id, source_version),
                )
        if version_changed:
            raise SimulationError("The source version changed; review before processing")

    def claim(self, run_id, *, lease_seconds):
        if (isinstance(lease_seconds, bool) or not isinstance(lease_seconds, (int, float))
                or not math.isfinite(lease_seconds) or lease_seconds <= 0):
            raise SimulationError("A positive finite lease is required")
        with closing(self._connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute(
                "SELECT id, kind, source_id, source_version FROM jobs"
                " WHERE run_id = ? AND state = 'pending' ORDER BY id LIMIT 1",
                (run_id,),
            ).fetchone()
            if row is None:
                if db.execute("SELECT 1 FROM runs WHERE id = ?", (run_id,)).fetchone() is None:
                    raise SimulationError("The run does not exist")
                return None
            token = uuid.uuid4().hex
            expires_at = self.clock() + lease_seconds
            db.execute("UPDATE jobs SET state = 'claimed', token = ?, expires_at = ? WHERE id = ?",
                       (token, expires_at, row[0]))
            return Claim(row[0], run_id, row[1], row[2], row[3], token, expires_at)

    def finish(self, claim, outcome):
        if outcome not in ("completed", "held"):
            raise SimulationError("The outcome must be completed or held")
        with closing(self._connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            updated = db.execute(
                "UPDATE jobs SET state = ?, token = NULL, expires_at = NULL"
                " WHERE id = ? AND run_id = ? AND state = 'claimed' AND token = ? AND expires_at > ?",
                (outcome, claim.job_id, claim.run_id, claim.token, self.clock()),
            ).rowcount
            if updated != 1:
                raise SimulationError("The claim expired or is no longer valid; reconcile the item")

    def recover_expired(self, run_id):
        with closing(self._connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            if db.execute("SELECT 1 FROM runs WHERE id = ?", (run_id,)).fetchone() is None:
                raise SimulationError("The run does not exist")
            return db.execute(
                "UPDATE jobs SET state = 'reconciliation', token = NULL, expires_at = NULL"
                " WHERE run_id = ? AND state = 'claimed' AND expires_at <= ?",
                (run_id, self.clock()),
            ).rowcount

    def requeue_after_reconciliation(self, run_id, job_id):
        with closing(self._connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            updated = db.execute(
                "UPDATE jobs SET state = 'pending'"
                " WHERE id = ? AND run_id = ? AND state = 'reconciliation'",
                (job_id, run_id),
            ).rowcount
            if updated != 1:
                raise SimulationError("The item is not awaiting reconciliation")

    def counts(self, run_id):
        with closing(self._connect()) as db:
            if db.execute("SELECT 1 FROM runs WHERE id = ?", (run_id,)).fetchone() is None:
                raise SimulationError("The run does not exist")
            return dict(db.execute(
                "SELECT state, COUNT(*) FROM jobs WHERE run_id = ? GROUP BY state", (run_id,)
            ))
