"""Batch response reassembly and corruption recovery (SPEC-00 CT-09, CT-10, CT-11).

Maps provider responses back onto passage IDs, rejoins sentence-split parts in ``part_index`` order
with boundary overlap de-duplication, restores unrefined items verbatim when configured or after
recovery, and executes a 3-stage recovery cascade when primary wire decoding fails:

1. ``structural_resync``: re-scan raw output for UUID/ItemId anchors across formats.
2. ``count_based_split``: when tags were stripped, split payload into chunks and align by position
   ONLY if the resulting segment count exactly equals the expected item count.
3. ``semantic_realignment``: align response chunks to original items via token-overlap /
   :class:`difflib.SequenceMatcher` similarity above a configurable threshold.

Raises :class:`DelimiterIntegrityError` carrying the :class:`IntegrityReport` when recovery cannot
safely reconstruct the batch or when fatal integrity violations (duplicated IDs, unknown/unexpected
IDs, empty items, or mid-word truncation) occur.
"""

from __future__ import annotations

import difflib
import re
from collections.abc import Mapping, Sequence

from pydantic import Field

from aesp.batch.planner import parse_part_instructions, split_sentences_local
from aesp.batch.wire import (
    DEFAULT_ESCAPE_GLYPH,
    WireCodec,
    unescape_delimiters,
)
from aesp.core.errors import DelimiterIntegrityError
from aesp.core.models import (
    Batch,
    DelimiterSpec,
    IntegrityReport,
    RefineItem,
    RefineItemResult,
    RefineResponse,
    StrictModel,
    WireFormat,
)

_CODE_FENCE_OUTER_RE = re.compile(
    r"^\s*```[A-Za-z0-9_-]*\s*\n(.*?)\n\s*```\s*$",
    re.DOTALL,
)
_PROSE_PREAMBLE_RE = re.compile(
    r"^\s*(?:here\s+is|here\s+are|below\s+is|sure[,!]?|certainly[,!]?)[^\n]*:\s*\n+",
    re.IGNORECASE,
)


class ReassembledBatch(StrictModel):
    """Output of :meth:`Reassembler.reassemble`."""

    passages: dict[str, str] = Field(default_factory=dict)
    items: dict[str, str] = Field(default_factory=dict)
    integrity: IntegrityReport = Field(default_factory=IntegrityReport)
    strategy: str = "structural"
    repairs: list[str] = Field(default_factory=list)


def deduplicate_overlap(first: str, second: str) -> str:
    """Join two consecutive passage parts, de-duplicating any repeated boundary sentence or suffix/prefix.

    Failure modes:
        Pure function; never raises.
    """
    a = first.strip()
    b = second.strip()
    if not a:
        return b
    if not b:
        return a

    # 1. Exact sentence-level overlap at the boundary (e.g. provider echoed context_before/after)
    a_sents = split_sentences_local(a)
    b_sents = split_sentences_local(b)
    if a_sents and b_sents and a_sents[-1].strip() == b_sents[0].strip():
        remaining_b = " ".join(b_sents[1:]).strip()
        return f"{a} {remaining_b}".strip() if remaining_b else a

    # 2. Word-level suffix/prefix overlap (at least 3 words to avoid accidental single-word collisions)
    a_words = a.split()
    b_words = b.split()
    max_k = min(len(a_words), len(b_words), 25)
    for k in range(max_k, 2, -1):
        if a_words[-k:] == b_words[:k]:
            tail = " ".join(b_words[k:])
            return f"{a} {tail}".strip() if tail else a

    return f"{a} {b}"


class Reassembler:
    """Reassembles a :class:`RefineResponse` back onto passages with 3-tier recovery (SPEC-00 CT-09..11).

    Failure modes:
        Raises :class:`DelimiterIntegrityError` with ``details["integrity"]`` set to the serialized
        :class:`IntegrityReport` when integrity checks fail and cannot be deterministically repaired.
    """

    def __init__(
        self,
        *,
        codec: WireCodec | None = None,
        similarity_threshold: float = 0.45,
        truncation_min_ratio: float = 0.45,
        allow_verbatim_fallback_for_skipped: bool = True,
        escape_glyph: str = DEFAULT_ESCAPE_GLYPH,
    ) -> None:
        self.codec = codec
        self.similarity_threshold = similarity_threshold
        self.truncation_min_ratio = truncation_min_ratio
        self.allow_verbatim_fallback_for_skipped = allow_verbatim_fallback_for_skipped
        self.escape_glyph = escape_glyph

    def reassemble(
        self,
        response: RefineResponse,
        batch: Batch,
        items_by_id: Mapping[str, RefineItem],
        *,
        wire_format: WireFormat | str | None = None,
        delimiter_spec: DelimiterSpec | None = None,
        salt: str | None = None,
        with_checksums: bool = False,
    ) -> ReassembledBatch:
        """Reassemble ``response`` against ``batch`` and ``items_by_id``.

        Tries primary decoding first. If primary decoding fails:
        - Fatal violations (unexpected/extra IDs, duplicated IDs, checksum failures, empty items,
          or mid-word truncation) fail loudly with :class:`DelimiterIntegrityError`.
        - Framing corruptions (reordered items, prose wrappers, markdown fences, or stripped tags)
          trigger the ordered recovery strategies:
            1. ``structural_resync``
            2. ``count_based_split``
            3. ``semantic_realignment``
          Every attempted strategy is appended to ``repairs``.

        Failure modes:
            Raises :class:`DelimiterIntegrityError` carrying the :class:`IntegrityReport` when
            none of the strategies recovers a valid mapping or when a hard invariant is violated.
        """
        ordered_batch_items = sorted(batch.items, key=lambda bi: bi.order)
        expected_ids = [bi.id for bi in ordered_batch_items]

        codec = self.codec or WireCodec(
            spec=delimiter_spec or DelimiterSpec(),
            salt=salt,
            format=wire_format or WireFormat.XML_TAGS,
            with_checksums=with_checksums,
            escape_glyph=self.escape_glyph,
            batch_id=batch.id,
        )

        repairs: list[str] = []
        decoded_results: list[RefineItemResult] = []
        report: IntegrityReport

        if response.raw.strip():
            decoded_results, report = codec.decode(response.raw, expected_ids, strict=False)
        else:
            # Construct report from pre-populated response.items if raw is empty
            decoded_results, report = self._evaluate_preparsed_items(
                response.items, expected_ids
            )

        if not report.order_ok and report.ok:
            repairs.append("reorder_normalized")

        # Hard violations per CT-09 / CT-11 that must NEVER be masked by fallback recovery:
        # 1. Unexpected / extra IDs (CT-11: Extra ids => whole response rejected)
        # 2. Duplicated IDs (decode never guesses which duplicate wins)
        # 3. Checksum mismatch
        # 4. Empty item text
        # 5. Unclosed / truncated item tag where a tag opened for an ID but never closed
        has_empty_note = any(n.startswith("empty_text:") for n in report.notes)
        has_unclosed_tag = any(
            n.startswith("unclosed_item:")
            or n.startswith("unclosed_numeric_item:")
            or n.startswith("truncated_opaque_line:")
            for n in report.notes
        )

        fatal_structural_violation = (
            bool(report.unexpected)
            or bool(report.duplicated)
            or not report.checksum_ok
            or has_empty_note
            or has_unclosed_tag
        )

        if fatal_structural_violation:
            raise DelimiterIntegrityError(
                "Response violated delimiter integrity invariants",
                report=report.model_dump(),
            )

        # Check mid-word truncation on any decoded items before accepting
        truncated_ids = self._detect_midword_truncation(decoded_results, items_by_id)
        if truncated_ids:
            report.notes.extend(f"truncated_item:{tid}" for tid in truncated_ids)
            report.recovered = len(decoded_results) - len(truncated_ids)
            for tid in truncated_ids:
                if tid not in report.missing:
                    report.missing.append(tid)
            raise DelimiterIntegrityError(
                f"Detected mid-word truncation in items: {truncated_ids}",
                report=report.model_dump(),
            )

        strategy_used = report.strategy
        recovered_map: dict[str, str] = {r.id: r.refined_text for r in decoded_results}

        # Check if primary structural decode succeeded completely
        unbalanced_note = "unbalanced_or_truncated_frame" in report.notes
        primary_ok = report.ok and not unbalanced_note

        if not primary_ok:
            # Try recovery strategies in strict order:
            # (1) structural_resync
            # (2) count_based_split
            # (3) semantic_realignment
            raw_text = response.raw

            # Strategy 1: structural_resync (re-scan with UUID / ItemId anchors)
            repairs.append("structural_resync")
            resync_map = self._try_structural_resync(raw_text, expected_ids, items_by_id)
            if resync_map is not None:
                recovered_map = resync_map
                strategy_used = "structural_resync"
                report = IntegrityReport(
                    expected=len(expected_ids),
                    recovered=len(recovered_map),
                    missing=[i for i in expected_ids if i not in recovered_map],
                    duplicated=[],
                    unexpected=[],
                    order_ok=True,
                    checksum_ok=True,
                    strategy=strategy_used,
                    notes=[*report.notes, "repaired_by:structural_resync"],
                )
            else:
                # Strategy 2: count_based_split
                repairs.append("count_based_split")
                count_map = self._try_count_based_split(raw_text, expected_ids, items_by_id)
                if count_map is not None:
                    recovered_map = count_map
                    strategy_used = "count_based_split"
                    report = IntegrityReport(
                        expected=len(expected_ids),
                        recovered=len(recovered_map),
                        missing=[],
                        duplicated=[],
                        unexpected=[],
                        order_ok=True,
                        checksum_ok=True,
                        strategy=strategy_used,
                        notes=[*report.notes, "repaired_by:count_based_split"],
                    )
                else:
                    # Strategy 3: semantic_realignment
                    repairs.append("semantic_realignment")
                    sem_map = self._try_semantic_realignment(
                        raw_text, expected_ids, items_by_id
                    )
                    if sem_map is not None:
                        recovered_map = sem_map
                        strategy_used = "semantic_realignment"
                        report = IntegrityReport(
                            expected=len(expected_ids),
                            recovered=len(recovered_map),
                            missing=[i for i in expected_ids if i not in recovered_map],
                            duplicated=[],
                            unexpected=[],
                            order_ok=True,
                            checksum_ok=True,
                            strategy=strategy_used,
                            notes=[*report.notes, "repaired_by:semantic_realignment"],
                        )

            # Optional verbatim fallback for skipped items when primary framing was valid
            # (some valid items were structurally decoded and no tags were unclosed/unbalanced)
            if (
                self.allow_verbatim_fallback_for_skipped
                and not unbalanced_note
                and 0 < len(recovered_map) < len(expected_ids)
            ):
                for exp_id in expected_ids:
                    if exp_id not in recovered_map and exp_id in items_by_id:
                        recovered_map[exp_id] = items_by_id[exp_id].text
                        repairs.append(f"verbatim_restore:{exp_id}")
                report.missing = [i for i in expected_ids if i not in recovered_map]
                report.recovered = len(recovered_map)
                report.notes.append("verbatim_restored_skipped_items")

            if len(recovered_map) != len(expected_ids) or not report.ok:
                raise DelimiterIntegrityError(
                    "All reassembly recovery strategies failed to reconstruct the batch",
                    report=report.model_dump(),
                )

        # Map item texts back onto passages, rejoining split parts in part_index order
        passages_out = self._join_into_passages(
            ordered_batch_items=ordered_batch_items,
            recovered_map=recovered_map,
            items_by_id=items_by_id,
            repairs=repairs,
        )

        return ReassembledBatch(
            passages=passages_out,
            items=recovered_map,
            integrity=report,
            strategy=strategy_used,
            repairs=repairs,
        )

    # ----------------------------------------------------------------------------------
    # Pre-parsed items evaluation & truncation detection
    # ----------------------------------------------------------------------------------

    def _evaluate_preparsed_items(
        self,
        items: Sequence[RefineItemResult],
        expected_ids: Sequence[str],
    ) -> tuple[list[RefineItemResult], IntegrityReport]:
        expected_set = set(expected_ids)
        counts: dict[str, int] = {}
        unexpected: list[str] = []
        seen_order: list[str] = []
        notes: list[str] = []
        valid_results: list[RefineItemResult] = []

        for item in items:
            unescaped, _ = unescape_delimiters(item.refined_text, self.escape_glyph)
            if item.id not in expected_set:
                if item.id not in unexpected:
                    unexpected.append(item.id)
                continue
            counts[item.id] = counts.get(item.id, 0) + 1
            if counts[item.id] == 1:
                seen_order.append(item.id)
            if not unescaped.strip():
                notes.append(f"empty_text:{item.id}")
                continue
            if counts[item.id] == 1:
                valid_results.append(
                    item.model_copy(update={"refined_text": unescaped})
                )

        duplicated = [iid for iid in expected_ids if counts.get(iid, 0) > 1]
        recovered_ids = {r.id for r in valid_results}
        missing = [iid for iid in expected_ids if iid not in recovered_ids]
        expected_present = [iid for iid in expected_ids if iid in seen_order]
        order_ok = seen_order == expected_present

        by_id = {r.id: r for r in valid_results}
        ordered = [by_id[iid] for iid in expected_ids if iid in by_id]

        report = IntegrityReport(
            expected=len(expected_ids),
            recovered=len(ordered),
            missing=missing,
            duplicated=duplicated,
            unexpected=unexpected,
            order_ok=order_ok,
            checksum_ok=True,
            strategy="structural",
            notes=notes,
        )
        return ordered, report

    def _detect_midword_truncation(
        self,
        results: Sequence[RefineItemResult],
        items_by_id: Mapping[str, RefineItem],
    ) -> list[str]:
        """Detect items that were truncated mid-sentence / mid-word compared to their original."""
        truncated: list[str] = []
        for res in results:
            orig_item = items_by_id.get(res.id)
            if orig_item is None:
                continue
            orig = orig_item.text.strip()
            ref = res.refined_text.strip()
            if not orig or not ref:
                continue

            # If original ended with terminal sentence punctuation (.!?) or closing bracket/quote,
            # and refined text is both drastically shorter (< truncation_min_ratio) AND ends
            # mid-word or with a dangling hyphen/incomplete token without terminal punctuation:
            orig_ends_sentence = bool(re.search(r"[.!?][\"'\)\]]?$", orig))
            ref_ends_sentence = bool(re.search(r"[.!?][\"'\)\]]?$", ref))
            len_ratio = len(ref) / max(1, len(orig))

            if orig_ends_sentence and not ref_ends_sentence and len_ratio < self.truncation_min_ratio:
                truncated.append(res.id)
                continue

            # Also check if the last word of ref is a strict prefix (length >= 2) of a word in orig
            # while the sentence ends abruptly without punctuation and ratio < 0.75
            if orig_ends_sentence and not ref_ends_sentence and len_ratio < 0.75:
                last_token = ref.split()[-1] if ref.split() else ""
                orig_tokens = {w.strip(".,;:!?\"'()[]") for w in orig.split()}
                if (
                    last_token
                    and last_token.isalpha()
                    and last_token not in orig_tokens
                    and any(ow.startswith(last_token) and len(ow) > len(last_token) for ow in orig_tokens)
                ):
                    truncated.append(res.id)

        return truncated

    # ----------------------------------------------------------------------------------
    # Recovery Strategy 1: Structural Resync
    # ----------------------------------------------------------------------------------

    def _try_structural_resync(
        self,
        raw: str,
        expected_ids: Sequence[str],
        items_by_id: Mapping[str, RefineItem],
    ) -> dict[str, str] | None:
        """Re-scan raw response for explicit item ID anchors even if outer tags were mangled."""
        if not raw.strip() or not expected_ids:
            return None

        cleaned = self._strip_wrappers(raw)

        # Build regex matching any expected_id used as an anchor (e.g. `itm_...`, `[itm_...]:`, `id="itm_..."`)
        escaped_ids = [re.escape(iid) for iid in expected_ids]
        # Also detect any unexpected `itm_` IDs in the text
        all_itm_tokens = set(re.findall(r"\bitm_[0-9A-Z]{10,32}\b", cleaned))
        if any(tok not in set(expected_ids) for tok in all_itm_tokens):
            return None

        anchor_re = re.compile(
            rf"(?:<\s*[A-Za-z0-9_:-]+[^>]*\bid\s*=\s*[\"']?({'|'.join(escaped_ids)})[\"']?[^>]*>|"
            rf"\[\[[^\]]*\bid\s*=\s*[\"']?({'|'.join(escaped_ids)})[\"']?[^\]]*\]\]|"
            rf"(?:^|\n)\s*({'|'.join(escaped_ids)})\s*(?:::|:|-|\])\s*)",
            re.IGNORECASE,
        )

        matches = list(anchor_re.finditer(cleaned))
        if len(matches) != len(expected_ids):
            return None

        found_ids: list[str] = []
        spans: list[tuple[str, int, int]] = []
        for idx, m in enumerate(matches):
            iid = next(g for g in m.groups() if g is not None)
            if iid in found_ids:
                # Duplicate anchor
                return None
            found_ids.append(iid)
            start = m.end()
            end = matches[idx + 1].start() if idx + 1 < len(matches) else len(cleaned)
            spans.append((iid, start, end))

        if set(found_ids) != set(expected_ids):
            return None

        recovered: dict[str, str] = {}
        for iid, start, end in spans:
            chunk = cleaned[start:end]
            # Strip any trailing closing tags like </AESP_ITEM>, </AESP_BATCH>, [[/ITEM:1]]
            chunk = re.sub(r"</\s*AESP_[A-Za-z0-9_:-]+\s*>", "", chunk, flags=re.IGNORECASE)
            chunk = re.sub(r"\[\[\s*/\s*ITEM[^\]]*\]\]", "", chunk, flags=re.IGNORECASE)
            chunk, _ = unescape_delimiters(chunk.strip(), self.escape_glyph)
            if not chunk:
                return None
            recovered[iid] = chunk

        # Check truncation on recovered items
        dummy_results = [
            RefineItemResult(id=k, refined_text=v) for k, v in recovered.items()
        ]
        if self._detect_midword_truncation(dummy_results, items_by_id):
            return None

        return recovered

    # ----------------------------------------------------------------------------------
    # Recovery Strategy 2: Count-Based Split
    # ----------------------------------------------------------------------------------

    def _try_count_based_split(
        self,
        raw: str,
        expected_ids: Sequence[str],
        items_by_id: Mapping[str, RefineItem],
    ) -> dict[str, str] | None:
        """When tags were completely stripped, split payload by item count and align by position.

        Only succeeds if:
        - No item tags or JSON structures remain in the payload (tags were genuinely stripped), AND
        - The resulting non-empty segment count EXACTLY matches ``len(expected_ids)``, AND
        - Each segment aligns in sequential order with its positional item (not swapped/shuffled).
        """
        if not raw.strip() or not expected_ids:
            return None

        cleaned = self._strip_wrappers(raw)
        # If XML/numeric tags or JSON array brackets are still present, do not do blind count split
        if re.search(r"<\s*/?\s*AESP_ITEM\b|\[\[\s*/?\s*ITEM\b", cleaned, re.IGNORECASE):
            return None
        if cleaned.lstrip().startswith("[") and cleaned.rstrip().endswith("]"):
            return None

        n_expected = len(expected_ids)
        chunks = self._split_stripped_chunks(cleaned, n_expected)
        if chunks is None or len(chunks) != n_expected:
            return None

        # Verify positional alignment: if we have >= 2 items and original texts are available,
        # reject count-based split if a chunk is clearly much more similar to a DIFFERENT item
        # than its positional item (which indicates reordering/swapping that needs semantic_realignment).
        for idx, iid in enumerate(expected_ids):
            chunk_text, _ = unescape_delimiters(chunks[idx].strip(), self.escape_glyph)
            if not chunk_text:
                return None
            orig_item = items_by_id.get(iid)
            if orig_item and len(expected_ids) > 1:
                own_sim = self._similarity(orig_item.text, chunk_text)
                best_other = max(
                    (
                        self._similarity(items_by_id[other_id].text, chunk_text)
                        for other_id in expected_ids
                        if other_id != iid and other_id in items_by_id
                    ),
                    default=0.0,
                )
                # If another item matches this positional chunk significantly better, defer to
                # semantic_realignment instead of mis-assigning by position.
                if best_other > own_sim + 0.15 and best_other >= self.similarity_threshold:
                    return None

        recovered: dict[str, str] = {}
        for iid, chunk in zip(expected_ids, chunks, strict=True):
            unesc, _ = unescape_delimiters(chunk.strip(), self.escape_glyph)
            recovered[iid] = unesc

        dummy_results = [
            RefineItemResult(id=k, refined_text=v) for k, v in recovered.items()
        ]
        if self._detect_midword_truncation(dummy_results, items_by_id):
            return None

        return recovered

    # ----------------------------------------------------------------------------------
    # Recovery Strategy 3: Semantic Realignment
    # ----------------------------------------------------------------------------------

    def _try_semantic_realignment(
        self,
        raw: str,
        expected_ids: Sequence[str],
        items_by_id: Mapping[str, RefineItem],
    ) -> dict[str, str] | None:
        """Align candidate chunks to expected items using token-overlap / difflib similarity."""
        if not raw.strip() or not expected_ids:
            return None
        if not all(iid in items_by_id for iid in expected_ids):
            return None

        cleaned = self._strip_wrappers(raw)
        # Strip any residual broken tags to get clean text chunks
        tag_stripped = re.sub(r"</?\s*AESP_[A-Za-z0-9_:-]+[^>]*>", "\n\n", cleaned)
        tag_stripped = re.sub(r"\[\[\s*/?\s*ITEM[^\]]*\]\]", "\n\n", tag_stripped)

        chunks = self._split_stripped_chunks(tag_stripped, len(expected_ids))
        if not chunks or len(chunks) != len(expected_ids):
            return None

        clean_chunks: list[str] = []
        for c in chunks:
            u, _ = unescape_delimiters(c.strip(), self.escape_glyph)
            if not u:
                return None
            clean_chunks.append(u)

        # Compute similarity matrix between expected items and candidate chunks
        scored_pairs: list[tuple[float, str, int]] = []
        for iid in expected_ids:
            orig_text = items_by_id[iid].text
            for c_idx, c_text in enumerate(clean_chunks):
                sim = self._similarity(orig_text, c_text)
                scored_pairs.append((sim, iid, c_idx))

        # Greedy maximum-weight bipartite matching
        scored_pairs.sort(key=lambda t: t[0], reverse=True)
        assigned_items: dict[str, str] = {}
        used_chunks: set[int] = set()

        for sim, iid, c_idx in scored_pairs:
            if iid in assigned_items or c_idx in used_chunks:
                continue
            if sim < self.similarity_threshold:
                return None
            assigned_items[iid] = clean_chunks[c_idx]
            used_chunks.add(c_idx)

        if len(assigned_items) != len(expected_ids):
            return None

        dummy_results = [
            RefineItemResult(id=k, refined_text=v) for k, v in assigned_items.items()
        ]
        if self._detect_midword_truncation(dummy_results, items_by_id):
            return None

        return assigned_items

    # ----------------------------------------------------------------------------------
    # Helpers
    # ----------------------------------------------------------------------------------

    @staticmethod
    def _strip_wrappers(raw: str) -> str:
        """Strip markdown code fences, prose preambles ('Here is the refined text:'), and batch tags."""
        text = raw.replace("\r\n", "\n").replace("\r", "\n").strip()
        text = _PROSE_PREAMBLE_RE.sub("", text).strip()
        fence_m = _CODE_FENCE_OUTER_RE.match(text)
        if fence_m:
            text = fence_m.group(1).strip()
        # Strip outer batch open/close tags if present
        text = re.sub(r"^\s*<\s*AESP_BATCH\b[^>]*>\s*", "", text, flags=re.IGNORECASE)
        text = re.sub(r"\s*</\s*AESP_BATCH\b[^>]*>\s*$", "", text, flags=re.IGNORECASE)
        return text.strip()

    @staticmethod
    def _split_stripped_chunks(cleaned: str, expected_count: int) -> list[str] | None:
        """Split a tag-stripped payload into candidate chunks without guessing when ambiguous."""
        if not cleaned:
            return None

        # 1. Try blank-line paragraphs (\n\n+)
        paras = [p.strip() for p in re.split(r"\n\s*\n+", cleaned) if p.strip()]
        if len(paras) == expected_count:
            return paras

        # 2. Try numbered/bulleted list items (e.g. "1. ...", "2. ...")
        numbered = [
            re.sub(r"^\s*(?:\d+[\.\):]|[-*])\s+", "", line).strip()
            for line in cleaned.split("\n")
            if line.strip()
        ]
        if len(numbered) == expected_count:
            return numbered

        # 3. Try non-empty lines
        lines = [line.strip() for line in cleaned.split("\n") if line.strip()]
        if len(lines) == expected_count:
            return lines

        return None

    @staticmethod
    def _similarity(original: str, candidate: str) -> float:
        """Compute combined character-sequence and token-jaccard similarity in ``[0.0, 1.0]``."""
        a = original.lower().strip()
        b = candidate.lower().strip()
        if not a or not b:
            return 0.0
        seq_ratio = difflib.SequenceMatcher(None, a, b).ratio()
        a_tokens = set(re.findall(r"[a-z0-9]+", a))
        b_tokens = set(re.findall(r"[a-z0-9]+", b))
        if not a_tokens or not b_tokens:
            return seq_ratio
        jaccard = len(a_tokens & b_tokens) / len(a_tokens | b_tokens)
        return 0.6 * seq_ratio + 0.4 * jaccard

    def _join_into_passages(
        self,
        *,
        ordered_batch_items: Sequence[ object ],
        recovered_map: Mapping[str, str],
        items_by_id: Mapping[str, RefineItem],
        repairs: list[str],
    ) -> dict[str, str]:
        """Group item texts by ``passage_id`` and rejoin multi-part passages in ``part_index`` order."""
        # Map passage_id -> list of (part_index, item_order, text)
        grouped: dict[str, list[tuple[int, int, str]]] = {}

        for ord_idx, b_item in enumerate(ordered_batch_items):
            from aesp.core.models import BatchItem

            assert isinstance(b_item, BatchItem)
            item_id = b_item.id
            r_item = items_by_id.get(item_id)

            if item_id in recovered_map:
                text = recovered_map[item_id]
            elif r_item is not None and self.allow_verbatim_fallback_for_skipped:
                text = r_item.text
                repairs.append(f"verbatim_restore:{item_id}")
            else:
                continue

            part_meta = parse_part_instructions(r_item.instructions) if r_item else None
            passage_id = (
                (str(part_meta["passage_id"]) if part_meta and "passage_id" in part_meta else None)
                or b_item.passage_id
                or item_id
            )
            part_index = (
                int(part_meta["part_index"])
                if part_meta and "part_index" in part_meta
                else ord_idx
            )
            grouped.setdefault(passage_id, []).append((part_index, ord_idx, text))

        passages_out: dict[str, str] = {}
        for passage_id, parts in grouped.items():
            parts.sort(key=lambda t: (t[0], t[1]))
            if len(parts) == 1:
                passages_out[passage_id] = parts[0][2]
            else:
                acc = parts[0][2]
                for _, _, next_text in parts[1:]:
                    acc = deduplicate_overlap(acc, next_text)
                passages_out[passage_id] = acc

        return passages_out
