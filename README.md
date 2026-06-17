# Activity Lease Plane

A durable advisory-lease HTTP authority that lets a fleet of agents take short-lived leases on shared resources, so two agents do not silently clobber the same file, module, or record.

## What it's for

Multiple agents working over one codebase or dataset each share *knowledge* but not *current intent*: two of them can independently decide to edit `src/foo.py` and overwrite each other. This service is a "who's editing what right now" signboard. Before touching a resource, an agent (or a proxy acting for it) claims it for a bounded time; others can see the active leases, and an enforcement layer can call a fast `check` to deny a conflicting mutation. Leases are **advisory and cooperative** — there is no OS-level file locking — so it changes nothing about how an agent reasons, only whether a collision is silent or serialized.

## Install

Requires **Python 3.11+**. From the project root:

```bash
pip install -e .
```

That makes the `lease` package importable and installs the `lease` console-script entry point. To install the test extra as well:

```bash
pip install -e '.[test]'
```

## Run

The service reads its bearer tokens from the environment and **fails fast at startup if they are missing** — it never boots without auth configured. Set `LEASE_TOKENS` (one or more `seat:token` pairs, comma-separated), then launch:

```bash
export LEASE_TOKENS="seat-a:tok-a,seat-b:tok-b"
python -m lease
```

(The installed console script `lease` is equivalent to `python -m lease`.)

On startup it prints to stderr:

```
lease plane listening on http://127.0.0.1:8765
```

By default it binds the loopback host `127.0.0.1` on port `8765`. The listener is **never widened to a public interface implicitly** — the MVP entrypoint always binds loopback.

## Endpoints

Every endpoint is `POST` and speaks JSON. Every request requires an `Authorization: Bearer <token>` header whose token matches one configured in `LEASE_TOKENS`. The request body must be a JSON object.

| Method | Path       | Purpose                                                                                  |
| ------ | ---------- | ---------------------------------------------------------------------------------------- |
| POST   | `/claim`   | Take a lease on a resource for `ttl_s` seconds; granted if free/expired/same-holder, else conflict. |
| POST   | `/release` | Release a lease you hold, by `lease_id` + `holder`.                                       |
| POST   | `/renew`   | Extend a lease you hold to a fresh deadline.                                              |
| POST   | `/active`  | List all currently live leases.                                                          |
| POST   | `/check`   | Ask whether a resource is blocked for a given holder (a live lease held by someone else). |

Auth and routing responses: a missing or invalid bearer token returns `401 {"error": "unauthorized"}`; an unknown path returns `404 {"error": "not found"}`; any non-POST method returns `405 {"error": "method not allowed"}`; a malformed JSON body or a missing/wrong-typed field returns `400 {"error": "<reason>"}`.

### `/claim`

Request:

```json
{"resource": "src/foo.py", "holder": "seat-a", "ttl_s": 600}
```

Granted response (`200`):

```json
{"granted": true, "lease_id": "9f1c...", "expires_at": 1600.0}
```

Conflict response (`200`) — a different holder already holds a live lease:

```json
{"granted": false, "conflict": true, "holder": "seat-a", "expires_at": 1600.0}
```

### `/release`

Request:

```json
{"lease_id": "9f1c...", "holder": "seat-a"}
```

Response (`200`) — `released` is `false` if the lease is absent, expired, or not yours:

```json
{"released": true}
```

### `/renew`

Request:

```json
{"lease_id": "9f1c...", "holder": "seat-a", "ttl_s": 600}
```

Granted response (`200`):

```json
{"granted": true, "lease_id": "9f1c...", "expires_at": 2200.0}
```

Not-granted response (`200`) — absent, expired, wrong holder, or wrong id:

```json
{"granted": false}
```

### `/active`

Request (body is an empty object):

```json
{}
```

Response (`200`):

```json
{"leases": [{"resource": "src/foo.py", "holder": "seat-a", "expires_at": 1600.0}]}
```

### `/check`

Request:

```json
{"resource": "src/foo.py", "holder": "seat-b"}
```

Blocked response (`200`) — a live lease on the resource is held by a different holder; `holder` names the current holder:

```json
{"blocked": true, "holder": "seat-a"}
```

Unblocked response (`200`) — free, expired, or held by this same holder; no `holder` key is present:

```json
{"blocked": false}
```

## Quickstart

With the service running and `LEASE_TOKENS="seat-a:tok-a,seat-b:tok-b"`:

```bash
# 1. seat-a claims src/foo.py for 600 seconds
curl -s http://127.0.0.1:8765/claim \
  -H "Authorization: Bearer tok-a" -H "Content-Type: application/json" \
  -d '{"resource": "src/foo.py", "holder": "seat-a", "ttl_s": 600}'
# -> {"granted": true, "lease_id": "<id>", "expires_at": <deadline>}

# 2. seat-b checks the same resource -> blocked, naming seat-a
curl -s http://127.0.0.1:8765/check \
  -H "Authorization: Bearer tok-b" -H "Content-Type: application/json" \
  -d '{"resource": "src/foo.py", "holder": "seat-b"}'
# -> {"blocked": true, "holder": "seat-a"}

# 3. seat-a releases it (use the lease_id from step 1)
curl -s http://127.0.0.1:8765/release \
  -H "Authorization: Bearer tok-a" -H "Content-Type: application/json" \
  -d '{"lease_id": "<id>", "holder": "seat-a"}'
# -> {"released": true}
```

After the release, the same `/check` from seat-b returns `{"blocked": false}`.

## Configuration

All secrets and overrides are read from environment variables.

| Variable        | Required | Default     | Meaning                                                                                   |
| --------------- | -------- | ----------- | ----------------------------------------------------------------------------------------- |
| `LEASE_TOKENS`  | Yes      | —           | Comma-separated `seat:token` pairs, e.g. `seat-a:tok-a,seat-b:tok-b`. Missing or empty aborts startup. |
| `LEASE_DB_PATH` | No       | `leases.db` | Path to the SQLite database file used for durable lease storage.                          |

The host (`127.0.0.1`) and port (`8765`) are fixed defaults for the entrypoint and are not widened to a public interface implicitly.

## Behavior & guarantees

- **At most one live holder per resource**, enforced by the database. The `resource` column is the primary key and each grant runs inside a `BEGIN IMMEDIATE` write transaction, so concurrent claims on one free resource serialize and exactly one wins — the rest receive a conflict naming the single winner.
- **Leases expire by absolute deadline.** A claim's `expires_at` is `now + ttl_s` as a wall-clock timestamp; a lease is live strictly before that deadline. Expiry is evaluated lazily on read/claim from the stored timestamp — there is no background sweeper.
- **Leases survive a restart.** State lives in SQLite, so a lease granted before a shutdown still blocks a different holder after the service comes back up, as long as its TTL has not elapsed.
- **Loopback by default, never public implicitly.** The listener binds `127.0.0.1`; exposing it on another interface would require an explicit non-default host, which the entrypoint does not do.
- **Fail-fast on missing secrets.** If `LEASE_TOKENS` is unset, empty, or has no valid `seat:token` pair, startup aborts with a nonzero exit code and binds nothing, rather than booting an open service.
- **Audited.** Every claim, release, renew, and lazy expiry is recorded to an audit log in the database.

## Running the tests

```bash
python -m pytest
```

(Install the test dependency first with `pip install -e '.[test]'`.)

## License

MIT — see [LICENSE](LICENSE).
