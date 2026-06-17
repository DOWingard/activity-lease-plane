"""HTTP-shell tests: drive a real ThreadingHTTPServer bound to an ephemeral loopback
port with urllib. Cover the documented JSON contract, the auth gate, malformed input,
loopback binding, and fail-fast startup."""

import json
import socket
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path

from lease.server import main, make_server
from lease.service import LeaseService
from lease.store import Store

TOKENS = {"tok-a": "seat-a", "tok-b": "seat-b"}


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


def post(base, path, body, token="tok-a", raw_body=None):
    """POST JSON and return (status, parsed_json_or_None). Non-2xx is captured, not raised."""
    data = raw_body if raw_body is not None else json.dumps(body).encode()
    req = urllib.request.Request(base + path, data=data, method="POST")
    req.add_header("Content-Type", "application/json")
    if token is not None:
        req.add_header("Authorization", f"Bearer {token}")
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            payload = resp.read()
            return resp.status, (json.loads(payload) if payload else None)
    except urllib.error.HTTPError as e:
        payload = e.read()
        parsed = None
        try:
            parsed = json.loads(payload) if payload else None
        except json.JSONDecodeError:
            parsed = None
        return e.code, parsed


class ServerTestCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        db_path = str(Path(self._tmp.name) / "leases.db")
        self.store = Store(db_path)
        self.clock = Clock()
        svc = LeaseService(self.store, now=self.clock, new_id=IdGen())
        self.httpd = make_server(svc, TOKENS, host="127.0.0.1", port=0)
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
    def test_http_claim_returns_grant_json(self):
        status, body = post(self.base, "/claim", {"resource": "r", "holder": "seat-a", "ttl_s": 600})
        self.assertEqual(status, 200)
        self.assertEqual(body["granted"], True)
        self.assertEqual(body["lease_id"], "lid-1")
        self.assertEqual(body["expires_at"], 1600.0)

    def test_http_claim_returns_conflict_json(self):
        post(self.base, "/claim", {"resource": "r", "holder": "seat-a", "ttl_s": 600})
        status, body = post(
            self.base, "/claim", {"resource": "r", "holder": "seat-b", "ttl_s": 600}, token="tok-b"
        )
        self.assertEqual(status, 200)
        self.assertEqual(body["granted"], False)
        self.assertEqual(body["conflict"], True)
        self.assertEqual(body["holder"], "seat-a")
        self.assertEqual(body["expires_at"], 1600.0)


class TestOtherRoutes(ServerTestCase):
    def test_release_and_renew_and_active_and_check(self):
        _, grant = post(self.base, "/claim", {"resource": "r", "holder": "seat-a", "ttl_s": 600})
        lid = grant["lease_id"]

        # check by other -> blocked with holder
        status, chk = post(self.base, "/check", {"resource": "r", "holder": "seat-b"}, token="tok-b")
        self.assertEqual(status, 200)
        self.assertEqual(chk["blocked"], True)
        self.assertEqual(chk["holder"], "seat-a")

        # active lists the live lease
        status, act = post(self.base, "/active", {})
        self.assertEqual(status, 200)
        self.assertEqual(len(act["leases"]), 1)
        self.assertEqual(act["leases"][0]["resource"], "r")
        self.assertEqual(act["leases"][0]["holder"], "seat-a")

        # renew extends
        status, ren = post(self.base, "/renew", {"lease_id": lid, "holder": "seat-a", "ttl_s": 600})
        self.assertEqual(status, 200)
        self.assertEqual(ren["granted"], True)

        # release frees it
        status, rel = post(self.base, "/release", {"lease_id": lid, "holder": "seat-a"})
        self.assertEqual(status, 200)
        self.assertEqual(rel["released"], True)

        # now check by other is unblocked, no holder key
        status, chk2 = post(self.base, "/check", {"resource": "r", "holder": "seat-b"}, token="tok-b")
        self.assertEqual(chk2["blocked"], False)
        self.assertNotIn("holder", chk2)

    def test_release_unknown_returns_not_held(self):
        status, body = post(self.base, "/release", {"lease_id": "absent", "holder": "seat-a"})
        self.assertEqual(status, 200)
        self.assertEqual(body["released"], False)

    def test_renew_unknown_returns_not_granted(self):
        status, body = post(self.base, "/renew", {"lease_id": "absent", "holder": "seat-a", "ttl_s": 600})
        self.assertEqual(status, 200)
        self.assertEqual(body["granted"], False)


class TestAuthGate(ServerTestCase):
    def test_request_without_token_401(self):
        status, _ = post(self.base, "/claim", {"resource": "r", "holder": "seat-a", "ttl_s": 600}, token=None)
        self.assertEqual(status, 401)
        # No state change: the resource must remain unclaimed.
        self.assertEqual(self.store.get("r"), None)

    def test_request_bad_token_401(self):
        status, _ = post(
            self.base, "/claim", {"resource": "r", "holder": "seat-a", "ttl_s": 600}, token="wrong"
        )
        self.assertEqual(status, 401)
        self.assertEqual(self.store.get("r"), None)


class TestMalformed(ServerTestCase):
    def test_http_bad_body_400(self):
        status, _ = post(self.base, "/claim", None, raw_body=b"{not json")
        self.assertEqual(status, 400)
        self.assertEqual(self.store.get("r"), None)

    def test_missing_field_400(self):
        status, _ = post(self.base, "/claim", {"resource": "r"})  # no holder/ttl_s
        self.assertEqual(status, 400)
        self.assertEqual(self.store.get("r"), None)

    def test_unknown_route_404(self):
        status, _ = post(self.base, "/nope", {})
        self.assertEqual(status, 404)

    def test_non_post_405(self):
        req = urllib.request.Request(self.base + "/active", method="GET")
        req.add_header("Authorization", "Bearer tok-a")
        try:
            with urllib.request.urlopen(req, timeout=5) as resp:
                status = resp.status
        except urllib.error.HTTPError as e:
            status = e.code
        self.assertEqual(status, 405)


class TestBinding(unittest.TestCase):
    def _service(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        store = Store(str(Path(tmp.name) / "leases.db"))
        self.addCleanup(store.close)
        return LeaseService(store, now=Clock(), new_id=IdGen())

    def test_binds_loopback_by_default(self):
        # Override only the port (ephemeral) so this never collides with a fixed port;
        # the host must still default to loopback.
        httpd = make_server(self._service(), TOKENS, port=0)
        self.addCleanup(httpd.server_close)
        self.assertEqual(httpd.server_address[0], "127.0.0.1")

    def test_does_not_bind_public_interface(self):
        # The default bind address must be a loopback address and never the wildcard
        # 0.0.0.0 / "" that would expose the listener on every interface.
        httpd = make_server(self._service(), TOKENS, port=0)
        self.addCleanup(httpd.server_close)
        bound_host = httpd.server_address[0]
        self.assertTrue(
            bound_host.startswith("127."),
            f"expected a loopback bind, got {bound_host!r}",
        )
        self.assertNotIn(bound_host, ("0.0.0.0", "", "::"))
        # The bound socket must actually be reachable on loopback (sanity that the
        # loopback bind is real, not a no-op), and the address family is IPv4 loopback.
        port = httpd.server_address[1]
        probe = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        probe.settimeout(2.0)
        thread = threading.Thread(
            target=lambda: httpd.serve_forever(poll_interval=0.02), daemon=True
        )
        thread.start()
        self.addCleanup(lambda: (httpd.shutdown(), thread.join(timeout=5)))
        try:
            probe.connect(("127.0.0.1", port))  # must succeed: it is bound to loopback
        finally:
            probe.close()


class TestFailFastStartup(unittest.TestCase):
    def test_missing_env_secret_aborts_startup(self):
        # main() with no LEASE_TOKENS must return nonzero and never bind a socket.
        rc = main(argv=[], env={})
        self.assertNotEqual(rc, 0)


if __name__ == "__main__":
    unittest.main()
