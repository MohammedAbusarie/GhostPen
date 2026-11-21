"""Dependency-free word-level diffing for the approval view (SPEC-00 §9).

The diff is presentation only: guardrails decide what may be applied, this module decides how a
reviewer sees it. Tokens keep their trailing whitespace so a re-render never invents or drops
spaces.

Failure modes
-------------
* :func:`hunks` is total and deterministic; empty inputs produce equal/empty hunks as appropriate.
* :func:`render_text` renders whatever payload it is given and never raises on missing hunks.
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from typing import Any

from aesp.core.models import ApprovalPayload, DiffHunk

_TOKEN_RE = re.compile(r"\S+\s*")
_COALESCE_EQUAL_TOKENS = 3


def _tokenize(text: str) -> list[str]:
    return [match.group(0) for match in _TOKEN_RE.finditer(text)]


def _kind(tag: str) -> str:
    return {"equal": "equal", "replace": "replace", "delete": "delete", "insert": "insert"}[tag]


def hunks(
    before: str,
    after: str,
    edit_ids: Mapping[tuple[int, int], str] | None = None,
) -> list[DiffHunk]:
    """Return coalesced :class:`DiffHunk` rows between ``before`` and ``after``.

    ``edit_ids`` optionally maps a character span in ``before`` to the edit id that produced the
    change, so a hunk can be traced back to its approval decision. Adjacent equal runs shorter
    than three tokens are folded into the neighbouring change to keep the view readable.
    """
    import difflib

    left = _tokenize(before)
    right = _tokenize(after)
    matcher = difflib.SequenceMatcher(a=left, b=right, autojunk=False)

    raw: list[DiffHunk] = []
    offsets: list[int] = []
    cursor = 0
    for token in left:
        offsets.append(cursor)
        cursor += len(token)

    for tag, i1, i2, j1, j2 in matcher.get_opcodes():
        start = offsets[i1] if i1 < len(offsets) else len(before)
        end = offsets[i2 - 1] + len(left[i2 - 1]) if i2 > i1 else start
        raw.append(
            DiffHunk(
                kind=_kind(tag),
                before="".join(left[i1:i2]),
                after="".join(right[j1:j2]),
                edit_id=(edit_ids or {}).get((start, end)),
            )
        )

    merged: list[DiffHunk] = []
    index = 0
    while index < len(raw):
        hunk = raw[index]
        folds = (
            hunk.kind == "equal"
            and len(hunk.before.split()) < _COALESCE_EQUAL_TOKENS
            and bool(merged)
            and merged[-1].kind != "equal"
            and index + 1 < len(raw)
            and raw[index + 1].kind != "equal"
        )
        if folds:
            previous = merged.pop()
            nxt = raw[index + 1]
            merged.append(
                DiffHunk(
                    kind="replace",
                    before=previous.before + hunk.before + nxt.before,
                    after=previous.after + hunk.after + nxt.after,
                    edit_id=previous.edit_id or nxt.edit_id,
                )
            )
            index += 2
            continue
        merged.append(hunk)
        index += 1

    return [hunk for hunk in merged if hunk.kind != "equal" or hunk.before or hunk.after]


def render_text(payload: ApprovalPayload) -> str:
    """Render a reviewable three-pane text diff: ORIGINAL / REFINED DRAFT / PROPOSED EDITS."""
    lines: list[str] = [
        f"PASSAGE {payload.passage_id}  state={payload.state}  revision={payload.revision}",
        "",
        "=== ORIGINAL ===",
        payload.original,
        "",
        "=== REFINED DRAFT ===",
        payload.refined,
        "",
        "=== PROPOSED EDITS ===",
        f"edited draft: {payload.edited}",
        "",
    ]
    if payload.hunks:
        for hunk in payload.hunks:
            if hunk.kind == "replace":
                lines.append(f"- {hunk.before.strip()}")
                lines.append(f"+ {hunk.after.strip()}")
            elif hunk.kind == "insert":
                lines.append(f"+ {hunk.after.strip()}")
            elif hunk.kind == "delete":
                lines.append(f"- {hunk.before.strip()}")
            if hunk.edit_id:
                lines.append(f"  ({hunk.edit_id})")
        lines.append("")
    else:
        lines.append("(no proposed changes)")
        lines.append("")

    for edit in payload.edits:
        if edit.id in payload.guardrail_report.accepted:
            lines.append(
                f"[{edit.id}] {edit.op} '{edit.before}' -> '{edit.after}' "
                f"reason={edit.reason_code} risk={edit.risk}"
            )
            lines.append(f"    {edit.justification}")
    for rejected in payload.guardrail_report.rejected:
        lines.append(
            f"[REJECTED {rejected.get('edit_id')}] {rejected.get('rule')}: "
            f"{rejected.get('detail')}"
        )
    for warning in payload.guardrail_report.warnings:
        lines.append(f"[WARNING] {warning}")
    return "\n".join(lines).rstrip() + "\n"


def to_dict(payload: ApprovalPayload) -> dict[str, Any]:
    """Return the JSON an agent or UI consumes for one approval payload."""
    document = payload.model_dump(mode="json")
    document["summary"] = {
        "accepted": len(payload.guardrail_report.accepted),
        "rejected": len(payload.guardrail_report.rejected),
        "hunks": len(payload.hunks),
        "would_be_rewrite": payload.guardrail_report.would_be_rewrite,
    }
    return document


def hunk_kinds(rows: Sequence[DiffHunk]) -> list[str]:
    """Small helper for tests and callers that only need the hunk kinds."""
    return [hunk.kind for hunk in rows]
