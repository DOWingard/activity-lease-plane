"""SQLite shell: owns the schema, the connection, persistence round-trips, the audit
log, and the atomic write-transaction boundary. No lease decisions live here — this
layer only stores and retrieves rows and exposes BEGIN IMMEDIATE as a context manager.

The connection runs in autocommit mode (isolation_level=None) so the *only* transactions
are the explicit BEGIN IMMEDIATE blocks the service opens. That makes the
read-decide-write grant sequence a single, deterministic write transaction rather than
relying on the driver's implicit transaction handling."""

import sqlite3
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
        # autocommit: explicit BEGIN IMMEDIATE blocks are the only transactions.
        self.conn = sqlite3.connect(db_path, isolation_level=None)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.execute("PRAGMA foreign_keys=ON")
        self.conn.executescript(SCHEMA)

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
        is atomic against any other writer; commit on success, roll back on error."""
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            yield
        except BaseException:
            self.conn.execute("ROLLBACK")
            raise
        else:
            self.conn.execute("COMMIT")

    def close(self) -> None:
        self.conn.close()
