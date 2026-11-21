"""CAPTCHA solving as a *pluggable capability*, not a hardcoded bypass.

A web-session provider cannot be driven without a Turnstile token, and the token cannot be minted
from an automated context when Cloudflare refuses the client (measured: see
docs/REVERSE-ENGINEERING.md §6). This module makes "mint me a token" an injected dependency:

* ``HttpTokenSolver``   — talks to a local solver service (e.g. cloudflare-solver) over HTTP
* ``ManualTokenProvider`` — blocks on a human paste (last resort, no automation)
* ``NullTokenProvider`` — always refuses with a precise error (default)

The seam matters: a solver service is an external capability with its own lifecycle, cost and
failure modes. Providers take a ``token_provider`` and never know which one they got.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from typing import Any, Protocol

import httpx

from aesp.core.errors import AespError, ErrorCode

TokenProvider = Callable[[str], Awaitable[str] | str]


class TokenSolver(Protocol):
    """Mints a challenge token for a target origin + site key."""

    async def solve(self, url: str, sitekey: str, *, action: str | None = None,
                    cdata: str | None = None, proxy: str | None = None) -> str: ...


@dataclass(slots=True)
class SolverConfig:
    """Configuration for a local solver service (data, not code)."""

    base_url: str = "http://127.0.0.1:407"
    solve_path: str = "/turnstile"
    health_path: str = "/health"
    timeout_s: float = 120.0
    proxy: str | None = None
    retries: int = 1
    headers: dict[str, str] = field(default_factory=lambda: {"content-type": "application/json"})


class HttpTokenSolver:
    """Client for a Turnstile solver service.

    Failure modes
    -------------
    * ``E_PROVIDER_UNAVAILABLE`` — solver unreachable or unhealthy.
    * ``E_RATE_LIMITED`` — solver reports no capacity.
    * ``E_FORBIDDEN`` — the solver itself could not pass the challenge (dedicated error, because
      retrying immediately is pointless and the caller should rotate egress or stop).
    * ``E_PROVIDER_SCHEMA`` — solver answered something that is not a token.
    """

    def __init__(
        self,
        config: SolverConfig | Mapping[str, Any] | None = None,
        *,
        client_factory: Callable[[], httpx.AsyncClient] | None = None,
    ) -> None:
        if isinstance(config, Mapping):
            config = SolverConfig(**{k: v for k, v in config.items() if k in SolverConfig.__annotations__})
        self.config = config or SolverConfig()
        self._client_factory = client_factory or (lambda: httpx.AsyncClient(follow_redirects=True))

    async def health(self) -> dict[str, Any]:
        async with self._client_factory() as client:
            try:
                resp = await client.get(f"{self.config.base_url}{self.config.health_path}", timeout=10)
            except httpx.HTTPError as exc:
                raise AespError(
                    ErrorCode.E_PROVIDER_UNAVAILABLE,
                    f"token solver unreachable: {exc}",
                    details={"base_url": self.config.base_url},
                ) from exc
            if resp.status_code != 200:
                raise AespError(
                    ErrorCode.E_PROVIDER_UNAVAILABLE,
                    f"token solver unhealthy ({resp.status_code})",
                    details={"body": resp.text[:200]},
                )
            return dict(resp.json())

    async def solve(
        self,
        url: str,
        sitekey: str,
        *,
        action: str | None = None,
        cdata: str | None = None,
        proxy: str | None = None,
    ) -> str:
        payload: dict[str, Any] = {"url": url, "sitekey": sitekey}
        if action:
            payload["action"] = action
        if cdata:
            payload["cdata"] = cdata
        chosen_proxy = proxy or self.config.proxy
        if chosen_proxy:
            payload["proxy"] = chosen_proxy

        last_error: AespError | None = None
        for attempt in range(1, max(1, self.config.retries) + 1):
            async with self._client_factory() as client:
                try:
                    resp = await client.post(
                        f"{self.config.base_url}{self.config.solve_path}",
                        json=payload,
                        timeout=self.config.timeout_s,
                        headers=self.config.headers,
                    )
                except httpx.HTTPError as exc:
                    last_error = AespError(
                        ErrorCode.E_PROVIDER_UNAVAILABLE,
                        f"token solver call failed: {exc}",
                        details={"attempt": attempt},
                    )
                    await asyncio.sleep(1.5 * attempt)
                    continue

            body: Any
            try:
                body = resp.json()
            except ValueError:
                body = {"raw": resp.text[:300]}

            token = body.get("token") if isinstance(body, Mapping) else None
            if isinstance(token, str) and len(token) > 20:
                return token

            message = str(body.get("message", "")) if isinstance(body, Mapping) else ""
            if "timeout" in message.lower() or "timed out" in message.lower():
                last_error = AespError(
                    ErrorCode.E_FORBIDDEN,
                    "solver could not pass the challenge (no token issued — egress or fingerprint refused)",
                    details={"status": resp.status_code, "solver": message, "attempt": attempt,
                             "hint": "retry from a different egress IP; the solver accepts a proxy field"},
                )
            elif resp.status_code == 429:
                last_error = AespError(
                    ErrorCode.E_RATE_LIMITED,
                    "solver has no free capacity",
                    details={"status": 429},
                    retryable=True,
                )
            else:
                last_error = AespError(
                    ErrorCode.E_PROVIDER_SCHEMA,
                    "solver answered without a usable token",
                    details={"status": resp.status_code, "body": str(body)[:300]},
                )
            await asyncio.sleep(1.5 * attempt)

        assert last_error is not None
        raise last_error


class NullTokenProvider:
    """Refuses to obtain a token; used when no solver/credential is configured."""

    async def __call__(self, action: str) -> str:
        raise AespError(
            ErrorCode.E_FORBIDDEN,
            "no CAPTCHA capability configured for this provider",
            details={"action": action, "remedy": "configure captcha.solver_url or pass session cookies"},
        )


class ManualTokenProvider:
    """Blocks until a human (or an operator tool) supplies a token."""

    def __init__(self, prompt: Callable[[str], str], *, timeout_s: float = 300.0) -> None:
        self.prompt = prompt
        self.timeout_s = timeout_s

    async def __call__(self, action: str) -> str:
        token = await asyncio.to_thread(self.prompt, action)
        if not token:
            raise AespError(ErrorCode.E_FORBIDDEN, "operator supplied no token", details={"action": action})
        return token


def solver_from_config(config: Mapping[str, Any] | None) -> HttpTokenSolver | None:
    """Build a solver client from a provider/mailbox config block, or ``None`` when unconfigured."""
    if not config:
        return None
    block = config.get("solver") if "solver" in config else config
    if not block or not block.get("base_url"):
        return None
    return HttpTokenSolver(block)


def token_provider_from_config(
    config: Mapping[str, Any] | None,
    *,
    solver: HttpTokenSolver | None = None,
) -> TokenProvider:
    """Return a callable suitable for adapters wanting ``token_provider(action) -> str``.

    Resolution order: explicit solver → config ``solver`` block → refuse.
    """
    client = solver or solver_from_config(config)
    if client is None:
        return NullTokenProvider()

    token_url = str((config or {}).get("token_url") or (config or {}).get("base_url_for_token") or "")
    sitekey = str((config or {}).get("sitekey") or "")
    action = str((config or {}).get("action") or "signup")
    if not token_url or not sitekey:
        raise AespError(
            ErrorCode.E_VALIDATION,
            "captcha capability needs token_url and sitekey to mint a token",
            details={"missing": [k for k, v in {"token_url": token_url, "sitekey": sitekey}.items() if not v]},
        )

    async def provider(_action: str) -> str:
        return await client.solve(token_url, sitekey, action=action or _action)

    return provider
