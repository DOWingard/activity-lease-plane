"""HTTP-shell tests: drive a real ThreadingHTTPServer bound to an ephemeral loopback port
with urllib. Cover the set-lease JSON contract, self-minted identity, GET / discovery,
loopback binding, malformed input, and that the service is loopback-open (no auth)."""

import json
import socket
import tempfile
import threading
import unittest
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from lease.server import make_server
from lease.service import LeaseService
from lease.store import Store


class Clock:
    def __init__(self, t=1000.0):
        self.t = t

    def __call__(self):
        return self.t


class IdGen:
    def __init__(self):
        self.n = 0

    def __call__(self):
        self.n += 1
        return f"lid-{self.n}"


def post(base, path, body, raw_body=None):
    """POST JSON and return (status, parsed_json_or_None). No auth header is sent — the
    service is loopback-open. Non-2xx is captured, not raised."""
    data = raw_body if raw_body is not None else json.dumps(body).encode()
    req = Request(base + path, data=data, method="POST")
    req.add_header("Content-Type", "application/json")
    try:
        with urlopen(req, timeout=5) as resp:
            payload = resp.read()
            return resp.status, (json.loads(payload) if payload else None)
    except HTTPError as e:
        payload = e.read()
        try:
            parsed = json.loads(payload) if payload else None
        except json.JSONDecodeError:
            parsed = None
        return e.code, parsed


def get(base, path):
    """GET and return the status (no body parsing needed for the GET cases under test)."""
    req = Request(base + path, method="GET")
    try:
        with urlopen(req, timeout=5) as resp:
            return resp.status, (json.loads(resp.read()) if resp.length != 0 else None)
    except HTTPError as e:
        return e.code, None


class ServerTestCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        db_path = str(Path(self._tmp.name) / "leases.db")
        self.store = Store(db_path)
        self.clock = Clock()
        # new_id injected (deterministic lease ids); new_identity left as the default
        # CSPRNG so /identity returns real unique hex.
        svc = LeaseService(self.store, now=self.clock, new_id=IdGen())
        self.httpd = make_server(svc, host="127.0.0.1", port=0)
        self.thread = threading.Thread(
            target=lambda: self.httpd.serve_forever(poll_interval=0.02), daemon=True
        )
        self.thread.start()
        host, port = self.httpd.server_address[0], self.httpd.server_address[1]
        self.base = f"http://{host}:{port}"

    def tearDown(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        self.thread.join(timeout=5)
        self.store.close()
        self._tmp.cleanup()


class TestClaimContract(ServerTestCase):
    def test_claim_set_grant_json(self):
        status, body = post(
            self.base, "/claim", {"resources": ["a", "b"], "holder": "seat-a", "ttl_s": 600}
        )
        self.assertEqual(status, 200)
        self.assertEqual(body["granted"], True)
        self.assertEqual(body["lease_id"], "lid-1")
        self.assertEqual(body["resources"], ["a", "b"])
        self.assertEqual(body["expires_at"], 1600.0)

    def test_claim_set_conflict_json(self):
        post(self.base, "/claim", {"resources": ["b"], "holder": "seat-x", "ttl_s": 600})
        status, body = post(
            self.base, "/claim", {"resources": ["a", "b"], "holder": "seat-a", "ttl_s": 600}
        )
        self.assertEqual(status, 200)
        self.assertEqual(body["granted"], False)
        self.assertEqual(body["conflict"], True)
        self.assertEqual(
            body["conflicts"], [{"resource": "b", "holder": "seat-x", "expires_at": 1600.0}]
        )
        self.assertEqual(body["retry_after_s"], 600.0)  # 1600 - 1000


class TestIdentity(ServerTestCase):
    def test_identity_route_mints_unique_hex(self):
        _, b1 = post(self.base, "/identity", {})
        _, b2 = post(self.base, "/identity", {})
        self.assertNotEqual(b1["identity"], b2["identity"])
        for ident in (b1["identity"], b2["identity"]):
            self.assertEqual(len(ident), 32)
            int(ident, 16)  # valid hex or ValueError


class TestDiscovery(ServerTestCase):
    def test_get_root_returns_protocol(self):
        status, doc = get(self.base, "/")
        self.assertEqual(status, 200)
        # The discovery doc must carry the route table and the anti-footgun rules as a
        # machine-readable contract for the integration glue.
        for key in ("routes", "on_conflict", "keep_alive", "claim_is_authoritative", "long_tasks"):
            self.assertIn(key, doc)

    def test_non_root_get_405(self):
        status, _ = get(self.base, "/active")
        self.assertEqual(status, 405)


class TestRouting(ServerTestCase):
    def test_unknown_route_404(self):
        status, _ = post(self.base, "/nope", {})
        self.assertEqual(status, 404)

    def test_claim_works_without_auth_header(self):
        # No Authorization header is ever sent: a claim must still be granted (loopback-open).
        status, body = post(
            self.base, "/claim", {"resources": ["a"], "holder": "seat-a", "ttl_s": 600}
        )
        self.assertEqual(status, 200)
        self.assertEqual(body["granted"], True)


class TestFullFlow(ServerTestCase):
    def test_full_flow_release_renew_active_check(self):
        _, grant = post(
            self.base, "/claim", {"resources": ["a", "b"], "holder": "seat-a", "ttl_s": 600}
        )
        lid = grant["lease_id"]

        _, chk = post(self.base, "/check", {"resource": "a", "holder": "seat-b"})
        self.assertEqual(chk["blocked"], True)
        self.assertEqual(chk["holder"], "seat-a")

        _, ren = post(self.base, "/renew", {"lease_id": lid, "holder": "seat-a", "ttl_s": 600})
        self.assertEqual(ren["granted"], True)

        _, rel = post(self.base, "/release", {"lease_id": lid, "holder": "seat-a"})
        self.assertEqual(rel["released"], True)

        _, chk2 = post(self.base, "/check", {"resource": "a", "holder": "seat-b"})
        self.assertEqual(chk2["blocked"], False)
        self.assertNotIn("holder", chk2)

    def test_active_groups_set_by_lease(self):
        post(self.base, "/claim", {"resources": ["a", "b"], "holder": "seat-a", "ttl_s": 600})
        post(self.base, "/claim", {"resources": ["c"], "holder": "seat-b", "ttl_s": 600})
        status, act = post(self.base, "/active", {})
        self.assertEqual(status, 200)
        self.assertEqual(len(act["leases"]), 2)
        by_holder = {lease["holder"]: lease for lease in act["leases"]}
        self.assertEqual(sorted(by_holder["seat-a"]["resources"]), ["a", "b"])
        self.assertEqual(by_holder["seat-b"]["resources"], ["c"])
        self.assertEqual(by_holder["seat-a"]["expires_at"], 1600.0)
        self.assertEqual(by_holder["seat-a"]["lease_id"], "lid-1")

    def test_release_unknown_returns_not_released(self):
        status, body = post(self.base, "/release", {"lease_id": "absent", "holder": "seat-a"})
        self.assertEqual(status, 200)
        self.assertEqual(body["released"], False)

    def test_renew_unknown_returns_not_granted(self):
        status, body = post(
            self.base, "/renew", {"lease_id": "absent", "holder": "seat-a", "ttl_s": 600}
        )
        self.assertEqual(status, 200)
        self.assertEqual(body["granted"], False)


class TestMalformed(ServerTestCase):
    def test_bad_json_400(self):
        status, _ = post(self.base, "/claim", None, raw_body=b"{not json")
        self.assertEqual(status, 400)

    def test_resources_not_list_400(self):
        status, _ = post(
            self.base, "/claim", {"resources": "a", "holder": "seat-a", "ttl_s": 600}
        )
        self.assertEqual(status, 400)
        self.assertIsNone(self.store.get("a"))

    def test_empty_resources_400(self):
        status, _ = post(
            self.base, "/claim", {"resources": [], "holder": "seat-a", "ttl_s": 600}
        )
        self.assertEqual(status, 400)

    def test_resources_non_str_element_400(self):
        status, _ = post(
            self.base, "/claim", {"resources": ["a", 3], "holder": "seat-a", "ttl_s": 600}
        )
        self.assertEqual(status, 400)

    def test_missing_field_400(self):
        status, _ = post(self.base, "/claim", {"resources": ["a"]})  # no holder/ttl_s
        self.assertEqual(status, 400)


class TestBinding(unittest.TestCase):
    def _service(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        store = Store(str(Path(tmp.name) / "leases.db"))
        self.addCleanup(store.close)
        return LeaseService(store, now=Clock(), new_id=IdGen())

    def test_binds_loopback_by_default(self):
        httpd = make_server(self._service(), port=0)  # only the port overridden
        self.addCleanup(httpd.server_close)
        self.assertEqual(httpd.server_address[0], "127.0.0.1")

    def test_does_not_bind_public_interface(self):
        httpd = make_server(self._service(), port=0)
        self.addCleanup(httpd.server_close)
        bound_host = httpd.server_address[0]
        self.assertTrue(bound_host.startswith("127."), f"expected loopback, got {bound_host!r}")
        self.assertNotIn(bound_host, ("0.0.0.0", "", "::"))
        # The bound socket must actually be reachable on loopback (the bind is real).
        port = httpd.server_address[1]
        thread = threading.Thread(
            target=lambda: httpd.serve_forever(poll_interval=0.02), daemon=True
        )
        thread.start()
        self.addCleanup(lambda: (httpd.shutdown(), thread.join(timeout=5)))
        probe = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        probe.settimeout(2.0)
        try:
            probe.connect(("127.0.0.1", port))  # must succeed: bound to loopback
        finally:
            probe.close()


if __name__ == "__main__":
    unittest.main()
