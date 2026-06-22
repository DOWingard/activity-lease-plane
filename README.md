# Activity Lease Plane

A durable advisory-lease HTTP authority that lets a fleet of agents take short-lived leases on **sets** of shared resources, so two agents do not silently clobber the same file, module, or record.

## What it's for

Multiple agents working over one codebase or dataset each share *knowledge* but not *current intent*: two of them can independently decide to edit `src/foo.py` and overwrite each other. This service is a "who's editing what right now" signboard. Before touching a set of resources, an agent (or a proxy acting for it) claims them for a bounded time; others can see the active leases, and an enforcement layer can call a fast `check` to deny a conflicting mutation. Leases are **advisory and cooperative** — there is no OS-level file locking — so it changes nothing about how an agent reasons, only whether a collision is silent or serialized.

A lease covers an **atomic set** of resources: a claim is granted only if *every* resource in the set is free (or already held live by the same holder), and one `lease_id` covers the whole set. The claim is all-or-nothing, so there is never a partial hold.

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

The service is **loopback-open**: it has no auth and requires no secret, so there is nothing to configure before launch.

```bash
python -m lease
```

(The installed console script `lease` is equivalent to `python -m lease`.)

On startup it prints to stderr:

```
lease plane listening on http://127.0.0.1:8765
```

By default it binds the loopback host `127.0.0.1` on port `8765`. The listener is **never widened to a public interface implicitly** — the entrypoint always binds loopback. Because it is unauthenticated, do not expose it beyond loopback.

## Endpoints

Every operational endpoint is `POST` and speaks JSON; the request body must be a JSON object. `GET /` returns a machine-readable protocol document for discovery.

| Method | Path        | Purpose                                                                                       |
| ------ | ----------- | --------------------------------------------------------------------------------------------- |
| POST   | `/identity` | Mint a fresh holder id (a 32-hex token) for an agent to use as its `holder`.                   |
| POST   | `/claim`    | Take a lease on a **set** of resources for `ttl_s` seconds; granted only if the whole set is free/expired/same-holder, else conflict. |
| POST   | `/release`  | Release a lease you hold, by `lease_id` + `holder` (frees the whole set).                      |
| POST   | `/renew`    | Extend a lease you hold to a fresh deadline (slides the whole set to `now + ttl_s`).           |
| POST   | `/active`   | List all currently live leases, grouped by `lease_id`.                                         |
| POST   | `/check`    | Ask whether a single resource is blocked for a given holder (a live lease held by someone else). |
| GET    | `/`         | Return the protocol/discovery document.                                                        |

Routing responses: an unknown path returns `404 {"error": "not found"}`; any non-POST method other than `GET /` returns `405 {"error": "method not allowed"}`; a malformed JSON body, a missing/wrong-typed field, or a `resources` that is not a non-empty list of strings returns `400 {"error": "<reason>"}`. There is **no authentication and no `401`**.

### `/identity`

Self-minted, stateless identity. The agent (or its wrapper) mints one id and reuses it as `holder` for every claim/renew/release. The board keeps no registry — collision is negligible by entropy.

Request (empty object):

```json
{}
```

Response (`200`):

```json
{"identity": "9f1c2d3e4f5a6b7c8d9e0f1a2b3c4d5e"}
```

### `/claim`

Request — `resources` is a non-empty list of resource identifiers:

```json
{"resources": ["src/foo.py", "src/bar.py"], "holder": "9f1c...", "ttl_s": 600}
```

Granted response (`200`):

```json
{"granted": true, "lease_id": "1a2b...", "resources": ["src/foo.py", "src/bar.py"], "expires_at": 1600.0}
```

Conflict response (`200`) — at least one resource in the set is live-held by a different holder. Every blocker is named, and `retry_after_s` is the wait until the last blocker's deadline (the soonest the whole set could be free):

```json
{
  "granted": false,
  "conflict": true,
  "conflicts": [{"resource": "src/bar.py", "holder": "other", "expires_at": 1900.0}],
  "retry_after_s": 900.0
}
```

On a conflict, back off `min(retry_after_s, cap) + jitter` and retry, or do other work. Do **not** pre-read `/active` to "avoid" conflicts: that is racy and unnecessary — the claim is atomic, so just claim and react to the result.

`ttl_s` is clamped to `[1, 1800]` seconds (see [Behavior & guarantees](#behavior--guarantees)).

### `/release`

Request:

```json
{"lease_id": "1a2b...", "holder": "9f1c..."}
```

Response (`200`) — `released` is `false` if the lease is absent, expired, or not yours:

```json
{"released": true}
```

### `/renew`

Request:

```json
{"lease_id": "1a2b...", "holder": "9f1c...", "ttl_s": 600}
```

Granted response (`200`) — the whole set slides to a fresh deadline (`now + ttl_s`, not additive):

```json
{"granted": true, "lease_id": "1a2b...", "expires_at": 2200.0}
```

Not-granted response (`200`) — absent, expired, or wrong holder:

```json
{"granted": false}
```

### `/active`

Request (body is an empty object):

```json
{}
```

Response (`200`) — live leases grouped by `lease_id`, each listing its resource set:

```json
{"leases": [{"lease_id": "1a2b...", "holder": "9f1c...", "resources": ["src/bar.py", "src/foo.py"], "expires_at": 1600.0}]}
```

### `/check`

Per-file enforcement check (single resource — the hot path an enforcement layer calls before each mutating action).

Request:

```json
{"resource": "src/foo.py", "holder": "other"}
```

Blocked response (`200`) — a live lease on the resource is held by a different holder; `holder` names the current holder:

```json
{"blocked": true, "holder": "9f1c..."}
```

Unblocked response (`200`) — free, expired, or held by this same holder; no `holder` key is present:

```json
{"blocked": false}
```

## Quickstart

With the service running:

```bash
BASE=http://127.0.0.1:8765

# 1. mint an identity to use as the holder
ID=$(curl -s $BASE/identity -d '{}' | jq -r .identity)

# 2. claim a set of resources for 600 seconds
curl -s $BASE/claim -H "Content-Type: application/json" \
  -d "{\"resources\": [\"src/foo.py\", \"src/bar.py\"], \"holder\": \"$ID\", \"ttl_s\": 600}"
# -> {"granted": true, "lease_id": "<id>", "resources": [...], "expires_at": <deadline>}

# 3. someone else checks one of the resources -> blocked, naming the holder
curl -s $BASE/check -H "Content-Type: application/json" \
  -d '{"resource": "src/foo.py", "holder": "someone-else"}'
# -> {"blocked": true, "holder": "<ID>"}

# 4. release the lease (use the lease_id from step 2)
curl -s $BASE/release -H "Content-Type: application/json" \
  -d "{\"lease_id\": \"<id>\", \"holder\": \"$ID\"}"
# -> {"released": true}
```

After the release, the same `/check` returns `{"blocked": false}`.

## The keeper (cooperative wrapper)

Keep-alive is **consumer-side and harness-agnostic**: the board stays a dumb HTTP authority, and a small wrapper claims the set before an agent starts and releases it on exit. The agent's own reasoning never sees the lease machinery. A minimal keeper wraps any command:

```sh
BASE=http://127.0.0.1:8765
ID=$(curl -s $BASE/identity -d '{}' | jq -r .identity)                                   # mint once
LID=$(curl -s $BASE/claim -d "{\"resources\":[\"src/foo.py\"],\"holder\":\"$ID\",\"ttl_s\":1800}" | jq -r .lease_id)
trap 'curl -s $BASE/release -d "{\"lease_id\":\"$LID\",\"holder\":\"$ID\"}"' EXIT INT TERM
your-agent-command "$@"                                                                   # the real work
```

Normal exit and most crashes free the set instantly via the trap. A hard-kill (SIGKILL / OOM / power loss) leaves the set locked for at most `ttl_s`, after which it expires on its own.

For tasks that can run **longer** than a single lease, a renewal timer should `renew` the lease before `expires_at` (each renew slides the deadline to `now + ttl_s`). Renewal belongs to a timer/daemon that holds the `lease_id` — not to the agent's reasoning, which cannot reliably track elapsed wall-time. The board needs no change for this: `renew` already exists.

## Configuration

| Variable        | Required | Default     | Meaning                                                            |
| --------------- | -------- | ----------- | ------------------------------------------------------------------ |
| `LEASE_DB_PATH` | No       | `leases.db` | Path to the SQLite database file used for durable lease storage.   |

There is no required secret. The host (`127.0.0.1`) and port (`8765`) are fixed defaults for the entrypoint and are not widened to a public interface implicitly.

## Behavior & guarantees

- **At most one live holder per resource**, enforced by the database. The `resource` column is the primary key and each grant runs inside a `BEGIN IMMEDIATE` write transaction, so concurrent claims that overlap on a resource serialize and exactly one wins — the rest receive a conflict naming the blockers.
- **Set claims are atomic and all-or-nothing.** A claim is granted only if every resource in the set is free, expired, or already held live by the same holder; otherwise nothing is written and every blocker is listed. There is never a partial hold.
- **Self-minted identity.** `POST /identity` returns a fresh random holder id; the board keeps no registry of who exists.
- **Bounded wait on conflict.** A conflict carries `retry_after_s`, the time until the last blocker's deadline, so a blocked caller can back off intelligently instead of busy-spinning.
- **Leases expire by absolute deadline.** A claim's `expires_at` is `now + ttl_s` (clamped) as a wall-clock timestamp; a lease is live strictly before that deadline. Expiry is evaluated lazily on read/claim from the stored timestamp — there is no background sweeper.
- **TTL is a clamped backstop, not a heartbeat.** `ttl_s` is clamped to `[1, 1800]` seconds (default ceiling 30 minutes). The TTL only bites on a hard-kill; the primary reclaim path is release-on-exit via the keeper. Renewal is optional and is never required of the agent.
- **Leases survive a restart.** State lives in SQLite, so a lease granted before a shutdown still blocks a different holder after the service comes back up, as long as its TTL has not elapsed.
- **Loopback by default, never public implicitly.** The listener binds `127.0.0.1`; exposing it on another interface would require an explicit non-default host, which the entrypoint does not do.
- **Self-describing.** `GET /` serves a terse, machine-readable protocol document (route table plus the conflict, keep-alive, and long-task rules) aimed at integration glue.
- **Audited.** Every claim, release, renew, and lazy expiry is recorded per resource to an audit log in the database.

## Running the tests

```bash
python -m pytest
```

(Install the test dependency first with `pip install -e '.[test]'`.)

## License

MIT — see [LICENSE](LICENSE).
