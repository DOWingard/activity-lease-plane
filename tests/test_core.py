"""Pure decision-logic tests. No I/O, no real clock: time is a plain float argument."""

import unittest

from lease.core import (
    Conflict,
    Granted,
    LeaseRow,
    NotHeld,
    Released,
    decide_check,
    decide_claim,
    decide_release,
    decide_renew,
    is_live,
    new_expires_at,
)


def row(resource="r", holder="h", lease_id="lid", granted_at=100.0, expires_at=200.0):
    return LeaseRow(
        resource=resource,
        holder=holder,
        lease_id=lease_id,
        granted_at=granted_at,
        expires_at=expires_at,
    )


class TestIsLive(unittest.TestCase):
    def test_conflict_clears_after_ttl(self):
        # is_live form: a lease is live strictly before expiry and dead at/after it.
        r = row(expires_at=200.0)
        self.assertTrue(is_live(r, now=199.999))
        self.assertFalse(is_live(r, now=200.0))  # boundary: now >= expires_at is expired
        self.assertFalse(is_live(r, now=200.001))


class TestNewExpiresAt(unittest.TestCase):
    def test_new_expires_at_is_now_plus_ttl(self):
        self.assertEqual(new_expires_at(now=1000.0, ttl_s=600.0), 1600.0)


class TestDecideClaim(unittest.TestCase):
    def test_claim_free_grants(self):
        result = decide_claim(
            existing=None,
            resource="src/foo.py",
            holder="seat-a",
            ttl_s=600.0,
            lease_id="new-lid",
            now=1000.0,
        )
        self.assertIsInstance(result, Granted)
        self.assertEqual(result.lease_id, "new-lid")
        self.assertEqual(result.resource, "src/foo.py")
        self.assertEqual(result.holder, "seat-a")
        self.assertEqual(result.expires_at, 1600.0)  # now + ttl

    def test_claim_held_by_other_conflicts(self):
        existing = row(resource="r", holder="seat-a", lease_id="old", expires_at=2000.0)
        result = decide_claim(
            existing=existing,
            resource="r",
            holder="seat-b",
            ttl_s=600.0,
            lease_id="new-lid",
            now=1000.0,
        )
        self.assertIsInstance(result, Conflict)
        self.assertEqual(result.resource, "r")
        self.assertEqual(result.holder, "seat-a")  # the *current* holder
        self.assertEqual(result.expires_at, 2000.0)

    def test_same_holder_reclaim_grants(self):
        existing = row(resource="r", holder="seat-a", lease_id="old", expires_at=2000.0)
        result = decide_claim(
            existing=existing,
            resource="r",
            holder="seat-a",
            ttl_s=600.0,
            lease_id="new-lid",
            now=1000.0,
        )
        self.assertIsInstance(result, Granted)
        self.assertEqual(result.holder, "seat-a")
        self.assertEqual(result.expires_at, 1600.0)  # refreshed deadline

    def test_claim_over_expired_grants(self):
        # An existing-but-expired row is as good as free, even for a different holder.
        existing = row(resource="r", holder="seat-a", lease_id="old", expires_at=500.0)
        result = decide_claim(
            existing=existing,
            resource="r",
            holder="seat-b",
            ttl_s=600.0,
            lease_id="new-lid",
            now=1000.0,
        )
        self.assertIsInstance(result, Granted)
        self.assertEqual(result.holder, "seat-b")
        self.assertEqual(result.expires_at, 1600.0)


class TestDecideRenew(unittest.TestCase):
    def test_renew_own_live_lease(self):
        existing = row(holder="seat-a", lease_id="lid", expires_at=2000.0)
        result = decide_renew(
            existing=existing, lease_id="lid", holder="seat-a", ttl_s=600.0, now=1000.0
        )
        self.assertIsInstance(result, Granted)
        self.assertEqual(result.lease_id, "lid")
        self.assertEqual(result.expires_at, 1600.0)  # extended

    def test_renew_foreign_or_expired_not_held(self):
        live = row(holder="seat-a", lease_id="lid", expires_at=2000.0)
        # wrong holder
        self.assertIsInstance(
            decide_renew(live, lease_id="lid", holder="seat-b", ttl_s=600.0, now=1000.0),
            NotHeld,
        )
        # wrong lease id
        self.assertIsInstance(
            decide_renew(live, lease_id="other", holder="seat-a", ttl_s=600.0, now=1000.0),
            NotHeld,
        )
        # expired (right holder + id, but dead)
        expired = row(holder="seat-a", lease_id="lid", expires_at=500.0)
        self.assertIsInstance(
            decide_renew(expired, lease_id="lid", holder="seat-a", ttl_s=600.0, now=1000.0),
            NotHeld,
        )
        # absent
        self.assertIsInstance(
            decide_renew(None, lease_id="lid", holder="seat-a", ttl_s=600.0, now=1000.0),
            NotHeld,
        )


class TestDecideRelease(unittest.TestCase):
    def test_release_own_lease(self):
        existing = row(holder="seat-a", lease_id="lid", expires_at=2000.0)
        self.assertIsInstance(
            decide_release(existing, lease_id="lid", holder="seat-a", now=1000.0),
            Released,
        )

    def test_release_foreign_or_absent_not_held(self):
        live = row(holder="seat-a", lease_id="lid", expires_at=2000.0)
        self.assertIsInstance(
            decide_release(live, lease_id="lid", holder="seat-b", now=1000.0), NotHeld
        )
        self.assertIsInstance(
            decide_release(live, lease_id="other", holder="seat-a", now=1000.0), NotHeld
        )
        self.assertIsInstance(
            decide_release(None, lease_id="lid", holder="seat-a", now=1000.0), NotHeld
        )


class TestDecideCheck(unittest.TestCase):
    def test_check_blocked_by_other(self):
        existing = row(resource="r", holder="seat-a", expires_at=2000.0)
        self.assertTrue(decide_check(existing, resource="r", holder="seat-b", now=1000.0))

    def test_check_self_not_blocked(self):
        existing = row(resource="r", holder="seat-a", expires_at=2000.0)
        self.assertFalse(decide_check(existing, resource="r", holder="seat-a", now=1000.0))

    def test_check_unheld_or_expired_not_blocked(self):
        self.assertFalse(decide_check(None, resource="r", holder="seat-b", now=1000.0))
        expired = row(resource="r", holder="seat-a", expires_at=500.0)
        self.assertFalse(decide_check(expired, resource="r", holder="seat-b", now=1000.0))


if __name__ == "__main__":
    unittest.main()
