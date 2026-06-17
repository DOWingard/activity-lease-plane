"""Use-case layer: one method per lease operation. Each method reads the current row,
asks the pure core for a decision, and applies the result inside a single BEGIN IMMEDIATE
transaction together with its audit record. Time and lease-id minting are injected so the
behaviour is deterministic and testable without sleeping.

Expiry is lazy: whenever an operation observes a row whose absolute deadline has passed,
it records an 'expire' audit event and treats the resource as free. There is no
background sweeper — expiry is evaluated only on read/claim, from the stored timestamp."""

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
    ) -> None:
        self.store = store
        self.now = now
        self.new_id = new_id

    def _audit_expired(self, row: LeaseRow, ts: float) -> None:
        """Record that a previously held lease has expired (lazy expiry)."""
        self.store.append_audit(ts, "expire", row.resource, row.holder, row.lease_id)

    def claim(self, resource: str, holder: str, ttl_s: float) -> Granted | Conflict:
        ts = self.now()
        lease_id = self.new_id()
        with self.store.begin_immediate():
            existing = self.store.get(resource)
            if existing is not None and not core.is_live(existing, ts):
                self._audit_expired(existing, ts)
            decision = core.decide_claim(existing, resource, holder, ttl_s, lease_id, ts)
            if isinstance(decision, Granted):
                self.store.upsert_grant(
                    LeaseRow(
                        resource=resource,
                        holder=holder,
                        lease_id=lease_id,
                        granted_at=ts,
                        expires_at=decision.expires_at,
                    )
                )
                self.store.append_audit(ts, "claim", resource, holder, lease_id)
            return decision

    def release(self, lease_id: str, holder: str) -> Released | NotHeld:
        ts = self.now()
        with self.store.begin_immediate():
            existing = self.store.get_by_lease_id(lease_id)
            decision = core.decide_release(existing, lease_id, holder, ts)
            if isinstance(decision, Released):
                self.store.delete(existing.resource)
                self.store.append_audit(ts, "release", existing.resource, holder, lease_id)
            return decision

    def renew(self, lease_id: str, holder: str, ttl_s: float) -> Granted | NotHeld:
        ts = self.now()
        with self.store.begin_immediate():
            existing = self.store.get_by_lease_id(lease_id)
            decision = core.decide_renew(existing, lease_id, holder, ttl_s, ts)
            if isinstance(decision, Granted):
                self.store.upsert_grant(
                    LeaseRow(
                        resource=existing.resource,
                        holder=holder,
                        lease_id=lease_id,
                        granted_at=existing.granted_at,
                        expires_at=decision.expires_at,
                    )
                )
                self.store.append_audit(ts, "renew", existing.resource, holder, lease_id)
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
