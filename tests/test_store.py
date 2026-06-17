"""SQLite shell tests: persistence round-trips, the active() expiry filter, the audit
log, the BEGIN IMMEDIATE rollback boundary, idempotent schema, and the UNIQUE(resource)
backstop. These exercise storage mechanics only — no lease decisions live here."""

import sqlite3
import tempfile
import unittest
from pathlib import Path

from lease.core import LeaseRow
from lease.store import Store


def row(resource="r", holder="h", lease_id="lid", granted_at=100.0, expires_at=200.0):
    return LeaseRow(
        resource=resource,
        holder=holder,
        lease_id=lease_id,
        granted_at=granted_at,
        expires_at=expires_at,
    )


class StoreTestCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = str(Path(self._tmp.name) / "leases.db")
        self.store = Store(self.db_path)

    def tearDown(self):
        self.store.close()
        self._tmp.cleanup()


class TestRoundTrip(StoreTestCase):
    def test_upsert_get_roundtrip(self):
        r = row(resource="src/foo.py", holder="seat-a", lease_id="lid-1")
        self.store.upsert_grant(r)
        got = self.store.get("src/foo.py")
        self.assertEqual(got, r)

    def test_get_missing_returns_none(self):
        self.assertIsNone(self.store.get("nope"))

    def test_get_by_lease_id(self):
        r = row(resource="src/foo.py", holder="seat-a", lease_id="lid-7")
        self.store.upsert_grant(r)
        self.assertEqual(self.store.get_by_lease_id("lid-7"), r)
        self.assertIsNone(self.store.get_by_lease_id("absent"))

    def test_upsert_replaces_same_resource(self):
        self.store.upsert_grant(row(resource="r", holder="a", lease_id="l1", expires_at=200.0))
        self.store.upsert_grant(row(resource="r", holder="b", lease_id="l2", expires_at=300.0))
        got = self.store.get("r")
        self.assertEqual(got.holder, "b")
        self.assertEqual(got.lease_id, "l2")
        self.assertEqual(got.expires_at, 300.0)

    def test_delete(self):
        self.store.upsert_grant(row(resource="r", lease_id="l1"))
        self.store.delete("r")
        self.assertIsNone(self.store.get("r"))


class TestActiveFilter(StoreTestCase):
    def test_active_excludes_expired(self):
        self.store.upsert_grant(row(resource="live", lease_id="l1", expires_at=2000.0))
        self.store.upsert_grant(row(resource="dead", lease_id="l2", expires_at=500.0))
        active = self.store.active(now=1000.0)
        resources = {a.resource for a in active}
        self.assertEqual(resources, {"live"})

    def test_active_boundary_is_expired(self):
        # now == expires_at is not active (consistent with is_live now < expires_at).
        self.store.upsert_grant(row(resource="edge", lease_id="l1", expires_at=1000.0))
        self.assertEqual(self.store.active(now=1000.0), [])
        self.assertEqual(len(self.store.active(now=999.0)), 1)


class TestAudit(StoreTestCase):
    def test_append_audit_readable(self):
        self.store.append_audit(1.0, "claim", "r", "seat-a", "lid-1")
        self.store.append_audit(2.0, "release", "r", "seat-a", "lid-1")
        rows = self.store.conn.execute(
            "SELECT ts, event, resource, holder, lease_id FROM audit ORDER BY ts"
        ).fetchall()
        self.assertEqual(
            [tuple(x) for x in rows],
            [(1.0, "claim", "r", "seat-a", "lid-1"), (2.0, "release", "r", "seat-a", "lid-1")],
        )

    def test_append_audit_allows_null_lease_id(self):
        self.store.append_audit(3.0, "expire", "r", "seat-a", None)
        got = self.store.conn.execute("SELECT lease_id FROM audit").fetchone()
        self.assertIsNone(got[0])


class TestTransaction(StoreTestCase):
    def test_begin_immediate_commits(self):
        with self.store.begin_immediate():
            self.store.upsert_grant(row(resource="r", lease_id="l1"))
        self.assertIsNotNone(self.store.get("r"))

    def test_begin_immediate_rolls_back_on_exception(self):
        with self.assertRaises(RuntimeError):
            with self.store.begin_immediate():
                self.store.upsert_grant(row(resource="r", lease_id="l1"))
                raise RuntimeError("boom")
        # The write inside the aborted transaction must not have persisted.
        self.assertIsNone(self.store.get("r"))


class TestSchemaAndUnique(StoreTestCase):
    def test_schema_idempotent(self):
        # Re-opening the same db must not raise (CREATE TABLE IF NOT EXISTS).
        second = Store(self.db_path)
        second.close()

    def test_unique_resource_rejects_second_distinct_row(self):
        # The DB itself must forbid two live rows for one resource. A raw INSERT that
        # bypasses upsert must hit the UNIQUE/PRIMARY KEY constraint.
        self.store.upsert_grant(row(resource="r", lease_id="l1"))
        with self.assertRaises(sqlite3.IntegrityError):
            self.store.conn.execute(
                "INSERT INTO leases(resource, holder, lease_id, granted_at, expires_at) "
                "VALUES(?,?,?,?,?)",
                ("r", "other", "l2", 100.0, 200.0),
            )

    def test_unique_lease_id_rejects_duplicate(self):
        self.store.upsert_grant(row(resource="r1", lease_id="dup"))
        with self.assertRaises(sqlite3.IntegrityError):
            self.store.conn.execute(
                "INSERT INTO leases(resource, holder, lease_id, granted_at, expires_at) "
                "VALUES(?,?,?,?,?)",
                ("r2", "other", "dup", 100.0, 200.0),
            )


if __name__ == "__main__":
    unittest.main()
