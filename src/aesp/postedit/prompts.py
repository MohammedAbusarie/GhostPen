"""Post-edit prompt templates and edit-response parsing (SPEC-00 §9).

No model is called here: :func:`render` builds chat messages from data, and :func:`parse_edits`
validates whatever JSON a caller obtained. Both are deterministic and offline.

Failure modes
-------------
* :func:`load_template` raises :class:`~aesp.core.errors.GuardrailViolation` (rule ``R-POLICY``)
  when the template file exists but is unreadable or not a mapping.
* :func:`parse_edits` raises :class:`~aesp.core.errors.GuardrailViolation` with rule
  ``R-PARSE`` for non-JSON output, a missing ``edits`` list, an unknown op/reason, an
  over-long justification, or too many edits for one segment.
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from typing import Any

from aesp.core.errors import GuardrailViolation
from aesp.core.models import MicroEdit, Passage
from aesp.postedit.guardrails import (
    ALLOWED_OPS,
    ALLOWED_REASONS,
    DEFAULT_POLICY_PATH,
    deterministic_id,
    load_policy,
    segment_label,
)

_JSON_OBJECT_RE = re.compile(r"\{.*\}", re.DOTALL)


def load_template(name: str = "default") -> dict[str, Any]:
    """Load ``config/postedit/<name>.yaml`` merged over the baked-in policy."""
    if name == "default":
        return load_policy()
    path = DEFAULT_POLICY_PATH.with_name(f"{name}.yaml")
    return load_policy(path)


def render(
    passage: Passage,
    refined: str,
    policy: Mapping[str, Any] | None = None,
) -> list[dict[str, str]]:
    """Return the chat messages for one post-edit request.

    The system prompt carries the guardrails as hard constraints; the user prompt carries the
    original (fact authority), the refined draft (the only text offsets may address), the segment
    map and the JSON response schema.
    """
    resolved = dict(policy) if policy is not None else load_template()
    messages = [
        {"role": "system", "content": str(resolved.get("system_prompt", "")).strip()},
    ]
    rules = resolved.get("rules") or []
    rule_lines = []
    for rule in rules if isinstance(rules, list) else []:
        if isinstance(rule, Mapping):
            rule_lines.append(f"- {rule.get('id', 'RULE')}: {rule.get('text', '')}")
    segments = "\n".join(segment_label(segment) for segment in passage.segments) or "(no segments)"
    template = str(resolved.get("user_prompt", ""))
    user = template
    substitutions = {
        "{{passage_id}}": passage.id,
        "{{original}}": passage.text,
        "{{refined}}": refined,
        "{{segments}}": f"{segments}\n\nHARD CONSTRAINTS:\n" + "\n".join(rule_lines),
        "{{max_edits_per_segment}}": str(resolved.get("max_edits_per_segment", 4)),
        "{{max_justification_chars}}": str(resolved.get("max_justification_chars", 240)),
        "{{schema}}": json.dumps(resolved.get("response_schema") or {}, indent=2, sort_keys=True),
    }
    for needle, value in substitutions.items():
        user = user.replace(needle, str(value))
    messages.append({"role": "user", "content": user.strip()})
    return messages


def parse_edits(text: str, policy: Mapping[str, Any] | None = None) -> list[MicroEdit]:
    """Parse provider JSON into validated :class:`MicroEdit` rows.

    Accepts a bare JSON object, a fenced block, or an object embedded in prose (the widest
    balanced ``{...}`` span is tried). Ids are generated deterministically when absent.
    """
    resolved = dict(policy) if policy is not None else load_template()
    payload = _extract(text)
    if not isinstance(payload, Mapping):
        raise GuardrailViolation("R-PARSE", "post-edit response must be a JSON object")
    raw_edits = payload.get("edits")
    if not isinstance(raw_edits, list):
        raise GuardrailViolation(
            "R-PARSE", "post-edit response must contain an 'edits' list", keys=sorted(payload)
        )

    max_justification = int(resolved.get("max_justification_chars", 240))
    max_per_segment = int(resolved.get("max_edits_per_segment", 4))
    counts: dict[str, int] = {}
    edits: list[MicroEdit] = []

    for index, raw in enumerate(raw_edits):
        if not isinstance(raw, Mapping):
            raise GuardrailViolation("R-PARSE", f"edit #{index} is not an object")
        op = raw.get("op")
        reason = raw.get("reason_code")
        if op not in ALLOWED_OPS:
            raise GuardrailViolation("R-PARSE", f"edit #{index} has unknown op {op!r}", op=op)
        if reason not in ALLOWED_REASONS:
            raise GuardrailViolation(
                "R-PARSE", f"edit #{index} has unknown reason_code {reason!r}", reason=reason
            )
        justification = str(raw.get("justification", ""))
        if len(justification) > max_justification:
            raise GuardrailViolation(
                "R-PARSE",
                f"edit #{index} justification exceeds {max_justification} characters",
                length=len(justification),
            )
        segment_id = str(raw.get("segment_id", ""))
        counts[segment_id] = counts.get(segment_id, 0) + 1
        if counts[segment_id] > max_per_segment:
            raise GuardrailViolation(
                "R-PARSE",
                f"segment {segment_id} exceeds max_edits_per_segment={max_per_segment}",
                segment_id=segment_id,
            )
        span = raw.get("span") or [0, 0]
        before = str(raw.get("before", ""))
        after = str(raw.get("after", ""))
        edit_id = str(raw.get("id") or deterministic_id("edt", segment_id, op, span, before, after))
        try:
            edits.append(
                MicroEdit.model_validate(
                    {
                        "id": edit_id,
                        "segment_id": segment_id,
                        "op": op,
                        "span": (int(span[0]), int(span[1])),
                        "before": before,
                        "after": after,
                        "reason_code": reason,
                        "justification": justification,
                        "risk": raw.get("risk", "low"),
                    }
                )
            )
        except (ValueError, TypeError, IndexError) as exc:
            raise GuardrailViolation(
                "R-PARSE", f"edit #{index} is invalid: {exc}", edit=dict(raw)
            ) from exc
    return edits


def _extract(text: str) -> Any:
    """Return the JSON payload from ``text`` or raise ``R-PARSE``."""
    if not isinstance(text, str) or not text.strip():
        raise GuardrailViolation("R-PARSE", "post-edit response was empty")
    stripped = text.strip()
    for candidate in (stripped, _strip_fence(stripped), _widest_object(stripped)):
        if candidate is None:
            continue
        try:
            return json.loads(candidate)
        except (json.JSONDecodeError, TypeError):
            continue
    raise GuardrailViolation("R-PARSE", "post-edit response was not valid JSON")


def _strip_fence(text: str) -> str | None:
    if not text.startswith("```"):
        return None
    body = text.split("\n", 1)[1] if "\n" in text else ""
    return body.rsplit("```", 1)[0].strip() or None


def _widest_object(text: str) -> str | None:
    match = _JSON_OBJECT_RE.search(text)
    return match.group(0) if match else None
