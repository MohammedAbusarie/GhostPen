"""Idempotency-Key handling for mutating POST requests (SPEC-00 §11, API.md §1)."""

from __future__ import annotations

import hashlib
import json
from datetime import UTC, datetime, timedelta

from starlette.middleware.base import BaseHTTPMiddleware, RequestResponseEndpoint
from starlette.requests import Request
from starlette.responses import JSONResponse, Response

from aesp.api.envelope import make_error_response
from aesp.core.errors import ErrorCode


def _parse_iso(s: str) -> datetime:
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    return datetime.fromisoformat(s)


def _format_iso(dt: datetime) -> str:
    return dt.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


class IdempotencyMiddleware(BaseHTTPMiddleware):
    """Middleware enforcing 24-hour Idempotency-Key semantics on POST requests."""

    async def dispatch(self, request: Request, call_next: RequestResponseEndpoint) -> Response:
        if request.method != "POST":
            return await call_next(request)

        key = request.headers.get("Idempotency-Key")
        if not key:
            return await call_next(request)

        cfg = getattr(request.app.state, "config", None)
        revision = getattr(cfg, "revision", 1)
        req_id = getattr(request.state, "request_id", None) or "req_idempotency"

        # Validate key length and ASCII characters
        if not (1 <= len(key) <= 128) or not key.isascii():
            return make_error_response(
                code=ErrorCode.E_VALIDATION,
                message="Idempotency-Key header must be 1 to 128 ASCII characters",
                status_code=422,
                retryable=False,
                details={"issues": [{"field": "Idempotency-Key", "message": "invalid length or non-ASCII"}]},
                request_id=req_id,
                revision=revision,
            )

        db = getattr(request.app.state, "db", None)
        if db is None:
            return await call_next(request)

        # Read and cache request body
        body_bytes = await request.body()
        req_hash = hashlib.sha256(body_bytes).hexdigest()
        scope = f"POST {request.url.path}"
        now = datetime.now(UTC)

        # Check existing idempotency record
        row = db.one(
            "SELECT request_hash, response, status, created_at, expires_at FROM idempotency WHERE key = ?",
            (key,),
        )
        if row is not None:
            expires_at = _parse_iso(str(row["expires_at"]))
            if now < expires_at:
                stored_hash = str(row["request_hash"])
                if stored_hash != req_hash:
                    return make_error_response(
                        code=ErrorCode.E_IDEMPOTENCY,
                        message="Same Idempotency-Key reused with different request payload",
                        status_code=409,
                        retryable=False,
                        details={
                            "key": key,
                            "scope": scope,
                            "expected_hash": stored_hash,
                            "actual_hash": req_hash,
                        },
                        request_id=req_id,
                        revision=revision,
                    )

                # Replay stored response
                stored_payload = json.loads(row["response"])
                stored_status = int(row["status"])
                req_id = getattr(request.state, "request_id", None) or "req_idempotent_replay"
                cfg = getattr(request.app.state, "config", None)
                revision = getattr(cfg, "revision", 1)

                headers = {
                    "X-Request-Id": req_id,
                    "X-Config-Revision": str(revision),
                    "Idempotent-Replayed": "true",
                }
                return JSONResponse(status_code=stored_status, content=stored_payload, headers=headers)
            else:
                # Expired key; remove old row
                db.execute("DELETE FROM idempotency WHERE key = ?", (key,))

        # Execute downstream handlers
        response = await call_next(request)

        # Only cache non-5xx responses (2xx, 3xx, 4xx)
        if response.status_code < 500:
            # Consume response body to store and return fresh Response
            response_body = [section async for section in response.body_iterator]
            full_body = b"".join(response_body)

            try:
                # Validate response is JSON before caching
                parsed_json = json.loads(full_body.decode("utf-8"))
                expires_iso = _format_iso(now + timedelta(hours=24))
                created_iso = _format_iso(now)

                db.execute(
                    """
                    INSERT INTO idempotency (key, scope, request_hash, response, status, created_at, expires_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(key) DO UPDATE SET
                        request_hash = excluded.request_hash,
                        response = excluded.response,
                        status = excluded.status,
                        created_at = excluded.created_at,
                        expires_at = excluded.expires_at
                    """,
                    (
                        key,
                        scope,
                        req_hash,
                        json.dumps(parsed_json, ensure_ascii=False),
                        response.status_code,
                        created_iso,
                        expires_iso,
                    ),
                )
            except Exception:
                pass  # If body cannot be decoded or parsed as JSON, don't break response

            return Response(
                content=full_body,
                status_code=response.status_code,
                headers=dict(response.headers),
                media_type=response.media_type,
            )

        return response
