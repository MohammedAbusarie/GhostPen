"""Egress rotation: a pool of proxy endpoints plus a per-attempt router.

Why this exists
---------------
Some upstreams cap *per source IP* on top of the per-account cap (the vendor contract documents
``IP_LIMIT`` with ``used``/``limit``/``usageDate``). A single residential line therefore bottoms
out long before the account bank does. This module holds a pool of candidate egress endpoints
(HTTP, HTTPS-CONNECT or SOCKS5 proxies), leases one per attempt, parks an endpoint when the
upstream reports an IP-scoped cap, and reports exactly what was used so the caller can persist it
as run metadata.

Design constraints
------------------
* Selection is pure: no sockets, no sleeps, no ambient clock. Probing lives in
  ``tools/proxy_pool.py`` so the library never blocks on the network.
* Nothing here names a provider: strategies, cooldowns and limits come from ``config/egress.yaml``.
* Proxy credentials never leave this module in a readable form: ``trace()`` emits an id, not a URL.

Failure modes
-------------
* :class:`~aesp.core.errors.ValidationError` when the config document or an endpoint row is
  malformed.
* :meth:`ProxyPool.lease` returns ``None`` when nothing is available and direct egress is off;
  callers then decide whether that is a hard stop.
"""

from __future__ import annotations

import hashlib
from collections.abc import Callable, Iterable, Mapping
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Literal
from urllib.parse import quote, unquote

from pydantic import BaseModel, ConfigDict, Field, field_validator

from aesp.core.errors import AespError, ValidationError

EgressScheme = Literal["http", "https", "socks5", "socks5h"]
Strategy = Literal["round_robin", "least_failures", "least_recently_used", "fastest", "sticky"]

#: error codes that are worth another endpoint (the request itself was fine)
RETRYABLE_CODES = frozenset({"E_RATE_LIMITED", "E_PROVIDER_UNAVAILABLE", "E_PROVIDER_UPSTREAM"})


def _utcnow() -> datetime:
    return datetime.now(UTC)


def _as_ts(value: Any) -> float | None:
    """Parse an ISO-8601 string (or epoch seconds) into epoch seconds; ``None`` when absent."""
    if value in (None, ""):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    text = str(value).strip().replace("Z", "+00:00")
    try:
        return datetime.fromisoformat(text).timestamp()
    except ValueError:
        return None


def _iso(seconds: float) -> str:
    return datetime.fromtimestamp(seconds, UTC).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


class EgressEndpoint(BaseModel):
    """One outbound proxy. ``id`` is stable and is what run metadata records."""

    model_config = ConfigDict(extra="ignore")

    id: str
    scheme: EgressScheme = "http"
    host: str
    port: int = Field(ge=1, le=65535)
    username: str | None = None
    password: str | None = None
    label: str | None = None
    source: str | None = None
    country: str | None = None
    exit_ip: str | None = None
    latency_ms: float | None = None
    trusted: bool = False
    disabled: bool = False
    successes: int = 0
    failures: int = 0
    consecutive_failures: int = 0
    cooldown_until: str | None = None
    parked_reason: str | None = None
    last_used_at: str | None = None
    last_error: str | None = None

    @field_validator("host")
    @classmethod
    def _bare_host(cls, value: str) -> str:
        text = str(value).strip()
        if not text:
            raise ValueError("host is empty")
        if "://" in text:
            raise ValueError("host must not contain a scheme; use scheme= separately")
        return text

    # -- rendering ---------------------------------------------------------------
    @property
    def key(self) -> tuple[str, str, int, str | None]:
        return (self.scheme, self.host, self.port, self.username)

    @property
    def url(self) -> str:
        """Full proxy URL including credentials (never log this)."""
        auth = ""
        if self.username:
            auth = f"{quote(self.username, safe='')}:{quote(self.password or '', safe='')}@"
        return f"{self.scheme}://{auth}{self.host}:{self.port}"

    @property
    def redacted(self) -> str:
        return f"{self.scheme}://{self.host}:{self.port}"

    # -- constructors -------------------------------------------------------------
    @classmethod
    def parse(
        cls,
        spec: str | Mapping[str, Any],
        *,
        index: int = 0,
        default_id: str | None = None,
        source: str | None = None,
    ) -> EgressEndpoint:
        """Accept ``host:port``, ``scheme://[user:pass@]host:port`` or a mapping row."""
        fallback_id = default_id or f"ep-{index:04d}"
        if isinstance(spec, Mapping):
            row = dict(spec)
            row.setdefault("id", fallback_id)
            row.setdefault("source", source)
            return cls.model_validate(row)
        raw = str(spec).strip()
        scheme: EgressScheme = "http"
        rest = raw
        if "://" in raw:
            scheme = raw.split("://", 1)[0]  # type: ignore[assignment]
            if scheme not in ("http", "https", "socks5", "socks5h"):
                raise ValueError(f"unsupported proxy scheme {scheme!r}")
            rest = raw.split("://", 1)[1]
        auth: str | None = None
        if "@" in rest:
            auth, rest = rest.rsplit("@", 1)
        host, _, port_text = rest.partition(":")
        if not host:
            raise ValueError(f"proxy spec {raw!r} has no host")
        if not port_text:
            raise ValueError(f"proxy spec {raw!r} has no port")
        username = password = None
        if auth:
            username, _, password = auth.partition(":")
        return cls(
            id=fallback_id,
            scheme=scheme,
            host=host,
            port=int(port_text),
            username=unquote(username) if username else None,
            password=unquote(password) if password else None,
            source=source,
        )


class ProxyPool:
    """Ordered set of egress endpoints plus the parking/cooldown policy."""

    def __init__(
        self,
        endpoints: Iterable[EgressEndpoint | Mapping[str, Any] | str] | None = None,
        *,
        strategy: Strategy = "least_failures",
        max_attempts: int = 4,
        direct_fallback: bool = True,
        ip_limit_cooldown: str | int = "next_utc_midnight",
        failure_cooldown_s: int = 45,
        failure_threshold: int = 2,
        raw: Mapping[str, Any] | None = None,
    ) -> None:
        self.strategy: Strategy = strategy
        self.max_attempts = max(1, int(max_attempts))
        self.direct_fallback = bool(direct_fallback)
        self.ip_limit_cooldown = ip_limit_cooldown
        self.failure_cooldown_s = max(0, int(failure_cooldown_s))
        self.failure_threshold = max(1, int(failure_threshold))
        self.raw: dict[str, Any] = dict(raw or {})
        self._endpoints: dict[str, EgressEndpoint] = {}
        self._rr = 0
        if endpoints:
            self.add_many(endpoints)

    # -- construction -------------------------------------------------------------
    @classmethod
    def from_config(
        cls,
        cfg: Mapping[str, Any] | None,
        *,
        root: str | Path | None = None,
    ) -> ProxyPool:
        """Build a pool from a ``config/egress.yaml`` document (+ an optional proxies file)."""
        doc: dict[str, Any] = dict(cfg or {})
        cooldowns = doc.get("cooldowns") or {}
        pool_cfg = doc.get("pool") or {}
        pool = cls(
            strategy=doc.get("strategy", "least_failures"),
            max_attempts=int(doc.get("max_attempts", 4)),
            direct_fallback=bool(doc.get("direct_fallback", True)),
            ip_limit_cooldown=cooldowns.get("ip_limit", "next_utc_midnight"),
            failure_cooldown_s=int(cooldowns.get("failure_s", 45)),
            failure_threshold=int(cooldowns.get("failure_threshold", 2)),
            raw=doc,
        )
        rows: list[tuple[str, Any]] = []
        for origin, items in (
            ("inline", list(pool_cfg.get("inline") or []) or list(pool_cfg.get("endpoints") or [])),
            ("file", None),
        ):
            if origin == "file":
                file_rel = pool_cfg.get("file")
                if not file_rel:
                    continue
                path = Path(file_rel)
                if root is not None and not path.is_absolute():
                    path = Path(root) / path
                items = _read_endpoints_file(path)
            for index, row in enumerate(items or []):
                rows.append((f"{origin}-{index:04d}", row))
        for default_id, row in rows:
            try:
                pool.add(EgressEndpoint.parse(row, default_id=default_id))
            except ValueError as exc:
                raise ValidationError(
                    f"egress endpoint {default_id} is invalid: {exc}",
                    issues=[{"field": "pool", "message": str(exc)}],
                ) from exc
        return pool

    # -- membership ---------------------------------------------------------------
    def add(self, endpoint: EgressEndpoint) -> EgressEndpoint:
        existing = self._endpoints.get(endpoint.id)
        if existing is not None:
            return existing
        for other in self._endpoints.values():
            if other.key == endpoint.key:
                return other
        self._endpoints[endpoint.id] = endpoint
        return endpoint

    def add_many(self, rows: Iterable[EgressEndpoint | Mapping[str, Any] | str]) -> int:
        added = 0
        for index, row in enumerate(rows):
            endpoint = row if isinstance(row, EgressEndpoint) else EgressEndpoint.parse(row, index=index)
            if self.add(endpoint) is endpoint:
                added += 1
        return added

    def get(self, endpoint_id: str | None) -> EgressEndpoint | None:
        return self._endpoints.get(endpoint_id) if endpoint_id else None

    @property
    def endpoints(self) -> list[EgressEndpoint]:
        return list(self._endpoints.values())

    def __len__(self) -> int:
        return len(self._endpoints)

    # -- availability -------------------------------------------------------------
    def is_available(self, endpoint: EgressEndpoint, now: datetime | None = None) -> bool:
        if endpoint.disabled:
            return False
        until = _as_ts(endpoint.cooldown_until)
        if until is None:
            return True
        return (now or _utcnow()).timestamp() >= until

    def available(
        self,
        now: datetime | None = None,
        *,
        exclude: Iterable[str] = (),
    ) -> list[EgressEndpoint]:
        skip = {str(x) for x in exclude}
        return [
            ep
            for ep in self._endpoints.values()
            if ep.id not in skip and self.is_available(ep, now)
        ]

    # -- selection ----------------------------------------------------------------
    def _rank(self, endpoint: EgressEndpoint) -> tuple[Any, ...]:
        latency = endpoint.latency_ms if endpoint.latency_ms is not None else 10_000.0
        if self.strategy == "least_failures":
            return (endpoint.consecutive_failures, endpoint.failures, latency, endpoint.id)
        if self.strategy == "fastest":
            return (endpoint.consecutive_failures, latency, endpoint.failures, endpoint.id)
        if self.strategy == "least_recently_used":
            return (_as_ts(endpoint.last_used_at) or 0.0, endpoint.failures, endpoint.id)
        return (0, latency, endpoint.id)

    def lease(
        self,
        now: datetime | None = None,
        *,
        exclude: Iterable[str] = (),
        sticky_key: str | None = None,
    ) -> EgressEndpoint | None:
        """Pick the next endpoint, or ``None`` when none is usable."""
        candidates = self.available(now, exclude=exclude)
        if not candidates:
            return None
        if self.strategy == "sticky" and sticky_key:
            digest = hashlib.sha256(sticky_key.encode("utf-8")).digest()
            return candidates[int.from_bytes(digest[:4], "big") % len(candidates)]
        ordered = sorted(candidates, key=self._rank)
        if self.strategy == "round_robin":
            pick = ordered[self._rr % len(ordered)]
            self._rr += 1
            return pick
        return ordered[0]

    def plan(
        self,
        now: datetime | None = None,
        *,
        provider_id: str | None = None,
        limit: int | None = None,
    ) -> list[EgressEndpoint]:
        """Predictable attempt order: every usable endpoint, then nothing (caller adds direct)."""
        budget = limit if limit is not None else self.max_attempts
        chosen: list[EgressEndpoint] = []
        exclude: set[str] = set()
        for _ in range(min(budget, len(self._endpoints) or budget)):
            endpoint = self.lease(now, exclude=exclude, sticky_key=provider_id)
            if endpoint is None:
                break
            chosen.append(endpoint)
            exclude.add(endpoint.id)
            if len(chosen) >= budget:
                break
        return chosen

    # -- feedback -----------------------------------------------------------------
    def mark_used(self, endpoint: EgressEndpoint, now: datetime | None = None) -> None:
        endpoint.last_used_at = _iso((now or _utcnow()).timestamp())

    def mark_success(
        self,
        endpoint: EgressEndpoint,
        now: datetime | None = None,
        *,
        latency_ms: float | None = None,
    ) -> None:
        stamp = now or _utcnow()
        endpoint.successes += 1
        endpoint.consecutive_failures = 0
        endpoint.cooldown_until = None
        endpoint.parked_reason = None
        endpoint.last_error = None
        endpoint.last_used_at = _iso(stamp.timestamp())
        if latency_ms is not None:
            endpoint.latency_ms = round(float(latency_ms), 1)

    def mark_failure(
        self,
        endpoint: EgressEndpoint,
        now: datetime | None = None,
        *,
        error: str | None = None,
        park: bool = False,
    ) -> None:
        stamp = now or _utcnow()
        endpoint.failures += 1
        endpoint.consecutive_failures += 1
        endpoint.last_error = (error or "transport failure")[:300]
        endpoint.last_used_at = _iso(stamp.timestamp())
        if (park or endpoint.consecutive_failures >= self.failure_threshold) and self.failure_cooldown_s > 0:
            self.park(endpoint, stamp + timedelta(seconds=self.failure_cooldown_s), "failure")

    def mark_ip_limit(
        self,
        endpoint: EgressEndpoint,
        now: datetime | None = None,
        *,
        retry_after_s: int | None = None,
    ) -> None:
        stamp = now or _utcnow()
        endpoint.failures += 1
        endpoint.consecutive_failures += 1
        endpoint.last_error = "IP_LIMIT"
        endpoint.last_used_at = _iso(stamp.timestamp())
        self.park(endpoint, self.resolve_ip_limit_reset(stamp, retry_after_s), "ip_limit")

    def park(self, endpoint: EgressEndpoint, until: datetime, reason: str) -> None:
        endpoint.cooldown_until = _iso(until.timestamp())
        endpoint.parked_reason = reason

    def resolve_ip_limit_reset(
        self,
        now: datetime | None = None,
        retry_after_s: int | None = None,
    ) -> datetime:
        """When an IP-scoped cap is lifted: explicit retry-after, a fixed window, or next UTC day."""
        stamp = now or _utcnow()
        rule = self.ip_limit_cooldown
        if str(rule) == "retry_after" and retry_after_s:
            return stamp + timedelta(seconds=int(retry_after_s))
        if isinstance(rule, int):
            return stamp + timedelta(seconds=max(0, rule))
        text = str(rule)
        if text.isdigit():
            return stamp + timedelta(seconds=int(text))
        midnight = datetime(stamp.year, stamp.month, stamp.day, tzinfo=UTC) + timedelta(days=1)
        return midnight

    # -- reporting ----------------------------------------------------------------
    def stats(self, now: datetime | None = None) -> dict[str, Any]:
        stamp = now or _utcnow()
        usable = self.available(stamp)
        return {
            "strategy": str(self.strategy),
            "total": len(self._endpoints),
            "available": len(usable),
            "parked": len(self._endpoints) - len(usable),
            "direct_fallback": self.direct_fallback,
            "next_reset": self.next_reset(stamp),
            "endpoints": [
                {
                    "id": ep.id,
                    "endpoint": ep.redacted,
                    "exit_ip": ep.exit_ip,
                    "available": self.is_available(ep, stamp),
                    "parked_reason": ep.parked_reason,
                    "cooldown_until": ep.cooldown_until,
                    "successes": ep.successes,
                    "failures": ep.failures,
                    "latency_ms": ep.latency_ms,
                }
                for ep in self._endpoints.values()
            ],
        }

    def next_reset(self, now: datetime | None = None) -> str | None:
        """Earliest moment a parked endpoint becomes usable again (ISO-8601, or ``None``)."""
        stamp = now or _utcnow()
        pending = [
            _as_ts(ep.cooldown_until)
            for ep in self._endpoints.values()
            if not ep.disabled and not self.is_available(ep, stamp)
        ]
        pending = [value for value in pending if value is not None]
        return _iso(min(pending)) if pending else None

    def save(self, path: str | Path) -> Path:
        """Persist the pool (states included) so cooldowns survive a process restart."""
        import json

        target = Path(path)
        target.parent.mkdir(parents=True, exist_ok=True)
        document = {
            "version": 1,
            "updated_at": _iso(_utcnow().timestamp()),
            "endpoints": [ep.model_dump() for ep in self._endpoints.values()],
        }
        target.write_text(json.dumps(document, indent=2, ensure_ascii=False), encoding="utf-8")
        return target


class EgressRouter:
    """Turns a pool into client kwargs plus the per-attempt booking.

    Deliberately transport-free: it never imports ``httpx`` (CT-01 keeps HTTP out of everything
    except the adapter layer), it only hands the caller ``client_kwargs`` to splat into its own
    client. ``transport`` lets a caller (or a test) pin the actual connection.
    """

    def __init__(
        self,
        pool: ProxyPool,
        *,
        timeout_s: float = 120.0,
        clock: Callable[[], datetime] | Any | None = None,
        transport: Callable[[EgressEndpoint | None], Any] | None = None,
        max_attempts: int | None = None,
    ) -> None:
        self.pool = pool
        self.timeout_s = float(timeout_s)
        self._clock = clock
        self._transport = transport
        self.max_attempts = max(1, int(max_attempts or pool.max_attempts))

    # -- construction -------------------------------------------------------------
    @classmethod
    def from_config(
        cls,
        cfg: Mapping[str, Any] | None,
        *,
        root: str | Path | None = None,
        timeout_s: float = 120.0,
        clock: Callable[[], datetime] | Any | None = None,
    ) -> EgressRouter | None:
        """``None`` when egress rotation is switched off or has no endpoint to offer."""
        doc = dict(cfg or {})
        if not doc or not doc.get("enabled", False):
            return None
        pool = ProxyPool.from_config(doc, root=root)
        if not pool.endpoints and not pool.direct_fallback:
            return None
        return cls(pool, timeout_s=timeout_s, clock=clock)

    @property
    def enabled(self) -> bool:
        return bool(self.pool.endpoints)

    # -- clock --------------------------------------------------------------------
    def now(self) -> datetime:
        source = self._clock
        if source is None:
            return _utcnow()
        value = source() if callable(source) else source.now()
        return value if isinstance(value, datetime) else _utcnow()

    # -- clients ------------------------------------------------------------------
    def client_kwargs(self, endpoint: EgressEndpoint | None, *, timeout: float | None = None) -> dict[str, Any]:
        """Keyword arguments for ``httpx.AsyncClient(**kwargs)`` on this endpoint."""
        kwargs: dict[str, Any] = {"timeout": timeout or self.timeout_s}
        self.mark_used(endpoint)
        if self._transport is not None:
            # An injected transport already *is* the route (tests, or a pinned connection pool);
            # sending proxy= as well would be ignored or rejected by the client.
            kwargs["transport"] = self._transport(endpoint)
            return kwargs
        if endpoint is not None:
            kwargs["proxy"] = endpoint.url
        return kwargs

    def mark_used(self, endpoint: EgressEndpoint | None) -> None:
        if endpoint is not None:
            self.pool.mark_used(endpoint, self.now())

    def attempts(self, *, provider_id: str | None = None) -> list[EgressEndpoint | None]:
        """Attempt plan: distinct endpoints first, direct egress last (when allowed)."""
        plan: list[EgressEndpoint | None] = list(
            self.pool.plan(self.now(), provider_id=provider_id, limit=self.max_attempts)
        )
        if self.pool.direct_fallback:
            plan.append(None)
        return plan or [None]

    # -- classification -----------------------------------------------------------
    @staticmethod
    def classify(exc: AespError) -> Literal["ip_limit", "retryable", "fatal"]:
        if str(exc.code) == "E_RATE_LIMITED" and exc.details.get("ip_limit"):
            return "ip_limit"
        if str(exc.code) in RETRYABLE_CODES:
            return "retryable"
        return "fatal"

    def report(self, endpoint: EgressEndpoint | None, *, exc: AespError | None = None) -> str:
        """Book one attempt. Returns ``ok``, ``parked``, ``penalized`` or ``ignored``."""
        if endpoint is None:
            return "ignored"
        stamp = self.now()
        if exc is None:
            self.pool.mark_success(endpoint, stamp)
            return "ok"
        outcome = self.classify(exc)
        if outcome == "ip_limit":
            retry_after = exc.details.get("retry_after")
            try:
                retry_s = int(retry_after) if retry_after not in (None, "") else None
            except (TypeError, ValueError):
                retry_s = None
            self.pool.mark_ip_limit(endpoint, stamp, retry_after_s=retry_s)
            return "parked"
        if outcome == "retryable":
            self.pool.mark_failure(endpoint, stamp, error=str(exc.details.get("error") or exc.message))
            return "penalized"
        self.pool.mark_failure(endpoint, stamp, error=exc.message)
        return "penalized"

    @staticmethod
    def trace(
        endpoint: EgressEndpoint | None,
        *,
        attempt: int,
        outcome: str,
        exc: AespError | None = None,
    ) -> dict[str, Any]:
        """Metadata-safe record of one attempt (no credentials, no cookies)."""
        row: dict[str, Any] = {
            "attempt": attempt,
            "endpoint_id": endpoint.id if endpoint else "direct",
            "outcome": outcome,
        }
        if endpoint is not None:
            row["endpoint"] = endpoint.redacted
            if endpoint.exit_ip:
                row["exit_ip"] = endpoint.exit_ip
            if endpoint.country:
                row["country"] = endpoint.country
            if endpoint.parked_reason:
                row["parked_reason"] = endpoint.parked_reason
            if endpoint.cooldown_until:
                row["cooldown_until"] = endpoint.cooldown_until
        if exc is not None:
            row["error_code"] = str(exc.code)
            if exc.details.get("ip_limit"):
                row["ip_limit"] = True
        return row


def _read_endpoints_file(path: Path) -> list[Any]:
    """Read ``.recon/proxies.json`` (or a plain newline list) without failing on absence."""
    import json

    if not path.exists():
        return []
    text = path.read_text(encoding="utf-8").strip()
    if not text:
        return []
    try:
        payload = json.loads(text)
    except ValueError:
        return [line.strip() for line in text.splitlines() if line.strip()]
    if isinstance(payload, Mapping):
        rows = payload.get("endpoints") or payload.get("proxies") or []
        return list(rows) if isinstance(rows, list) else []
    if isinstance(payload, list):
        return [row.get("url") or row for row in payload] if all(isinstance(r, Mapping) for r in payload) else list(payload)
    return []
