"""Pipeline collaborator graph: one place that builds every service from config + DB.

Nothing here names a provider or a limit: providers and accounts are upserted from
``config/providers/*.yaml`` and ``config/accounts/*.yaml`` on first use, and credentials are only
ever read through :class:`~aesp.secrets.vault.SecretVault`.

Failure modes
-------------
* :class:`~aesp.core.errors.ValidationError` when a configured provider row cannot be parsed.
* Adapter credential lookups raise through the vault (``E_NOT_FOUND`` / ``E_AUTH``); adapters
  receive a *resolver*, never a secret.
"""

from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from aesp.batch import BatchPlanner
from aesp.core.config import ConfigStore
from aesp.core.context import Context
from aesp.core.db import Database
from aesp.core.errors import ValidationError
from aesp.core.models import Account, ProviderRecord
from aesp.providers import AdapterContext, ProviderRegistry
from aesp.quota import QuotaLedger
from aesp.secrets import SecretVault


@dataclass(slots=True)
class PipelineDeps:
    """Every collaborator an orchestrator needs, built once per process."""

    ctx: Context
    registry: ProviderRegistry
    quota: QuotaLedger
    vault: SecretVault
    planner: BatchPlanner

    @property
    def db(self) -> Database:
        return self.ctx.db

    @property
    def config(self) -> ConfigStore:
        return self.ctx.config

    @classmethod
    def from_context(cls, ctx: Context, *, master_key: str | bytes | None = None) -> PipelineDeps:
        """Build the graph from ``ctx``; ``master_key`` defaults to ``AESP_MASTER_KEY``."""
        key = master_key if master_key is not None else os.environ.get("AESP_MASTER_KEY")
        vault = SecretVault(ctx.db, key_provider=key)
        adapter_context = AdapterContext(
            credential_resolver=vault.get,
            clock=ctx.clock,
            db=ctx.db,
            vault=vault,
            egress=_egress_router(ctx),
        )
        registry = ProviderRegistry(db=ctx.db, config=ctx.config, adapter_context=adapter_context)
        deps = cls(
            ctx=ctx,
            registry=registry,
            quota=QuotaLedger(ctx.db, ctx.config, ctx.clock),
            vault=vault,
            planner=BatchPlanner(),
        )
        deps.seed()
        return deps

    def seed(self) -> None:
        """Upsert configured providers/accounts idempotently (safe to call repeatedly)."""
        for raw in self.config.providers():
            if not isinstance(raw, Mapping) or "id" not in raw or "kind" not in raw:
                continue
            try:
                record = ProviderRecord.model_validate(raw)
            except ValueError as exc:
                raise ValidationError(
                    f"provider row {raw.get('id')!r} is invalid: {exc}",
                    issues=[{"field": "config/providers", "message": str(exc)}],
                ) from exc
            self.registry.upsert(record)
        for raw in self.config.accounts():
            if not isinstance(raw, Mapping) or "id" not in raw:
                continue
            self._upsert_account(raw)

    def _upsert_account(self, raw: Mapping[str, Any]) -> None:
        account = Account.model_validate(raw)
        self.db.execute(
            """
            INSERT INTO accounts(id, provider_id, label, credential_id, plan, enabled, limits,
                                 created_at, notes)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(id) DO UPDATE SET
                provider_id = excluded.provider_id,
                label = excluded.label,
                credential_id = excluded.credential_id,
                plan = excluded.plan,
                enabled = excluded.enabled,
                limits = excluded.limits,
                notes = excluded.notes
            """,
            (
                account.id,
                account.provider_id,
                account.label,
                account.credential_id,
                account.plan,
                1 if account.enabled else 0,
                _json(account.limits),
                account.created_at.strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z",
                account.notes,
            ),
        )

    def provider(self, provider_id: str) -> Any:
        """Instantiate (or reuse) the adapter for ``provider_id``."""
        if provider_id not in self.registry._records:
            if f"{provider_id}.local" in self.registry._records:
                return self.registry.get(f"{provider_id}.local")
            for k in self.registry._records:
                if k.startswith(f"{provider_id}."):
                    return self.registry.get(k)
        return self.registry.get(provider_id)

    def resolve_credentials(self, credential_id: str) -> dict[str, Any]:
        """Return decrypted credentials for ``credential_id`` (never log the result)."""
        return self.vault.get(credential_id)


def _json(value: Any) -> str:
    import json

    return json.dumps(value, ensure_ascii=False, sort_keys=True)


def _egress_router(ctx: Context) -> Any:
    """Build the egress router from ``config/egress.yaml``; ``None`` when rotation is off.

    Failure modes:
        * ``ValidationError`` when an endpoint row cannot be parsed (raised by the pool).
    """
    from aesp.net import EgressRouter

    try:
        cfg = ctx.config.egress()
    except Exception:  # pragma: no cover - config store without egress support
        return None
    try:
        return EgressRouter.from_config(cfg, root=ctx.config.root, clock=ctx.clock)
    except ValidationError:
        raise

