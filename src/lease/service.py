"""Use-case layer: one method per lease operation over a set of resources. Each method
reads the current rows, asks the pure core for a decision, and applies the result inside a
single BEGIN IMMEDIATE transaction together with its audit records. Time, lease-id minting,
and identity minting are injected so behaviour is deterministic and testable without
sleeping.

Atomicity of a set grant comes from the store: the whole claim runs under one
BEGIN IMMEDIATE, and the decision is taken *before* any write, so a conflicting claim
writes nothing at all (no partial grant).

Expiry is lazy: whenever an operation observes a row whose absolute deadline has passed it
records an 'expire' audit event and treats the resource as free. There is no background
sweeper — expiry is evaluated only on read/claim, from the stored timestamp."""

import secrets
import time
from collections.abc import Callable

from lease import core
from lease.core import (
    Conflict,
    Granted,
    LeaseRow,
    NotHeld,
    Released,
)
from lease.store import Store


class LeaseService:
    def __init__(
        self,
        store: Store,
        now: Callable[[], float] = time.time,
        new_id: Callable[[], str] = lambda: secrets.token_hex(16),
        new_identity: Callable[[], str] = lambda: secrets.token_hex(16),
    ) -> None:
        self.store = store
        self.now = now
        self.new_id = new_id
        self.new_identity = new_identity

    def mint_identity(self) -> str:
        # Stateless by design: a fresh CSPRNG id with no registry, transaction, or audit —
        # there is no state to change. Collision is ~0 by entropy, and reuse after a holder
        # decays is harmless because a fresh mint never matches a retired id.
        return self.new_identity()

    def _audit_expired(self, row: LeaseRow, ts: float) -> None:
        """Record that a previously held lease row has expired (lazy expiry)."""
        self.store.append_audit(ts, "expire", row.resource, row.holder, row.lease_id)

    def claim(self, resources: list[str], holder: str, ttl_s: float) -> Granted | Conflict:
        ts = self.now()
        lease_id = self.new_id()
        # Order-preserving dedup: a repeated resource yields one row and one audit.
        resources = list(dict.fromkeys(resources))
        with self.store.begin_immediate():
            existing = self.store.get_many(resources)
            for res in resources:
                row = existing.get(res)
                if row is not None and not core.is_live(row, ts):
                    self._audit_expired(row, ts)
            decision = core.decide_claim(existing, resources, holder, ttl_s, lease_id, ts)
            if isinstance(decision, Granted):
                self.store.upsert_grant_set(
                    [
                        LeaseRow(
                            resource=res,
                            holder=holder,
                            lease_id=lease_id,
                            granted_at=ts,
                            expires_at=decision.expires_at,
                        )
                        for res in resources
                    ]
                )
                for res in resources:
                    self.store.append_audit(ts, "claim", res, holder, lease_id)
            return decision

    def release(self, lease_id: str, holder: str) -> Released | NotHeld:
        ts = self.now()
        with self.store.begin_immediate():
            rows = self.store.get_by_lease_id(lease_id)
            decision = core.decide_release(rows, holder, ts)
            if isinstance(decision, Released):
                self.store.delete_by_lease_id(lease_id)
                for r in rows:
                    self.store.append_audit(ts, "release", r.resource, holder, lease_id)
            return decision

    def renew(self, lease_id: str, holder: str, ttl_s: float) -> Granted | NotHeld:
        ts = self.now()
        with self.store.begin_immediate():
            rows = self.store.get_by_lease_id(lease_id)
            decision = core.decide_renew(rows, holder, ttl_s, ts)
            if isinstance(decision, Granted):
                self.store.renew_by_lease_id(lease_id, decision.expires_at)
                for r in rows:
                    self.store.append_audit(ts, "renew", r.resource, holder, lease_id)
            return decision

    def active(self) -> list[LeaseRow]:
        return self.store.active(self.now())

    def check(self, resource: str, holder: str) -> bool:
        ts = self.now()
        existing = self.store.get(resource)
        if existing is not None and not core.is_live(existing, ts):
            # Observing an expired lease on a read path records the expiry once.
            with self.store.begin_immediate():
                self._audit_expired(existing, ts)
        return core.decide_check(existing, resource, holder, ts)
