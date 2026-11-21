"""Encode/decode the request envelope used by the humanizer web app.

Recovered from the shipped client bundle (module id 352759), verbatim shape:

    function xor(bytes, s) {
      const key = "sw_r3sp0ns3_k3y_2024!xQ9" + s;
      const out = new Uint8Array(bytes.length);
      for (let i = 0; i < bytes.length; i++) out[i] = bytes[i] ^ key.charCodeAt(i % key.length);
      return out;
    }
    decodePayload(e) -> JSON.parse(utf8(xor(b64decode(e.d), e.s)))
    encodePayload(obj) -> {
      s: Date.now().toString(36) + Math.random().toString(36).slice(2, 6),
      d: b64(xor(utf8(JSON.stringify(obj)), "sw_r3sp0ns3_k3y_2024!xQ9" + s)),
    }

That is not encryption: it is a fixed-key XOR obfuscation with a per-request nonce. It only stops
naive scraping, and it is exactly the kind of thing that changes when the vendor ships a new
client. Hence: keep the key, the field names and the nonce policy in *config*, and detect drift
instead of crashing (see ``EnvelopeCodec.detect``).
"""

from __future__ import annotations

import base64
import json
import random
import string
import time
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

DEFAULT_KEY = "sw_r3sp0ns3_k3y_2024!xQ9"
DEFAULT_DATA_FIELD = "d"
DEFAULT_NONCE_FIELD = "s"


class EnvelopeError(ValueError):
    """Raised when a payload cannot be encoded or decoded with the current contract."""


@dataclass(slots=True)
class EnvelopeCodec:
    """XOR+base64 envelope with a per-request nonce (config-driven, drift-detecting)."""

    key_prefix: str = DEFAULT_KEY
    data_field: str = DEFAULT_DATA_FIELD
    nonce_field: str = DEFAULT_NONCE_FIELD
    nonce_length: int = 4

    # -- primitives --------------------------------------------------------------
    def _xor(self, data: bytes, nonce: str) -> bytes:
        key = (self.key_prefix + nonce).encode("utf-8")
        return bytes(b ^ key[i % len(key)] for i, b in enumerate(data))

    def new_nonce(self) -> str:
        """``Date.now().toString(36) + random base36`` — the shape the client sends."""
        stamp = _base36(int(time.time() * 1000))
        tail = "".join(random.choices(string.ascii_lowercase + string.digits, k=self.nonce_length))
        return f"{stamp}{tail}"

    # -- public API --------------------------------------------------------------
    def encode(self, obj: Mapping[str, Any], nonce: str | None = None) -> dict[str, str]:
        """Return ``{"d": base64, "s": nonce}`` for ``obj``."""
        token = nonce or self.new_nonce()
        raw = json.dumps(obj, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
        return {self.data_field: base64.b64encode(self._xor(raw, token)).decode("ascii"), self.nonce_field: token}

    def decode(self, payload: Mapping[str, Any]) -> Any:
        """Decode a ``{"d","s"}`` envelope back into JSON."""
        try:
            data = payload[self.data_field]
            nonce = payload[self.nonce_field]
        except (KeyError, TypeError) as exc:
            raise EnvelopeError(f"missing envelope field (expected {self.data_field}/{self.nonce_field})") from exc
        try:
            raw = base64.b64decode(str(data), validate=True)
        except Exception as exc:  # noqa: BLE001 - any base64 failure is the same signal
            raise EnvelopeError("payload is not valid base64") from exc
        plain = self._xor(raw, str(nonce))
        if not plain:
            raise EnvelopeError("empty payload")
        try:
            return json.loads(plain.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise EnvelopeError("payload decoded to non-JSON (key or nonce changed?)") from exc

    # -- drift detection ---------------------------------------------------------
    def detect(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        """Report whether ``payload`` still matches the known contract.

        Returns ``{"ok": bool, "schema": "envelope"|"plain_json"|"unknown", "detail": str}``.
        A provider that silently switches to plain JSON, or rotates the key prefix, shows up here
        as a schema event instead of an exception deep in the pipeline.
        """
        if not isinstance(payload, Mapping):
            return {"ok": False, "schema": "unknown", "detail": f"payload is {type(payload).__name__}"}
        if self.data_field in payload and self.nonce_field in payload:
            try:
                decoded = self.decode(payload)
            except EnvelopeError as exc:
                return {"ok": False, "schema": "envelope", "detail": str(exc)}
            return {"ok": True, "schema": "envelope", "detail": f"decoded {type(decoded).__name__}"}
        if any(k in payload for k in ("sentences", "humanized", "text", "data")):
            return {"ok": True, "schema": "plain_json", "detail": "vendor answered unencoded"}
        return {"ok": False, "schema": "unknown", "detail": f"keys={sorted(map(str, payload))[:8]}"}


def _base36(value: int) -> str:
    digits = "0123456789abcdefghijklmnopqrstuvwxyz"
    if value == 0:
        return "0"
    out = []
    while value:
        value, rem = divmod(value, 36)
        out.append(digits[rem])
    return "".join(reversed(out))
