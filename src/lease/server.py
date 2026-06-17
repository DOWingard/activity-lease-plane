"""HTTP shell: bind loopback, gate on a bearer token, parse and validate JSON, route to
the service, and serialize the documented response shapes. The shell holds no lease logic
of its own — it translates between HTTP and the service layer. `main` performs fail-fast
startup: load secrets from the environment, open the store, bind, and serve.

The listener binds 127.0.0.1 by default and is never widened implicitly: binding a public
interface requires passing an explicit non-default host, which the MVP entrypoint does not
do."""

import json
import os
import sys
from collections.abc import Mapping, Sequence
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from lease.auth import load_tokens, seat_for_token
from lease.core import Conflict, Granted, Released
from lease.service import LeaseService
from lease.store import Store

DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8765
DEFAULT_DB_PATH = "leases.db"


class _BadRequest(Exception):
    """Raised when a request body is missing required fields or is the wrong shape."""


def _require(body: Mapping, key: str, types: tuple[type, ...]):
    if key not in body or not isinstance(body[key], types):
        raise _BadRequest(f"missing or invalid field: {key}")
    return body[key]


def build_handler(
    service: LeaseService, tokens: Mapping[str, str]
) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        # Silence the default stderr request logging in tests/production.
        def log_message(self, *args):
            return

        def _send(self, status: int, payload: dict | None) -> None:
            data = b"" if payload is None else json.dumps(payload).encode()
            self.send_response(status)
            if data:
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            if data:
                self.wfile.write(data)

        def _authed(self) -> bool:
            header = self.headers.get("Authorization", "")
            presented = None
            if header.startswith("Bearer "):
                presented = header[len("Bearer ") :]
            return seat_for_token(tokens, presented) is not None

        def _read_json(self) -> dict:
            length = int(self.headers.get("Content-Length", 0) or 0)
            raw = self.rfile.read(length) if length else b""
            try:
                body = json.loads(raw) if raw else {}
            except json.JSONDecodeError as exc:
                raise _BadRequest("malformed JSON body") from exc
            if not isinstance(body, dict):
                raise _BadRequest("body must be a JSON object")
            return body

        def do_GET(self):  # noqa: N802 (BaseHTTPRequestHandler dispatch name)
            # Only POST is supported; report 405 without consulting auth/routes.
            self._send(405, {"error": "method not allowed"})

        do_PUT = do_GET
        do_DELETE = do_GET
        do_PATCH = do_GET

        def do_POST(self):  # noqa: N802
            if not self._authed():
                self._send(401, {"error": "unauthorized"})
                return
            route = self.path.split("?", 1)[0]
            handler = _ROUTES.get(route)
            if handler is None:
                self._send(404, {"error": "not found"})
                return
            try:
                body = self._read_json()
                status, payload = handler(service, body)
            except _BadRequest as exc:
                self._send(400, {"error": str(exc)})
                return
            self._send(status, payload)

    return Handler


def _claim(service: LeaseService, body: Mapping):
    resource = _require(body, "resource", (str,))
    holder = _require(body, "holder", (str,))
    ttl_s = _require(body, "ttl_s", (int, float))
    result = service.claim(resource, holder, float(ttl_s))
    if isinstance(result, Granted):
        return 200, {"granted": True, "lease_id": result.lease_id, "expires_at": result.expires_at}
    assert isinstance(result, Conflict)
    return 200, {
        "granted": False,
        "conflict": True,
        "holder": result.holder,
        "expires_at": result.expires_at,
    }


def _release(service: LeaseService, body: Mapping):
    lease_id = _require(body, "lease_id", (str,))
    holder = _require(body, "holder", (str,))
    result = service.release(lease_id, holder)
    return 200, {"released": isinstance(result, Released)}


def _renew(service: LeaseService, body: Mapping):
    lease_id = _require(body, "lease_id", (str,))
    holder = _require(body, "holder", (str,))
    ttl_s = _require(body, "ttl_s", (int, float))
    result = service.renew(lease_id, holder, float(ttl_s))
    if isinstance(result, Granted):
        return 200, {"granted": True, "lease_id": result.lease_id, "expires_at": result.expires_at}
    return 200, {"granted": False}


def _active(service: LeaseService, body: Mapping):
    leases = [
        {"resource": r.resource, "holder": r.holder, "expires_at": r.expires_at}
        for r in service.active()
    ]
    return 200, {"leases": leases}


def _check(service: LeaseService, body: Mapping):
    resource = _require(body, "resource", (str,))
    holder = _require(body, "holder", (str,))
    blocked = service.check(resource, holder)
    payload = {"blocked": blocked}
    if blocked:
        current = service.store.get(resource)
        if current is not None:
            payload["holder"] = current.holder
    return 200, payload


_ROUTES = {
    "/claim": _claim,
    "/release": _release,
    "/renew": _renew,
    "/active": _active,
    "/check": _check,
}


class _LeaseHTTPServer(ThreadingHTTPServer):
    # A fleet of agents may open many connections at once; a deep listen backlog keeps
    # bursts of concurrent claims from being reset before they are accepted.
    request_queue_size = 128
    daemon_threads = True
    allow_reuse_address = True


def make_server(
    service: LeaseService,
    tokens: Mapping[str, str],
    host: str = DEFAULT_HOST,
    port: int = DEFAULT_PORT,
) -> ThreadingHTTPServer:
    return _LeaseHTTPServer((host, port), build_handler(service, tokens))


def main(
    argv: Sequence[str] | None = None,
    env: Mapping[str, str] | None = None,
) -> int:
    """Fail-fast startup: load required secrets, open the store, bind loopback, serve.

    Returns nonzero (and binds nothing) when a required secret is missing. LEASE_DB_PATH
    is an optional override with a default; only the required LEASE_TOKENS aborts startup."""
    env = os.environ if env is None else env
    try:
        tokens = load_tokens(env)
    except RuntimeError as exc:
        print(f"startup aborted: {exc}", file=sys.stderr)
        return 1

    db_path = env.get("LEASE_DB_PATH", DEFAULT_DB_PATH)
    store = Store(db_path)
    service = LeaseService(store)
    httpd = make_server(service, tokens, host=DEFAULT_HOST, port=DEFAULT_PORT)
    host, port = httpd.server_address[0], httpd.server_address[1]
    print(f"lease plane listening on http://{host}:{port}", file=sys.stderr)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        httpd.server_close()
        store.close()
    return 0
