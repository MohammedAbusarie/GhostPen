"""Provider plugin registry, protocol, and built-in adapters (SPEC-00 §3)."""

from __future__ import annotations

from aesp.providers.base import (
    AdapterContext,
    BaseProvider,
    CredentialResolver,
    HttpClientFactory,
    RefinementProvider,
    redact_headers,
)
from aesp.providers.builtin import (
    HttpJsonProvider,
    MockProvider,
    OpenAICompatibleProvider,
    apply_strategy,
    resolve_json_path,
)
from aesp.providers.registry import AdapterFactory, ProviderRegistry

__all__ = [
    "AdapterContext",
    "AdapterFactory",
    "BaseProvider",
    "CredentialResolver",
    "HttpClientFactory",
    "HttpJsonProvider",
    "MockProvider",
    "OpenAICompatibleProvider",
    "ProviderRegistry",
    "RefinementProvider",
    "apply_strategy",
    "redact_headers",
    "resolve_json_path",
]
