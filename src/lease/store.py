"""SQLite shell: owns the schema, the connection, persistence round-trips, the audit
log, and the atomic write-transaction boundary. No lease decisions live here — this
layer only stores and retrieves rows and exposes BEGIN IMMEDIATE as a context manager.

Connections are thread-local. A threaded HTTP server handles each request in its own
thread, and each thread needs its own connection so it can open an independent
BEGIN IMMEDIATE transaction. Independent connections also make concurrent claims contend
for SQLite's write lock for real — which, together with the UNIQUE(resource) constraint,
is what enforces the at-most-one-live-holder invariant under concurrency.

Each connection runs in autocommit mode (isolation_level=None) so the *only* transactions
are the explicit BEGIN IMMEDIATE blocks the service opens."""

import sqlite3
import threading
from contextlib import contextmanager

from lease.core import LeaseRow

SCHEMA = """
CREATE TABLE IF NOT EXISTS leases (
    resource   TEXT PRIMARY KEY,
    holder     TEXT NOT NULL,
    lease_id   TEXT NOT NULL UNIQUE,
    granted_at REAL NOT NULL,
    expires_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS audit (
    ts        REAL NOT NULL,
    event     TEXT NOT NULL,
    resource  TEXT NOT NULL,
    holder    TEXT NOT NULL,
    lease_id  TEXT
);
"""

_LEASE_COLUMNS = "resource, holder, lease_id, granted_at, expires_at"

# How long a writer waits for the write lock before raising, so contending claims block
# (and exactly one wins) rather than failing fast with "database is locked".
_BUSY_TIMEOUT_S = 30.0


def _to_row(record: sqlite3.Row | None) -> LeaseRow | None:
    if record is None:
        return None
    return LeaseRow(
        resource=record["resource"],
        holder=record["holder"],
        lease_id=record["lease_id"],
        granted_at=record["granted_at"],
        expires_at=record["expires_at"],
    )


class Store:
    def __init__(self, db_path: str) -> None:
        self.db_path = db_path
        self._local = threading.local()
        # Apply the schema once up front (and validate the path) on the creating thread.
        self._connect()

    def _connect(self) -> sqlite3.Connection:
        # autocommit: explicit BEGIN IMMEDIATE blocks are the only transactions.
        conn = sqlite3.connect(
            self.db_path, isolation_level=None, timeout=_BUSY_TIMEOUT_S
        )
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA foreign_keys=ON")
        conn.executescript(SCHEMA)
        self._local.conn = conn
        return conn

    @property
    def conn(self) -> sqlite3.Connection:
        conn = getattr(self._local, "conn", None)
        if conn is None:
            conn = self._connect()
        return conn

    def get(self, resource: str) -> LeaseRow | None:
        record = self.conn.execute(
            f"SELECT {_LEASE_COLUMNS} FROM leases WHERE resource = ?", (resource,)
        ).fetchone()
        return _to_row(record)

    def get_by_lease_id(self, lease_id: str) -> LeaseRow | None:
        record = self.conn.execute(
            f"SELECT {_LEASE_COLUMNS} FROM leases WHERE lease_id = ?", (lease_id,)
        ).fetchone()
        return _to_row(record)

    def active(self, now: float) -> list[LeaseRow]:
        records = self.conn.execute(
            f"SELECT {_LEASE_COLUMNS} FROM leases WHERE expires_at > ?", (now,)
        ).fetchall()
        return [_to_row(r) for r in records]

    def upsert_grant(self, row: LeaseRow) -> None:
        self.conn.execute(
            f"INSERT INTO leases({_LEASE_COLUMNS}) VALUES(?,?,?,?,?) "
            "ON CONFLICT(resource) DO UPDATE SET "
            "holder=excluded.holder, lease_id=excluded.lease_id, "
            "granted_at=excluded.granted_at, expires_at=excluded.expires_at",
            (row.resource, row.holder, row.lease_id, row.granted_at, row.expires_at),
        )

    def delete(self, resource: str) -> None:
        self.conn.execute("DELETE FROM leases WHERE resource = ?", (resource,))

    def append_audit(
        self, ts: float, event: str, resource: str, holder: str, lease_id: str | None
    ) -> None:
        self.conn.execute(
            "INSERT INTO audit(ts, event, resource, holder, lease_id) VALUES(?,?,?,?,?)",
            (ts, event, resource, holder, lease_id),
        )

    @contextmanager
    def begin_immediate(self):
        """Take the write lock up front (BEGIN IMMEDIATE) so a read-decide-write grant
        is atomic against any other writer; commit on success, roll back on error.
        A second writer's BEGIN IMMEDIATE blocks here until the first commits or rolls
        back, so two concurrent claims on one free resource cannot both read it free."""
        conn = self.conn
        conn.execute("BEGIN IMMEDIATE")
        try:
            yield
        except BaseException:
            conn.execute("ROLLBACK")
            raise
        else:
            conn.execute("COMMIT")

    def close(self) -> None:
        conn = getattr(self._local, "conn", None)
        if conn is not None:
            conn.close()
            self._local.conn = None
