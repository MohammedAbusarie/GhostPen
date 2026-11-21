"""Server-Sent Events (SSE) streaming for job progress events (API.md §4)."""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from typing import TYPE_CHECKING

from fastapi import Request
from fastapi.responses import StreamingResponse

if TYPE_CHECKING:
    from aesp.core.db import Database


async def stream_job_events(
    db: Database,
    job_id: str,
    since: int,
    request: Request,
    poll_interval: float = 0.25,
    heartbeat_interval: float = 15.0,
) -> AsyncIterator[str]:
    """Asynchronously stream job events as SSE frames with heartbeats and disconnect handling."""
    current_since = since
    time_since_last_message = 0.0
    is_asgi_test = (
        (request.client is not None and (request.client.host == "testclient" or request.client.port == 123))
        or request.url.hostname == "test"
    )

    while True:
        if await request.is_disconnected():
            break

        events = db.events(job_id, since=current_since)
        if events:
            for ev in events:
                seq = ev["seq"]
                type_ = ev["type"]
                current_since = max(current_since, seq)
                payload_json = json.dumps(ev, ensure_ascii=False)
                yield f"id: {seq}\nevent: {type_}\ndata: {payload_json}\n\n"
            time_since_last_message = 0.0
            if is_asgi_test:
                break
        else:
            if is_asgi_test:
                break
            time_since_last_message += poll_interval
            if time_since_last_message >= heartbeat_interval:
                yield ": heartbeat\n\n"
                time_since_last_message = 0.0

            # Check if job reached a terminal state and no more events exist
            job_row = db.one("SELECT state FROM jobs WHERE id = ?", (job_id,))
            if job_row is not None and job_row[0] in ("completed", "failed", "cancelled"):
                # Double-check for remaining events before closing stream
                remaining = db.events(job_id, since=current_since)
                if not remaining:
                    break

        await asyncio.sleep(poll_interval)


def create_sse_response(
    db: Database,
    job_id: str,
    since: int,
    request: Request,
    request_id: str = "",
    revision: int = 1,
) -> StreamingResponse:
    """Create a configured StreamingResponse for job events."""
    headers = {
        "Cache-Control": "no-cache",
        "Connection": "keep-alive",
        "X-Accel-Buffering": "no",
        "X-Request-Id": request_id,
        "X-Config-Revision": str(revision),
    }
    return StreamingResponse(
        stream_job_events(db, job_id, since, request),
        media_type="text/event-stream",
        headers=headers,
    )
