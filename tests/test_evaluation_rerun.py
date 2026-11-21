"""Selective rerun planning: intersections, budget guard, escalation, cost accounting."""

from __future__ import annotations

import pytest

from aesp.core.errors import BudgetLockedError, ErrorCode
from aesp.core.models import Passage, Segment, SegmentStatus
from aesp.evaluate import RerunSelector

TEXT = (
    "We measured throughput on eight nodes. The median latency fell by nineteen percent. "
    "A second experiment confirmed the trend. We repeated the run twice. "
    "The variance stayed small. Every node used the same image."
)


def _passage() -> Passage:
    sentences = [part.strip() for part in TEXT.split(". ") if part.strip()]
    segments = []
    cursor = 0
    for index, sentence in enumerate(sentences):
        text = sentence if sentence.endswith(".") else f"{sentence}."
        status = SegmentStatus.FLAGGED if index in (0, 3) else SegmentStatus.PASSED
        score = 0.25 if status is SegmentStatus.FLAGGED else 0.92
        segments.append(
            Segment(
                id=f"seg_{index}",
                passage_id="pas_1",
                order=index,
                text=text,
                char_span=(cursor, cursor + len(text)),
                status=status,
                score=score,
                rerun_count=0,
            )
        )
        cursor += len(text) + 1
    return Passage(
        id="pas_1",
        doc_id="doc_1",
        order=0,
        page=1,
        bbox=(0.0, 0.0, 1.0, 1.0),
        text=TEXT,
        segments=segments,
    )


def test_only_flagged_selects_just_the_flagged_segments() -> None:
    plans = RerunSelector().select([_passage()], {"only_flagged": True})
    assert [plan.segment_ids for plan in plans] == [["seg_0", "seg_3"]]
    assert all(plan.action == "rerun" for plan in plans)


def test_only_flagged_costs_strictly_less_than_rerunning_the_passage() -> None:
    passage = _passage()
    everything = RerunSelector().select([passage], {})
    flagged = RerunSelector().select([passage], {"only_flagged": True})
    assert sum(p.words_budget for p in everything) > sum(p.words_budget for p in flagged)
    assert sum(p.words_budget for p in flagged) < len(passage.text.split())


def test_selector_criteria_intersect() -> None:
    plans = RerunSelector().select(
        [_passage()],
        {"segment_ids": ["seg_0", "seg_1"], "only_flagged": True},
    )
    assert [plan.segment_ids for plan in plans] == [["seg_0"]]


def test_score_below_selects_only_low_scores() -> None:
    plans = RerunSelector().select([_passage()], {"score_below": 0.6})
    assert [plan.segment_ids for plan in plans] == [["seg_0", "seg_3"]]


def test_passage_filter_excludes_other_passages() -> None:
    plans = RerunSelector().select([_passage()], {"passage_ids": ["pas_other"]})
    assert plans == []


def test_budget_guard_refuses_the_plan() -> None:
    passage = _passage()
    selector = RerunSelector({"budget_guard_words": 3})
    with pytest.raises(BudgetLockedError) as excinfo:
        selector.select([passage], {})
    assert excinfo.value.code is ErrorCode.E_BUDGET_LOCKED
    assert excinfo.value.details["limit"] == 3


def test_exhausted_segment_escalates_with_fallback_provider() -> None:
    passage = _passage()
    passage.segments[0].rerun_count = 2
    plans = RerunSelector(
        {"max_reruns_per_segment": 2, "fallback_provider_id": "prv_backup"}
    ).select([passage], {"only_flagged": True})
    actions = {plan.action: plan for plan in plans}
    assert actions["escalate"].segment_ids == ["seg_0"]
    assert actions["escalate"].provider_id == "prv_backup"
    assert actions["rerun"].segment_ids == ["seg_3"]


def test_escalation_without_fallback_keeps_provider_none() -> None:
    passage = _passage()
    passage.segments[3].rerun_count = 5
    plans = RerunSelector().select([passage], {"only_flagged": True})
    escalated = [plan for plan in plans if plan.action == "escalate"]
    assert escalated[0].provider_id is None
