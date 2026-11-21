"""Encrypted credential vault and key derivation utilities (SPEC-00 §10)."""

from __future__ import annotations

from aesp.secrets.vault import (
    KeyProvider,
    SecretVault,
    default_key_provider,
    derive_master_key,
    key_fingerprint,
)

__all__ = [
    "KeyProvider",
    "SecretVault",
    "default_key_provider",
    "derive_master_key",
    "key_fingerprint",
]
