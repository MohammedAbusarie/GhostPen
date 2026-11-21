"""AES-256-GCM encrypted credential vault for provider accounts (SPEC-00 §10)."""

from __future__ import annotations

import base64
import binascii
import contextlib
import hashlib
import json
import os
import secrets
from collections.abc import Callable, Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

from aesp.core.context import Clock, SystemClock
from aesp.core.db import Database
from aesp.core.errors import AespError, ErrorCode, NotFoundError, ValidationError
from aesp.core.ids import new_id

KeyProvider = Callable[[], bytes]

_HKDF_SALT = b"aesp.secrets.vault.v1"
_HKDF_INFO = b"aesp-master-key-aes256gcm"
_PRIMARY_FIELDS = ("api_key", "token", "secret", "password", "key", "client_secret")


def derive_master_key(raw: str | bytes) -> bytes:
    """Derive a 32-byte AES-256 key from a base64 key or raw passphrase using HKDF-SHA256.

    If ``raw`` is already 32 raw bytes, or a valid base64 string encoding 32 bytes, those 32 bytes
    are used directly; otherwise HKDF-SHA256 derives 32 bytes deterministically.

    Failure modes:
        Raises :class:`AespError` with ``E_AUTH`` if ``raw`` is empty.
    """
    if isinstance(raw, bytes):
        if not raw:
            raise AespError(ErrorCode.E_AUTH, "Master key cannot be empty")
        if len(raw) == 32:
            return raw
        material = raw
    else:
        stripped = raw.strip()
        if not stripped:
            raise AespError(ErrorCode.E_AUTH, "Master key cannot be empty")
        try:
            decoded = base64.b64decode(stripped, validate=True)
            if len(decoded) == 32:
                return decoded
        except (binascii.Error, ValueError):
            pass
        material = stripped.encode("utf-8")

    hkdf = HKDF(
        algorithm=hashes.SHA256(),
        length=32,
        salt=_HKDF_SALT,
        info=_HKDF_INFO,
    )
    return hkdf.derive(material)


def key_fingerprint(key: bytes) -> str:
    """Return the first 8 hex characters of ``sha256(key)``.

    Failure modes:
        Pure function; does not raise.
    """
    return hashlib.sha256(key).hexdigest()[:8]


def default_key_provider(
    *,
    env: Mapping[str, str] | None = None,
    key_file: Path | None = None,
) -> bytes:
    """Load or create the master key from ``AESP_MASTER_KEY`` or ``$DSH_HOME/aesp/master.key``.

    Never prints or logs the key material.

    Failure modes:
        Raises :class:`AespError` with ``E_AUTH`` if the environment variable or key file is invalid.
    """
    environ = env if env is not None else os.environ
    env_val = environ.get("AESP_MASTER_KEY")
    if env_val is not None and env_val.strip():
        return derive_master_key(env_val)

    if key_file is None:
        dsh_home = environ.get("DSH_HOME")
        base_dir = Path(dsh_home) if dsh_home else (Path.home() / ".dsh")
        key_file = base_dir / "aesp" / "master.key"

    if key_file.exists():
        content = key_file.read_text(encoding="utf-8").strip()
        return derive_master_key(content)

    key_file.parent.mkdir(parents=True, exist_ok=True)
    raw_key = secrets.token_bytes(32)
    b64_key = base64.b64encode(raw_key).decode("ascii")
    key_file.write_text(b64_key, encoding="utf-8")
    with contextlib.suppress(OSError):
        os.chmod(key_file, 0o600)
    return raw_key


def _format_iso(dt: datetime) -> str:
    utc_dt = dt.astimezone(UTC) if dt.tzinfo is not None else dt.replace(tzinfo=UTC)
    return utc_dt.strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


def _compute_hint(secret: Mapping[str, Any]) -> str:
    primary_val: str | None = None
    for field_name in _PRIMARY_FIELDS:
        if field_name in secret and secret[field_name] is not None:
            primary_val = str(secret[field_name])
            break
    if primary_val is None and secret:
        first_val = next(iter(secret.values()))
        primary_val = "" if first_val is None else str(first_val)
    if not primary_val:
        return ""
    return primary_val[-4:]


class SecretVault:
    """AES-256-GCM encrypted credential store backed by the ``credentials`` table (SPEC-00 §10).

    Stores ciphertext and 12-byte nonce in separate BLOB columns alongside an 8-hex-character
    ``key_fingerprint`` (first 8 hex of ``sha256(key)``) so a mismatched master key raises a
    clear ``E_AUTH`` error rather than crashing.

    Failure modes:
        - :class:`AespError` (``E_AUTH``) when the current master key does not match the stored
          ``key_fingerprint`` or when AES-GCM authentication tag verification fails.
        - :class:`NotFoundError` (``E_NOT_FOUND``) when a ``crd_id`` is not found.
        - :class:`ValidationError` (``E_VALIDATION``) when storing an empty or non-dict secret.
    """

    def __init__(
        self,
        db: Database,
        key_provider: KeyProvider | bytes | str | None = None,
        clock: Clock | None = None,
    ) -> None:
        self.db = db
        self.clock: Clock = clock or SystemClock()
        if key_provider is None:
            self._key_provider: KeyProvider = default_key_provider
        elif isinstance(key_provider, (bytes, str)):
            derived = derive_master_key(key_provider)
            self._key_provider = lambda: derived
        else:
            self._key_provider = key_provider
        self._known_secrets: set[str] = set()

    def _get_key(self) -> tuple[bytes, str]:
        raw = self._key_provider()
        key = derive_master_key(raw)
        return key, key_fingerprint(key)

    def _track_secret_values(self, secret: Mapping[str, Any]) -> None:
        for val in secret.values():
            if isinstance(val, str) and len(val) >= 4:
                self._known_secrets.add(val)

    def put(self, provider_id: str, label: str, secret: Mapping[str, Any]) -> str:
        """Encrypt and persist ``secret`` for ``provider_id``, returning the new ``crd_<ULID>`` id.

        Failure modes:
            - Raises :class:`ValidationError` (``E_VALIDATION``) if ``secret`` is not a non-empty mapping.
            - Raises :class:`AespError` (``E_AUTH``) if the master key cannot be resolved.
        """
        if not isinstance(secret, Mapping) or not secret:
            raise ValidationError(
                "Secret payload must be a non-empty dictionary",
                issues=[{"field": "secret", "message": "must be a non-empty mapping"}],
            )
        key, fp = self._get_key()
        nonce = os.urandom(12)
        plaintext = json.dumps(dict(secret), sort_keys=True, ensure_ascii=False).encode("utf-8")
        aad = f"{provider_id}:{label}".encode()
        ciphertext = AESGCM(key).encrypt(nonce, plaintext, aad)
        crd_id = new_id("credential")
        hint_val = _compute_hint(secret)
        now_iso = _format_iso(self.clock.now())

        self.db.execute(
            """
            INSERT INTO credentials(
                id, provider_id, label, ciphertext, nonce,
                key_fingerprint, hint, created_at, rotated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, NULL)
            """,
            (
                crd_id,
                provider_id,
                label,
                ciphertext,
                nonce,
                fp,
                hint_val,
                now_iso,
            ),
        )
        self._track_secret_values(secret)
        return crd_id

    def get(self, crd_id: str) -> dict[str, Any]:
        """Decrypt and return the secret dictionary for ``crd_id``.

        Failure modes:
            - Raises :class:`NotFoundError` (``E_NOT_FOUND``) if ``crd_id`` does not exist.
            - Raises :class:`AespError` (``E_AUTH``) with message
              ``"credential undecryptable with the current master key"`` if the key fingerprint
              differs or AES-GCM authentication fails.
        """
        row = self.db.one(
            "SELECT id, provider_id, label, ciphertext, nonce, key_fingerprint "
            "FROM credentials WHERE id = ?",
            (crd_id,),
        )
        if row is None:
            raise NotFoundError("credential", crd_id)

        key, fp = self._get_key()
        stored_fp = str(row["key_fingerprint"])
        if stored_fp != fp:
            raise AespError(
                ErrorCode.E_AUTH,
                "credential undecryptable with the current master key",
                retryable=False,
                details={
                    "credential_id": crd_id,
                    "expected_fingerprint": stored_fp,
                    "actual_fingerprint": fp,
                },
            )

        aad = f"{row['provider_id']}:{row['label']}".encode()
        try:
            plaintext = AESGCM(key).decrypt(bytes(row["nonce"]), bytes(row["ciphertext"]), aad)
        except InvalidTag as exc:
            raise AespError(
                ErrorCode.E_AUTH,
                "credential undecryptable with the current master key",
                retryable=False,
                details={"credential_id": crd_id, "reason": "invalid_tag"},
            ) from exc

        payload = json.loads(plaintext.decode("utf-8"))
        if isinstance(payload, dict):
            self._track_secret_values(payload)
            return payload
        raise AespError(
            ErrorCode.E_AUTH,
            "credential undecryptable with the current master key",
            retryable=False,
            details={"credential_id": crd_id, "reason": "corrupt_payload"},
        )

    def rotate(self, crd_id: str, new_secret: Mapping[str, Any]) -> str:
        """Re-encrypt ``crd_id`` with ``new_secret`` and a fresh nonce under the current master key.

        Failure modes:
            - Raises :class:`NotFoundError` (``E_NOT_FOUND``) if ``crd_id`` does not exist.
            - Raises :class:`ValidationError` (``E_VALIDATION``) if ``new_secret`` is empty.
        """
        if not isinstance(new_secret, Mapping) or not new_secret:
            raise ValidationError(
                "Secret payload must be a non-empty dictionary",
                issues=[{"field": "new_secret", "message": "must be a non-empty mapping"}],
            )
        row = self.db.one(
            "SELECT id, provider_id, label FROM credentials WHERE id = ?",
            (crd_id,),
        )
        if row is None:
            raise NotFoundError("credential", crd_id)

        key, fp = self._get_key()
        nonce = os.urandom(12)
        plaintext = json.dumps(dict(new_secret), sort_keys=True, ensure_ascii=False).encode("utf-8")
        aad = f"{row['provider_id']}:{row['label']}".encode()
        ciphertext = AESGCM(key).encrypt(nonce, plaintext, aad)
        hint_val = _compute_hint(new_secret)
        now_iso = _format_iso(self.clock.now())

        self.db.execute(
            """
            UPDATE credentials
            SET ciphertext = ?, nonce = ?, key_fingerprint = ?, hint = ?, rotated_at = ?
            WHERE id = ?
            """,
            (ciphertext, nonce, fp, hint_val, now_iso, crd_id),
        )
        self._track_secret_values(new_secret)
        return crd_id

    def delete(self, crd_id: str) -> None:
        """Delete credential ``crd_id`` and clear references on any linked ``accounts`` rows.

        Failure modes:
            Raises :class:`NotFoundError` (``E_NOT_FOUND``) if ``crd_id`` does not exist.
        """
        row = self.db.one("SELECT id FROM credentials WHERE id = ?", (crd_id,))
        if row is None:
            raise NotFoundError("credential", crd_id)
        with self.db.transaction():
            self.db.execute(
                "UPDATE accounts SET credential_id = NULL WHERE credential_id = ?",
                (crd_id,),
            )
            self.db.execute("DELETE FROM credentials WHERE id = ?", (crd_id,))

    def hint(self, crd_id: str) -> str:
        """Return the last 4 characters of the primary field of ``crd_id`` without exposing the secret.

        Failure modes:
            Raises :class:`NotFoundError` (``E_NOT_FOUND``) if ``crd_id`` does not exist.
        """
        row = self.db.one("SELECT hint FROM credentials WHERE id = ?", (crd_id,))
        if row is None:
            raise NotFoundError("credential", crd_id)
        return str(row["hint"] or "")

    def audit_redaction(self, text: str) -> str:
        """Return ``text`` with every known or decryptable secret value replaced by ``"***"``.

        Failure modes:
            Does not raise even if some stored credentials use a different key fingerprint;
            redacts all decryptable and previously seen secret values in descending length order.
        """
        if not text:
            return text
        rows = self.db.query("SELECT id FROM credentials")
        for r in rows:
            try:
                sec = self.get(str(r["id"]))
                self._track_secret_values(sec)
            except AespError:
                continue

        redacted = text
        for secret_val in sorted(self._known_secrets, key=len, reverse=True):
            if secret_val and secret_val in redacted:
                redacted = redacted.replace(secret_val, "***")
        return redacted
