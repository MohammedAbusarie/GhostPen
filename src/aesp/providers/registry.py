"""Runtime provider discovery, precedence resolution, and lifecycle registry (SPEC-00 CT-02..CT-05)."""

from __future__ import annotations

import importlib.metadata
import json
from collections.abc import Callable, Mapping
from datetime import UTC, datetime
from typing import Any

from aesp.core.config import ConfigStore
from aesp.core.context import Clock, SystemClock
from aesp.core.db import Database
from aesp.core.errors import NotFoundError, UnsupportedCapabilityError
from aesp.core.models import (
    ProviderCapabilities,
    ProviderHealth,
    ProviderRecord,
)
from aesp.providers.base import AdapterContext, RefinementProvider
from aesp.providers.builtin.http_json import HttpJsonProvider
from aesp.providers.builtin.mock import MockProvider
from aesp.providers.builtin.openai_compatible import OpenAICompatibleProvider
from aesp.providers.builtin.stealth_web import StealthWebProvider

AdapterFactory = Callable[[ProviderRecord, AdapterContext], RefinementProvider]


def _make_ep_factory(target: Any) -> AdapterFactory:
    def _factory(rec: ProviderRecord, ctx: AdapterContext) -> RefinementProvider:
        try:
            return target(rec, ctx)
        except TypeError:
            try:
                return target(rec)
            except TypeError:
                return target()

    return _factory


def _parse_iso(value: str | datetime | None) -> datetime:
    if isinstance(value, datetime):
        return value if value.tzinfo is not None else value.replace(tzinfo=UTC)
    if not value:
        return datetime(1970, 1, 1, tzinfo=UTC)
    text = str(value).strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return datetime(1970, 1, 1, tzinfo=UTC)
    return dt if dt.tzinfo is not None else dt.replace(tzinfo=UTC)


def _format_iso(dt: datetime) -> str:
    utc_dt = dt.astimezone(UTC) if dt.tzinfo is not None else dt.replace(tzinfo=UTC)
    return utc_dt.strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


def _row_to_record(raw: Mapping[str, Any], *, default_ts: datetime) -> ProviderRecord:
    cfg = raw.get("config") or {}
    if isinstance(cfg, str):
        cfg = json.loads(cfg) if cfg else {}
    caps_raw = raw.get("capabilities") or {}
    if isinstance(caps_raw, str):
        caps_raw = json.loads(caps_raw) if caps_raw else {}
    caps = (
        caps_raw
        if isinstance(caps_raw, ProviderCapabilities)
        else ProviderCapabilities.model_validate(caps_raw)
    )
    created_at = _parse_iso(raw.get("created_at")) if raw.get("created_at") else default_ts
    updated_at = _parse_iso(raw.get("updated_at")) if raw.get("updated_at") else created_at
    return ProviderRecord(
        id=str(raw["id"]),
        kind=str(raw["kind"]),
        version=str(raw.get("version", "0.1.0")),
        enabled=bool(raw.get("enabled", True)),
        priority=int(raw.get("priority", 0)),
        config=dict(cfg),
        capabilities=caps,
        created_at=created_at,
        updated_at=updated_at,
        notes=str(raw.get("notes", "")),
    )


def _with_winner(record: ProviderRecord, winner: str) -> ProviderRecord:
    cfg = dict(record.config)
    cfg["_source"] = winner
    notes = record.notes
    tag = f"[source={winner}]"
    if tag not in notes:
        # Remove any previous [source=...] tag
        cleaned = " ".join(part for part in notes.split() if not part.startswith("[source="))
        notes = f"{cleaned} {tag}".strip() if cleaned else tag
    return record.model_copy(update={"config": cfg, "notes": notes})


class ProviderRegistry:
    """Plugin registry discovering providers from entry points, YAML config, and SQLite.

    Discovery order (SPEC-00 CT-02):
        (a) Python entry points in group ``aesp.providers``
        (b) YAML rows from :class:`ConfigStore` (``config/providers/*.yaml``)
        (c) Rows persisted in the ``providers`` database table (DB wins over YAML at equal id
            only when the DB row's ``updated_at`` is strictly newer than the YAML row's
            ``updated_at``; the winning source is recorded in ``record.config["_source"]``
            and ``record.notes``).

    Unknown ``kind`` is not an error at discovery time; it raises
    :class:`UnsupportedCapabilityError` (``E_UNSUPPORTED_CAPABILITY`` with ``details.kind``)
    only when that provider is instantiated or used.

    Failure modes:
        - :class:`NotFoundError` (``E_NOT_FOUND``) when an unknown provider id is requested.
        - :class:`UnsupportedCapabilityError` (``E_UNSUPPORTED_CAPABILITY``) when a provider's
          ``kind`` has no registered adapter factory, when a disabled/deleted provider is used,
          or when no provider satisfies ``resolve_for(job_requirements)``.
    """

    def __init__(
        self,
        db: Database | None = None,
        config: ConfigStore | None = None,
        adapter_context: AdapterContext | None = None,
        clock: Clock | None = None,
        *,
        health_ttl_seconds: float = 30.0,
    ) -> None:
        self.db = db
        self.config = config
        self.clock: Clock = clock or (adapter_context.clock if adapter_context else SystemClock())
        self.adapter_context = adapter_context or AdapterContext(clock=self.clock)
        self.health_ttl_seconds = health_ttl_seconds

        self._factories: dict[str, AdapterFactory] = {}
        self._records: dict[str, ProviderRecord] = {}
        self._instances: dict[str, RefinementProvider] = {}
        self._sources: dict[str, str] = {}
        self._health_cache: dict[str, tuple[float, ProviderHealth]] = {}

        self._register_builtin_factories()
        self.discover()

    def _register_builtin_factories(self) -> None:
        self.register_kind("mock", lambda rec, ctx: MockProvider(rec, ctx))
        self.register_kind("http_json", lambda rec, ctx: HttpJsonProvider(rec, ctx))
        self.register_kind("stealth_web", lambda rec, ctx: StealthWebProvider(rec, ctx))
        self.register_kind(
            "openai_compatible", lambda rec, ctx: OpenAICompatibleProvider(rec, ctx)
        )

    def register_kind(self, kind: str, factory: AdapterFactory) -> None:
        """Register an adapter factory for a provider ``kind``.

        Failure modes:
            Does not raise; overwrites any existing factory for ``kind`` and clears cached instances.
        """
        self._factories[kind] = factory
        self._instances.clear()

    def _discover_entry_points(self, default_ts: datetime) -> None:
        try:
            eps = importlib.metadata.entry_points(group="aesp.providers")
        except Exception:
            return
        for ep in eps:
            kind = ep.name
            try:
                loaded = ep.load()
            except Exception:
                continue

            if kind not in self._factories:
                self._factories[kind] = _make_ep_factory(loaded)

            # If the entry point exposes a standalone provider record or default id, register it
            # unless overridden by YAML or DB.
            ep_id = getattr(loaded, "provider_id", None)
            if isinstance(ep_id, str) and ep_id not in self._records:
                rec = ProviderRecord(
                    id=ep_id,
                    kind=kind,
                    version=str(getattr(loaded, "version", "0.1.0")),
                    enabled=True,
                    created_at=default_ts,
                    updated_at=default_ts,
                )
                self._records[ep_id] = _with_winner(rec, "entry_point")
                self._sources[ep_id] = "entry_point"

    def registered_kinds(self) -> list[str]:
        """Return the adapter kinds currently registered (entry points + runtime additions)."""
        return sorted(self._factories)
    def discover(self) -> list[ProviderRecord]:
        """Discover providers from entry points, ConfigStore YAML rows, and the SQLite ``providers`` table.

        Failure modes:
            Never raises on unknown ``kind`` at discovery time.
        """
        epoch_ts = datetime(2020, 1, 1, tzinfo=UTC)
        self._records.clear()
        self._instances.clear()
        self._sources.clear()

        # (a) Python entry points in group "aesp.providers"
        self._discover_entry_points(epoch_ts)

        # (b) YAML rows from ConfigStore
        if self.config is not None:
            for raw in self.config.providers():
                if not isinstance(raw, Mapping) or "id" not in raw or "kind" not in raw:
                    continue
                rec = _row_to_record(raw, default_ts=epoch_ts)
                rec = _with_winner(rec, "yaml")
                self._records[rec.id] = rec
                self._sources[rec.id] = "yaml"

        # (c) Rows persisted in the `providers` table
        if self.db is not None:
            rows = self.db.query(
                "SELECT id, kind, version, enabled, priority, config, capabilities, "
                "created_at, updated_at, notes FROM providers"
            )
            for row in rows:
                db_rec = _row_to_record(dict(row), default_ts=epoch_ts)
                existing = self._records.get(db_rec.id)
                if existing is None:
                    won = _with_winner(db_rec, "db")
                    self._records[db_rec.id] = won
                    self._sources[db_rec.id] = "db"
                else:
                    # DB wins over YAML at equal id only when the DB row's updated_at is newer
                    if db_rec.updated_at > existing.updated_at:
                        won = _with_winner(db_rec, "db")
                        self._records[db_rec.id] = won
                        self._sources[db_rec.id] = "db"
                    else:
                        won = _with_winner(existing, "yaml")
                        self._records[existing.id] = won
                        self._sources[existing.id] = "yaml"

        return self.list()

    def source_of(self, provider_id: str) -> str:
        """Return which source won discovery for ``provider_id`` (``"yaml"``, ``"db"``, or ``"entry_point"``).

        Failure modes:
            Raises :class:`NotFoundError` if ``provider_id`` is not registered.
        """
        if provider_id not in self._records:
            raise NotFoundError("provider", provider_id)
        return self._sources.get(provider_id, "unknown")

    def list(self, *, enabled_only: bool = False) -> list[ProviderRecord]:
        """Return all discovered provider records sorted by priority descending, then id ascending.

        Failure modes:
            Does not raise.
        """
        records = list(self._records.values())
        if enabled_only:
            records = [r for r in records if r.enabled]
        records.sort(key=lambda r: (-r.priority, r.id))
        return records

    def get_record(self, provider_id: str) -> ProviderRecord:
        """Return the :class:`ProviderRecord` for ``provider_id``.

        Failure modes:
            Raises :class:`NotFoundError` (``E_NOT_FOUND``) if unknown.
        """
        rec = self._records.get(provider_id)
        if rec is None:
            raise NotFoundError("provider", provider_id)
        return rec

    def get(self, provider_id: str) -> RefinementProvider:
        """Instantiate or return the cached :class:`RefinementProvider` for ``provider_id``.

        Failure modes:
            - Raises :class:`NotFoundError` (``E_NOT_FOUND``) if ``provider_id`` does not exist
              (unless it was previously removed or refers to an unknown provider for a job).
            - Raises :class:`UnsupportedCapabilityError` (``E_UNSUPPORTED_CAPABILITY``) with
              ``details.kind`` if the provider's ``kind`` is unknown, or if the provider is disabled.
        """
        rec = self._records.get(provider_id)
        if rec is None:
            raise NotFoundError("provider", provider_id)
        factory = self._factories.get(rec.kind)
        if factory is None:
            raise UnsupportedCapabilityError(
                f"Unsupported provider kind {rec.kind!r} for provider {provider_id!r}",
                provider_id=provider_id,
                kind=rec.kind,
            )
        if not rec.enabled:
            raise UnsupportedCapabilityError(
                f"Provider {provider_id!r} is disabled",
                provider_id=provider_id,
                kind=rec.kind,
                enabled=False,
            )
        instance = self._instances.get(provider_id)
        if instance is None:
            clean_cfg = {k: v for k, v in rec.config.items() if k != "_source"}
            clean_rec = rec.model_copy(update={"config": clean_cfg})
            instance = factory(clean_rec, self.adapter_context)
            self._instances[provider_id] = instance
        return instance

    def upsert(self, record: ProviderRecord | Mapping[str, Any]) -> ProviderRecord:
        """Create or update a provider record at runtime and persist it in the ``providers`` table.

        Failure modes:
            Does not fail on unknown ``kind`` (allows staging disabled/custom rows); raises
            Pydantic validation errors if ``record`` is malformed.
        """
        now = self.clock.now()
        if isinstance(record, ProviderRecord):
            rec = record
        else:
            rec = _row_to_record(record, default_ts=now)

        existing = self._records.get(rec.id)
        updated_at = rec.updated_at
        if existing is not None and updated_at <= existing.updated_at:
            updated_at = max(now, existing.updated_at)
            if updated_at <= existing.updated_at:
                from datetime import timedelta

                updated_at = existing.updated_at + timedelta(milliseconds=1)

        clean_cfg = {k: v for k, v in rec.config.items() if k != "_source"}
        persisted = rec.model_copy(update={"config": clean_cfg, "updated_at": updated_at})

        if self.db is not None:
            self.db.execute(
                """
                INSERT INTO providers(
                    id, kind, version, enabled, priority, config, capabilities,
                    created_at, updated_at, notes
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                    kind = excluded.kind,
                    version = excluded.version,
                    enabled = excluded.enabled,
                    priority = excluded.priority,
                    config = excluded.config,
                    capabilities = excluded.capabilities,
                    updated_at = excluded.updated_at,
                    notes = excluded.notes
                """,
                (
                    persisted.id,
                    persisted.kind,
                    persisted.version,
                    1 if persisted.enabled else 0,
                    persisted.priority,
                    json.dumps(persisted.config, ensure_ascii=False),
                    persisted.capabilities.model_dump_json(),
                    _format_iso(persisted.created_at),
                    _format_iso(persisted.updated_at),
                    persisted.notes,
                ),
            )

        won = _with_winner(persisted, "db" if self.db is not None else "runtime")
        self._records[won.id] = won
        self._sources[won.id] = "db" if self.db is not None else "runtime"
        self._instances.pop(won.id, None)
        self._health_cache.pop(won.id, None)
        return won

    def remove(self, provider_id: str) -> None:
        """Remove a provider from the registry and database, disabling dependent active jobs (CT-05).

        Dependent non-terminal jobs in the ``jobs`` table are marked ``failed`` with
        ``E_UNSUPPORTED_CAPABILITY`` and a ``job_events`` recovery entry so deletion never crashes.

        Failure modes:
            Raises :class:`NotFoundError` (``E_NOT_FOUND``) if ``provider_id`` does not exist.
        """
        if provider_id not in self._records:
            raise NotFoundError("provider", provider_id)

        self._records.pop(provider_id, None)
        self._instances.pop(provider_id, None)
        self._sources.pop(provider_id, None)
        self._health_cache.pop(provider_id, None)

        if self.db is not None:
            self.db.execute("DELETE FROM providers WHERE id = ?", (provider_id,))
            now_iso = _format_iso(self.clock.now())
            err_payload = json.dumps(
                {
                    "code": "E_UNSUPPORTED_CAPABILITY",
                    "message": f"Provider {provider_id} was removed",
                    "retryable": False,
                    "details": {"provider_id": provider_id, "recovery_action": "replan"},
                },
                ensure_ascii=False,
            )
            dependent_jobs = self.db.query(
                "SELECT id FROM jobs WHERE provider_id = ? AND state NOT IN ('completed', 'failed', 'cancelled')",
                (provider_id,),
            )
            for job_row in dependent_jobs:
                job_id = str(job_row["id"])
                self.db.execute(
                    "UPDATE jobs SET state = 'failed', error = ?, updated_at = ?, revision = revision + 1 WHERE id = ?",
                    (err_payload, now_iso, job_id),
                )
                self.db.append_event(
                    job_id,
                    now_iso,
                    "job.provider_removed",
                    {
                        "code": "E_UNSUPPORTED_CAPABILITY",
                        "provider_id": provider_id,
                        "recovery_action": "replan",
                    },
                )

    def enable(self, provider_id: str, enabled: bool = True) -> ProviderRecord:
        """Enable or disable a provider at runtime and persist the change.

        Failure modes:
            Raises :class:`NotFoundError` (``E_NOT_FOUND``) if ``provider_id`` does not exist.
        """
        rec = self.get_record(provider_id)
        updated = rec.model_copy(update={"enabled": bool(enabled), "updated_at": self.clock.now()})
        return self.upsert(updated)

    def capabilities(self, provider_id: str) -> ProviderCapabilities:
        """Return the :class:`ProviderCapabilities` for ``provider_id``.

        Failure modes:
            - Raises :class:`NotFoundError` if ``provider_id`` is not in the registry.
            - Raises :class:`UnsupportedCapabilityError` with ``details.kind`` if ``kind`` is unknown.
        """
        rec = self.get_record(provider_id)
        if rec.kind not in self._factories:
            raise UnsupportedCapabilityError(
                f"Unsupported provider kind {rec.kind!r} for provider {provider_id!r}",
                provider_id=provider_id,
                kind=rec.kind,
            )
        if rec.enabled:
            return self.get(provider_id).capabilities()
        return rec.capabilities

    async def health(self, provider_id: str, *, force_refresh: bool = False) -> ProviderHealth:
        """Return the :class:`ProviderHealth` for ``provider_id``, using a small TTL cache.

        Failure modes:
            - Raises :class:`NotFoundError` if ``provider_id`` is not registered.
            - Raises :class:`UnsupportedCapabilityError` with ``details.kind`` if ``kind`` is unknown.
        """
        rec = self.get_record(provider_id)
        if rec.kind not in self._factories:
            raise UnsupportedCapabilityError(
                f"Unsupported provider kind {rec.kind!r} for provider {provider_id!r}",
                provider_id=provider_id,
                kind=rec.kind,
            )
        now_ts = self.clock.now().timestamp()
        if not force_refresh and provider_id in self._health_cache:
            cached_at, cached_health = self._health_cache[provider_id]
            if (now_ts - cached_at) <= self.health_ttl_seconds:
                return cached_health

        if not rec.enabled:
            result = ProviderHealth(
                ok=False,
                latency_ms=0.0,
                checked_at=self.clock.now(),
                detail="disabled",
            )
        else:
            provider = self.get(provider_id)
            result = await provider.health()

        self._health_cache[provider_id] = (now_ts, result)
        return result

    def resolve_for(self, job_requirements: Mapping[str, Any] | None = None) -> RefinementProvider:
        """Choose an enabled provider by capability match, then priority descending (never by hardcoded name).

        Supported ``job_requirements`` keys:
            - ``wire_format``: required :class:`WireFormat` or string value
            - ``min_words_per_request`` / ``words``: minimum ``max_words_per_request``
            - ``min_tokens_per_request`` / ``tokens``: minimum ``max_tokens_per_request``
            - ``min_items_per_request`` / ``items``: minimum ``max_items_per_request``
            - ``supports``: mapping or list of capability flag names that must be truthy
              (e.g. ``{"segment_status": True}`` or ``["json_mode", "segment_status"]``)
            - ``model``: model identifier that must be in ``capabilities.models``
            - ``max_per_unit_cost``: maximum ``capabilities.pricing.per_unit``
            - ``provider_id``: explicit provider selection (still verified against capability requirements)

        Failure modes:
            Raises :class:`UnsupportedCapabilityError` (``E_UNSUPPORTED_CAPABILITY``) when no
            enabled provider with a known ``kind`` satisfies the requirements.
        """
        reqs = dict(job_requirements or {})
        candidates = self.list(enabled_only=True)

        explicit_id = reqs.get("provider_id")
        if explicit_id is not None:
            if explicit_id not in self._records:
                raise UnsupportedCapabilityError(
                    f"Requested provider {explicit_id!r} is not available",
                    provider_id=explicit_id,
                    requirements=reqs,
                )
            rec = self._records[explicit_id]
            if not rec.enabled:
                raise UnsupportedCapabilityError(
                    f"Requested provider {explicit_id!r} is disabled",
                    provider_id=explicit_id,
                    enabled=False,
                )
            candidates = [rec]

        for rec in candidates:
            if rec.kind not in self._factories:
                if explicit_id is not None:
                    raise UnsupportedCapabilityError(
                        f"Unsupported provider kind {rec.kind!r}",
                        provider_id=rec.id,
                        kind=rec.kind,
                    )
                continue
            if self._matches_requirements(rec.capabilities, reqs):
                return self.get(rec.id)

        raise UnsupportedCapabilityError(
            "No enabled provider satisfies the requested job capabilities",
            requirements=reqs,
        )

    @staticmethod
    def _matches_requirements(
        caps: ProviderCapabilities,
        reqs: Mapping[str, Any],
    ) -> bool:
        wire_fmt = reqs.get("wire_format")
        if wire_fmt is not None and str(caps.wire_format) != str(wire_fmt):
            return False

        min_words = reqs.get("min_words_per_request", reqs.get("words"))
        if min_words is not None and caps.max_words_per_request < int(min_words):
            return False

        min_tokens = reqs.get("min_tokens_per_request", reqs.get("tokens"))
        if min_tokens is not None and caps.max_tokens_per_request < int(min_tokens):
            return False

        min_items = reqs.get("min_items_per_request", reqs.get("items"))
        if min_items is not None and caps.max_items_per_request < int(min_items):
            return False

        max_cost = reqs.get("max_per_unit_cost")
        if max_cost is not None and caps.pricing.per_unit > float(max_cost):
            return False

        model = reqs.get("model")
        if model is not None and (
            model not in caps.models and caps.default_model != model
        ):
            return False

        supports_req = reqs.get("supports")
        if isinstance(supports_req, Mapping):
            sup_dict = caps.supports.model_dump()
            for flag, expected in supports_req.items():
                if bool(sup_dict.get(flag, False)) != bool(expected):
                    return False
        elif isinstance(supports_req, (list, tuple, set)):
            sup_dict = caps.supports.model_dump()
            for flag in supports_req:
                if not sup_dict.get(str(flag), False):
                    return False

        for flag in ("json_mode", "segment_status", "streaming", "temperature", "system_prompt"):
            if flag in reqs:
                sup_dict = caps.supports.model_dump()
                if bool(sup_dict.get(flag, False)) != bool(reqs[flag]):
                    return False

        return True
