"""Provider answer → normalised per-segment statuses (SPEC-00 §8).

A provider is free to say anything about quality, and different providers say it differently. This
module turns both dialects into one shape:

* inline markers the provider sprinkled through its prose, e.g. ``[SEG:seg_1:FLAGGED]`` or a
  trailing ``[[status=passed]]`` that applies to the segment marker on the same line;
* a JSON block, either a bare document, a fenced ```` ```json ```` block, or an object embedded in
  prose (first balanced JSON object wins).

Failure modes — none of them raise:

* a label nobody configured maps to :attr:`SegmentStatus.PENDING` and adds a warning;
* an id the caller never issued is dropped from the mapping and reported in ``warnings``: a provider
  must not be able to invent segments;
* unparseable JSON degrades to marker parsing with a warning;
* text that carries neither dialect yields ``strategy="none"`` and an empty mapping.

Repeated observations of one segment are merged by severity (``failed > flagged > refined >
passed > skipped > pending``), the worst score wins and reasons are unioned: a segment that is
flagged anywhere is flagged.
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from pydantic import Field

from aesp.core.models import SegmentResult, SegmentStatus, StrictModel

DEFAULT_STATUS_MARKERS = r"^\[SEG:(?P<id>[\w-]+):(?P<label>[A-Za-z_ ]+)\]"
DEFAULT_LABELS: dict[str, tuple[str, ...]] = {
    "flag": ("FLAGGED",),
    "pass": ("PASSED",),
    "uncertain": ("UNCERTAIN",),
}
DEFAULT_SCORES: dict[str, float] = {"0": 0.1, "1": 0.9}
DEFAULT_SCORE_PASS_THRESHOLD = 0.6

#: Label families a config file may use to name a status bucket.
_FAMILY: dict[str, SegmentStatus] = {
    "flag": SegmentStatus.FLAGGED,
    "flagged": SegmentStatus.FLAGGED,
    "flags": SegmentStatus.FLAGGED,
    "pass": SegmentStatus.PASSED,
    "passed": SegmentStatus.PASSED,
    "passing": SegmentStatus.PASSED,
    "ok": SegmentStatus.PASSED,
    "uncertain": SegmentStatus.PENDING,
    "unknown": SegmentStatus.PENDING,
    "pending": SegmentStatus.PENDING,
    "unsure": SegmentStatus.PENDING,
}

#: Severity used when one segment is observed more than once.
_SEVERITY: dict[SegmentStatus, int] = {
    SegmentStatus.PENDING: 1,
    SegmentStatus.SKIPPED: 2,
    SegmentStatus.PASSED: 3,
    SegmentStatus.REFINED: 4,
    SegmentStatus.FLAGGED: 5,
    SegmentStatus.FAILED: 6,
}

_GENERIC_MARKER = re.compile(r"\[SEG:(?P<id>[\w.\-]+):\s*(?P<label>[\w.\- ]+?)\s*\]")
_TRAILING_MARKER = re.compile(r"\[\[\s*status\s*=\s*(?P<label>[\w.\- ]+?)\s*\]\]")
_FENCE = re.compile(r"```[ \t]*(?:json|JSON)?[ \t]*\r?\n(?P<body>.*?)```", re.DOTALL)
_LABEL_NOISE = re.compile(r"[^a-z0-9_.]+")
_LABEL_SEP = re.compile(r"[\s\-]+")


def load_evaluator_config(name: str) -> Mapping[str, Any]:
    """Return ``config/evaluators/<name>.yaml`` as a mapping, or ``{}`` when absent.

    Failure mode: the config tree is optional, so a missing directory, a missing file or an
    unreadable one yields an empty mapping and every caller falls back to its defaults.
    """
    root = _repo_config_root()
    if root is None:
        return {}
    try:
        from aesp.core.config import ConfigStore

        payload = ConfigStore.load(root).evaluator(name)
    except Exception:  # noqa: BLE001 - optional config must never break evaluation
        return {}
    return payload if isinstance(payload, Mapping) else {}


def _repo_config_root() -> Path | None:
    """Locate the ``config/`` directory from the cwd, then from the package location."""
    candidates = [Path.cwd() / "config", Path(__file__).resolve().parents[3] / "config"]
    for candidate in candidates:
        if candidate.is_dir():
            return candidate
    return None


def normalize_label(label: str) -> str:
    """Fold a provider label to a comparable key: lowercase, spaces/hyphens → ``_``."""
    text = _LABEL_SEP.sub("_", str(label).strip().lower())
    return _LABEL_NOISE.sub("", text).strip("_")


def _as_float(value: Any, fallback: float) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return fallback


def _dedupe(values: Sequence[str]) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for value in values:
        if value not in seen:
            seen.add(value)
            out.append(value)
    return out


def _worse(left: SegmentStatus, right: SegmentStatus) -> SegmentStatus:
    return left if _SEVERITY[left] >= _SEVERITY[right] else right


def _merge_into(target: dict[str, SegmentResult], result: SegmentResult) -> None:
    """Merge ``result`` into ``target`` keyed by segment id (severity wins, worst score wins)."""
    existing = target.get(result.id)
    if existing is None:
        target[result.id] = result
        return
    scores = [score for score in (existing.score, result.score) if score is not None]
    target[result.id] = SegmentResult(
        id=result.id,
        status=_worse(existing.status, result.status),
        score=min(scores) if scores else None,
        reasons=_dedupe([*existing.reasons, *result.reasons]),
    )


class StatusParse(StrictModel):
    """Outcome of one provider response.

    ``mapping`` only ever contains ids the caller requested; ``warnings`` explains every anomaly
    (unknown label, unknown id, unparseable JSON) without aborting the pipeline.
    """

    mapping: dict[str, SegmentResult] = Field(default_factory=dict)
    warnings: list[str] = Field(default_factory=list)
    strategy: str = "none"


class StatusMapper:
    """Data-driven mapping of provider labels onto :class:`SegmentStatus`.

    Config shape (all keys optional; unknown keys are ignored)::

        labels:
          flag: [FLAGGED, "still detected", ai, "high risk"]
          pass: [PASSED, clean, human]
          uncertain: [UNCERTAIN, maybe]
        scores: {"0": 0.1, "1": 0.9}
        score_pass_threshold: 0.6
        status_markers: "^\\\\[SEG:(?P<id>[\\\\w-]+):(?P<label>[A-Za-z_ ]+)\\\\]"

    Failure modes: a broken ``status_markers`` regex falls back to the built-in pattern; a label
    list with a non-string member is skipped; numeric labels outside ``scores`` are read as floats.
    """

    def __init__(self, config: Mapping[str, Any] | None = None) -> None:
        merged: dict[str, Any] = dict(load_evaluator_config("inline_status"))
        if config:
            merged.update(dict(config))
        self.config: dict[str, Any] = merged
        self.config_warnings: list[str] = []
        self._label_map = self._build_label_map(merged)
        self._score_map = self._build_score_map(merged)
        self._pass_threshold = _as_float(
            merged.get("score_pass_threshold"), DEFAULT_SCORE_PASS_THRESHOLD
        )
        self._primary = self._compile_markers(merged.get("status_markers"))

    # -- construction ------------------------------------------------------------
    def _build_label_map(self, config: Mapping[str, Any]) -> dict[str, SegmentStatus]:
        labels = config.get("labels")
        rows: Mapping[str, Any] = labels if isinstance(labels, Mapping) else DEFAULT_LABELS
        mapping: dict[str, SegmentStatus] = {}
        for family, values in rows.items():
            status = _FAMILY.get(normalize_label(str(family)))
            if status is None:
                self.config_warnings.append(f"unknown label family {family!r} ignored")
                continue
            for value in values if isinstance(values, (list, tuple, set)) else [values]:
                key = normalize_label(str(value))
                if key:
                    mapping[key] = status
        return mapping

    @staticmethod
    def _build_score_map(config: Mapping[str, Any]) -> dict[str, float]:
        scores = config.get("scores")
        rows: Mapping[str, Any] = scores if isinstance(scores, Mapping) else DEFAULT_SCORES
        resolved: dict[str, float] = {}
        for key, value in rows.items():
            parsed = _as_float(value, -1.0)
            if parsed >= 0.0:
                resolved[normalize_label(str(key))] = parsed
        return resolved

    def _compile_markers(self, configured: Any) -> re.Pattern[str]:
        patterns = configured if isinstance(configured, (list, tuple)) else [configured]
        regexes: list[re.Pattern[str]] = []
        for pattern in patterns:
            if not isinstance(pattern, str) or not pattern:
                continue
            try:
                regexes.append(re.compile(pattern, re.MULTILINE))
            except re.error:
                self.config_warnings.append(f"invalid status_markers pattern {pattern!r} ignored")
        regexes.append(re.compile(DEFAULT_STATUS_MARKERS, re.MULTILINE))
        return regexes[0] if regexes else re.compile(DEFAULT_STATUS_MARKERS, re.MULTILINE)

    # -- labels ------------------------------------------------------------------
    def map_label(self, label: str) -> SegmentStatus | None:
        """Return the status for ``label``, or ``None`` when no rule matches.

        Canonical status names always map to themselves, so a config file can never re-classify
        ``"passed"`` as flagged by accident. A numeric label is read through ``scores`` (or as a
        bare 0..1 score) and crosses ``score_pass_threshold``.
        """
        if not isinstance(label, str):
            return None
        key = normalize_label(label)
        if not key:
            return None
        try:
            return SegmentStatus(key)
        except ValueError:
            pass
        if key in self._label_map:
            return self._label_map[key]
        score = self._numeric_score(key)
        if score is not None:
            return (
                SegmentStatus.PASSED
                if score >= self._pass_threshold
                else SegmentStatus.FLAGGED
            )
        return None

    def _numeric_score(self, key: str) -> float | None:
        try:
            parsed = float(key)
        except ValueError:
            return None
        if not 0.0 <= parsed <= 1.0:
            return None
        return self._score_map.get(key, parsed)

    # -- parsing -----------------------------------------------------------------
    def from_response(self, text: str, segment_ids: Sequence[str]) -> StatusParse:
        """Parse ``text`` into a mapping restricted to ``segment_ids``.

        Failure modes: never raises. Empty or non-text input yields an empty parse; ids absent from
        ``segment_ids`` are dropped with a warning; labels without a rule yield ``PENDING``.
        """
        requested = [str(sid) for sid in segment_ids]
        order = {sid: index for index, sid in enumerate(requested)}
        allowed = set(requested)
        warnings: list[str] = []
        if not isinstance(text, str) or not text.strip():
            return StatusParse(mapping={}, warnings=warnings, strategy="none")

        collected: dict[str, SegmentResult] = {}
        payload, json_strategy, json_warning = self._extract_json(text)
        if json_warning:
            warnings.append(json_warning)
        strategy = "none"
        if payload is not None:
            strategy = json_strategy
            self._apply_json(payload, allowed, collected, warnings)

        marker_results, marker_warnings = self._apply_markers(text, allowed)
        warnings.extend(marker_warnings)
        if marker_results:
            if strategy == "none":
                strategy = "markers"
            for result in marker_results:
                _merge_into(collected, result)

        ordered = sorted(collected, key=lambda sid: order.get(sid, len(order)))
        mapping = {sid: collected[sid] for sid in ordered}
        return StatusParse(mapping=mapping, warnings=_dedupe(warnings), strategy=strategy)

    # -- JSON dialect ------------------------------------------------------------
    def _extract_json(self, text: str) -> tuple[Any | None, str, str | None]:
        """Return ``(payload, strategy, warning)`` for the first usable JSON block in ``text``."""
        stripped = text.strip()
        if stripped[:1] in {"{", "["}:
            payload = _loads(stripped)
            if payload is not None:
                return payload, "json", None
        for match in _FENCE.finditer(text):
            payload = _loads(match.group("body").strip())
            if payload is not None:
                return payload, "fenced_json", None
        candidates: list[tuple[int, Any]] = []
        for start, stop in _json_spans(text):
            payload = _loads(text[start:stop])
            if payload is not None:
                candidates.append((stop - start, payload))
        if candidates:
            candidates.sort(key=lambda item: item[0], reverse=True)
            return candidates[0][1], "prose_json", None
        looks_like_json = stripped[:1] == "{" or re.match(r"\[\s*[\{\"]", stripped) is not None
        if looks_like_json or "```" in text:
            return None, "none", "provider returned JSON-looking text that could not be parsed"
        return None, "none", None

    def _apply_json(
        self,
        payload: Any,
        allowed: set[str],
        collected: dict[str, SegmentResult],
        warnings: list[str],
    ) -> None:
        entries = _json_entries(payload, warnings)
        if not entries:
            warnings.append("provider JSON carried no segment entries")
            return
        for entry in entries:
            if not isinstance(entry, Mapping):
                warnings.append("provider JSON entry is not an object; dropped")
                continue
            segment_id = entry.get("id") or entry.get("segment_id") or entry.get("segment")
            if not isinstance(segment_id, str) or not segment_id.strip():
                warnings.append("provider JSON entry without an id; dropped")
                continue
            segment_id = segment_id.strip()
            raw_label = _first_present(
                entry, ("status", "label", "verdict", "result", "state", "score")
            )
            if raw_label is None:
                warnings.append(f"provider JSON entry for {segment_id!r} carried no status; dropped")
                continue
            if segment_id not in allowed:
                warnings.append(f"unknown segment id {segment_id!r} in provider response; dropped")
                continue
            status, score = self._interpret(raw_label)
            explicit = entry.get("score")
            if score is None and explicit is not None:
                score = _as_float(explicit, 0.0) if _is_number(explicit) else None
            reasons = _reasons(entry)
            if status is None:
                reasons.append(f"unmapped provider label: {raw_label}")
            _merge_into(
                collected,
                SegmentResult(
                    id=segment_id,
                    status=status or SegmentStatus.PENDING,
                    score=score,
                    reasons=reasons,
                ),
            )

    # -- marker dialect ----------------------------------------------------------
    def _apply_markers(
        self, text: str, allowed: set[str]
    ) -> tuple[list[SegmentResult], list[str]]:
        events = self._marker_events(text)
        results: list[SegmentResult] = []
        warnings: list[str] = []
        current: tuple[int, str] | None = None
        for line_no, kind, segment_id, label in events:
            if kind == "marker":
                current = (line_no, segment_id)
                target = segment_id
            else:
                if current is None or current[0] != line_no:
                    warnings.append(
                        f"line {line_no}: trailing status {label!r} has no segment marker; ignored"
                    )
                    continue
                target = current[1]
            if target not in allowed:
                warnings.append(f"unknown segment id {target!r} in provider response; dropped")
                continue
            status, score = self._interpret(label)
            reasons: list[str] = []
            if status is None:
                reasons.append(f"unmapped provider label: {label}")
            results.append(
                SegmentResult(
                    id=target,
                    status=status or SegmentStatus.PENDING,
                    score=score,
                    reasons=reasons,
                )
            )
        return results, warnings

    def _marker_events(self, text: str) -> list[tuple[int, str, str, str]]:
        """Return ``(line_no, kind, segment_id, label)`` events in source order."""
        raw: list[tuple[int, str, str, str]] = []
        seen: set[int] = set()
        for pattern in (self._primary, _GENERIC_MARKER):
            for match in pattern.finditer(text):
                if match.start() in seen:
                    continue
                seen.add(match.start())
                raw.append(
                    (
                        match.start(),
                        "marker",
                        (match.groupdict().get("id") or "").strip(),
                        match.group("label").strip(),
                    )
                )
        for match in _TRAILING_MARKER.finditer(text):
            if match.start() in seen:
                continue
            seen.add(match.start())
            raw.append((match.start(), "trailing", "", match.group("label").strip()))
        raw.sort(key=lambda item: item[0])
        return [(text.count("\n", 0, pos), kind, sid, label) for pos, kind, sid, label in raw]

    def _interpret(self, label: Any) -> tuple[SegmentStatus | None, float | None]:
        """Map one raw label to ``(status, score)``; ``status`` is ``None`` when unmapped."""
        if isinstance(label, bool):
            return None, None
        text = str(label).strip()
        status = self.map_label(text)
        key = normalize_label(text)
        score = self._numeric_score(key) if key else None
        return status, score


# --------------------------------------------------------------------------------------
# helpers
# --------------------------------------------------------------------------------------


def _json_entries(payload: Any, warnings: list[str]) -> list[Any]:
    """Normalise the accepted JSON dialects into a flat list of entries."""
    if isinstance(payload, list):
        return list(payload)
    if isinstance(payload, Mapping):
        for key in ("segments", "results", "items"):
            value = payload.get(key)
            if isinstance(value, list):
                return list(value)
        entries: list[Any] = []
        for key, value in payload.items():
            if isinstance(value, Mapping):
                entries.append({"id": key, **dict(value)})
            elif isinstance(value, str):
                entries.append({"id": key, "status": value})
            else:
                warnings.append(f"provider JSON key {key!r} has an unusable value; dropped")
        return entries
    return []


def _first_present(entry: Mapping[str, Any], keys: Sequence[str]) -> Any:
    for key in keys:
        if key in entry and entry[key] is not None:
            return entry[key]
    return None


def _is_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _reasons(entry: Mapping[str, Any]) -> list[str]:
    raw = entry.get("reasons", entry.get("reason"))
    if raw is None:
        return []
    if isinstance(raw, str):
        return [raw] if raw.strip() else []
    if isinstance(raw, (list, tuple)):
        return [str(item) for item in raw if str(item).strip()]
    return [str(raw)]


def _loads(text: str) -> Any | None:
    if not text:
        return None
    try:
        return json.loads(text)
    except (json.JSONDecodeError, TypeError, ValueError):
        return None


def _json_spans(text: str) -> list[tuple[int, int]]:
    """Yield ``(start, stop)`` spans of every balanced ``{...}`` / ``[...]`` in ``text``.

    String literals are skipped so braces inside prose quotes cannot unbalance the scan.
    """
    spans: list[tuple[int, int]] = []
    stack: list[int] = []
    in_string = False
    escaped = False
    for index, char in enumerate(text):
        if in_string:
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == '"':
                in_string = False
            continue
        if char == '"':
            in_string = True
        elif char in "{[":
            stack.append(index)
        elif char in "}]" and stack:
            spans.append((stack.pop(), index + 1))
    return spans
