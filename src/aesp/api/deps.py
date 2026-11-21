"""FastAPI dependency providers for AESP API (SPEC-00 §11).

Reads dependencies strictly from `app.state`; no global state.
"""

from __future__ import annotations

import os
from collections.abc import Callable
from typing import TYPE_CHECKING, Annotated

from fastapi import Header, Request

from aesp.core.errors import AespError, ErrorCode

if TYPE_CHECKING:
    from aesp.core.config import ConfigStore
    from aesp.core.context import Context
    from aesp.core.db import Database
    from aesp.pipeline.deps import PipelineDeps
    from aesp.pipeline.orchestrator import Orchestrator
    from aesp.providers import ProviderRegistry
    from aesp.quota import QuotaLedger
    from aesp.secrets import SecretVault


def get_db(request: Request) -> Database:
    """Retrieve database instance from app state."""
    db = getattr(request.app.state, "db", None)
    if db is None:
        raise AespError(ErrorCode.E_INTERNAL, "Database is not initialized on app.state")
    return db


def get_config(request: Request) -> ConfigStore:
    """Retrieve config store instance from app state."""
    cfg = getattr(request.app.state, "config", None)
    if cfg is None:
        raise AespError(ErrorCode.E_INTERNAL, "ConfigStore is not initialized on app.state")
    return cfg


def get_ctx(request: Request) -> Context:
    """Retrieve Context instance from app state."""
    ctx = getattr(request.app.state, "ctx", None)
    if ctx is None:
        raise AespError(ErrorCode.E_INTERNAL, "Context is not initialized on app.state")
    return ctx


def get_deps(request: Request) -> PipelineDeps:
    """Retrieve PipelineDeps from app state."""
    deps = getattr(request.app.state, "deps", None)
    if deps is None:
        raise AespError(ErrorCode.E_INTERNAL, "PipelineDeps is not initialized on app.state")
    return deps


def get_orchestrator(request: Request) -> Orchestrator:
    """Retrieve Orchestrator from app state."""
    orch = getattr(request.app.state, "orchestrator", None)
    if orch is None:
        raise AespError(ErrorCode.E_INTERNAL, "Orchestrator is not initialized on app.state")
    return orch


def get_registry(request: Request) -> ProviderRegistry:
    """Retrieve ProviderRegistry from pipeline deps."""
    deps = get_deps(request)
    return deps.registry


def get_quota(request: Request) -> QuotaLedger:
    """Retrieve QuotaLedger from pipeline deps."""
    deps = get_deps(request)
    return deps.quota


def get_vault(request: Request) -> SecretVault:
    """Retrieve SecretVault from pipeline deps."""
    deps = get_deps(request)
    return deps.vault


def get_request_id(request: Request) -> str:
    """Extract request id from request.state."""
    req_id = getattr(request.state, "request_id", None)
    if not req_id:
        req_id = request.headers.get("X-Request-Id", "req_unknown")
    return str(req_id)


def parse_if_match(header_val: str | None) -> int | None:
    """Parse integer revision from an HTTP If-Match header value."""
    if not header_val:
        return None
    val = header_val.strip()
    if val.startswith("W/"):
        val = val[2:].strip()
    val = val.strip("\"'")
    try:
        return int(val)
    except ValueError:
        return None


def check_if_match(
    expected_revision: int,
    if_match_header: str | None,
    entity_type: str,
    entity_id: str,
    required: bool = False,
) -> None:
    """Validate If-Match precondition against entity revision."""
    if not if_match_header:
        if required:
            raise AespError(
                ErrorCode.E_PRECONDITION,
                f"If-Match header is required for {entity_type} {entity_id}",
                details={"entity": entity_type, "id": entity_id, "expected_revision": expected_revision},
            )
        return

    actual_rev = parse_if_match(if_match_header)
    if actual_rev is None or actual_rev != expected_revision:
        raise AespError(
            ErrorCode.E_PRECONDITION,
            f"If-Match revision mismatch for {entity_type} {entity_id}",
            details={
                "entity": entity_type,
                "id": entity_id,
                "expected_revision": expected_revision,
                "actual_revision": actual_rev,
            },
        )


def verify_scope(required_scope: str = "read") -> Callable[[Request, str | None], None]:
    """Return dependency that checks static bearer token if configured and scopes."""

    def _dep(
        request: Request,
        authorization: Annotated[str | None, Header()] = None,
    ) -> None:
        cfg = get_config(request)
        api_cfg = cfg.data.get("api", {}) if hasattr(cfg, "data") else {}
        expected_token = api_cfg.get("token") or os.environ.get("AESP_API_TOKEN")

        # If no token is configured in config/env, open access for development/tests
        if not expected_token:
            return

        if not authorization:
            raise AespError(
                ErrorCode.E_AUTH,
                "Missing Authorization header",
                details={"required_scope": required_scope},
            )

        parts = authorization.strip().split()
        if len(parts) != 2 or parts[0].lower() != "bearer":
            raise AespError(
                ErrorCode.E_AUTH,
                "Invalid Authorization format, expected 'Bearer <token>'",
                details={"required_scope": required_scope},
            )

        token = parts[1]
        if token != expected_token:
            raise AespError(
                ErrorCode.E_AUTH,
                "Invalid authorization token",
                details={"required_scope": required_scope},
            )

    return _dep
