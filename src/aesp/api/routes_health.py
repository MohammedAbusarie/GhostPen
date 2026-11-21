"""Health, metadata, and configuration routes (API.md §2.1)."""

from __future__ import annotations

import json
import time
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Request

from aesp.api.deps import get_config, get_db, get_request_id, verify_scope
from aesp.api.envelope import format_iso, make_response
from aesp.api.schemas import ConfigReloadRequest
from aesp.core.config import ConfigStore
from aesp.core.db import Database

router = APIRouter(prefix="/v1", tags=["health"])

_START_TIME = time.time()
_REDACT_TERMS = ("key", "token", "secret", "password", "authorization")


def _redact_secrets(data: Any) -> Any:
    if isinstance(data, dict):
        new_dict: dict[str, Any] = {}
        for k, v in data.items():
            k_lower = str(k).lower()
            if any(term in k_lower for term in _REDACT_TERMS):
                new_dict[k] = "***"
            else:
                new_dict[k] = _redact_secrets(v)
        return new_dict
    elif isinstance(data, list):
        return [_redact_secrets(item) for item in data]
    return data


@router.get("/health", dependencies=[Depends(verify_scope("read"))])
def get_health(
    request: Request,
    db: Annotated[Database, Depends(get_db)],
    config: Annotated[ConfigStore, Depends(get_config)],
) -> Any:
    """Return process health, SQLite schema version, and uptime."""
    req_id = get_request_id(request)
    schema_row = db.one("SELECT value FROM meta WHERE key = 'schema_version'")
    schema_ver = int(schema_row[0]) if schema_row else 1
    uptime_s = round(time.time() - _START_TIME, 2)

    data = {
        "ok": True,
        "version": "0.1.0",
        "db_schema": schema_ver,
        "uptime_s": uptime_s,
    }
    return make_response(data, request_id=req_id, revision=config.revision)


@router.get("/config", dependencies=[Depends(verify_scope("read"))])
def get_config_endpoint(
    request: Request,
    config: Annotated[ConfigStore, Depends(get_config)],
) -> Any:
    """Return composed configuration with sensitive keys redacted."""
    req_id = get_request_id(request)
    redacted_data = _redact_secrets(config.data)
    data = {
        "revision": config.revision,
        "digest": config.digest,
        **redacted_data,
    }
    return make_response(data, request_id=req_id, revision=config.revision)


@router.post("/config/reload", dependencies=[Depends(verify_scope("admin"))])
def reload_config(
    body: ConfigReloadRequest,
    request: Request,
    db: Annotated[Database, Depends(get_db)],
    config: Annotated[ConfigStore, Depends(get_config)],
) -> Any:
    """Atomically reload YAML configuration from disk and record revision."""
    req_id = get_request_id(request)
    old_digest = config.digest
    old_revision = config.revision

    if not body.validate_only:
        new_revision = config.reload()
        # If digest changed, record to config_revisions table
        if config.digest != old_digest or new_revision > old_revision:
            now_str = format_iso()
            db.execute(
                """
                INSERT INTO config_revisions (at, source, digest, payload)
                VALUES (?, ?, ?, ?)
                """,
                (now_str, "POST /v1/config/reload", config.digest, json.dumps(config.documents, ensure_ascii=False)),
            )

    changed_files = list(config.documents.keys())
    data = {
        "revision": config.revision,
        "changed": changed_files,
    }
    return make_response(data, request_id=req_id, revision=config.revision)


@router.get("/config/revision", dependencies=[Depends(verify_scope("read"))])
def get_config_revision(
    request: Request,
    config: Annotated[ConfigStore, Depends(get_config)],
) -> Any:
    """Poll the active configuration revision and digest."""
    req_id = get_request_id(request)
    data = {
        "revision": config.revision,
        "digest": config.digest,
        "at": format_iso(),
    }
    return make_response(data, request_id=req_id, revision=config.revision)
