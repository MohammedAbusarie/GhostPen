"""Offline tests for SecretVault AES-256-GCM encryption, rotation, key fingerprints, and redaction (SPEC-00 §10)."""

from __future__ import annotations

import base64
from pathlib import Path

import pytest

from aesp.core.db import Database
from aesp.core.errors import AespError, ErrorCode, NotFoundError
from aesp.secrets import SecretVault, default_key_provider, derive_master_key, key_fingerprint


def test_vault_put_get_hint_rotate_delete_and_storage_invariants() -> None:
    """Plaintext never hits SQLite; nonce is stored separately; hint is last 4 chars of primary field."""
    db = Database.open(":memory:")
    master_key = derive_master_key("correct-horse-battery-staple")
    fp = key_fingerprint(master_key)
    assert len(fp) == 8

    vault = SecretVault(db=db, key_provider=lambda: master_key)
    raw_api_key = "sk_live_9876543210_XYZW"
    crd_id = vault.put(
        "official.default",
        "primary-account",
        {"api_key": raw_api_key, "org": "org_123"},
    )
    assert crd_id.startswith("crd_")
    assert vault.hint(crd_id) == "XYZW"

    # Verify DB row stores separate nonce, ciphertext, and 8-char key_fingerprint, never plaintext
    row = db.one("SELECT ciphertext, nonce, key_fingerprint, hint FROM credentials WHERE id = ?", (crd_id,))
    assert row is not None
    assert len(bytes(row["nonce"])) == 12
    assert row["key_fingerprint"] == fp
    assert row["hint"] == "XYZW"
    assert raw_api_key.encode("utf-8") not in bytes(row["ciphertext"])

    # Round-trip decryption
    recovered = vault.get(crd_id)
    assert recovered == {"api_key": raw_api_key, "org": "org_123"}

    # Rotate secret -> new nonce, new ciphertext, rotated_at timestamp populated
    old_nonce = bytes(row["nonce"])
    new_api_key = "sk_live_000011112222_ABCD"
    vault.rotate(crd_id, {"api_key": new_api_key})
    assert vault.hint(crd_id) == "ABCD"
    assert vault.get(crd_id) == {"api_key": new_api_key}

    row_after = db.one("SELECT nonce, rotated_at FROM credentials WHERE id = ?", (crd_id,))
    assert row_after is not None
    assert bytes(row_after["nonce"]) != old_nonce
    assert str(row_after["rotated_at"]).endswith("Z")

    # Audit redaction scrubs both current and rotated secret strings
    log_line = f"Calling endpoint with token={new_api_key} (previous={raw_api_key})"
    scrubbed = vault.audit_redaction(log_line)
    assert new_api_key not in scrubbed
    assert raw_api_key not in scrubbed
    assert scrubbed == "Calling endpoint with token=*** (previous=***)"

    # Delete credential removes it and unlinks any referencing account
    db.execute(
        "INSERT INTO accounts(id, provider_id, label, credential_id, created_at) VALUES (?, ?, ?, ?, ?)",
        ("acc_1", "official.default", "main", crd_id, "2026-06-01T00:00:00.000Z"),
    )
    vault.delete(crd_id)
    with pytest.raises(NotFoundError):
        vault.get(crd_id)
    acc_row = db.one("SELECT credential_id FROM accounts WHERE id = 'acc_1'")
    assert acc_row is not None and acc_row["credential_id"] is None


def test_wrong_master_key_yields_clear_e_auth_error() -> None:
    """Wrong key fingerprint or tampered ciphertext yields E_AUTH with exact clear message."""
    db = Database.open(":memory:")
    key_a = derive_master_key("master-passphrase-alpha")
    key_b = derive_master_key("master-passphrase-beta")

    vault_a = SecretVault(db=db, key_provider=lambda: key_a)
    crd_id = vault_a.put("official.default", "acct", {"token": "super_secret_token_9999"})

    vault_b = SecretVault(db=db, key_provider=lambda: key_b)
    with pytest.raises(AespError) as exc_info:
        vault_b.get(crd_id)

    assert exc_info.value.code is ErrorCode.E_AUTH
    assert "credential undecryptable with the current master key" in exc_info.value.message
    assert exc_info.value.details["expected_fingerprint"] == key_fingerprint(key_a)
    assert exc_info.value.details["actual_fingerprint"] == key_fingerprint(key_b)


def test_default_key_provider_env_and_dsh_home_keyfile(tmp_path: Path) -> None:
    """default_key_provider reads AESP_MASTER_KEY (base64 or passphrase) or creates $DSH_HOME/aesp/master.key."""
    # 1. Base64-encoded 32-byte key in AESP_MASTER_KEY
    raw_32 = b"0123456789abcdef0123456789abcdef"
    b64_str = base64.b64encode(raw_32).decode("ascii")
    k1 = default_key_provider(env={"AESP_MASTER_KEY": b64_str})
    assert k1 == raw_32

    # 2. Raw passphrase in AESP_MASTER_KEY -> HKDF-SHA256 to 32 bytes
    k2 = default_key_provider(env={"AESP_MASTER_KEY": "my-passphrase"})
    assert len(k2) == 32
    assert k2 == derive_master_key("my-passphrase")

    # 3. $DSH_HOME/aesp/master.key created on first use and reused on subsequent calls
    env_no_key = {"DSH_HOME": str(tmp_path)}
    expected_file = tmp_path / "aesp" / "master.key"
    assert not expected_file.exists()

    k_created = default_key_provider(env=env_no_key)
    assert len(k_created) == 32
    assert expected_file.exists()

    k_reloaded = default_key_provider(env=env_no_key)
    assert k_reloaded == k_created
