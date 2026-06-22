"""Pure lease-decision logic over a *set* of resources: given a snapshot of stored rows
and the current time, decide the outcome of an operation. No I/O, no clock of its own —
the caller supplies `now` and any freshly minted `lease_id`. Atomicity itself is not
decided here: it is enforced in the store (BEGIN IMMEDIATE + the resource primary key).
This layer only reasons about a snapshot, which keeps every branch unit-testable without a
database or sleeping.

A lease covers an atomic set of resources sharing one `lease_id`. Because the rows of a
set are only ever written together (granted/renewed/deleted as a unit), every row of a
given `lease_id` carries the same holder and deadline; the decision functions rely on that
invariant rather than re-checking each row against the others."""

from dataclasses import dataclass

MIN_TTL_S = 1.0
MAX_TTL_S = 1800.0  # 30 min. A generous fixed backstop, not a heartbeat clock: it only
# bites on a hard-kill, since release-on-exit is the primary reclaim path. Tunable.


@dataclass(frozen=True)
class LeaseRow:
    """A stored lease row as the pure core sees it. No sqlite types cross this boundary.
    One row per resource; rows sharing a `lease_id` form one set."""

    resource: str
    holder: str
    lease_id: str
    granted_at: float  # epoch seconds
    expires_at: float  # epoch seconds, absolute


@dataclass(frozen=True)
class Blocker:
    """A live resource in a requested set already held by a different holder."""

    resource: str
    holder: str
    expires_at: float


@dataclass(frozen=True)
class Granted:
    lease_id: str
    resources: tuple[str, ...]
    holder: str
    expires_at: float


@dataclass(frozen=True)
class Conflict:
    """At least one requested resource was live-held by another. Every such blocker is
    named; `retry_after_s` is the wait until the last blocker's deadline — the soonest the
    whole set could be free."""

    conflicts: tuple[Blocker, ...]
    retry_after_s: float


@dataclass(frozen=True)
class Released:
    pass


@dataclass(frozen=True)
class NotHeld:
    """release/renew of a lease_id whose set is absent, expired, or not yours."""

    pass


def clamp_ttl_s(ttl_s: float) -> float:
    """Bound a requested TTL to [MIN_TTL_S, MAX_TTL_S]. The single place a TTL is bounded,
    so an unsafe lease length cannot be requested through any path."""
    return max(MIN_TTL_S, min(ttl_s, MAX_TTL_S))


def new_expires_at(now: float, ttl_s: float) -> float:
    """The single place that turns a (clamped) TTL into an absolute wall-clock deadline."""
    return now + clamp_ttl_s(ttl_s)


def is_live(row: LeaseRow, now: float) -> bool:
    """True iff the lease has not expired at `now`. Live strictly before its deadline;
    at or past `expires_at` it is expired (now >= expires_at -> dead)."""
    return now < row.expires_at


def decide_claim(
    existing: dict[str, LeaseRow],
    resources: list[str],
    holder: str,
    ttl_s: float,
    lease_id: str,
    now: float,
) -> Granted | Conflict:
    """Grant the whole set, or conflict naming every blocker. A resource blocks only when
    it is live and held by a *different* holder; free, expired, and same-holder-live
    (reclaim) resources are all claimable. All-or-nothing: any blocker fails the set.

    `existing` maps resource -> its current row (present resources only). On Conflict,
    `retry_after_s = max(blocker.expires_at) - now`; positivity is guaranteed because a
    blocker is only listed while live (now < expires_at), so no `max(0, ...)` is needed."""
    blockers = [
        Blocker(resource=res, holder=row.holder, expires_at=row.expires_at)
        for res in resources
        if (row := existing.get(res)) is not None
        and is_live(row, now)
        and row.holder != holder
    ]
    if blockers:
        retry_after_s = max(b.expires_at for b in blockers) - now
        return Conflict(conflicts=tuple(blockers), retry_after_s=retry_after_s)
    return Granted(
        lease_id=lease_id,
        resources=tuple(resources),
        holder=holder,
        expires_at=new_expires_at(now, ttl_s),
    )


def decide_renew(
    rows: list[LeaseRow],
    holder: str,
    ttl_s: float,
    now: float,
) -> Granted | NotHeld:
    """Extend a whole set to a fresh deadline. Granted iff the set is non-empty, owned by
    `holder`, and still live; anything else (absent, expired, wrong holder) -> NotHeld.
    Rows of one lease share holder and deadline, so a representative row decides both."""
    if rows and rows[0].holder == holder and is_live(rows[0], now):
        return Granted(
            lease_id=rows[0].lease_id,
            resources=tuple(r.resource for r in rows),
            holder=holder,
            expires_at=new_expires_at(now, ttl_s),
        )
    return NotHeld()


def decide_release(
    rows: list[LeaseRow],
    holder: str,
    now: float,
) -> Released | NotHeld:
    """Release a whole set. Released iff the set is non-empty, owned by `holder`, and live;
    else NotHeld. Expired sets release as NotHeld — they no longer belong to anyone."""
    if rows and rows[0].holder == holder and is_live(rows[0], now):
        return Released()
    return NotHeld()


def decide_check(
    existing: LeaseRow | None,
    resource: str,
    holder: str,
    now: float,
) -> bool:
    """Per-file enforcement: blocked iff a live lease on `resource` is held by a different
    holder. A single-row lookup — the hot path is unchanged by the set model."""
    return (
        existing is not None
        and is_live(existing, now)
        and existing.holder != holder
    )
