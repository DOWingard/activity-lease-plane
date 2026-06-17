"""Cross-cutting guarantees exercised against the fully assembled system: exactly one
grant under concurrent claims (through the real HTTP server), and lease durability across
a service restart (through a real on-disk database)."""

import json
import tempfile
import threading
import unittest
import urllib.request
from pathlib import Path

from lease.server import make_server
from lease.service import LeaseService
from lease.store import Store

TOKENS = {f"tok-{i}": f"seat-{i}" for i in range(64)}
FIXED_NOW = 1_000_000.0


class SeqIds:
    """Thread-safe unique id generator so concurrent claims get distinct lease ids."""

    def __init__(self):
        self._lock = threading.Lock()
        self._n = 0

    def __call__(self):
        with self._lock:
            self._n += 1
            return f"lid-{self._n}"


def post_claim(base, resource, holder, token, ttl_s=3600):
    body = json.dumps({"resource": resource, "holder": holder, "ttl_s": ttl_s}).encode()
    req = urllib.request.Request(base + "/claim", data=body, method="POST")
    req.add_header("Content-Type", "application/json")
    req.add_header("Authorization", f"Bearer {token}")
    with urllib.request.urlopen(req, timeout=10) as resp:
        return json.loads(resp.read())


class TestConcurrency(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = str(Path(self._tmp.name) / "leases.db")
        self.store = Store(self.db_path)
        # Fixed clock so every concurrent claim is unambiguously within TTL; the only
        # thing under test is the at-most-one-grant invariant, not expiry timing.
        svc = LeaseService(self.store, now=lambda: FIXED_NOW, new_id=SeqIds())
        self.httpd = make_server(svc, TOKENS, host="127.0.0.1", port=0)
        self.thread = threading.Thread(
            target=lambda: self.httpd.serve_forever(poll_interval=0.02), daemon=True
        )
        self.thread.start()
        h, p = self.httpd.server_address[0], self.httpd.server_address[1]
        self.base = f"http://{h}:{p}"

    def tearDown(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        self.thread.join(timeout=5)
        self.store.close()
        self._tmp.cleanup()

    def test_concurrent_claims_single_grant(self):
        n = 32
        barrier = threading.Barrier(n)
        results = [None] * n
        errors = [None] * n

        def worker(i):
            # Release all threads simultaneously to maximise contention on one resource.
            barrier.wait()
            try:
                results[i] = post_claim(self.base, "src/shared.py", f"seat-{i}", f"tok-{i}")
            except Exception as exc:  # capture so a dropped/errored request fails the test
                errors[i] = repr(exc)

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(n)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=15)

        # Every claim must get a clean answer: contention must serialize, not error out
        # (e.g. "database is locked") or drop the connection.
        self.assertEqual(
            [e for e in errors if e], [], f"some claims errored under contention: {errors}"
        )
        self.assertTrue(all(r is not None for r in results))

        granted = [r for r in results if r and r.get("granted") is True]
        conflicted = [r for r in results if r and r.get("granted") is False]
        self.assertEqual(len(granted), 1, f"expected exactly one grant, got {len(granted)}")
        self.assertEqual(len(conflicted), n - 1)

        # The DB itself must hold exactly one live row for the resource.
        live = self.store.active(FIXED_NOW)
        rows_for_resource = [r for r in live if r.resource == "src/shared.py"]
        self.assertEqual(len(rows_for_resource), 1)

        # Every conflict must name the single winning holder.
        winner = granted[0]["lease_id"]
        winning_holder = rows_for_resource[0].holder
        for c in conflicted:
            self.assertEqual(c["holder"], winning_holder)
        self.assertEqual(rows_for_resource[0].lease_id, winner)


class TestDurability(unittest.TestCase):
    def test_lease_survives_restart(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        db_path = str(Path(tmp.name) / "leases.db")

        # Instance A grants a lease at a fixed time with a generous TTL.
        store_a = Store(db_path)
        svc_a = LeaseService(store_a, now=lambda: 1000.0, new_id=lambda: "lid-A")
        grant = svc_a.claim("src/foo.py", "seat-a", ttl_s=600.0)  # expires at 1600
        self.assertEqual(grant.expires_at, 1600.0)
        store_a.close()  # simulate a full service shutdown

        # Instance B opens the same on-disk DB at a later (but pre-expiry) time.
        store_b = Store(db_path)
        self.addCleanup(store_b.close)
        svc_b = LeaseService(store_b, now=lambda: 1300.0)  # still < 1600
        # A different holder must still be blocked, proving the lease persisted.
        self.assertTrue(svc_b.check("src/foo.py", "seat-b"))
        # And a competing claim must conflict, naming the original holder.
        from lease.core import Conflict

        result = svc_b.claim("src/foo.py", "seat-b", ttl_s=600.0)
        self.assertIsInstance(result, Conflict)
        self.assertEqual(result.holder, "seat-a")
        self.assertEqual(result.expires_at, 1600.0)

    def test_lease_does_not_survive_past_ttl_after_restart(self):
        # Companion to the durability test: after restart but *past* TTL, the lease is
        # free again — proving expiry is computed from the stored absolute deadline.
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        db_path = str(Path(tmp.name) / "leases.db")

        store_a = Store(db_path)
        svc_a = LeaseService(store_a, now=lambda: 1000.0, new_id=lambda: "lid-A")
        svc_a.claim("src/foo.py", "seat-a", ttl_s=600.0)  # expires at 1600
        store_a.close()

        store_b = Store(db_path)
        self.addCleanup(store_b.close)
        svc_b = LeaseService(store_b, now=lambda: 1700.0)  # past expiry
        self.assertFalse(svc_b.check("src/foo.py", "seat-b"))
        from lease.core import Granted

        result = svc_b.claim("src/foo.py", "seat-b", ttl_s=600.0)
        self.assertIsInstance(result, Granted)
        self.assertEqual(result.holder, "seat-b")


if __name__ == "__main__":
    unittest.main()
