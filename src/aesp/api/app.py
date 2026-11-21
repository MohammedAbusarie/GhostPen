"""FastAPI application factory for AESP agent-facing HTTP API (SPEC-00 §11)."""

from __future__ import annotations

import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.middleware.base import BaseHTTPMiddleware, RequestResponseEndpoint
from starlette.responses import JSONResponse, Response

from aesp.api.envelope import (
    aesp_error_handler,
    generic_exception_handler,
    http_exception_handler,
    validation_error_handler,
)
from aesp.api.idempotency import IdempotencyMiddleware
from aesp.api.routes_admin import router as router_admin
from aesp.api.routes_approvals import router as router_approvals
from aesp.api.routes_batches import router as router_batches
from aesp.api.routes_documents import router as router_documents
from aesp.api.routes_health import router as router_health
from aesp.api.routes_jobs import router as router_jobs
from aesp.api.routes_tools import router as router_tools
from aesp.core.config import ConfigStore
from aesp.core.context import Context
from aesp.core.db import Database
from aesp.core.errors import AespError, ErrorCode
from aesp.core.ids import new_id
from aesp.pipeline.deps import PipelineDeps
from aesp.pipeline.orchestrator import Orchestrator
from aesp.quota import ensure_views


class RequestContextMiddleware(BaseHTTPMiddleware):
    """Assigns X-Request-Id (req_<ULID>), measures latency, and sets diagnostic headers."""

    async def dispatch(self, request: Request, call_next: RequestResponseEndpoint) -> Response:
        req_id = request.headers.get("X-Request-Id")
        if not req_id:
            req_id = new_id("request")
        request.state.request_id = req_id

        start_time = time.perf_counter()
        response = await call_next(request)
        duration_ms = (time.perf_counter() - start_time) * 1000.0

        response.headers["X-Request-Id"] = req_id
        response.headers["X-Process-Time-Ms"] = f"{duration_ms:.2f}"

        cfg = getattr(request.app.state, "config", None)
        if cfg is not None and hasattr(cfg, "revision"):
            response.headers["X-Config-Revision"] = str(cfg.revision)

        return response


class BodySizeLimitMiddleware(BaseHTTPMiddleware):
    """Enforces body size limit (50 MB default)."""

    def __init__(self, app: FastAPI, max_bytes: int = 50 * 1024 * 1024) -> None:
        super().__init__(app)
        self.max_bytes = max_bytes

    async def dispatch(self, request: Request, call_next: RequestResponseEndpoint) -> Response:
        content_length = request.headers.get("content-length")
        if content_length:
            try:
                length = int(content_length)
                if length > self.max_bytes:
                    req_id = getattr(request.state, "request_id", "req_unknown")
                    envelope = {
                        "ok": False,
                        "error": {
                            "code": ErrorCode.E_VALIDATION.value,
                            "message": f"Request body too large ({length} > {self.max_bytes} bytes)",
                            "retryable": False,
                            "details": {"max_bytes": self.max_bytes, "actual_bytes": length},
                            "request_id": req_id,
                        },
                    }
                    return JSONResponse(status_code=413, content=envelope)
            except ValueError:
                pass

        return await call_next(request)


def create_app(
    config: ConfigStore | None = None,
    db: Database | None = None,
    deps: PipelineDeps | None = None,
) -> FastAPI:
    """Create and configure a FastAPI application instance."""

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        # Initialize collaborators if not pre-populated
        if not hasattr(app.state, "deps") or app.state.deps is None:
            active_db = getattr(app.state, "db", None) or Database.open(":memory:")
            active_cfg = getattr(app.state, "config", None) or ConfigStore.load("config")
            active_ctx = getattr(app.state, "ctx", None) or Context(db=active_db, config=active_cfg)
            active_deps = PipelineDeps.from_context(active_ctx)
            active_orch = Orchestrator(active_deps)

            app.state.db = active_db
            app.state.config = active_cfg
            app.state.ctx = active_ctx
            app.state.deps = active_deps
            app.state.orchestrator = active_orch

        ensure_views(app.state.db)
        yield

    app = FastAPI(
        title="AESP Agent-Facing API",
        version="0.1.0",
        lifespan=lifespan,
        docs_url=None,
        redoc_url=None,
        openapi_url="/v1/openapi.json",
    )

    # Pre-populate state if passed directly into factory
    if deps is not None:
        app.state.deps = deps
        app.state.db = deps.db
        app.state.config = deps.config
        app.state.ctx = deps.ctx
        app.state.orchestrator = Orchestrator(deps)
    else:
        if db is not None:
            app.state.db = db
        if config is not None:
            app.state.config = config
        if db is not None and config is not None:
            ctx = Context(db=db, config=config)
            app.state.ctx = ctx
            pipeline_deps = PipelineDeps.from_context(ctx)
            app.state.deps = pipeline_deps
            app.state.orchestrator = Orchestrator(pipeline_deps)

    # Install middleware (order matters: innermost executed last)
    app.add_middleware(IdempotencyMiddleware)
    app.add_middleware(BodySizeLimitMiddleware)
    app.add_middleware(RequestContextMiddleware)

    # Register exception handlers
    app.add_exception_handler(AespError, aesp_error_handler)  # type: ignore[arg-type]
    app.add_exception_handler(RequestValidationError, validation_error_handler)  # type: ignore[arg-type]
    app.add_exception_handler(StarletteHTTPException, http_exception_handler)  # type: ignore[arg-type]
    app.add_exception_handler(Exception, generic_exception_handler)

    # Mount routers under /v1
    app.include_router(router_health)
    app.include_router(router_documents)
    app.include_router(router_jobs)
    app.include_router(router_batches)
    app.include_router(router_approvals)
    app.include_router(router_admin)
    app.include_router(router_tools)

    return app
