"""Selective re-run planning: spend quota only where it can change the answer (SPEC-00 §8).

A re-run is a *paid* request. The selector therefore builds plans from segment selection only,
prices exactly the selected segments (plus their configured context), and refuses to plan
anything when the resulting budget would cross ``budget_guard_words``.

Failure modes
-------------
* :class:`~aesp.core.errors.BudgetLockedError` when the selection exceeds the guard
  (``details.words`` / ``details.limit`` carry the numbers).
* :class:`~aesp.core.errors.ValidationError` when the selector or policy is malformed.
* A segment that already exhausted its re-runs is never re-queued silently: it comes back as
  ``action="escalate"`` with the fallback provider (or ``None`` when none is configured).
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any, Literal

from pydantic import Field

from aesp.core.errors import BudgetLockedError, ValidationError
from aesp.core.models import Passage, Segment, SegmentStatus, StrictModel

DEFAULT_POLICY: dict[str, Any] = {
    "max_reruns_per_segment": 2,
    "escalate_after": 2,
    "fallback_provider_id": None,
    "budget_guard_words": None,
    "context_words": 0,
}

_FLAGGING = (SegmentStatus.FLAGGED, SegmentStatus.FAILED)


class RerunPlan(StrictModel):
    """One unit of re-run work: which segments, at what price, and what happens next."""

    passage_id: str
    segment_ids: list[str] = Field(default_factory=list)
    words_budget: int = 0
    action: Literal["rerun", "escalate"] = "rerun"
    provider_id: str | None = None
    reason: str = ""


class RerunSelector:
    """Turn a selector + policy into deterministically ordered :class:`RerunPlan` rows.

    Selector keys (any combination intersects; ``{}`` means "everything eligible")::

        {"segment_ids": [...]}, {"passage_ids": [...]},
        {"only_flagged": true}, {"score_below": 0.6}

    Policy keys (all optional): ``max_reruns_per_segment``, ``escalate_after``,
    ``fallback_provider_id``, ``budget_guard_words``, ``context_words``.
    """

    def __init__(self, policy: Mapping[str, Any] | None = None) -> None:
        merged = dict(DEFAULT_POLICY)
        merged.update(dict(policy or {}))
        self.policy = merged

    def select(
        self,
        passages: Sequence[Passage],
        selector: Mapping[str, Any] | None = None,
        policy: Mapping[str, Any] | None = None,
    ) -> list[RerunPlan]:
        """Return plans ordered by passage order then segment order; never mutates input."""
        effective = dict(self.policy)
        effective.update(dict(policy or {}))
        criteria = dict(selector or {})
        segment_filter = self._string_set(criteria.get("segment_ids"), "segment_ids")
        passage_filter = self._string_set(criteria.get("passage_ids"), "passage_ids")
        only_flagged = bool(criteria.get("only_flagged", False))
        score_below = criteria.get("score_below")
        if score_below is not None and not isinstance(score_below, (int, float)):
            raise ValidationError(
                "selector.score_below must be a number",
                issues=[{"field": "selector.score_below", "message": "must be a number"}],
            )

        max_reruns = int(effective["max_reruns_per_segment"])
        context_words = int(effective["context_words"])
        fallback = effective.get("fallback_provider_id")
        plans: list[RerunPlan] = []

        for passage in sorted(passages, key=lambda item: item.order):
            if passage_filter and passage.id not in passage_filter:
                continue
            rerun: list[Segment] = []
            escalate: list[Segment] = []
            for segment in sorted(passage.segments, key=lambda item: item.order):
                if not self._matches(segment, segment_filter, only_flagged, score_below):
                    continue
                if segment.rerun_count >= max_reruns:
                    escalate.append(segment)
                else:
                    rerun.append(segment)
            for group, action, reason in (
                (rerun, "rerun", "selected for another attempt"),
                (
                    escalate,
                    "escalate",
                    f"rerun_count >= {max_reruns}; escalating instead of re-queueing",
                ),
            ):
                if not group:
                    continue
                words = sum(len(segment.text.split()) for segment in group) + context_words
                plans.append(
                    RerunPlan(
                        passage_id=passage.id,
                        segment_ids=[segment.id for segment in group],
                        words_budget=words,
                        action=action,
                        provider_id=None if action == "rerun" else fallback,
                        reason=reason,
                    )
                )

        guard = effective.get("budget_guard_words")
        if guard is not None:
            total = sum(plan.words_budget for plan in plans)
            if total > int(guard):
                raise BudgetLockedError(
                    "rerun",
                    f"rerun selection costs {total} words, above the {int(guard)}-word guard",
                    words=total,
                    limit=int(guard),
                )
        return plans

    @staticmethod
    def _string_set(value: Any, field: str) -> set[str]:
        if value is None:
            return set()
        if not isinstance(value, (list, tuple, set)):
            raise ValidationError(
                f"selector.{field} must be a list",
                issues=[{"field": f"selector.{field}", "message": "must be a list of ids"}],
            )
        return {str(item) for item in value}

    @staticmethod
    def _matches(
        segment: Segment,
        segment_filter: set[str],
        only_flagged: bool,
        score_below: float | None,
    ) -> bool:
        if segment_filter and segment.id not in segment_filter:
            return False
        if only_flagged and segment.status not in _FLAGGING:
            return False
        return not (
            score_below is not None
            and (segment.score is None or segment.score >= float(score_below))
        )
