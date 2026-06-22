"""SQLite shell: owns the schema, the connection, persistence round-trips, the audit
log, and the atomic write-transaction boundary. No lease decisions live here — this layer
only stores and retrieves rows and exposes BEGIN IMMEDIATE as a context manager.

A lease covers a set of resources sharing one `lease_id`. `resource` is the PRIMARY KEY,
so two live rows for one resource are physically impossible; `lease_id` is indexed but not
unique, so it *groups* the rows of one set for fetch/renew/delete. A set grant writes its
N rows inside one caller-held BEGIN IMMEDIATE transaction: the write lock plus the resource
primary key make a partial or double grant impossible under any interleaving.

Connections are thread-local. A threaded HTTP server handles each request in its own
thread, and each thread needs its own connection so it can open an independent
BEGIN IMMEDIATE transaction. Independent connections also make concurrent claims contend
for SQLite's write lock for real — which, together with the resource primary key, is what
enforces the at-most-one-live-holder invariant under concurrency.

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
    lease_id   TEXT NOT NULL,
    granted_at REAL NOT NULL,
    expires_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_leases_lease_id ON leases(lease_id);
CREATE TABLE IF NOT EXISTS audit (
    ts        REAL NOT NULL,
    event     TEXT NOT NULL,
    resource  TEXT NOT NULL,
    holder    TEXT NOT NULL,
    lease_id  TEXT
);
"""

_LEASE_COLUMNS = "resource, holder, lease_id, granted_at, expires_at"

_UPSERT_GRANT = (
    f"INSERT INTO leases({_LEASE_COLUMNS}) VALUES(?,?,?,?,?) "
    "ON CONFLICT(resource) DO UPDATE SET "
    "holder=excluded.holder, lease_id=excluded.lease_id, "
    "granted_at=excluded.granted_at, expires_at=excluded.expires_at"
)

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
        """Single-row lookup for the per-file `check` hot path."""
        record = self.conn.execute(
            f"SELECT {_LEASE_COLUMNS} FROM leases WHERE resource = ?", (resource,)
        ).fetchone()
        return _to_row(record)

    def get_many(self, resources: list[str]) -> dict[str, LeaseRow]:
        """Fetch the present rows for a requested set, keyed by resource. Absent resources
        are simply missing from the result (free). Empty input -> empty result."""
        if not resources:
            return {}
        placeholders = ",".join("?" * len(resources))
        records = self.conn.execute(
            f"SELECT {_LEASE_COLUMNS} FROM leases WHERE resource IN ({placeholders})",
            tuple(resources),
        ).fetchall()
        return {r["resource"]: _to_row(r) for r in records}

    def get_by_lease_id(self, lease_id: str) -> list[LeaseRow]:
        """All rows of one lease set, in no particular order. Empty if the id is unknown."""
        records = self.conn.execute(
            f"SELECT {_LEASE_COLUMNS} FROM leases WHERE lease_id = ?", (lease_id,)
        ).fetchall()
        return [_to_row(r) for r in records]

    def active(self, now: float) -> list[LeaseRow]:
        records = self.conn.execute(
            f"SELECT {_LEASE_COLUMNS} FROM leases WHERE expires_at > ?", (now,)
        ).fetchall()
        return [_to_row(r) for r in records]

    def upsert_grant_set(self, rows: list[LeaseRow]) -> None:
        """Write every row of a granted set. ON CONFLICT(resource) overwrites the prior row
        for a resource — safe because the caller (under BEGIN IMMEDIATE) has already decided
        each such resource is free, expired, or a same-holder reclaim."""
        self.conn.executemany(
            _UPSERT_GRANT,
            [(r.resource, r.holder, r.lease_id, r.granted_at, r.expires_at) for r in rows],
        )

    def delete_by_lease_id(self, lease_id: str) -> None:
        """Release a whole set in one statement."""
        self.conn.execute("DELETE FROM leases WHERE lease_id = ?", (lease_id,))

    def renew_by_lease_id(self, lease_id: str, expires_at: float) -> None:
        """Slide every row of a set to the same fresh deadline."""
        self.conn.execute(
            "UPDATE leases SET expires_at = ? WHERE lease_id = ?", (expires_at, lease_id)
        )

    def append_audit(
        self, ts: float, event: str, resource: str, holder: str, lease_id: str | None
    ) -> None:
        self.conn.execute(
            "INSERT INTO audit(ts, event, resource, holder, lease_id) VALUES(?,?,?,?,?)",
            (ts, event, resource, holder, lease_id),
        )

    @contextmanager
    def begin_immediate(self):
        """Take the write lock up front (BEGIN IMMEDIATE) so a read-decide-write grant is
        atomic against any other writer; commit on success, roll back on error. A second
        writer's BEGIN IMMEDIATE blocks here until the first commits or rolls back, so two
        concurrent claims that overlap on a resource cannot both read it free."""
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
