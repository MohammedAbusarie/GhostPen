"""Machine-readable export of a completed job (entry point ``aesp.export.json_export``)."""

from __future__ import annotations

import json
from collections.abc import Sequence
from pathlib import Path

from aesp.core.models import ApprovalPayload, Job, Passage
from aesp.export.base import ExportResult
from aesp.postedit.diff import to_dict


class JsonExporter:
    """Write one ``<job>.json`` document with the job, passages and approvals."""

    name = "json"

    def export(
        self,
        job: Job,
        passages: Sequence[Passage],
        approvals: Sequence[ApprovalPayload],
        out_dir: str | Path,
    ) -> str:
        """Write the export and return its path; the directory is created if missing."""
        target = Path(out_dir)
        target.mkdir(parents=True, exist_ok=True)
        path = target / f"{job.id}.json"
        document = {
            "job": job.model_dump(mode="json"),
            "passages": [passage.model_dump(mode="json") for passage in passages],
            "approvals": [to_dict(payload) for payload in approvals],
            "summary": {
                "passages": len(passages),
                "approvals": len(approvals),
                "approved": sum(
                    1 for payload in approvals if str(payload.state) in ("approved", "exported")
                ),
                "partially_approved": sum(
                    1 for payload in approvals if str(payload.state) == "partially_approved"
                ),
            },
        }
        path.write_text(json.dumps(document, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        return str(path)


__all__ = ["ExportResult", "JsonExporter"]
