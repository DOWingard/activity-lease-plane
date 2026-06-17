"""Service-layer tests: operations end-to-end against a real temp SQLite DB, with time
and lease-id generation injected so behaviour is deterministic (no sleeps). These cover
release/expiry transitions, lazy expiry, and the audit trail."""

import tempfile
import unittest
from pathlib import Path

from lease.core import Conflict, Granted, NotHeld, Released
from lease.service import LeaseService
from lease.store import Store


class Clock:
    """A mutable wall-clock stand-in. Call it to read now; set .t to advance."""

    def __init__(self, t=1000.0):
        self.t = t

    def __call__(self):
        return self.t


class IdGen:
    """Deterministic, unique lease ids."""

    def __init__(self):
        self.n = 0

    def __call__(self):
        self.n += 1
        return f"lid-{self.n}"


class ServiceTestCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = str(Path(self._tmp.name) / "leases.db")
        self.store = Store(self.db_path)
        self.clock = Clock()
        self.ids = IdGen()
        self.svc = LeaseService(self.store, now=self.clock, new_id=self.ids)

    def tearDown(self):
        self.store.close()
        self._tmp.cleanup()

    def audit_events(self):
        return [
            (r["event"], r["resource"], r["holder"])
            for r in self.store.conn.execute(
                "SELECT event, resource, holder FROM audit ORDER BY rowid"
            ).fetchall()
        ]


class TestClaimRelease(ServiceTestCase):
    def test_claim_free_grants(self):
        result = self.svc.claim("src/foo.py", "seat-a", 600.0)
        self.assertIsInstance(result, Granted)
        self.assertEqual(result.expires_at, 1600.0)
        self.assertEqual(result.lease_id, "lid-1")

    def test_claim_held_by_other_conflicts(self):
        self.svc.claim("r", "seat-a", 600.0)
        result = self.svc.claim("r", "seat-b", 600.0)
        self.assertIsInstance(result, Conflict)
        self.assertEqual(result.holder, "seat-a")
        self.assertEqual(result.expires_at, 1600.0)

    def test_same_holder_reclaim_grants(self):
        first = self.svc.claim("r", "seat-a", 600.0)
        self.clock.t = 1200.0
        again = self.svc.claim("r", "seat-a", 600.0)
        self.assertIsInstance(again, Granted)
        self.assertEqual(again.expires_at, 1800.0)  # refreshed from the new now
        # Same resource still has exactly one row.
        self.assertEqual(len(self.store.active(self.clock.t)), 1)
        self.assertNotEqual(first.lease_id, again.lease_id)

    def test_conflict_clears_after_release(self):
        granted = self.svc.claim("r", "seat-a", 600.0)
        released = self.svc.release(granted.lease_id, "seat-a")
        self.assertIsInstance(released, Released)
        # Now a different holder can claim.
        result = self.svc.claim("r", "seat-b", 600.0)
        self.assertIsInstance(result, Granted)
        self.assertEqual(result.holder, "seat-b")

    def test_release_foreign_lease_not_held(self):
        granted = self.svc.claim("r", "seat-a", 600.0)
        result = self.svc.release(granted.lease_id, "seat-b")
        self.assertIsInstance(result, NotHeld)
        # The lease must still be in force for the real holder.
        self.assertTrue(self.svc.check("r", "seat-b"))


class TestRenew(ServiceTestCase):
    def test_renew_own_live_lease(self):
        granted = self.svc.claim("r", "seat-a", 600.0)
        self.clock.t = 1300.0
        renewed = self.svc.renew(granted.lease_id, "seat-a", 600.0)
        self.assertIsInstance(renewed, Granted)
        self.assertEqual(renewed.expires_at, 1900.0)
        # The extension must be persisted, not only reflected in the return value.
        self.assertEqual(self.store.get("r").expires_at, 1900.0)
        # And it must still be live just before the new deadline (would be dead at 1600
        # if renew failed to extend the stored row).
        self.clock.t = 1899.0
        self.assertTrue(self.svc.check("r", "seat-b"))

    def test_renew_foreign_or_expired_not_held(self):
        granted = self.svc.claim("r", "seat-a", 600.0)
        # wrong holder
        self.assertIsInstance(self.svc.renew(granted.lease_id, "seat-b", 600.0), NotHeld)
        # expired
        self.clock.t = 2000.0
        self.assertIsInstance(self.svc.renew(granted.lease_id, "seat-a", 600.0), NotHeld)
        # unknown id
        self.assertIsInstance(self.svc.renew("absent", "seat-a", 600.0), NotHeld)


class TestCheck(ServiceTestCase):
    def test_check_blocked_by_other(self):
        self.svc.claim("r", "seat-a", 600.0)
        self.assertTrue(self.svc.check("r", "seat-b"))

    def test_check_self_not_blocked(self):
        self.svc.claim("r", "seat-a", 600.0)
        self.assertFalse(self.svc.check("r", "seat-a"))

    def test_check_unblocks_after_release(self):
        granted = self.svc.claim("r", "seat-a", 600.0)
        self.assertTrue(self.svc.check("r", "seat-b"))
        self.svc.release(granted.lease_id, "seat-a")
        self.assertFalse(self.svc.check("r", "seat-b"))

    def test_check_unblocks_after_ttl(self):
        self.svc.claim("r", "seat-a", 600.0)
        self.assertTrue(self.svc.check("r", "seat-b"))
        self.clock.t = 1600.0  # exactly at expiry -> expired
        self.assertFalse(self.svc.check("r", "seat-b"))
        # Lazy expiry on check must have written an expire audit row.
        self.assertIn(("expire", "r", "seat-a"), self.audit_events())


class TestLazyExpiry(ServiceTestCase):
    def test_expired_row_reclaimable_and_audited(self):
        self.svc.claim("r", "seat-a", 600.0)  # expires at 1600
        self.clock.t = 1700.0
        result = self.svc.claim("r", "seat-b", 600.0)
        self.assertIsInstance(result, Granted)
        self.assertEqual(result.holder, "seat-b")
        events = self.audit_events()
        # The expired prior lease must be audited as expired before the new claim.
        self.assertIn(("expire", "r", "seat-a"), events)
        self.assertIn(("claim", "r", "seat-b"), events)
        self.assertLess(
            events.index(("expire", "r", "seat-a")),
            events.index(("claim", "r", "seat-b")),
        )

    def test_active_excludes_expired(self):
        self.svc.claim("live", "seat-a", 600.0)  # expires 1600
        self.svc.claim("dead", "seat-b", 100.0)  # expires 1100
        self.clock.t = 1200.0
        active = self.svc.active()
        self.assertEqual({a.resource for a in active}, {"live"})


class TestAuditTrail(ServiceTestCase):
    def test_audit_trail_records_events(self):
        granted = self.svc.claim("r", "seat-a", 600.0)
        self.svc.renew(granted.lease_id, "seat-a", 600.0)
        self.svc.release(granted.lease_id, "seat-a")
        self.assertEqual(
            self.audit_events(),
            [("claim", "r", "seat-a"), ("renew", "r", "seat-a"), ("release", "r", "seat-a")],
        )

    def test_no_audit_on_conflict(self):
        self.svc.claim("r", "seat-a", 600.0)
        self.svc.claim("r", "seat-b", 600.0)  # conflict, no state change
        events = self.audit_events()
        self.assertEqual(events, [("claim", "r", "seat-a")])

    def test_no_audit_on_failed_release(self):
        self.svc.claim("r", "seat-a", 600.0)
        self.svc.release("absent", "seat-a")  # NotHeld
        self.assertEqual(self.audit_events(), [("claim", "r", "seat-a")])


if __name__ == "__main__":
    unittest.main()
