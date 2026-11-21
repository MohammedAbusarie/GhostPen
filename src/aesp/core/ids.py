"""Sortable identifiers (ULID-style) and their prefixes."""

from __future__ import annotations

import os
import secrets
import time

_CROCKFORD = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"
_PREFIXES = {
    "document": "doc",
    "passage": "pas",
    "segment": "seg",
    "batch": "bat",
    "item": "itm",
    "job": "job",
    "request": "req",
    "edit": "edt",
    "approval": "apr",
    "account": "acc",
    "credential": "crd",
    "provider": "prv",
    "export": "exp",
    "event": "evt",
    "mailbox": "mbx",
    "reservation": "rsv",
}


def _encode(value: int, length: int) -> str:
    out = []
    for _ in range(length):
        out.append(_CROCKFORD[value & 31])
        value >>= 5
    return "".join(reversed(out))


def ulid(timestamp_ms: int | None = None) -> str:
    """Return a 26-character Crockford-base32 ULID (48-bit ms + 80-bit randomness)."""
    ms = int(time.time() * 1000) if timestamp_ms is None else int(timestamp_ms)
    randomness = int.from_bytes(secrets.token_bytes(10), "big")
    return _encode(ms, 10) + _encode(randomness, 16)


def new_id(kind: str) -> str:
    """Return ``<prefix>_<ulid>`` for a known entity kind."""
    try:
        prefix = _PREFIXES[kind]
    except KeyError as exc:  # pragma: no cover - programming error
        raise KeyError(f"unknown id kind {kind!r}") from exc
    return f"{prefix}_{ulid()}"


def id_kind(value: str) -> str:
    """Return the entity kind for an id, or ``"unknown"``."""
    prefix = value.split("_", 1)[0]
    for kind, pre in _PREFIXES.items():
        if pre == prefix:
            return kind
    return "unknown"


def short_token(n: int = 8) -> str:
    """URL-safe random token used for delimiter salts and nonces."""
    return os.urandom(n).hex()
