"""Pure lease-decision logic: given a stored row and the current time, decide the
outcome of an operation. No I/O, no clock of its own — the caller supplies `now` and
any freshly minted `lease_id`. Keeping this layer pure lets every branch be unit-tested
without a database or sleeping."""

from dataclasses import dataclass


@dataclass(frozen=True)
class LeaseRow:
    """A stored lease as the pure core sees it. No sqlite types cross this boundary."""

    resource: str
    holder: str
    lease_id: str
    granted_at: float  # epoch seconds
    expires_at: float  # epoch seconds, absolute


@dataclass(frozen=True)
class Granted:
    lease_id: str
    resource: str
    holder: str
    expires_at: float


@dataclass(frozen=True)
class Conflict:
    resource: str
    holder: str  # the holder currently holding the live lease
    expires_at: float


@dataclass(frozen=True)
class Released:
    pass


@dataclass(frozen=True)
class NotHeld:
    """release/renew of a lease_id that is absent, expired, or not yours."""

    pass


def is_live(row: LeaseRow, now: float) -> bool:
    """True iff the lease has not expired at `now`. A lease is live strictly before its
    deadline; at or past `expires_at` it is expired (now >= expires_at -> dead)."""
    return now < row.expires_at


def new_expires_at(now: float, ttl_s: float) -> float:
    """The single place that turns a TTL into an absolute wall-clock deadline."""
    return now + ttl_s


def decide_claim(
    existing: LeaseRow | None,
    resource: str,
    holder: str,
    ttl_s: float,
    lease_id: str,
    now: float,
) -> Granted | Conflict:
    """Free, expired, or same-holder reclaim -> Granted with a fresh deadline.
    Live and held by a different holder -> Conflict naming the current holder."""
    if existing is not None and is_live(existing, now) and existing.holder != holder:
        return Conflict(
            resource=existing.resource,
            holder=existing.holder,
            expires_at=existing.expires_at,
        )
    return Granted(
        lease_id=lease_id,
        resource=resource,
        holder=holder,
        expires_at=new_expires_at(now, ttl_s),
    )


def decide_renew(
    existing: LeaseRow | None,
    lease_id: str,
    holder: str,
    ttl_s: float,
    now: float,
) -> Granted | NotHeld:
    """A live row matching both lease_id and holder extends to a new deadline.
    Anything else (absent, expired, wrong holder, wrong id) -> NotHeld."""
    if (
        existing is not None
        and is_live(existing, now)
        and existing.lease_id == lease_id
        and existing.holder == holder
    ):
        return Granted(
            lease_id=existing.lease_id,
            resource=existing.resource,
            holder=existing.holder,
            expires_at=new_expires_at(now, ttl_s),
        )
    return NotHeld()


def decide_release(
    existing: LeaseRow | None,
    lease_id: str,
    holder: str,
    now: float,
) -> Released | NotHeld:
    """A row matching both lease_id and holder is released. Otherwise NotHeld.
    Expired rows release as NotHeld; they no longer belong to anyone."""
    if (
        existing is not None
        and is_live(existing, now)
        and existing.lease_id == lease_id
        and existing.holder == holder
    ):
        return Released()
    return NotHeld()


def decide_check(
    existing: LeaseRow | None,
    resource: str,
    holder: str,
    now: float,
) -> bool:
    """Blocked iff a live lease on `resource` is held by a different holder."""
    return (
        existing is not None
        and is_live(existing, now)
        and existing.holder != holder
    )
