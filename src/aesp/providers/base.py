"""Base provider protocol, adapter context, and helper base class (SPEC-00 §3)."""

from __future__ import annotations

import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Any, Protocol, runtime_checkable

import httpx

from aesp.core.context import Clock, SystemClock
from aesp.core.models import (
    ConfigIssue,
    ProviderCapabilities,
    ProviderHealth,
    ProviderRecord,
    RefineRequest,
    RefineResponse,
    UsageEstimate,
)

CredentialResolver = Callable[[str], dict[str, Any]]
HttpClientFactory = Callable[[], httpx.AsyncClient]

_SECRET_HEADER_RE = re.compile(r"(key|token|secret|password|authorization)", re.IGNORECASE)


def redact_headers(headers: Mapping[str, Any]) -> dict[str, str]:
    """Return a copy of headers with sensitive values replaced by ``***``.

    Failure modes:
        Pure function; does not raise.
    """
    out: dict[str, str] = {}
    for k, v in headers.items():
        if _SECRET_HEADER_RE.search(str(k)):
            out[str(k)] = "***"
        else:
            out[str(k)] = str(v)
    return out


def _default_http_client_factory() -> httpx.AsyncClient:
    return httpx.AsyncClient()


def _default_credential_resolver(credential_id: str) -> dict[str, Any]:
    return {}


@dataclass(slots=True)
class AdapterContext:
    """Dependencies injected into provider adapters at instantiation time.

    ``db`` and ``vault`` are optional because a pure request/response adapter needs neither; an
    adapter that manages a bank of provider accounts (session cookies, rotating identities) uses
    both and must fail with ``E_UNSUPPORTED_CAPABILITY`` when they are absent.

    Failure modes:
        Callables invoked by adapters may raise :class:`aesp.core.errors.AespError`.
    """

    credential_resolver: CredentialResolver = _default_credential_resolver
    http_client_factory: HttpClientFactory = _default_http_client_factory
    clock: Clock = field(default_factory=SystemClock)
    env: Mapping[str, str] | None = None
    db: Any = None
    vault: Any = None
    #: Optional egress router (``aesp.net.egress``). Adapters that hit a per-IP cap use it to
    #: lease a different egress endpoint per attempt; ``None`` means "use the machine's own line".
    egress: Any = None


@runtime_checkable
class RefinementProvider(Protocol):
    """Uniform protocol implemented by every provider adapter (SPEC-00 §3).

    Failure modes:
        Implementations raise :class:`aesp.core.errors.AespError` subclasses on runtime errors.
    """

    id: str
    version: str

    def capabilities(self) -> ProviderCapabilities: ...

    def validate_config(self, cfg: Mapping[str, Any]) -> list[ConfigIssue]: ...

    async def refine(self, request: RefineRequest) -> RefineResponse: ...

    def estimate(self, request: RefineRequest) -> UsageEstimate: ...

    async def health(self) -> ProviderHealth: ...


class BaseProvider:
    """Helper base class providing default ``estimate()`` and ``health()`` implementations.

    Failure modes:
        Subclasses raise :class:`aesp.core.errors.AespError` on provider failures.
    """

    def __init__(
        self,
        record: ProviderRecord,
        context: AdapterContext | None = None,
    ) -> None:
        self.record = record
        self.id = record.id
        self.version = record.version
        self.context = context or AdapterContext()

    @property
    def config(self) -> dict[str, Any]:
        return self.record.config

    def capabilities(self) -> ProviderCapabilities:
        """Return the configured :class:`ProviderCapabilities` for this provider.

        Failure modes:
            Does not raise; returns validated capabilities from the provider record.
        """
        return self.record.capabilities

    def validate_config(self, cfg: Mapping[str, Any]) -> list[ConfigIssue]:
        """Validate adapter-specific configuration dictionary.

        Failure modes:
            Never raises; returns a list of :class:`ConfigIssue` objects.
        """
        return []

    def estimate(self, request: RefineRequest) -> UsageEstimate:
        """Compute an upfront usage and cost estimate before spending quota (SPEC-00 §4.5).

        Failure modes:
            Does not raise; falls back to character-based token heuristic.
        """
        total_words = 0
        total_chars = 0
        for item in request.items:
            words = len(item.text.split())
            total_words += words
            total_chars += len(item.text)
        if request.instructions:
            total_chars += len(request.instructions)
        est_tokens = max(total_words, int(round(total_chars / 4.2))) if total_chars > 0 else 0

        caps = self.capabilities()
        pricing = caps.pricing
        if pricing.unit == "words":
            units = float(total_words)
        elif pricing.unit == "tokens":
            units = float(est_tokens)
        elif pricing.unit == "characters":
            units = float(total_chars)
        else:
            units = 1.0 if request.items else 0.0

        raw_cost = units * pricing.per_unit
        cost = max(pricing.min_charge, raw_cost) if units > 0 else 0.0
        return UsageEstimate(
            words=total_words,
            tokens=est_tokens,
            units=units,
            cost=round(cost, 8),
            currency=pricing.currency,
            unknown=False,
            basis=f"pricing.unit={pricing.unit}",
        )

    async def health(self) -> ProviderHealth:
        """Return the adapter's health status.

        Failure modes:
            Does not raise; catches internal probe errors and returns ``ProviderHealth(ok=False)``.
        """
        return ProviderHealth(
            ok=self.record.enabled,
            latency_ms=0.0,
            checked_at=self.context.clock.now(),
            detail="ok" if self.record.enabled else "disabled",
        )
