"""Error taxonomy (SPEC-00 §7). Codes are stable API surface: never renumber them."""

from __future__ import annotations

from collections.abc import Mapping
from enum import StrEnum
from typing import Any


class ErrorCode(StrEnum):
    E_VALIDATION = "E_VALIDATION"
    E_AUTH = "E_AUTH"
    E_FORBIDDEN = "E_FORBIDDEN"
    E_NOT_FOUND = "E_NOT_FOUND"
    E_CONFLICT = "E_CONFLICT"
    E_IDEMPOTENCY = "E_IDEMPOTENCY"
    E_UNSUPPORTED_CAPABILITY = "E_UNSUPPORTED_CAPABILITY"
    E_QUOTA_EXCEEDED = "E_QUOTA_EXCEEDED"
    E_BUDGET_LOCKED = "E_BUDGET_LOCKED"
    E_RATE_LIMITED = "E_RATE_LIMITED"
    E_PROVIDER_UNAVAILABLE = "E_PROVIDER_UNAVAILABLE"
    E_PROVIDER_UPSTREAM = "E_PROVIDER_UPSTREAM"
    E_PROVIDER_SCHEMA = "E_PROVIDER_SCHEMA"
    E_DELIMITER_INTEGRITY = "E_DELIMITER_INTEGRITY"
    E_GUARDRAIL_VIOLATION = "E_GUARDRAIL_VIOLATION"
    E_APPROVAL_REQUIRED = "E_APPROVAL_REQUIRED"
    E_PRECONDITION = "E_PRECONDITION"
    E_INTERNAL = "E_INTERNAL"


HTTP_STATUS: dict[ErrorCode, int] = {
    ErrorCode.E_VALIDATION: 422,
    ErrorCode.E_AUTH: 401,
    ErrorCode.E_FORBIDDEN: 403,
    ErrorCode.E_NOT_FOUND: 404,
    ErrorCode.E_CONFLICT: 409,
    ErrorCode.E_IDEMPOTENCY: 409,
    ErrorCode.E_UNSUPPORTED_CAPABILITY: 400,
    ErrorCode.E_QUOTA_EXCEEDED: 429,
    ErrorCode.E_BUDGET_LOCKED: 402,
    ErrorCode.E_RATE_LIMITED: 429,
    ErrorCode.E_PROVIDER_UNAVAILABLE: 503,
    ErrorCode.E_PROVIDER_UPSTREAM: 502,
    ErrorCode.E_PROVIDER_SCHEMA: 502,
    ErrorCode.E_DELIMITER_INTEGRITY: 502,
    ErrorCode.E_GUARDRAIL_VIOLATION: 422,
    ErrorCode.E_APPROVAL_REQUIRED: 409,
    ErrorCode.E_PRECONDITION: 412,
    ErrorCode.E_INTERNAL: 500,
}

DEFAULT_RETRYABLE: dict[ErrorCode, bool] = {
    ErrorCode.E_QUOTA_EXCEEDED: True,
    ErrorCode.E_RATE_LIMITED: True,
    ErrorCode.E_PROVIDER_UNAVAILABLE: True,
    ErrorCode.E_PROVIDER_UPSTREAM: True,
    ErrorCode.E_DELIMITER_INTEGRITY: True,
    ErrorCode.E_INTERNAL: True,
}


class AespError(Exception):
    """Base error for every failure surfaced through the API."""

    def __init__(
        self,
        code: ErrorCode,
        message: str,
        *,
        retryable: bool | None = None,
        details: Mapping[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.retryable = DEFAULT_RETRYABLE.get(code, False) if retryable is None else retryable
        self.details = dict(details or {})

    @property
    def http_status(self) -> int:
        return HTTP_STATUS[self.code]

    def to_dict(self, request_id: str | None = None) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "code": str(self.code),
            "message": self.message,
            "retryable": self.retryable,
            "details": self.details,
        }
        if request_id:
            payload["request_id"] = request_id
        return payload

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        return f"AespError({self.code}, {self.message!r}, retryable={self.retryable})"


class ValidationError(AespError):
    def __init__(self, message: str, issues: list[Any] | None = None) -> None:
        super().__init__(ErrorCode.E_VALIDATION, message, details={"issues": issues or []})


class NotFoundError(AespError):
    """Unknown entity.

    Two call shapes are supported: ``NotFoundError("job", job_id)`` for the canonical
    ``<kind> <id> not found`` message, and ``NotFoundError("Job job_01ABC not found")`` when the
    caller already has a fully formed sentence.
    """

    def __init__(self, kind: str, ident: str | None = None) -> None:
        if ident is None:
            super().__init__(ErrorCode.E_NOT_FOUND, kind, details={})
        else:
            super().__init__(
                ErrorCode.E_NOT_FOUND,
                f"{kind} {ident} not found",
                details={"kind": kind, "id": ident},
            )


class ConflictError(AespError):
    def __init__(self, message: str, **details: Any) -> None:
        super().__init__(ErrorCode.E_CONFLICT, message, details=details)


class UnsupportedCapabilityError(AespError):
    def __init__(self, message: str, **details: Any) -> None:
        super().__init__(ErrorCode.E_UNSUPPORTED_CAPABILITY, message, details=details)


class QuotaExceededError(AespError):
    def __init__(self, scope: str, message: str, **details: Any) -> None:
        super().__init__(ErrorCode.E_QUOTA_EXCEEDED, message, details={"scope": scope, **details})


class BudgetLockedError(AespError):
    def __init__(self, scope: str, message: str, **details: Any) -> None:
        super().__init__(ErrorCode.E_BUDGET_LOCKED, message, details={"scope": scope, **details})


class DelimiterIntegrityError(AespError):
    def __init__(self, message: str, report: Mapping[str, Any] | None = None) -> None:
        super().__init__(ErrorCode.E_DELIMITER_INTEGRITY, message, details={"integrity": dict(report or {})})


class GuardrailViolation(AespError):
    def __init__(self, rule: str, message: str, **details: Any) -> None:
        super().__init__(ErrorCode.E_GUARDRAIL_VIOLATION, message, details={"rule": rule, **details})
