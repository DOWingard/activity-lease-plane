"""SQLite shell tests: set persistence round-trips, the active() expiry filter, the audit
log, the BEGIN IMMEDIATE rollback boundary, idempotent schema, the resource PRIMARY KEY
backstop, and that lease_id now *groups* rows rather than being unique. These exercise
storage mechanics only — no lease decisions live here."""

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


class TestSetPersistence(StoreTestCase):
    def test_upsert_grant_set_then_get_many(self):
        self.store.upsert_grant_set([
            row(resource="a", lease_id="L", holder="seat-a"),
            row(resource="b", lease_id="L", holder="seat-a"),
        ])
        got = self.store.get_many(["a", "b", "c"])  # c is absent
        self.assertEqual(set(got.keys()), {"a", "b"})
        self.assertEqual(got["a"].lease_id, "L")
        self.assertEqual(got["b"].holder, "seat-a")

    def test_get_many_empty_returns_empty(self):
        self.assertEqual(self.store.get_many([]), {})

    def test_get_single_and_missing(self):
        self.store.upsert_grant_set([row(resource="a", lease_id="L")])
        self.assertEqual(self.store.get("a"), row(resource="a", lease_id="L"))
        self.assertIsNone(self.store.get("nope"))

    def test_get_by_lease_id_returns_full_set(self):
        self.store.upsert_grant_set([
            row(resource="a", lease_id="L"),
            row(resource="b", lease_id="L"),
            row(resource="c", lease_id="L"),
        ])
        rows = self.store.get_by_lease_id("L")
        self.assertEqual(len(rows), 3)
        self.assertEqual({r.resource for r in rows}, {"a", "b", "c"})

    def test_get_by_lease_id_absent_returns_empty(self):
        self.assertEqual(self.store.get_by_lease_id("nope"), [])

    def test_lease_id_not_unique_allows_grouping(self):
        # Several rows may share one lease_id — lease_id is no longer UNIQUE.
        self.store.upsert_grant_set([
            row(resource="a", lease_id="L"),
            row(resource="b", lease_id="L"),
        ])
        self.assertEqual(len(self.store.get_by_lease_id("L")), 2)

    def test_delete_by_lease_id_removes_whole_set(self):
        self.store.upsert_grant_set([
            row(resource="a", lease_id="L"),
            row(resource="b", lease_id="L"),
        ])
        self.store.delete_by_lease_id("L")
        self.assertEqual(self.store.get_many(["a", "b"]), {})

    def test_renew_by_lease_id_updates_all_rows(self):
        self.store.upsert_grant_set([
            row(resource="a", lease_id="L", expires_at=200.0),
            row(resource="b", lease_id="L", expires_at=200.0),
        ])
        self.store.renew_by_lease_id("L", 999.0)
        rows = self.store.get_by_lease_id("L")
        self.assertEqual({r.expires_at for r in rows}, {999.0})

    def test_upsert_replaces_row_for_same_resource(self):
        # ON CONFLICT(resource): re-granting a resource moves it to the new lease/holder.
        self.store.upsert_grant_set([row(resource="r", holder="a", lease_id="L1", expires_at=200.0)])
        self.store.upsert_grant_set([row(resource="r", holder="b", lease_id="L2", expires_at=300.0)])
        got = self.store.get("r")
        self.assertEqual((got.holder, got.lease_id, got.expires_at), ("b", "L2", 300.0))


class TestResourcePrimaryKey(StoreTestCase):
    def test_resource_pk_blocks_second_live_holder(self):
        # The DB itself forbids two rows for one resource: a raw INSERT bypassing upsert
        # must hit the PRIMARY KEY constraint, even with a distinct lease_id/holder.
        self.store.upsert_grant_set([row(resource="a", holder="h1", lease_id="L1")])
        with self.assertRaises(sqlite3.IntegrityError):
            self.store.conn.execute(
                "INSERT INTO leases(resource, holder, lease_id, granted_at, expires_at) "
                "VALUES(?,?,?,?,?)",
                ("a", "h2", "L2", 100.0, 200.0),
            )


class TestActiveFilter(StoreTestCase):
    def test_active_excludes_expired(self):
        self.store.upsert_grant_set([
            row(resource="live", lease_id="l1", expires_at=2000.0),
            row(resource="dead", lease_id="l2", expires_at=500.0),
        ])
        active = self.store.active(now=1000.0)
        self.assertEqual({a.resource for a in active}, {"live"})

    def test_active_boundary_is_expired(self):
        self.store.upsert_grant_set([row(resource="edge", lease_id="l1", expires_at=1000.0)])
        self.assertEqual(self.store.active(now=1000.0), [])  # now == expires_at -> expired
        self.assertEqual(len(self.store.active(now=999.0)), 1)


class TestTransaction(StoreTestCase):
    def test_begin_immediate_commits(self):
        with self.store.begin_immediate():
            self.store.upsert_grant_set([row(resource="r", lease_id="l1")])
        self.assertIsNotNone(self.store.get("r"))

    def test_begin_immediate_rolls_back_on_error(self):
        with self.assertRaises(RuntimeError):
            with self.store.begin_immediate():
                self.store.upsert_grant_set([row(resource="r", lease_id="l1")])
                raise RuntimeError("boom")
        # The write inside the aborted transaction must not have persisted.
        self.assertIsNone(self.store.get("r"))


class TestAudit(StoreTestCase):
    def test_append_audit_roundtrip(self):
        self.store.append_audit(1.0, "claim", "r", "seat-a", "lid-1")
        self.store.append_audit(2.0, "expire", "r", "seat-a", None)
        rows = self.store.conn.execute(
            "SELECT ts, event, resource, holder, lease_id FROM audit ORDER BY ts"
        ).fetchall()
        self.assertEqual(
            [tuple(x) for x in rows],
            [(1.0, "claim", "r", "seat-a", "lid-1"), (2.0, "expire", "r", "seat-a", None)],
        )


class TestSchema(StoreTestCase):
    def test_schema_idempotent(self):
        # Re-opening the same db must not raise (CREATE TABLE/INDEX IF NOT EXISTS).
        second = Store(self.db_path)
        second.close()


if __name__ == "__main__":
    unittest.main()
