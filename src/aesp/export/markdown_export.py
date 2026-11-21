"""Readable review copy of a completed job: original, refined, edits, decisions."""

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path

from aesp.core.models import ApprovalPayload, Job, Passage


class MarkdownExporter:
    """Write one ``<job>.md`` review document with a section per passage."""

    name = "markdown"

    def export(
        self,
        job: Job,
        passages: Sequence[Passage],
        approvals: Sequence[ApprovalPayload],
        out_dir: str | Path,
    ) -> str:
        """Write the review copy and return its path."""
        target = Path(out_dir)
        target.mkdir(parents=True, exist_ok=True)
        path = target / f"{job.id}.md"
        by_passage = {payload.passage_id: payload for payload in approvals}

        lines: list[str] = [
            f"# AESP review — {job.id}",
            "",
            f"- document: `{job.doc_id}`",
            f"- provider: `{job.provider_id}` / account `{job.account_id}`",
            f"- state: `{job.state}`",
            f"- passages: {len(passages)}",
            "",
        ]
        for passage in sorted(passages, key=lambda item: item.order):
            payload = by_passage.get(passage.id)
            lines.extend(
                [
                    f"## Passage {passage.order} (page {passage.page})",
                    "",
                    "### Original",
                    "",
                    passage.text,
                    "",
                    "### Refined draft",
                    "",
                    passage.refined_text or "_(not refined)_",
                    "",
                ]
            )
            if payload is None:
                lines.extend(["### Approval", "", "_no approval payload_", ""])
                continue
            lines.extend(
                [
                    "### Decision",
                    "",
                    f"- state: `{payload.state}`",
                    f"- accepted edits: {len(payload.guardrail_report.accepted)}",
                    f"- rejected edits: {len(payload.guardrail_report.rejected)}",
                    "",
                    "### Proposed edits",
                    "",
                ]
            )
            accepted = set(payload.guardrail_report.accepted)
            for edit in payload.edits:
                chosen = "accepted" if edit.id in accepted else "rejected"
                lines.append(
                    f"- **{chosen}** `{edit.op}` `{edit.before}` → `{edit.after}` "
                    f"({edit.reason_code}, {edit.risk}) — {edit.justification}"
                )
            if not payload.edits:
                lines.append("- _none_")
            lines.extend(["", "### Final text", "", payload.edited, ""])

        path.write_text("\n".join(lines).rstrip() + "\n", encoding="utf-8")
        return str(path)
