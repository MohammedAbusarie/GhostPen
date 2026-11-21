"""Exporter contract shared by every output format (SPEC-00 §10)."""

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path
from typing import Any, Protocol, runtime_checkable

from pydantic import Field

from aesp.core.models import ApprovalPayload, Job, Passage, StrictModel


class ExportResult(StrictModel):
    """What the caller gets back after a successful export."""

    path: str
    format: str
    manifest: dict[str, Any] = Field(default_factory=dict)


@runtime_checkable
class Exporter(Protocol):
    """One output format; ``export`` writes a single file and returns its path."""

    name: str

    def export(
        self,
        job: Job,
        passages: Sequence[Passage],
        approvals: Sequence[ApprovalPayload],
        out_dir: str | Path,
    ) -> str: ...
