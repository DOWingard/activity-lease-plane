"""Pure decision-logic tests. No I/O, no real clock: time is a plain float argument.
A lease is now an atomic *set* of resources; the core takes a snapshot and returns a
tagged decision over the whole set."""

import unittest

from lease.core import (
    MAX_TTL_S,
    MIN_TTL_S,
    Blocker,
    Conflict,
    Granted,
    LeaseRow,
    NotHeld,
    Released,
    clamp_ttl_s,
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


class TestClampTtl(unittest.TestCase):
    def test_clamp_ttl_floor_and_ceiling(self):
        self.assertEqual(clamp_ttl_s(0.5), MIN_TTL_S)  # below floor -> floor
        self.assertEqual(clamp_ttl_s(1e9), MAX_TTL_S)  # above ceiling -> ceiling
        self.assertEqual(clamp_ttl_s(600.0), 600.0)  # in-band -> unchanged

    def test_new_expires_at_clamps(self):
        # An absurd ttl cannot produce an absurd deadline: it is clamped at this one point.
        self.assertEqual(new_expires_at(1000.0, 1e9), 1000.0 + MAX_TTL_S)
        self.assertEqual(new_expires_at(1000.0, 0.0), 1000.0 + MIN_TTL_S)
        self.assertEqual(new_expires_at(1000.0, 600.0), 1600.0)  # in-band unchanged


class TestIsLive(unittest.TestCase):
    def test_live_strictly_before_deadline(self):
        r = row(expires_at=200.0)
        self.assertTrue(is_live(r, now=199.999))
        self.assertFalse(is_live(r, now=200.0))  # now >= expires_at is expired
        self.assertFalse(is_live(r, now=200.001))


class TestDecideClaim(unittest.TestCase):
    def test_claim_all_free_grants(self):
        result = decide_claim(
            existing={}, resources=["a", "b"], holder="h",
            ttl_s=600.0, lease_id="lid", now=1000.0,
        )
        self.assertIsInstance(result, Granted)
        self.assertEqual(result.lease_id, "lid")
        self.assertEqual(result.resources, ("a", "b"))  # order preserved
        self.assertEqual(result.holder, "h")
        self.assertEqual(result.expires_at, 1600.0)

    def test_claim_partial_conflict_lists_blocker(self):
        # Only `b` is taken (by another, live); the conflict names exactly that blocker.
        existing = {"b": row(resource="b", holder="other", lease_id="L0", expires_at=2000.0)}
        result = decide_claim(
            existing=existing, resources=["a", "b"], holder="h",
            ttl_s=600.0, lease_id="lid", now=1000.0,
        )
        self.assertIsInstance(result, Conflict)
        self.assertEqual(len(result.conflicts), 1)
        blk = result.conflicts[0]
        self.assertEqual(blk, Blocker(resource="b", holder="other", expires_at=2000.0))

    def test_claim_is_conflict_when_any_blocked(self):
        # A single live foreign holder anywhere in the set blocks the whole claim.
        existing = {"a": row(resource="a", holder="x", lease_id="La", expires_at=2000.0)}
        result = decide_claim(
            existing=existing, resources=["a", "b", "c"], holder="h",
            ttl_s=600.0, lease_id="lid", now=1000.0,
        )
        self.assertIsInstance(result, Conflict)
        self.assertNotIsInstance(result, Granted)

    def test_retry_after_is_max_over_blockers(self):
        # You need the whole set free, so the *last*-expiring blocker bounds the retry.
        existing = {
            "a": row(resource="a", holder="x", lease_id="La", expires_at=2000.0),
            "b": row(resource="b", holder="y", lease_id="Lb", expires_at=2500.0),
        }
        result = decide_claim(
            existing=existing, resources=["a", "b"], holder="h",
            ttl_s=600.0, lease_id="lid", now=1000.0,
        )
        self.assertIsInstance(result, Conflict)
        self.assertEqual(len(result.conflicts), 2)
        self.assertEqual(result.retry_after_s, 1500.0)  # max(2000,2500) - 1000

    def test_same_holder_reclaim_not_conflict(self):
        existing = {
            "a": row(resource="a", holder="h", lease_id="L0", expires_at=2000.0),
            "b": row(resource="b", holder="h", lease_id="L0", expires_at=2000.0),
        }
        result = decide_claim(
            existing=existing, resources=["a", "b"], holder="h",
            ttl_s=600.0, lease_id="lid", now=1000.0,
        )
        self.assertIsInstance(result, Granted)
        self.assertEqual(result.resources, ("a", "b"))
        self.assertEqual(result.expires_at, 1600.0)  # fresh deadline

    def test_claim_over_expired_grants(self):
        # An expired foreign row is as good as free.
        existing = {"a": row(resource="a", holder="other", lease_id="L0", expires_at=500.0)}
        result = decide_claim(
            existing=existing, resources=["a"], holder="h",
            ttl_s=600.0, lease_id="lid", now=1000.0,
        )
        self.assertIsInstance(result, Granted)
        self.assertEqual(result.holder, "h")
        self.assertEqual(result.expires_at, 1600.0)


class TestDecideRenew(unittest.TestCase):
    def test_renew_set_owner_live_grants(self):
        rows = [
            row(resource="a", holder="h", lease_id="L", expires_at=2000.0),
            row(resource="b", holder="h", lease_id="L", expires_at=2000.0),
        ]
        result = decide_renew(rows, holder="h", ttl_s=600.0, now=1000.0)
        self.assertIsInstance(result, Granted)
        self.assertEqual(result.lease_id, "L")
        self.assertEqual(set(result.resources), {"a", "b"})
        self.assertEqual(result.expires_at, 1600.0)  # extended over the whole set

    def test_renew_foreign_expired_empty_not_held(self):
        live = [row(resource="a", holder="h", lease_id="L", expires_at=2000.0)]
        self.assertIsInstance(decide_renew(live, holder="other", ttl_s=600.0, now=1000.0), NotHeld)
        expired = [row(resource="a", holder="h", lease_id="L", expires_at=500.0)]
        self.assertIsInstance(decide_renew(expired, holder="h", ttl_s=600.0, now=1000.0), NotHeld)
        self.assertIsInstance(decide_renew([], holder="h", ttl_s=600.0, now=1000.0), NotHeld)


class TestDecideRelease(unittest.TestCase):
    def test_release_set_owner_releases(self):
        rows = [
            row(resource="a", holder="h", lease_id="L", expires_at=2000.0),
            row(resource="b", holder="h", lease_id="L", expires_at=2000.0),
        ]
        self.assertIsInstance(decide_release(rows, holder="h", now=1000.0), Released)

    def test_release_foreign_or_expired_not_held(self):
        live = [row(resource="a", holder="h", lease_id="L", expires_at=2000.0)]
        self.assertIsInstance(decide_release(live, holder="other", now=1000.0), NotHeld)
        expired = [row(resource="a", holder="h", lease_id="L", expires_at=500.0)]
        self.assertIsInstance(decide_release(expired, holder="h", now=1000.0), NotHeld)
        self.assertIsInstance(decide_release([], holder="h", now=1000.0), NotHeld)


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
