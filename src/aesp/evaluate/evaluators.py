"""Evaluator plugins: normalise a provider item result into per-segment verdicts (SPEC-00 §8)."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from aesp.core.models import Passage, RefineItemResult, SegmentResult, SegmentStatus
from aesp.evaluate.status import StatusMapper


class InlineStatusEvaluator:
    """Evaluator protocol implementation registered as ``aesp.evaluators:inline_status``.

    Preference order per item:

    1. structured ``item_result.segments`` (already-parsed provider verdicts);
    2. otherwise the inline/JSON status dialect embedded in ``item_result.refined_text``.

    Failure modes
    -------------
    * Never raises: unknown ids are dropped, labels without a rule become ``PENDING``, and a
      segment the provider skipped is reported as ``PENDING`` with an explicit reason.
    * An empty passage yields an empty list.
    """

    name = "inline_status"

    def __init__(self, config: Mapping[str, Any] | None = None) -> None:
        self.config: dict[str, Any] = dict(config or {})
        self.mapper = StatusMapper(self.config)

    def evaluate(self, item_result: RefineItemResult, passage: Passage) -> list[SegmentResult]:
        """Return exactly one :class:`SegmentResult` per segment of ``passage``, in order."""
        if not passage.segments:
            return []
        known = {segment.id for segment in passage.segments}
        found: dict[str, SegmentResult] = {}

        for result in item_result.segments:
            if result.id in known:
                found[result.id] = result.model_copy(deep=True)

        if not found and item_result.refined_text:
            parsed = self.mapper.from_response(item_result.refined_text, [s.id for s in passage.segments])
            found.update(parsed.mapping)

        ordered: list[SegmentResult] = []
        for segment in passage.segments:
            result = found.get(segment.id)
            if result is None:
                result = SegmentResult(
                    id=segment.id,
                    status=SegmentStatus.PENDING,
                    reasons=["provider returned no verdict for this segment"],
                )
            ordered.append(result)
        return ordered
