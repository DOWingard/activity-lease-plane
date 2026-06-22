"""Service-layer tests: set operations end-to-end against a real temp SQLite DB, with time
and id generation injected so behaviour is deterministic (no sleeps). These cover atomic
set grants, set release/renew, lazy expiry over a set, the per-resource audit trail, TTL
clamping, dedup, and stateless identity minting."""

import tempfile
import unittest
from pathlib import Path

from lease.core import MAX_TTL_S, Conflict, Granted, NotHeld, Released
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


class TestClaim(ServiceTestCase):
    def test_claim_set_grants_and_persists_one_lease_id(self):
        result = self.svc.claim(["a", "b"], "seat-a", 600.0)
        self.assertIsInstance(result, Granted)
        self.assertEqual(result.resources, ("a", "b"))
        self.assertEqual(result.expires_at, 1600.0)
        rows = self.store.get_by_lease_id(result.lease_id)
        self.assertEqual(len(rows), 2)
        self.assertEqual({r.resource for r in rows}, {"a", "b"})

    def test_claim_atomic_no_partial_write_on_conflict(self):
        # b is held live by another; claiming [a, b] must conflict and write NOTHING —
        # in particular `a` must not be partially granted. This is the atomicity contract.
        self.svc.claim(["b"], "seat-x", 600.0)
        result = self.svc.claim(["a", "b"], "seat-a", 600.0)
        self.assertIsInstance(result, Conflict)
        self.assertIsNone(self.store.get("a"))

    def test_claim_conflict_surfaces_blockers_and_retry_after_s(self):
        self.svc.claim(["b"], "seat-x", 600.0)  # expires 1600
        result = self.svc.claim(["a", "b"], "seat-a", 600.0)  # now == 1000
        self.assertIsInstance(result, Conflict)
        self.assertEqual([b.resource for b in result.conflicts], ["b"])
        self.assertEqual(result.conflicts[0].holder, "seat-x")
        self.assertEqual(result.retry_after_s, 600.0)  # 1600 - 1000

    def test_same_holder_reclaim_set_refreshes(self):
        first = self.svc.claim(["a", "b"], "seat-a", 600.0)
        self.clock.t = 1200.0
        again = self.svc.claim(["a", "b"], "seat-a", 600.0)
        self.assertIsInstance(again, Granted)
        self.assertEqual(again.expires_at, 1800.0)  # refreshed from the new now
        self.assertNotEqual(first.lease_id, again.lease_id)
        live = self.store.active(self.clock.t)
        self.assertEqual({r.resource for r in live}, {"a", "b"})
        self.assertEqual({r.lease_id for r in live}, {again.lease_id})  # all on the new id

    def test_ttl_clamped_on_claim(self):
        result = self.svc.claim(["a"], "seat-a", 1e9)  # absurd ttl
        self.assertIsInstance(result, Granted)
        self.assertEqual(result.expires_at, 1000.0 + MAX_TTL_S)

    def test_claim_dedups_duplicate_resources(self):
        result = self.svc.claim(["a", "a"], "seat-a", 600.0)
        self.assertIsInstance(result, Granted)
        self.assertEqual(result.resources, ("a",))
        self.assertEqual(len(self.store.active(self.clock.t)), 1)
        self.assertEqual(self.audit_events().count(("claim", "a", "seat-a")), 1)


class TestReleaseRenew(ServiceTestCase):
    def test_release_set_frees_all(self):
        g = self.svc.claim(["a", "b"], "seat-a", 600.0)
        self.assertIsInstance(self.svc.release(g.lease_id, "seat-a"), Released)
        self.assertEqual(self.svc.active(), [])
        self.assertFalse(self.svc.check("a", "seat-b"))
        self.assertFalse(self.svc.check("b", "seat-b"))

    def test_release_foreign_not_held_rows_remain(self):
        g = self.svc.claim(["a", "b"], "seat-a", 600.0)
        self.assertIsInstance(self.svc.release(g.lease_id, "seat-b"), NotHeld)
        # The set must survive a foreign release and still block others.
        self.assertTrue(self.svc.check("a", "seat-b"))
        self.assertEqual(len(self.store.get_by_lease_id(g.lease_id)), 2)

    def test_renew_set_extends_all_persisted(self):
        g = self.svc.claim(["a", "b"], "seat-a", 600.0)  # expires 1600
        self.clock.t = 1300.0
        ren = self.svc.renew(g.lease_id, "seat-a", 600.0)
        self.assertIsInstance(ren, Granted)
        self.assertEqual(ren.expires_at, 1900.0)
        rows = self.store.get_by_lease_id(g.lease_id)
        self.assertEqual(len(rows), 2)
        self.assertEqual({r.expires_at for r in rows}, {1900.0})  # whole set extended

    def test_renew_foreign_or_expired_not_held(self):
        g = self.svc.claim(["a", "b"], "seat-a", 600.0)
        self.assertIsInstance(self.svc.renew(g.lease_id, "seat-b", 600.0), NotHeld)
        self.clock.t = 2000.0  # expired
        self.assertIsInstance(self.svc.renew(g.lease_id, "seat-a", 600.0), NotHeld)
        self.assertIsInstance(self.svc.renew("absent", "seat-a", 600.0), NotHeld)


class TestCheck(ServiceTestCase):
    def test_check_per_file_blocked_by_other(self):
        self.svc.claim(["a", "b"], "seat-a", 600.0)
        self.assertTrue(self.svc.check("a", "seat-b"))

    def test_check_self_not_blocked(self):
        self.svc.claim(["a", "b"], "seat-a", 600.0)
        self.assertFalse(self.svc.check("a", "seat-a"))


class TestLazyExpiry(ServiceTestCase):
    def test_lazy_expiry_over_set_audited_before_claim(self):
        self.svc.claim(["a", "b"], "seat-a", 600.0)  # expires 1600
        self.clock.t = 1700.0
        result = self.svc.claim(["a", "b"], "seat-b", 600.0)
        self.assertIsInstance(result, Granted)
        events = self.audit_events()
        self.assertIn(("expire", "a", "seat-a"), events)
        self.assertIn(("expire", "b", "seat-a"), events)
        self.assertIn(("claim", "a", "seat-b"), events)
        self.assertLess(
            events.index(("expire", "a", "seat-a")),
            events.index(("claim", "a", "seat-b")),
        )

    def test_active_excludes_expired(self):
        self.svc.claim(["live"], "seat-a", 600.0)  # 1600
        self.svc.claim(["dead"], "seat-b", 100.0)  # 1100
        self.clock.t = 1200.0
        self.assertEqual({a.resource for a in self.svc.active()}, {"live"})


class TestAuditTrail(ServiceTestCase):
    def test_audit_records_per_resource_claim_renew_release(self):
        g = self.svc.claim(["a", "b"], "seat-a", 600.0)
        self.svc.renew(g.lease_id, "seat-a", 600.0)
        self.svc.release(g.lease_id, "seat-a")
        events = self.audit_events()
        for event in ("claim", "renew", "release"):
            self.assertEqual(events.count((event, "a", "seat-a")), 1)
            self.assertEqual(events.count((event, "b", "seat-a")), 1)
        self.assertEqual(len(events), 6)  # 2 resources * 3 ops

    def test_no_audit_on_conflict(self):
        self.svc.claim(["a"], "seat-a", 600.0)
        self.svc.claim(["a"], "seat-b", 600.0)  # conflict on a live blocker
        self.assertEqual(self.audit_events(), [("claim", "a", "seat-a")])


class TestIdentity(ServiceTestCase):
    def test_mint_identity_uses_injected_generator(self):
        svc = LeaseService(
            self.store, now=self.clock, new_id=self.ids, new_identity=lambda: "fixed-id"
        )
        self.assertEqual(svc.mint_identity(), "fixed-id")
        # Minting is stateless: no audit row is written.
        self.assertEqual(self.audit_events(), [])

    def test_mint_identity_default_32hex_unique(self):
        svc = LeaseService(self.store)  # default CSPRNG identity generator
        a, b = svc.mint_identity(), svc.mint_identity()
        self.assertNotEqual(a, b)
        for ident in (a, b):
            self.assertEqual(len(ident), 32)
            int(ident, 16)  # valid hex or ValueError


if __name__ == "__main__":
    unittest.main()
