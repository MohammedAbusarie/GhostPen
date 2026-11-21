"""Batch planner: packs highlighted passages into provider-compliant batches (SPEC-00 CT-07, CT-08).

Implements:
- Hierarchical per-request word and item caps:
  ``min(capabilities.max_words_per_request, account_limits["words_per_request"], options.guardrail_words)``
  and ``min(capabilities.max_items_per_request, account_limits["items_per_request"], options.guardrail_items)``.
- Oversized passage splitting at sentence boundaries (using a local sentence splitter, never
  splitting mid-sentence) with ``context_before`` / ``context_after`` hand-off from neighbouring
  parts and ``part_index`` / ``part_count`` recorded in ``RefineItem.instructions``.
- Oversized single sentence handling: when a single sentence exceeds the word cap, records a
  planner warning and sends it alone with ``oversize: true`` in instructions.
- First-Fit-Decreasing (FFD) bin packing on word count with deterministic tie-breaking, followed
  by restoring original document order inside each batch before dispatch.
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from pydantic import Field

from aesp.batch.wire import escape_delimiters
from aesp.core.errors import ValidationError
from aesp.core.ids import new_id
from aesp.core.models import (
    Batch,
    BatchItem,
    BatchState,
    Passage,
    ProviderCapabilities,
    RefineItem,
    StrictModel,
)

_WORD_SPLIT_RE = re.compile(r"\s+")
_SENT_BOUNDARY_RE = re.compile(r"(?<=[.!?])[\"'\)\]]?\s+")
_ABBREV_TAIL_RE = re.compile(
    r"(?:\b(?:e\.g|i\.e|et al|Fig|Figs|Eq|Eqs|vs|cf|Sec|Secs|resp|No|Nos|Dr|Prof|St|Ref|Refs|"
    r"approx|min|max|Tab)\.)$"
)


def count_words(text: str) -> int:
    """Return the whitespace-delimited word count of ``text``.

    Failure modes:
        Pure function; returns ``0`` for empty or whitespace-only text.
    """
    stripped = text.strip()
    if not stripped:
        return 0
    return len([w for w in _WORD_SPLIT_RE.split(stripped) if w])


def split_sentences_local(text: str) -> list[str]:
    """Split ``text`` into sentences at punctuation boundaries without importing the ingest layer.

    Protects common academic abbreviations (``et al.``, ``Fig.``, ``e.g.``, etc.) from false splits.
    Never splits mid-sentence.

    Failure modes:
        Pure function; returns ``[]`` if ``text`` is blank.
    """
    stripped = text.strip()
    if not stripped:
        return []

    sentences: list[str] = []
    cursor = 0
    for match in _SENT_BOUNDARY_RE.finditer(stripped):
        end = match.end()
        chunk = stripped[cursor:end].strip()
        if not chunk:
            cursor = end
            continue
        if _ABBREV_TAIL_RE.search(chunk):
            continue
        sentences.append(chunk)
        cursor = end

    if cursor < len(stripped):
        tail = stripped[cursor:].strip()
        if tail:
            sentences.append(tail)

    return sentences if sentences else [stripped]


class PlannerOptions(StrictModel):
    """Configurable guardrails and defaults for :class:`BatchPlanner`."""

    guardrail_words: int | None = Field(default=None, ge=1)
    guardrail_items: int | None = Field(default=None, ge=1)
    provider_id: str = "provider.default"
    account_id: str = "acc_default"
    target_style: str | None = None
    instructions: str = ""
    escape_glyph: str = "‹"


@dataclass(slots=True)
class _PlannedUnit:
    """Internal unit ready for bin packing (either a whole passage or one sentence-split part)."""

    doc_order: tuple[int, int]  # (passage_order, part_index)
    passage_id: str
    segment_ids: list[str]
    text: str
    words: int
    context_before: str
    context_after: str
    instructions: str
    target_style: str | None
    escaped_delimiters: int
    oversize: bool = False


@dataclass(slots=True)
class _Bin:
    """Internal accumulator for FFD packing."""

    units: list[_PlannedUnit] = field(default_factory=list)
    words: int = 0


def format_part_instructions(
    base_instructions: str,
    *,
    passage_id: str,
    part_index: int,
    part_count: int,
    oversize: bool = False,
) -> str:
    """Encode machine-readable split metadata into ``RefineItem.instructions``.

    Failure modes:
        Pure function; does not raise.
    """
    meta: dict[str, Any] = {
        "passage_id": passage_id,
        "part_index": part_index,
        "part_count": part_count,
    }
    if oversize:
        meta["oversize"] = True
    tag = f"[AESP_PART {json.dumps(meta, separators=(',', ':'), sort_keys=True)}]"
    if base_instructions.strip():
        return f"{base_instructions.strip()} {tag}"
    return tag


def parse_part_instructions(instructions: str) -> dict[str, Any] | None:
    """Extract split metadata created by :func:`format_part_instructions`, if present.

    Failure modes:
        Returns ``None`` if no valid ``[AESP_PART ...]`` tag is present.
    """
    m = re.search(r"\[AESP_PART\s+(\{[^\]]+\})\]", instructions)
    if not m:
        return None
    try:
        parsed = json.loads(m.group(1))
        return parsed if isinstance(parsed, dict) else None
    except json.JSONDecodeError:
        return None


class BatchPlanner:
    """First-Fit-Decreasing batch planner with sentence-boundary splitting and order restoration.

    Attributes:
        last_warnings: Warnings emitted during the most recent :meth:`plan` call (e.g. single
            sentences exceeding the word cap).
        last_items_by_id: Mapping of ``ItemId → RefineItem`` generated during the most recent
            :meth:`plan` call, ready for wire encoding and reassembly.
        last_requests_by_batch: Mapping of ``BatchId → list[RefineItem]`` in wire dispatch order.

    Failure modes:
        Raises :class:`ValidationError` if effective word or item caps are ``<= 0``.
    """

    def __init__(self) -> None:
        self.last_warnings: list[str] = []
        self.last_items_by_id: dict[str, RefineItem] = {}
        self.last_requests_by_batch: dict[str, list[RefineItem]] = {}

    @staticmethod
    def resolve_caps(
        capabilities: ProviderCapabilities,
        account_limits: Mapping[str, Any] | None,
        options: PlannerOptions,
    ) -> tuple[int, int]:
        """Resolve the most restrictive `(max_words, max_items)` across capabilities, account, and options.

        Failure modes:
            Raises :class:`ValidationError` if the resolved word cap or item cap is ``<= 0``.
        """
        limits = dict(account_limits or {})

        word_candidates: list[int] = [int(capabilities.max_words_per_request)]
        if limits.get("words_per_request") is not None:
            word_candidates.append(int(limits["words_per_request"]))
        if limits.get("max_words_per_request") is not None:
            word_candidates.append(int(limits["max_words_per_request"]))
        if options.guardrail_words is not None:
            word_candidates.append(int(options.guardrail_words))

        item_candidates: list[int] = [int(capabilities.max_items_per_request)]
        if limits.get("items_per_request") is not None:
            item_candidates.append(int(limits["items_per_request"]))
        if limits.get("max_items_per_request") is not None:
            item_candidates.append(int(limits["max_items_per_request"]))
        if options.guardrail_items is not None:
            item_candidates.append(int(options.guardrail_items))

        max_words = min(word_candidates)
        max_items = min(item_candidates)

        if max_words <= 0:
            raise ValidationError(
                f"Effective word cap must be >= 1 (got {max_words})",
                issues=[{"field": "max_words", "value": max_words}],
            )
        if max_items <= 0:
            raise ValidationError(
                f"Effective item cap must be >= 1 (got {max_items})",
                issues=[{"field": "max_items", "value": max_items}],
            )
        return max_words, max_items

    @staticmethod
    def coerce_options(options: PlannerOptions | Mapping[str, Any] | None) -> PlannerOptions:
        """Convert an optional dict or :class:`PlannerOptions` into a validated :class:`PlannerOptions`.

        Failure modes:
            Raises :class:`ValidationError` if option values are invalid.
        """
        if options is None:
            return PlannerOptions()
        if isinstance(options, PlannerOptions):
            return options
        if isinstance(options, Mapping):
            data = dict(options)
            # Support alias keys commonly passed in job options
            if "guardrail_hard" in data and "guardrail_words" not in data:
                data["guardrail_words"] = data.pop("guardrail_hard")
            if "max_words_per_request" in data and "guardrail_words" not in data:
                data["guardrail_words"] = data.pop("max_words_per_request")
            if "max_items_per_request" in data and "guardrail_items" not in data:
                data["guardrail_items"] = data.pop("max_items_per_request")
            allowed = set(PlannerOptions.model_fields.keys())
            filtered = {k: v for k, v in data.items() if k in allowed}
            try:
                return PlannerOptions(**filtered)
            except Exception as exc:
                raise ValidationError(f"Invalid planner options: {exc}") from exc
        raise ValidationError(f"Unsupported planner options type: {type(options)!r}")

    def plan(
        self,
        job_id: str,
        passages: Sequence[Passage | Mapping[str, Any]],
        capabilities: ProviderCapabilities | None = None,
        account_limits: Mapping[str, Any] | None = None,
        options: PlannerOptions | Mapping[str, Any] | None = None,
    ) -> list[Batch]:
        """Pack ``passages`` into a deterministic list of :class:`Batch` objects (SPEC-00 CT-07).

        Packing runs First-Fit-Decreasing (FFD) on word count while respecting both the word cap
        and the item cap. Once packed, items inside every batch are re-sorted into their original
        document order before dispatch.

        Oversized passages (``words > max_words``) are split at sentence boundaries with
        ``context_before`` and ``context_after`` populated from adjacent parts and
        ``part_index``/``part_count`` recorded in ``RefineItem.instructions``. A single sentence
        exceeding ``max_words`` is never split mid-sentence: it emits a planner warning in
        ``self.last_warnings`` and is placed in its own batch with ``oversize: true``.

        Failure modes:
            Raises :class:`ValidationError` if caps are ``<= 0`` or passages cannot be coerced.
        """
        caps = capabilities or ProviderCapabilities()
        opts = self.coerce_options(options)
        max_words, max_items = self.resolve_caps(caps, account_limits, opts)

        self.last_warnings = []
        self.last_items_by_id = {}
        self.last_requests_by_batch = {}

        norm_passages = self._normalise_passages(passages)
        if not norm_passages:
            return []

        units: list[_PlannedUnit] = []
        for idx, passage in enumerate(norm_passages):
            p_order = passage.order if passage.order is not None else idx
            units.extend(
                self._passage_to_units(
                    passage=passage,
                    passage_order=p_order,
                    max_words=max_words,
                    opts=opts,
                )
            )

        # Deterministic FFD sort: primary = descending word count, secondary = ascending doc_order
        sorted_units = sorted(units, key=lambda u: (-u.words, u.doc_order))

        bins: list[_Bin] = []
        for unit in sorted_units:
            if unit.oversize:
                # Single sentence larger than cap: always sent alone in its own batch
                bins.append(_Bin(units=[unit], words=unit.words))
                continue

            placed = False
            for b in bins:
                if (
                    not any(u.oversize for u in b.units)
                    and len(b.units) < max_items
                    and b.words + unit.words <= max_words
                ):
                    b.units.append(unit)
                    b.words += unit.words
                    placed = True
                    break
            if not placed:
                bins.append(_Bin(units=[unit], words=unit.words))

        # Restore document order inside each bin, and order bins deterministically by their
        # earliest document order unit.
        for b in bins:
            b.units.sort(key=lambda u: u.doc_order)
        bins.sort(key=lambda b: b.units[0].doc_order if b.units else (0, 0))

        batches: list[Batch] = []
        for b in bins:
            batch_id = new_id("batch")
            batch_items: list[BatchItem] = []
            refine_items: list[RefineItem] = []

            for item_ord, unit in enumerate(b.units):
                item_id = new_id("item")
                b_item = BatchItem(
                    id=item_id,
                    batch_id=batch_id,
                    passage_id=unit.passage_id,
                    segment_ids=list(unit.segment_ids),
                    words=unit.words,
                    escaped_delimiters=unit.escaped_delimiters,
                    order=item_ord,
                )
                r_item = RefineItem(
                    id=item_id,
                    text=unit.text,
                    context_before=unit.context_before,
                    context_after=unit.context_after,
                    instructions=unit.instructions,
                    target_style=unit.target_style,
                    segments=list(unit.segment_ids),
                )
                batch_items.append(b_item)
                refine_items.append(r_item)
                self.last_items_by_id[item_id] = r_item

            batch = Batch(
                id=batch_id,
                job_id=job_id,
                provider_id=opts.provider_id,
                account_id=opts.account_id,
                state=BatchState.PLANNED,
                items=batch_items,
                words=sum(bi.words for bi in batch_items),
            )
            batches.append(batch)
            self.last_requests_by_batch[batch_id] = refine_items

        return batches

    def _normalise_passages(
        self, passages: Sequence[Passage | Mapping[str, Any]]
    ) -> list[Passage]:
        out: list[Passage] = []
        for idx, p in enumerate(passages):
            if isinstance(p, Passage):
                out.append(p)
            elif isinstance(p, Mapping):
                d = dict(p)
                pid = str(d.get("id") or f"pas_fixture_{idx:04d}")
                doc_id = str(d.get("doc_id") or "doc_fixture")
                order = int(d.get("order", idx))
                page = max(1, int(d.get("page", 1)))
                raw_bbox = d.get("bbox") or (0.0, 0.0, 1.0, 1.0)
                bbox = (
                    float(raw_bbox[0]),
                    float(raw_bbox[1]),
                    float(raw_bbox[2]),
                    float(raw_bbox[3]),
                )
                out.append(
                    Passage(
                        id=pid,
                        doc_id=doc_id,
                        order=order,
                        page=page,
                        bbox=bbox,
                        text=str(d.get("text", "")),
                        context_before=str(d.get("context_before", "")),
                        context_after=str(d.get("context_after", "")),
                    )
                )
            else:
                raise ValidationError(f"Unsupported passage type: {type(p)!r}")
        # Sort by passage order to guarantee deterministic input baseline
        out.sort(key=lambda x: x.order)
        return out

    def _passage_to_units(
        self,
        *,
        passage: Passage,
        passage_order: int,
        max_words: int,
        opts: PlannerOptions,
    ) -> list[_PlannedUnit]:
        text = passage.text.strip()
        words = count_words(text)
        seg_ids = [s.id for s in passage.segments]

        if words <= max_words:
            _, esc_count = escape_delimiters(text, opts.escape_glyph)
            return [
                _PlannedUnit(
                    doc_order=(passage_order, 0),
                    passage_id=passage.id,
                    segment_ids=seg_ids,
                    text=text,
                    words=words,
                    context_before=passage.context_before,
                    context_after=passage.context_after,
                    instructions=opts.instructions,
                    target_style=opts.target_style,
                    escaped_delimiters=esc_count,
                    oversize=False,
                )
            ]

        # Passage exceeds max_words: split at sentence boundaries
        sentences = [s.text.strip() for s in passage.segments if s.text.strip()]
        if len(sentences) <= 1:
            sentences = split_sentences_local(text)

        # Greedily group consecutive sentences into parts of <= max_words
        part_chunks: list[tuple[str, int, bool]] = []  # (chunk_text, word_count, is_oversize)
        current_sents: list[str] = []
        current_words = 0

        for sent in sentences:
            s_words = count_words(sent)
            if s_words > max_words:
                # Flush any accumulated sentences before the oversized sentence
                if current_sents:
                    joined = " ".join(current_sents)
                    part_chunks.append((joined, count_words(joined), False))
                    current_sents = []
                    current_words = 0
                warning = (
                    f"oversize_sentence:passage={passage.id}:words={s_words}:cap={max_words}"
                )
                self.last_warnings.append(warning)
                part_chunks.append((sent, s_words, True))
            elif current_words + s_words <= max_words and current_sents:
                current_sents.append(sent)
                current_words += s_words
            elif not current_sents:
                current_sents.append(sent)
                current_words = s_words
            else:
                joined = " ".join(current_sents)
                part_chunks.append((joined, count_words(joined), False))
                current_sents = [sent]
                current_words = s_words

        if current_sents:
            joined = " ".join(current_sents)
            part_chunks.append((joined, count_words(joined), False))

        part_count = len(part_chunks)
        units: list[_PlannedUnit] = []

        for part_idx, (chunk_text, chunk_words, is_oversize) in enumerate(part_chunks):
            # Context hand-off from neighbouring parts so the provider never sees a sentence
            # without its antecedent or continuation.
            if part_idx == 0:
                ctx_before = passage.context_before
            else:
                prev_chunk = part_chunks[part_idx - 1][0]
                prev_sents = split_sentences_local(prev_chunk)
                ctx_before = prev_sents[-1] if prev_sents else prev_chunk

            if part_idx == part_count - 1:
                ctx_after = passage.context_after
            else:
                next_chunk = part_chunks[part_idx + 1][0]
                next_sents = split_sentences_local(next_chunk)
                ctx_after = next_sents[0] if next_sents else next_chunk

            instructions = format_part_instructions(
                opts.instructions,
                passage_id=passage.id,
                part_index=part_idx,
                part_count=part_count,
                oversize=is_oversize,
            )
            _, esc_count = escape_delimiters(chunk_text, opts.escape_glyph)
            units.append(
                _PlannedUnit(
                    doc_order=(passage_order, part_idx),
                    passage_id=passage.id,
                    segment_ids=seg_ids if part_count == 1 else [],
                    text=chunk_text,
                    words=chunk_words,
                    context_before=ctx_before,
                    context_after=ctx_after,
                    instructions=instructions,
                    target_style=opts.target_style,
                    escaped_delimiters=esc_count,
                    oversize=is_oversize,
                )
            )

        return units
