"""Cross-cutting guarantees exercised against the fully assembled system: exactly one
grant when many overlapping *set* claims race through the real HTTP server, all grants when
the sets are disjoint, and set-lease durability across a service restart through a real
on-disk database. No auth — the service is loopback-open."""

import json
import tempfile
import threading
import unittest
from pathlib import Path
from urllib.request import Request, urlopen

from lease.core import Conflict, Granted
from lease.server import make_server
from lease.service import LeaseService
from lease.store import Store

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


def post_claim(base, resources, holder, ttl_s=3600):
    body = json.dumps({"resources": resources, "holder": holder, "ttl_s": ttl_s}).encode()
    req = Request(base + "/claim", data=body, method="POST")
    req.add_header("Content-Type", "application/json")
    with urlopen(req, timeout=10) as resp:
        return json.loads(resp.read())


class ServerHarness(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = str(Path(self._tmp.name) / "leases.db")
        self.store = Store(self.db_path)
        # Fixed clock so every concurrent claim is unambiguously within TTL; only the
        # at-most-one-grant invariant is under test, not expiry timing.
        svc = LeaseService(self.store, now=lambda: FIXED_NOW, new_id=SeqIds())
        self.httpd = make_server(svc, host="127.0.0.1", port=0)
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

    def _run_concurrent(self, n, resources_for):
        barrier = threading.Barrier(n)
        results = [None] * n
        errors = [None] * n

        def worker(i):
            barrier.wait()  # release all threads at once to maximise contention
            try:
                results[i] = post_claim(self.base, resources_for(i), f"seat-{i}")
            except Exception as exc:  # capture so a dropped/errored request fails the test
                errors[i] = repr(exc)

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(n)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=15)
        self.assertEqual([e for e in errors if e], [], f"claims errored under contention: {errors}")
        self.assertTrue(all(r is not None for r in results))
        return results


class TestConcurrency(ServerHarness):
    def test_concurrent_overlapping_set_claims_single_grant(self):
        # Each thread claims a set sharing one contended resource plus a private one.
        # The set claim is all-or-nothing, so only the thread that wins the shared
        # resource grants its whole set; every other thread conflicts entirely.
        n = 32
        results = self._run_concurrent(n, lambda i: ["src/shared.py", f"src/t{i}.py"])

        granted = [r for r in results if r.get("granted") is True]
        conflicted = [r for r in results if r.get("granted") is False]
        self.assertEqual(len(granted), 1, f"expected exactly one grant, got {len(granted)}")
        self.assertEqual(len(conflicted), n - 1)

        # The DB holds exactly one live row (one holder) for the shared resource.
        live = self.store.active(FIXED_NOW)
        shared_rows = [r for r in live if r.resource == "src/shared.py"]
        self.assertEqual(len(shared_rows), 1)

        winner = granted[0]
        winning_holder = shared_rows[0].holder
        self.assertEqual(winner["lease_id"], shared_rows[0].lease_id)
        self.assertIn("src/shared.py", winner["resources"])
        # Every conflict must name the shared resource, blocked by the single winner.
        for c in conflicted:
            blockers = {b["resource"]: b["holder"] for b in c["conflicts"]}
            self.assertIn("src/shared.py", blockers)
            self.assertEqual(blockers["src/shared.py"], winning_holder)

    def test_concurrent_disjoint_set_claims_all_grant(self):
        # No two sets overlap, so every claim must be granted in full.
        n = 16
        results = self._run_concurrent(n, lambda i: [f"a{i}.py", f"b{i}.py"])
        self.assertTrue(all(r.get("granted") is True for r in results))
        # Two rows per lease, n leases, all live.
        self.assertEqual(len(self.store.active(FIXED_NOW)), 2 * n)


class TestDurability(unittest.TestCase):
    def test_set_lease_survives_restart_within_ttl(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        db_path = str(Path(tmp.name) / "leases.db")

        # Instance A grants a two-resource set at a fixed time with a generous TTL.
        store_a = Store(db_path)
        svc_a = LeaseService(store_a, now=lambda: 1000.0, new_id=lambda: "lid-A")
        grant = svc_a.claim(["src/foo.py", "src/bar.py"], "seat-a", ttl_s=600.0)  # expires 1600
        self.assertIsInstance(grant, Granted)
        self.assertEqual(grant.expires_at, 1600.0)
        store_a.close()  # simulate a full service shutdown

        # Instance B opens the same on-disk DB at a later (but pre-expiry) time.
        store_b = Store(db_path)
        self.addCleanup(store_b.close)
        svc_b = LeaseService(store_b, now=lambda: 1300.0)  # still < 1600
        # Both resources of the set must still block a different holder.
        self.assertTrue(svc_b.check("src/foo.py", "seat-b"))
        self.assertTrue(svc_b.check("src/bar.py", "seat-b"))
        # A competing claim on either must conflict, naming the original holder.
        result = svc_b.claim(["src/foo.py"], "seat-b", ttl_s=600.0)
        self.assertIsInstance(result, Conflict)
        self.assertEqual(result.conflicts[0].holder, "seat-a")
        self.assertEqual(result.conflicts[0].expires_at, 1600.0)

    def test_set_lease_expires_past_ttl_after_restart(self):
        # Companion: after restart but past TTL, the whole set is free — proving expiry is
        # computed from the stored absolute deadline, not from process lifetime.
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        db_path = str(Path(tmp.name) / "leases.db")

        store_a = Store(db_path)
        svc_a = LeaseService(store_a, now=lambda: 1000.0, new_id=lambda: "lid-A")
        svc_a.claim(["src/foo.py", "src/bar.py"], "seat-a", ttl_s=600.0)  # expires 1600
        store_a.close()

        store_b = Store(db_path)
        self.addCleanup(store_b.close)
        svc_b = LeaseService(store_b, now=lambda: 1700.0)  # past expiry
        self.assertFalse(svc_b.check("src/foo.py", "seat-b"))
        result = svc_b.claim(["src/foo.py", "src/bar.py"], "seat-b", ttl_s=600.0)
        self.assertIsInstance(result, Granted)
        self.assertEqual(result.holder, "seat-b")


if __name__ == "__main__":
    unittest.main()
