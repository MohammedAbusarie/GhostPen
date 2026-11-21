"""Deterministic offline mock provider used for tests and self-test (SPEC-00 §3)."""

from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Any

from aesp.core.errors import AespError, ErrorCode
from aesp.core.ids import new_id
from aesp.core.models import (
    ConfigIssue,
    IntegrityReport,
    ProviderCapabilities,
    ProviderRecord,
    RefineItem,
    RefineItemResult,
    RefineRequest,
    RefineResponse,
    SegmentResult,
    SegmentStatus,
    Supports,
    Usage,
)
from aesp.providers.base import AdapterContext, BaseProvider

_STRATEGIES = {"titlecase_first_word", "shuffle_adjectives", "identity"}
_WORD_RE = re.compile(r"\b([A-Za-z]+)\b")


def apply_strategy(text: str, strategy: str) -> str:
    """Apply a deterministic text refinement strategy.

    Failure modes:
        Raises :class:`AespError` with ``E_VALIDATION`` if ``strategy`` is unknown.
    """
    if strategy == "identity":
        return text
    if strategy == "titlecase_first_word":
        m = _WORD_RE.search(text)
        if not m:
            return text
        word = m.group(1)
        replaced = word[0].upper() + word[1:]
        if replaced == word and len(word) > 1:
            replaced = word.upper()
        return text[: m.start(1)] + replaced + text[m.end(1) :]
    if strategy == "shuffle_adjectives":
        # Swap consecutive comma-separated or "very <word>" adjective-like pairs deterministically,
        # or reverse adjacent descriptive words ending in -ive/-al/-ic/-ous/-ful, falling back to
        # swapping the first two words >=4 chars if no pair matches.
        pair_re = re.compile(r"\b([A-Za-z]{3,}),\s+([A-Za-z]{3,})\b")
        if pair_re.search(text):
            return pair_re.sub(r"\2, \1", text, count=1)
        tokens = text.split(" ")
        adj_indices = [
            i
            for i, tok in enumerate(tokens)
            if re.sub(r"[^A-Za-z]", "", tok).lower().endswith(("ive", "al", "ic", "ous", "ful", "ly", "ed"))
            or len(re.sub(r"[^A-Za-z]", "", tok)) >= 4
        ]
        if len(adj_indices) >= 2:
            i1, i2 = adj_indices[0], adj_indices[1]
            w1 = re.sub(r"[^A-Za-z]", "", tokens[i1])
            w2 = re.sub(r"[^A-Za-z]", "", tokens[i2])
            if w1 and w2:
                tokens[i1] = tokens[i1].replace(w1, w2, 1)
                tokens[i2] = tokens[i2].replace(w2, w1, 1)
                return " ".join(tokens)
        return text
    raise AespError(
        ErrorCode.E_VALIDATION,
        f"unknown mock strategy {strategy!r}",
        details={"strategy": strategy, "allowed": sorted(_STRATEGIES)},
    )


def format_wire_response(
    batch_id: str,
    items: list[tuple[str, str]],
    capabilities: ProviderCapabilities,
) -> str:
    """Format refined items using the provider's delimiter specification.

    Failure modes:
        Does not raise; substitutes ``{id}`` and ``{n}`` placeholders safely.
    """
    delim = capabilities.delimiters
    parts: list[str] = []
    if delim.batch_open:
        parts.append(delim.batch_open.replace("{id}", batch_id).replace("{n}", str(len(items))))
    for item_id, refined_text in items:
        open_tag = delim.item_open.replace("{id}", item_id)
        close_tag = delim.item_close.replace("{id}", item_id)
        parts.append(f"{open_tag}{refined_text}{close_tag}")
    if delim.batch_close:
        parts.append(delim.batch_close.replace("{id}", batch_id))
    return "\n".join(parts)


class MockProvider(BaseProvider):
    """Deterministic zero-network provider for offline testing and self-test.

    Records ``last_request`` on every call to :meth:`refine`.

    Failure modes:
        Raises :class:`AespError` with ``E_VALIDATION`` on invalid strategy, or
        ``E_PROVIDER_UNAVAILABLE`` if ``fail_rate >= 1.0`` or ``simulate_error`` is set.
    """

    def __init__(
        self,
        record: ProviderRecord | None = None,
        context: AdapterContext | None = None,
        *,
        strategy: str | None = None,
    ) -> None:
        if record is None:
            record = ProviderRecord(
                id="mock.local",
                kind="mock",
                version="0.1.0",
                enabled=True,
                priority=100,
                config={"strategy": strategy or "titlecase_first_word", "latency_ms": 0, "fail_rate": 0.0},
                capabilities=ProviderCapabilities(
                    max_words_per_request=3000,
                    max_tokens_per_request=4096,
                    max_items_per_request=40,
                    supports=Supports(
                        json_mode=True,
                        segment_status=True,
                        streaming=False,
                        temperature=False,
                        system_prompt=True,
                    ),
                ),
            )
        elif strategy is not None:
            record = record.model_copy(
                update={"config": {**record.config, "strategy": strategy}}
            )
        super().__init__(record, context)
        self.last_request: RefineRequest | None = None
        self.requests: list[RefineRequest] = []

    def validate_config(self, cfg: Mapping[str, Any]) -> list[ConfigIssue]:
        """Validate mock provider configuration.

        Failure modes:
            Never raises; returns :class:`ConfigIssue` items for invalid fields.
        """
        issues: list[ConfigIssue] = []
        strategy = cfg.get("strategy", "titlecase_first_word")
        if strategy not in _STRATEGIES:
            issues.append(
                ConfigIssue(
                    level="error",
                    field="strategy",
                    message=f"strategy must be one of {sorted(_STRATEGIES)}",
                )
            )
        fail_rate = cfg.get("fail_rate", 0.0)
        if not isinstance(fail_rate, (int, float)) or not (0.0 <= float(fail_rate) <= 1.0):
            issues.append(
                ConfigIssue(
                    level="error",
                    field="fail_rate",
                    message="fail_rate must be a number between 0.0 and 1.0",
                )
            )
        return issues

    def _build_segment_results(
        self,
        item: RefineItem,
        request: RefineRequest,
    ) -> list[SegmentResult]:
        explicit_request = (
            bool(item.segments)
            or request.task == "evaluate"
            or bool(request.metadata.get("emit_segment_status"))
            or bool(request.metadata.get("segment_statuses"))
            or bool(self.config.get("emit_segment_status"))
            or bool(self.config.get("segment_statuses"))
        )
        want_segments = (
            self.capabilities().supports.segment_status or explicit_request
        ) and bool(item.segments)
        if not want_segments:
            return []
        seg_ids = list(item.segments)
        status_map: Mapping[str, str] = (
            request.metadata.get("segment_statuses")
            or self.config.get("segment_statuses")
            or {}
        )
        default_status_raw = (
            request.metadata.get("default_segment_status")
            or self.config.get("default_segment_status")
            or ("refined" if request.task in ("refine", "rerun") else "passed")
        )
        results: list[SegmentResult] = []
        for seg_id in seg_ids:
            raw_st = status_map.get(seg_id, default_status_raw)
            try:
                st = SegmentStatus(raw_st)
            except ValueError:
                st = SegmentStatus.PASSED
            score = 0.25 if st is SegmentStatus.FLAGGED else 0.95
            reasons = ["flagged_by_mock"] if st is SegmentStatus.FLAGGED else []
            results.append(SegmentResult(id=seg_id, status=st, score=score, reasons=reasons))
        return results

    async def refine(self, request: RefineRequest) -> RefineResponse:
        """Deterministically refine ``request.items`` without network calls.

        Failure modes:
            Raises :class:`AespError` if ``simulate_error`` or ``fail_rate >= 1.0`` is configured,
            or ``E_VALIDATION`` if an unknown strategy is requested.
        """
        self.last_request = request
        self.requests.append(request)

        sim_error = request.metadata.get("simulate_error") or self.config.get("simulate_error")
        if sim_error:
            code = ErrorCode(sim_error) if sim_error in ErrorCode.__members__ else ErrorCode.E_PROVIDER_UNAVAILABLE
            raise AespError(code, f"Simulated mock error: {sim_error}")

        fail_rate = float(self.config.get("fail_rate", 0.0) or 0.0)
        if fail_rate >= 1.0:
            raise AespError(
                ErrorCode.E_PROVIDER_UNAVAILABLE,
                "Mock provider configured with fail_rate=1.0",
            )

        strategy = str(
            request.metadata.get("strategy")
            or self.config.get("strategy")
            or "titlecase_first_word"
        )

        item_results: list[RefineItemResult] = []
        wire_pairs: list[tuple[str, str]] = []
        words_in = 0
        words_out = 0
        chars_in = 0
        chars_out = 0

        raw_parts: list[str] = []
        cursor = 0
        delim = self.capabilities().delimiters
        if delim.batch_open:
            header = delim.batch_open.replace("{id}", request.batch_id).replace("{n}", str(len(request.items)))
            raw_parts.append(header)
            cursor += len(header) + 1

        for item in request.items:
            refined = apply_strategy(item.text, strategy)
            words_in += len(item.text.split())
            words_out += len(refined.split())
            chars_in += len(item.text)
            chars_out += len(refined)
            wire_pairs.append((item.id, refined))

            open_tag = delim.item_open.replace("{id}", item.id)
            close_tag = delim.item_close.replace("{id}", item.id)
            chunk = f"{open_tag}{refined}{close_tag}"
            start = cursor + len(open_tag)
            end = start + len(refined)
            raw_parts.append(chunk)
            cursor += len(chunk) + 1

            seg_results = self._build_segment_results(item, request)
            item_results.append(
                RefineItemResult(
                    id=item.id,
                    refined_text=refined,
                    segments=seg_results,
                    raw_span=(start, end),
                )
            )

        if delim.batch_close:
            raw_parts.append(delim.batch_close.replace("{id}", request.batch_id))

        raw_wire = "\n".join(raw_parts)
        tokens_in = max(words_in, int(round(chars_in / 4.2))) if chars_in > 0 else 0
        tokens_out = max(words_out, int(round(chars_out / 4.2))) if chars_out > 0 else 0

        pricing = self.capabilities().pricing
        if pricing.unit == "words":
            units = float(words_in)
        elif pricing.unit == "tokens":
            units = float(tokens_in + tokens_out)
        elif pricing.unit == "characters":
            units = float(chars_in)
        else:
            units = 1.0 if request.items else 0.0
        cost = round(max(pricing.min_charge, units * pricing.per_unit) if units > 0 else 0.0, 8)
        latency_ms = float(self.config.get("latency_ms", 0.0) or 0.0)

        usage = Usage(
            words_in=words_in,
            words_out=words_out,
            tokens_in=tokens_in,
            tokens_out=tokens_out,
            units_billed=units,
            cost=cost,
            currency=pricing.currency,
            latency_ms=latency_ms,
        )
        integrity = IntegrityReport(
            expected=len(request.items),
            recovered=len(item_results),
            order_ok=True,
            checksum_ok=True,
            strategy="mock_deterministic",
        )
        return RefineResponse(
            batch_id=request.batch_id,
            provider_id=self.id,
            request_id=new_id("request"),
            items=item_results,
            usage=usage,
            raw=raw_wire,
            integrity=integrity,
        )
