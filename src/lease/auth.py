"""Per-seat bearer auth. Tokens are read from the LEASE_TOKENS environment variable at
startup and matched in constant time. A missing or empty required secret aborts startup
rather than silently defaulting to an open service."""

import hmac
from collections.abc import Mapping

_ENV_VAR = "LEASE_TOKENS"


def load_tokens(env: Mapping[str, str]) -> dict[str, str]:
    """Parse LEASE_TOKENS ('seat1:tok1,seat2:tok2') into a {token: seat} mapping.

    Raise RuntimeError (aborting startup) if the variable is missing, empty, or yields
    no valid seat:token pairs — the service must never boot without auth configured."""
    raw = env.get(_ENV_VAR)
    if raw is None or not raw.strip():
        raise RuntimeError(
            f"{_ENV_VAR} is required but not set; refusing to start without auth tokens"
        )

    tokens: dict[str, str] = {}
    for pair in raw.split(","):
        if ":" not in pair:
            continue
        seat, token = pair.split(":", 1)
        seat = seat.strip()
        token = token.strip()
        if seat and token:
            tokens[token] = seat

    if not tokens:
        raise RuntimeError(
            f"{_ENV_VAR} contained no valid seat:token pairs; refusing to start"
        )
    return tokens


def seat_for_token(tokens: Mapping[str, str], presented: str | None) -> str | None:
    """Return the seat for a presented bearer token, or None if it matches none.

    Compares against every known token with hmac.compare_digest and never short-circuits
    on the first mismatch, so neither the comparison nor the iteration order leaks which
    token (if any) matched."""
    if not presented:
        return None
    match: str | None = None
    for token, seat in tokens.items():
        if hmac.compare_digest(token, presented):
            match = seat
    return match
