"""Explicit dependency container handed to every service (no module-level globals)."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, Protocol

from aesp.core.config import ConfigStore
from aesp.core.db import Database


class Clock(Protocol):
    def now(self) -> datetime: ...


@dataclass(slots=True)
class SystemClock:
    def now(self) -> datetime:
        return datetime.now(UTC)


@dataclass(slots=True)
class Context:
    """Everything a service is allowed to touch, injected explicitly."""

    db: Database
    config: ConfigStore
    clock: Clock = field(default_factory=SystemClock)
    request_id: str | None = None
    extras: dict[str, Any] = field(default_factory=dict)
    on_event: Callable[[str, str, dict[str, Any]], None] | None = None

    def now_iso(self) -> str:
        return self.clock.now().strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"

    def emit(self, job_id: str, type_: str, payload: dict[str, Any] | None = None) -> None:
        at = self.now_iso()
        self.db.append_event(job_id, at, type_, payload)
        if self.on_event is not None:
            self.on_event(job_id, type_, payload or {})

    def with_extras(self, **values: Any) -> Context:
        merged = {**self.extras, **values}
        return Context(
            db=self.db,
            config=self.config,
            clock=self.clock,
            request_id=self.request_id,
            extras=merged,
            on_event=self.on_event,
        )
