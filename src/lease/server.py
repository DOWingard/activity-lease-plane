"""HTTP shell: bind loopback, parse and validate JSON, route to the service, and serialize
the documented response shapes. The shell holds no lease logic of its own — it translates
between HTTP and the service layer. `main` opens the store, binds, and serves.

The service is loopback-open: there is no auth, so there is no required secret and nothing
to fail fast on at startup. The listener binds 127.0.0.1 by default and is never widened
implicitly: binding a public interface requires passing an explicit non-default host, which
the entrypoint does not do.

`GET /` serves a terse, machine-readable PROTOCOL document aimed at the integration glue
(the keeper that wraps an agent), never at an agent's own reasoning."""

import json
import os
import sys
from collections.abc import Mapping, Sequence
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from lease.core import MAX_TTL_S, MIN_TTL_S, Conflict, Granted, Released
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


def _require_resources(body: Mapping) -> list[str]:
    """resources must be a non-empty list of strings — the atomic set to lease."""
    resources = body.get("resources")
    if (
        not isinstance(resources, list)
        or not resources
        or not all(isinstance(r, str) for r in resources)
    ):
        raise _BadRequest("resources must be a non-empty list of strings")
    return resources


def build_handler(service: LeaseService) -> type[BaseHTTPRequestHandler]:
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
            # Discovery: GET / serves the PROTOCOL doc; any other GET is 405.
            if self.path.split("?", 1)[0] == "/":
                self._send(200, PROTOCOL)
            else:
                self._send(405, {"error": "method not allowed"})

        def _method_not_allowed(self):  # PUT/DELETE/PATCH are never supported.
            self._send(405, {"error": "method not allowed"})

        do_PUT = _method_not_allowed
        do_DELETE = _method_not_allowed
        do_PATCH = _method_not_allowed

        def do_POST(self):  # noqa: N802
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


def _identity(service: LeaseService, body: Mapping):
    return 200, {"identity": service.mint_identity()}


def _claim(service: LeaseService, body: Mapping):
    resources = _require_resources(body)
    holder = _require(body, "holder", (str,))
    ttl_s = _require(body, "ttl_s", (int, float))
    result = service.claim(resources, holder, float(ttl_s))
    if isinstance(result, Granted):
        return 200, {
            "granted": True,
            "lease_id": result.lease_id,
            "resources": list(result.resources),
            "expires_at": result.expires_at,
        }
    assert isinstance(result, Conflict)
    return 200, {
        "granted": False,
        "conflict": True,
        "conflicts": [
            {"resource": b.resource, "holder": b.holder, "expires_at": b.expires_at}
            for b in result.conflicts
        ],
        "retry_after_s": result.retry_after_s,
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
    # Group the live rows back into their sets by lease_id; resources sorted for a stable
    # response. All rows of a lease share holder and deadline.
    by_lease: dict[str, dict] = {}
    for r in service.active():
        entry = by_lease.get(r.lease_id)
        if entry is None:
            entry = {
                "lease_id": r.lease_id,
                "holder": r.holder,
                "resources": [],
                "expires_at": r.expires_at,
            }
            by_lease[r.lease_id] = entry
        entry["resources"].append(r.resource)
    for entry in by_lease.values():
        entry["resources"].sort()
    return 200, {"leases": list(by_lease.values())}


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
    "/identity": _identity,
    "/claim": _claim,
    "/release": _release,
    "/renew": _renew,
    "/active": _active,
    "/check": _check,
}

# Terse, machine-readable discovery doc served at GET /. Aimed at the integration glue
# (the keeper), never an agent's own reasoning. It must agree with README and the contract
# of record; keep it operational, not prose.
PROTOCOL = {
    "service": "activity-lease-plane",
    "protocol_version": 2,
    "auth": "none (loopback)",
    "model": (
        "Advisory leases over named resources. A claim grants an atomic SET of resources "
        "under one lease_id; at most one live holder per resource (DB-enforced). Consult "
        "check before a mutating action — the plane is cooperative, it does not lock the OS."
    ),
    "identity": (
        "POST /identity returns a fresh holder id (32 hex). Mint once per agent and reuse "
        "it as `holder` for claim/renew/release. No registration; the board tracks nothing."
    ),
    "routes": {
        "POST /identity": {"in": {}, "out": {"identity": "<hex>"}},
        "POST /claim": {
            "in": {"resources": ["<str>"], "holder": "<str>", "ttl_s": "<number>"},
            "out_granted": {
                "granted": True,
                "lease_id": "<str>",
                "resources": ["<str>"],
                "expires_at": "<epoch>",
            },
            "out_conflict": {
                "granted": False,
                "conflict": True,
                "conflicts": [{"resource": "<str>", "holder": "<str>", "expires_at": "<epoch>"}],
                "retry_after_s": "<number>",
            },
        },
        "POST /renew": {
            "in": {"lease_id": "<str>", "holder": "<str>", "ttl_s": "<number>"},
            "out": {"granted": "<bool>", "lease_id": "<str>", "expires_at": "<epoch>"},
        },
        "POST /release": {"in": {"lease_id": "<str>", "holder": "<str>"}, "out": {"released": "<bool>"}},
        "POST /check": {
            "in": {"resource": "<str>", "holder": "<str>"},
            "out": {"blocked": "<bool>", "holder": "<str?>"},
        },
        "POST /active": {
            "in": {},
            "out": {
                "leases": [
                    {"lease_id": "<str>", "holder": "<str>", "resources": ["<str>"], "expires_at": "<epoch>"}
                ]
            },
        },
        "GET /": {"out": "this document"},
    },
    "on_conflict": (
        "claim returned {granted:false, conflict:true, conflicts:[...], retry_after_s}. "
        "Back off min(retry_after_s, cap)+jitter, then retry or do other work. Do not spin."
    ),
    "keep_alive": (
        "Wrap the agent process: claim the set before it starts, release on exit (trap). "
        "renew is optional, for a renewal timer. The agent's own reasoning never sees this."
    ),
    "claim_is_authoritative": (
        "claim is atomic and all-or-nothing. Do NOT pre-read /active to avoid conflicts — "
        "that is racy (a TOCTOU between your read and your write) and unnecessary: the "
        "resource primary key plus an immediate write transaction make a double-hold "
        "impossible. Just claim; on conflict, back off or do other work."
    ),
    "long_tasks": (
        "Leases are fixed-length (ttl clamped to [ttl_min_s, ttl_max_s]). If a task can "
        "exceed its lease, the lease-driver — a timer, not the agent's reasoning — must "
        "renew before expires_at. renew slides the deadline to now+ttl_s: a fresh window, "
        "not additive."
    ),
    "ttl_min_s": MIN_TTL_S,
    "ttl_max_s": MAX_TTL_S,
}


class _LeaseHTTPServer(ThreadingHTTPServer):
    # A fleet of agents may open many connections at once; a deep listen backlog keeps
    # bursts of concurrent claims from being reset before they are accepted.
    request_queue_size = 128
    daemon_threads = True
    allow_reuse_address = True


def make_server(
    service: LeaseService,
    host: str = DEFAULT_HOST,
    port: int = DEFAULT_PORT,
) -> ThreadingHTTPServer:
    return _LeaseHTTPServer((host, port), build_handler(service))


def main(
    argv: Sequence[str] | None = None,
    env: Mapping[str, str] | None = None,
) -> int:
    """Open the store, bind loopback, and serve. There is no required secret, so nothing
    fails fast at startup; LEASE_DB_PATH is an optional override with a default. The host is
    always the loopback default and is never widened to a public interface implicitly."""
    env = os.environ if env is None else env
    db_path = env.get("LEASE_DB_PATH", DEFAULT_DB_PATH)
    store = Store(db_path)
    service = LeaseService(store)
    httpd = make_server(service, host=DEFAULT_HOST, port=DEFAULT_PORT)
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
