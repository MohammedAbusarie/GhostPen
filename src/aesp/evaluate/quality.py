"""Passage-level verdicts and offline heuristics (SPEC-00 §8).

Two questions are answered here:

* **given provider feedback**, does a passage pass, get refined, or stay flagged?
* **without any provider feedback**, is the text suspicious enough to flag on its own?

The second mode exists because a provider may say nothing at all, or return prose with no status
dialect. It is deliberately mechanical and configurable (``heuristics`` block); there is no
hardcoded banned-phrase list anywhere in this module.

Failure modes
-------------
* :meth:`QualityGate.evaluate` never raises: a segment id the passage does not own is dropped,
  a segment the provider forgot is reported as ``PENDING``, and every anomaly is a reason string.
* Heuristics are total and deterministic; empty text yields zeroed metrics and no trigger.
"""

from __future__ import annotations

import re
import statistics
from collections import Counter
from collections.abc import Mapping, Sequence
from typing import Any

from pydantic import Field

from aesp.core.models import Passage, SegmentResult, SegmentStatus, StrictModel

DEFAULT_HEURISTICS: dict[str, Any] = {
    "repeated_ngram_ratio": 0.35,
    "min_sentence_words": 3,
    "max_sentence_words": 60,
    "caps_ratio": 0.30,
    "min_sentences": 2,
    "max_length_variance": 4.0,
    "phrases": [],
}

DEFAULT_THRESHOLDS: dict[str, Any] = {
    "score_below": 0.6,
    "max_flagged_ratio": 0.0,
    "require_all_passed": False,
    "heuristics": DEFAULT_HEURISTICS,
}

_SENTENCE_RE = re.compile(r"[^.!?]+[.!?]?")
_WORD_RE = re.compile(r"\w+", re.UNICODE)
_FLAGGING = (SegmentStatus.FLAGGED, SegmentStatus.FAILED)
_PASSING = (SegmentStatus.PASSED, SegmentStatus.REFINED, SegmentStatus.SKIPPED)


def _words(text: str) -> list[str]:
    return _WORD_RE.findall(text)


def _sentences(text: str) -> list[str]:
    """Split on sentence terminators; whitespace-only fragments are discarded."""
    return [part.strip() for part in _SENTENCE_RE.findall(text) if part.strip()]


def _merged_heuristics(overrides: Mapping[str, Any] | None) -> dict[str, Any]:
    merged = dict(DEFAULT_HEURISTICS)
    merged.update(dict(overrides or {}))
    return merged


class PassageVerdict(StrictModel):
    """Normalised verdict for one passage, plus the metrics that produced it."""

    passage_id: str
    segments: list[SegmentResult] = Field(default_factory=list)
    flagged_count: int = 0
    worst_score: float | None = None
    status: SegmentStatus = SegmentStatus.PENDING
    heuristics: dict[str, Any] = Field(default_factory=dict)
    reasons: list[str] = Field(default_factory=list)


class QualityGate:
    """Turn per-segment feedback into a passage verdict (SPEC-00 §8).

    Config shape (all keys optional, deep-merged over the defaults)::

        score_below: 0.6
        max_flagged_ratio: 0.0
        require_all_passed: false
        heuristics:
          repeated_ngram_ratio: 0.35
          min_sentence_words: 3
          max_sentence_words: 60
          caps_ratio: 0.30
          min_sentences: 2
          max_length_variance: 4.0
          phrases: ["first and foremost"]     # empty by default — never in code

    Failure modes: a malformed config value is ignored (the default is used) rather than
    crashing evaluation; unknown keys are preserved but unused.
    """

    def __init__(self, config: Mapping[str, Any] | None = None) -> None:
        merged: dict[str, Any] = dict(DEFAULT_THRESHOLDS)
        merged.update(dict(config or {}))
        merged["heuristics"] = _merged_heuristics(merged.get("heuristics"))
        self.config = merged

    # -- provider-driven verdict ---------------------------------------------------
    def evaluate(
        self,
        passage: Passage,
        segment_results: Sequence[SegmentResult],
        refined: str | None = None,
    ) -> PassageVerdict:
        """Return a new verdict for ``passage`` without mutating it or its segments.

        The refined draft defaults to ``passage.refined_text`` and is only used to decide whether
        a passing passage was actually changed (``REFINED`` vs ``PASSED``) and which text the
        heuristics inspect.
        """
        text = refined if refined is not None else passage.refined_text
        known = {segment.id for segment in passage.segments}
        by_id: dict[str, SegmentResult] = {}
        reasons: list[str] = []

        for result in segment_results:
            if result.id not in known:
                reasons.append(f"unknown segment id {result.id!r} dropped")
                continue
            by_id[result.id] = self._apply_threshold(result)

        for segment in passage.segments:
            if segment.id not in by_id:
                by_id[segment.id] = SegmentResult(
                    id=segment.id,
                    status=SegmentStatus.PENDING,
                    reasons=["provider returned no verdict"],
                )

        ordered = [by_id[segment.id] for segment in passage.segments]
        flagged = [result for result in ordered if result.status in _FLAGGING]
        worst = min((r.score for r in ordered if r.score is not None), default=None)
        ratio = len(flagged) / len(ordered) if ordered else 0.0
        above_ratio = ratio > float(self.config["max_flagged_ratio"])
        flagged_count = len(flagged) if above_ratio else 0

        heuristics = self.heuristics(text if text is not None else passage.text)
        reasons.extend(heuristics["reasons"])

        if not segment_results:
            # No provider feedback at all: the heuristics decide.
            flagged_count = 1 if heuristics["triggered"] else 0
            status = SegmentStatus.FLAGGED if flagged_count else SegmentStatus.PASSED
        elif ordered:
            all_passed = all(result.status in _PASSING for result in ordered)
            if not all_passed and bool(self.config["require_all_passed"]):
                status = SegmentStatus.FLAGGED
                flagged_count = max(flagged_count, 1)
            elif flagged_count:
                status = SegmentStatus.FLAGGED
            elif all_passed:
                changed = text is not None and text.strip() != passage.text.strip()
                status = SegmentStatus.REFINED if changed else SegmentStatus.PASSED
            else:
                status = SegmentStatus.PENDING
        else:
            flagged_count = 0
            status = SegmentStatus.PASSED

        return PassageVerdict(
            passage_id=passage.id,
            segments=ordered,
            flagged_count=flagged_count,
            worst_score=worst,
            status=status,
            heuristics=heuristics,
            reasons=reasons,
        )

    def _apply_threshold(self, result: SegmentResult) -> SegmentResult:
        """Promote a passing segment whose score is below ``score_below`` to flagged."""
        floor = float(self.config["score_below"])
        if result.status in _FLAGGING or result.score is None or result.score >= floor:
            return result.model_copy(deep=True)
        reasons = [*result.reasons, f"score {result.score:.2f} < {floor:.2f}"]
        return result.model_copy(update={"status": SegmentStatus.FLAGGED, "reasons": reasons})

    # -- offline heuristics --------------------------------------------------------
    def heuristics(self, text: str) -> dict[str, Any]:
        """Return mechanical text metrics plus the trigger decision (deterministic, total)."""
        cfg = self.config["heuristics"] if isinstance(self.config["heuristics"], Mapping) else {}
        sentences = _sentences(text or "")
        words = _words(text or "")
        lengths = [len(_words(sentence)) for sentence in sentences] or [0]
        variance = statistics.pstdev(lengths) if len(lengths) > 1 else 0.0
        ngrams = self._ngram_ratio(words)
        caps = [word for word in words if len(word) > 2 and word.isupper()]
        caps_ratio = len(caps) / len(words) if words else 0.0
        phrases = [str(p) for p in (cfg.get("phrases") or []) if str(p).strip()]
        lowered = (text or "").casefold()
        hits = [phrase for phrase in phrases if phrase.casefold() in lowered]

        reasons: list[str] = []
        if len(sentences) >= int(cfg["min_sentences"]) and ngrams > float(
            cfg["repeated_ngram_ratio"]
        ):
            reasons.append(f"repeated 3-gram ratio {ngrams:.2f} above threshold")
        longest = max(lengths) if lengths else 0
        if longest > int(cfg["max_sentence_words"]):
            reasons.append(f"longest sentence has {longest} words")
        if caps_ratio > float(cfg["caps_ratio"]):
            reasons.append(f"upper-case word ratio {caps_ratio:.2f} above threshold")
        if len(sentences) >= int(cfg["min_sentences"]) and variance > float(
            cfg["max_length_variance"]
        ):
            reasons.append(f"sentence-length variance {variance:.2f} above threshold")
        reasons.extend(f"configured tell-phrase {phrase!r} present" for phrase in hits)

        return {
            "sentences": len(sentences),
            "words": len(words),
            "mean_sentence_words": round(sum(lengths) / len(lengths), 2),
            "length_variance": round(variance, 3),
            "repeated_ngram_ratio": round(ngrams, 3),
            "caps_ratio": round(caps_ratio, 3),
            "phrase_hits": hits,
            "reasons": reasons,
            "triggered": bool(reasons),
        }

    @staticmethod
    def _ngram_ratio(words: Sequence[str], size: int = 3) -> float:
        """Share of 3-grams that occur more than once (0.0 when the text is too short)."""
        if len(words) < size + 1:
            return 0.0
        grams = [
            tuple(word.casefold() for word in words[index : index + size])
            for index in range(len(words) - size + 1)
        ]
        counts = Counter(grams)
        repeated = sum(count for count in counts.values() if count > 1)
        return repeated / len(grams)
