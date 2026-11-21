"""Success and error response envelopes, headers, and exception handlers (SPEC-00 §7, §11)."""

from __future__ import annotations

from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any

from fastapi import Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException

from aesp.core.errors import (
    DEFAULT_RETRYABLE,
    HTTP_STATUS,
    AespError,
    ErrorCode,
)


def format_iso(dt: datetime | None = None) -> str:
    """Format datetime in UTC ISO-8601 with millisecond precision and 'Z' suffix."""
    if dt is None:
        dt = datetime.now(UTC)
    elif dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    else:
        dt = dt.astimezone(UTC)
    return dt.strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


def build_success_envelope(
    data: Any,
    request_id: str,
    revision: int = 1,
) -> dict[str, Any]:
    """Standard success envelope matching SPEC-00 §11 and API.md §1."""
    return {
        "ok": True,
        "data": data,
        "meta": {
            "request_id": request_id,
            "revision": revision,
        },
    }


def build_error_envelope(
    code: str | ErrorCode,
    message: str,
    retryable: bool,
    details: Mapping[str, Any] | None,
    request_id: str,
) -> dict[str, Any]:
    """Standard error envelope matching SPEC-00 §11 and API.md §1."""
    code_str = code.value if isinstance(code, ErrorCode) else str(code)
    return {
        "ok": False,
        "error": {
            "code": code_str,
            "message": message,
            "retryable": retryable,
            "details": dict(details or {}),
            "request_id": request_id,
        },
    }


def make_response(
    data: Any,
    status_code: int = 200,
    request_id: str = "",
    revision: int = 1,
    headers: dict[str, str] | None = None,
) -> JSONResponse:
    """Construct an enveloped JSONResponse with diagnostic headers."""
    resp_headers = dict(headers or {})
    if request_id:
        resp_headers["X-Request-Id"] = request_id
    resp_headers["X-Config-Revision"] = str(revision)

    envelope = build_success_envelope(data, request_id=request_id, revision=revision)
    return JSONResponse(status_code=status_code, content=envelope, headers=resp_headers)


def make_error_response(
    code: str | ErrorCode,
    message: str,
    status_code: int,
    retryable: bool,
    details: Mapping[str, Any] | None,
    request_id: str = "",
    revision: int = 1,
    headers: dict[str, str] | None = None,
) -> JSONResponse:
    """Construct an error JSONResponse with envelope and diagnostic headers."""
    resp_headers = dict(headers or {})
    if request_id:
        resp_headers["X-Request-Id"] = request_id
    resp_headers["X-Config-Revision"] = str(revision)
    if retryable and "Retry-After" not in resp_headers:
        retry_after = "5"
        if details and "retry_after_s" in details:
            retry_after = str(details["retry_after_s"])
        resp_headers["Retry-After"] = retry_after

    envelope = build_error_envelope(
        code=code,
        message=message,
        retryable=retryable,
        details=details,
        request_id=request_id,
    )
    return JSONResponse(status_code=status_code, content=envelope, headers=resp_headers)


def get_request_id_from_request(request: Request) -> str:
    """Read request_id from request.state or generate fallback."""
    req_id = getattr(request.state, "request_id", None)
    if not req_id:
        req_id = request.headers.get("X-Request-Id", "")
    return req_id or "req_unknown"


def get_revision_from_request(request: Request) -> int:
    """Read active configuration revision from request.app.state."""
    cfg = getattr(request.app.state, "config", None)
    if cfg is not None and hasattr(cfg, "revision"):
        return int(cfg.revision)
    return 1


async def aesp_error_handler(request: Request, exc: AespError) -> JSONResponse:
    """Translate AespError to HTTP status and standard error envelope."""
    request_id = get_request_id_from_request(request)
    revision = get_revision_from_request(request)
    status_code = HTTP_STATUS.get(exc.code, 500)
    retryable = exc.retryable
    return make_error_response(
        code=exc.code,
        message=exc.message,
        status_code=status_code,
        retryable=retryable,
        details=exc.details,
        request_id=request_id,
        revision=revision,
    )


async def validation_error_handler(request: Request, exc: RequestValidationError) -> JSONResponse:
    """Translate FastAPI/Pydantic validation errors to E_VALIDATION with field paths."""
    request_id = get_request_id_from_request(request)
    revision = get_revision_from_request(request)
    issues = []
    for err in exc.errors():
        loc = err.get("loc", ())
        field_parts = [str(part) for part in loc if part not in ("body",)]
        field = ".".join(field_parts) if field_parts else "body"
        issues.append({
            "field": field,
            "level": "error",
            "message": err.get("msg", "Invalid value"),
        })

    return make_error_response(
        code=ErrorCode.E_VALIDATION,
        message="Payload failed schema validation",
        status_code=422,
        retryable=False,
        details={"issues": issues},
        request_id=request_id,
        revision=revision,
    )


async def http_exception_handler(request: Request, exc: StarletteHTTPException) -> JSONResponse:
    """Translate Starlette HTTP exceptions into consistent error envelope."""
    request_id = get_request_id_from_request(request)
    revision = get_revision_from_request(request)

    status_code = exc.status_code
    if status_code == 404:
        code = ErrorCode.E_NOT_FOUND
        message = str(exc.detail) if exc.detail else "Not found"
        details = {"path": request.url.path}
    elif status_code == 401:
        code = ErrorCode.E_AUTH
        message = str(exc.detail) if exc.detail else "Authentication required"
        details = {}
    elif status_code == 403:
        code = ErrorCode.E_FORBIDDEN
        message = str(exc.detail) if exc.detail else "Forbidden"
        details = {}
    elif status_code == 405:
        code = ErrorCode.E_VALIDATION
        message = f"Method {request.method} not allowed for {request.url.path}"
        details = {"method": request.method, "path": request.url.path}
    elif status_code == 412:
        code = ErrorCode.E_PRECONDITION
        message = str(exc.detail) if exc.detail else "Precondition failed"
        details = {}
    else:
        code = ErrorCode.E_INTERNAL
        message = str(exc.detail) if exc.detail else f"HTTP error {status_code}"
        details = {"status_code": status_code}

    retryable = DEFAULT_RETRYABLE.get(code, False)
    return make_error_response(
        code=code,
        message=message,
        status_code=status_code,
        retryable=retryable,
        details=details,
        request_id=request_id,
        revision=revision,
    )


async def generic_exception_handler(request: Request, exc: Exception) -> JSONResponse:
    """Catch-all unhandled exception handler emitting E_INTERNAL."""
    request_id = get_request_id_from_request(request)
    revision = get_revision_from_request(request)
    return make_error_response(
        code=ErrorCode.E_INTERNAL,
        message="Internal server error",
        status_code=500,
        retryable=True,
        details={"component": "api", "recovery_action": "retry"},
        request_id=request_id,
        revision=revision,
    )
