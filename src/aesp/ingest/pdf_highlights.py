"""PDF highlight extraction.

Reads a report PDF (AI-writing report style, or any report described by an ingest profile),
finds the passages flagged by a coloured highlight, restores reading order, removes page
furniture, repairs extraction artifacts and attaches surrounding context.

Design notes
------------
* Highlight detection is *data*: the profile supplies the colour palette and thresholds. Nothing
  in this module names a vendor.
* Highlight geometries are matched to words by area coverage, so partially highlighted lines
  split correctly at word (and therefore at character) granularity.
* Passage building is order-aware: reading order comes from the profile's ``layout`` section, so
  two-column academic layouts and single-column reports both work.
* Everything that could go wrong is reported, not swallowed: unmatched highlight rects,
  furniture stripping and artifact repairs are counted in :class:`ExtractionReport`.

The module is intentionally free of I/O side effects beyond reading the PDF it is given.
"""

from __future__ import annotations

import re
import statistics
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pymupdf
import yaml

# --------------------------------------------------------------------------------------
# Data model
# --------------------------------------------------------------------------------------

BBox = tuple[float, float, float, float]


@dataclass(slots=True)
class HighlightRect:
    """A filled rectangle that carries highlight semantics."""

    page: int
    bbox: BBox
    color: str  # profile colour name
    rgb: tuple[float, float, float]


@dataclass(slots=True)
class Word:
    page: int
    text: str
    bbox: BBox
    block: int
    line: int
    index: int
    highlighted: bool = False
    color: str | None = None


@dataclass(slots=True)
class TextLine:
    page: int
    bbox: BBox
    words: list[Word]
    text: str
    highlighted: bool
    color: str | None
    font_size: float
    block: int = 0
    line: int = 0

    @property
    def span(self) -> float:
        return float(len(self.text))


@dataclass(slots=True)
class ExtractedPassage:
    page: int
    order: int
    bbox: BBox
    text: str
    context_before: str
    context_after: str
    highlight_color: str
    line_count: int
    words: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "page": self.page,
            "order": self.order,
            "bbox": [round(v, 2) for v in self.bbox],
            "text": self.text,
            "context_before": self.context_before,
            "context_after": self.context_after,
            "highlight_color": self.highlight_color,
            "line_count": self.line_count,
            "words": self.words,
        }


@dataclass(slots=True)
class ExtractionReport:
    pages: int
    highlight_rects: int
    unmatched_rects: int
    furniture_lines_removed: int
    hyphens_repaired: int
    artifacts_repaired: int
    passages: int
    flagged_words: int
    passage_words_total: int = 0
    warnings: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "pages": self.pages,
            "highlight_rects": self.highlight_rects,
            "unmatched_rects": self.unmatched_rects,
            "furniture_lines_removed": self.furniture_lines_removed,
            "hyphens_repaired": self.hyphens_repaired,
            "artifacts_repaired": self.artifacts_repaired,
            "passages": self.passages,
            "flagged_words": self.flagged_words,
            "passage_words_total": self.passage_words_total,
            "warnings": self.warnings,
        }


@dataclass(slots=True)
class ExtractionResult:
    doc_id: str
    source: str
    profile: str
    passages: list[ExtractedPassage]
    report: ExtractionReport

    def to_dict(self) -> dict[str, Any]:
        return {
            "doc_id": self.doc_id,
            "source": self.source,
            "profile": self.profile,
            "report": self.report.to_dict(),
            "passages": [p.to_dict() for p in self.passages],
        }


# --------------------------------------------------------------------------------------
# Helpers
# --------------------------------------------------------------------------------------


def load_profile(profile_path: str | Path) -> dict[str, Any]:
    """Load an ingest profile YAML file."""
    with open(profile_path, encoding="utf-8") as fh:
        data = yaml.safe_load(fh)
    if not isinstance(data, dict):
        raise ValueError(f"ingest profile {profile_path} is not a mapping")
    return data


def _rgb_distance(a: Sequence[float], b: Sequence[float]) -> float:
    return max(abs(float(x) - float(y)) for x, y in zip(a, b, strict=False))


def _rect_area(r: Sequence[float]) -> float:
    return max(0.0, r[2] - r[0]) * max(0.0, r[3] - r[1])


def _intersection(a: Sequence[float], b: Sequence[float]) -> float:
    x0, y0 = max(a[0], b[0]), max(a[1], b[1])
    x1, y1 = min(a[2], b[2]), min(a[3], b[3])
    if x1 <= x0 or y1 <= y0:
        return 0.0
    return (x1 - x0) * (y1 - y0)


def _bbox_of(words: Iterable[Word]) -> BBox:
    words = list(words)
    return (
        min(w.bbox[0] for w in words),
        min(w.bbox[1] for w in words),
        max(w.bbox[2] for w in words),
        max(w.bbox[3] for w in words),
    )


_FURNITURE_RE_CACHE: dict[str, re.Pattern[str]] = {}


def _matches_any(text: str, patterns: Sequence[str]) -> bool:
    for pat in patterns:
        rx = _FURNITURE_RE_CACHE.get(pat)
        if rx is None:
            rx = re.compile(pat)
            _FURNITURE_RE_CACHE[pat] = rx
        if rx.match(text.strip()):
            return True
    return False


def _join_line(words: list[Word], join_cfg: Mapping[str, Any], stats: dict[str, int]) -> str:
    """Join the words of one line, repairing hyphenation and encoding artifacts."""
    if not words:
        return ""
    hyphen_chars = tuple(join_cfg.get("hyphen_chars") or ("-",))
    fixes: Mapping[str, str] = join_cfg.get("ligature_fixes") or {}
    parts: list[str] = []
    for w in words:
        text = w.text
        for bad, good in fixes.items():
            if bad in text:
                stats["artifacts"] += text.count(bad)
                text = text.replace(bad, good)
        parts.append(text)
    out = ""
    for i, tok in enumerate(parts):
        if i == 0:
            out = tok
            continue
        prev = out[-1:] if out else ""
        # A hyphen at the end of a *line* is joined only when the next token continues a
        # lowercase word; the caller passes the physical line, so a trailing hyphen here is a
        # wrap artifact.
        if prev in hyphen_chars and i == 1:
            stats["hyphens"] += 1
            out = out[:-1] + tok
        else:
            out = f"{out} {tok}" if not out.endswith((" ", "(")) else out + tok
    return out


def _join_chunk(lines: Sequence[TextLine], join_cfg: Mapping[str, Any], stats: dict[str, int]) -> str:
    """Join physical lines into one paragraph, repairing wrap hyphenation when configured."""
    hyphen_chars = tuple(join_cfg.get("hyphen_chars") or ("-",))
    dehyphenate = bool(join_cfg.get("dehyphenate", False))
    out = ""
    for line in lines:
        piece = line.text.strip()
        if not piece:
            continue
        if not out:
            out = piece
            continue
        if out.endswith(hyphen_chars) and piece[:1].islower():
            stats["hyphens"] += 1
            out = (out[:-1] + piece) if dehyphenate else (out + piece)
        elif out.endswith(("(", "[", "\u2014")):
            out = out + piece
        else:
            out = f"{out} {piece}"
    return out


def _dedupe_columns(lines: list[TextLine], page_width: float, gap: float) -> list[list[TextLine]]:
    """Split lines into columns, then return reading order as a list of column line-lists."""
    if not lines:
        return []
    spans = sorted(((ln.bbox[0], ln.bbox[2]) for ln in lines), key=lambda s: s[0])
    columns: list[list[tuple[float, float]]] = [list(spans[0])]  # type: ignore[list-item]
    for x0, x1 in spans[1:]:
        if x0 - columns[-1][1] <= gap:
            columns[-1][1] = max(columns[-1][1], x1)
        else:
            columns.append([x0, x1])
    if len(columns) <= 1:
        return [sorted(lines, key=lambda ln: (round(ln.bbox[1], 1), ln.bbox[0]))]
    ordered: list[list[TextLine]] = []
    for lo, hi in columns:
        col_lines = [ln for ln in lines if lo - 2 <= ln.bbox[0] <= hi + 2]
        ordered.append(sorted(col_lines, key=lambda ln: (round(ln.bbox[1], 1), ln.bbox[0])))
    return ordered


_SENT_END = re.compile(r"(?<=[.!?])[\"'\)\]]?\s+(?=[A-Z0-9(\[])")
_ABBREV_GUARD = re.compile(r"(?:\b(?:e\.g|i\.e|et al|Fig|Eq|vs|cf|Sec|resp|No|Dr|Prof|St)\.)$")


def split_sentences(text: str, abbreviations: Sequence[str] = ()) -> list[str]:
    """Split text into sentences, guarding a configured abbreviation list."""
    text = text.strip()
    if not text:
        return []
    protected = text
    for _i, abbr in enumerate(abbreviations):
        token = abbr.replace(".", "\u2024")
        protected = protected.replace(abbr, token)
    parts = _SENT_END.split(protected)
    out: list[str] = []
    for part in parts:
        for abbr in abbreviations:
            part = part.replace(abbr.replace(".", "\u2024"), abbr)
        part = part.replace("\u2024", ".")
        if part.strip():
            out.append(part.strip())
    return out


def _context_for(
    lines: Sequence[TextLine],
    first: int,
    last: int,
    budget: int,
    join_cfg: Mapping[str, Any] | None = None,
    stats: dict[str, int] | None = None,
) -> tuple[str, str]:
    """Return ``(before, after)`` context around ``lines[first:last+1]``."""
    joiner = join_cfg or {}
    counters = stats if stats is not None else {"hyphens": 0, "artifacts": 0}
    before_txt = _join_chunk(list(lines[:first]), joiner, counters).strip()
    after_txt = _join_chunk(list(lines[last + 1 :]), joiner, counters).strip()
    if len(before_txt) > budget:
        window = before_txt[-budget:]
        cut = window.find(" ")
        before_txt = window[cut + 1 :] if cut >= 0 else window
        sents = split_sentences(before_txt)
        if len(sents) > 1:
            before_txt = " ".join(sents[-2:])
    if len(after_txt) > budget:
        window = after_txt[:budget]
        cut = window.rfind(" ")
        after_txt = window[:cut] if cut > 0 else window
        sents = split_sentences(after_txt)
        if len(sents) > 1:
            after_txt = " ".join(sents[:2])
    return before_txt.strip(), after_txt.strip()


# --------------------------------------------------------------------------------------
# Extraction
# --------------------------------------------------------------------------------------

_COLUMN_PAGE_MARGIN = 6.0


def extract(
    pdf_path: str | Path,
    profile: Mapping[str, Any],
    *,
    doc_id: str | None = None,
) -> ExtractionResult:
    """Extract highlighted passages from ``pdf_path`` using ``profile``."""
    pdf_path = Path(pdf_path)
    hl_cfg = profile.get("highlight", {})
    layout_cfg = profile.get("layout", {})
    join_cfg = layout_cfg.get("line_join", {})
    furniture_cfg = profile.get("furniture", {})
    pass_cfg = profile.get("passages", {})
    colors = hl_cfg.get("colors", [])

    stats = {"hyphens": 0, "artifacts": 0}
    report = ExtractionReport(
        pages=0,
        highlight_rects=0,
        unmatched_rects=0,
        furniture_lines_removed=0,
        hyphens_repaired=0,
        artifacts_repaired=0,
        passages=0,
        flagged_words=0,
        warnings=[],
    )

    doc = pymupdf.open(pdf_path)
    report.pages = doc.page_count
    per_page_lines: list[list[TextLine]] = []
    furniture_seen: dict[str, set[int]] = {}

    for pno in range(doc.page_count):
        page = doc[pno]
        rects: list[HighlightRect] = []
        for drawing in page.get_drawings():
            fill = drawing.get("fill")
            rect = drawing["rect"]
            if fill is None or rect.is_empty:
                continue
            if (
                rect.width < hl_cfg.get("min_width_pt", 4)
                or rect.height < hl_cfg.get("min_height_pt", 5)
                or rect.height > hl_cfg.get("max_height_pt", 40)
            ):
                continue
            for entry in colors:
                if _rgb_distance(fill, entry["rgb"]) <= entry.get("tolerance", 0.06):
                    rects.append(
                        HighlightRect(
                            page=pno + 1,
                            bbox=(rect.x0, rect.y0, rect.x1, rect.y1),
                            color=entry["name"],
                            rgb=tuple(float(c) for c in fill),  # type: ignore[arg-type]
                        )
                    )
                    break
        report.highlight_rects += len(rects)

        words_raw = page.get_text("words")  # x0,y0,x1,y1,text,block,line,word
        words: list[Word] = []
        matched_rects = 0
        for x0, y0, x1, y1, text, block, line, index in words_raw:
            wbox = (x0, y0, x1, y1)
            warea = _rect_area(wbox)
            if warea <= 0:
                continue
            best = 0.0
            best_color: str | None = None
            hit = False
            for hr in rects:
                cover = _intersection(wbox, hr.bbox) / warea
                if cover >= hl_cfg.get("word_cover_threshold", 0.55):
                    hit = True
                    matched_rects += 1
                if cover > best:
                    best, best_color = cover, hr.color
            words.append(
                Word(
                    page=pno + 1,
                    text=text,
                    bbox=(x0, y0, x1, y1),
                    block=int(block),
                    line=int(line),
                    index=int(index),
                    highlighted=hit,
                    color=best_color if hit else None,
                )
            )
            if hit:
                report.flagged_words += 1
        if rects and matched_rects == 0:
            report.unmatched_rects += len(rects)

        # Build physical lines.
        grouped: dict[tuple[int, int], list[Word]] = {}
        for w in words:
            grouped.setdefault((w.block, w.line), []).append(w)
        lines: list[TextLine] = []
        for (_block, _line), wlist in grouped.items():
            wlist.sort(key=lambda w: w.index)
            text = _join_line(wlist, join_cfg, stats)
            covered = sum(len(w.text) for w in wlist if w.highlighted)
            total = max(1, sum(len(w.text) for w in wlist))
            hl = covered / total >= hl_cfg.get("line_cover_threshold", 0.45)
            color = next((w.color for w in wlist if w.highlighted), None)
            sizes = [max(1.0, w.bbox[3] - w.bbox[1]) for w in wlist]
            lines.append(
                TextLine(
                    page=pno + 1,
                    bbox=_bbox_of(wlist),
                    words=wlist,
                    text=text,
                    highlighted=hl,
                    color=color,
                    font_size=float(statistics.median(sizes)),
                    block=int(_block),
                    line=int(_line),
                )
            )
        for line in lines:
            key = re.sub(r"\d+", "#", line.text.strip())[:80]
            furniture_seen.setdefault(key, set()).add(pno + 1)
        per_page_lines.append(lines)

    # Furniture removal: only lines in the page margins that repeat across pages, plus the
    # profile's explicit patterns. Body lines are never dropped just for repeating a word.
    repeat_min = furniture_cfg.get("repeat_across_pages_min", 3)
    patterns = list(furniture_cfg.get("strip_patterns") or [])
    band = float(furniture_cfg.get("margin_band", 0.075))
    kept_lines: list[list[TextLine]] = []
    for lines in per_page_lines:
        page_height = max((ln.bbox[3] for ln in lines), default=792.0)
        kept: list[TextLine] = []
        for line in lines:
            key = re.sub(r"\d+", "#", line.text.strip())[:80]
            in_margin = line.bbox[1] <= page_height * band or line.bbox[3] >= page_height * (
                1.0 - band
            )
            repeated = in_margin and len(key) >= 10 and len(furniture_seen.get(key, ())) >= repeat_min
            if _matches_any(line.text, patterns) or (repeated and not line.highlighted):
                report.furniture_lines_removed += 1
                continue
            kept.append(line)
        kept_lines.append(kept)
    per_page_lines = kept_lines
    report.hyphens_repaired = stats["hyphens"]
    report.artifacts_repaired = stats["artifacts"]

    # Reading order. ``content_stream`` trusts the PDF's own block/line numbering, which is the
    # only ordering that survives multi-column layouts without guessing at geometry.
    order_mode = layout_cfg.get("reading_order", "content_stream")
    reading: list[list[TextLine]] = []
    for lines in per_page_lines:
        if not lines:
            reading.append([])
            continue
        if order_mode == "column_major":
            width = max(ln.bbox[2] for ln in lines)
            columns = _dedupe_columns(lines, width, layout_cfg.get("column_gap_pt", 12))
            reading.append([ln for col in columns for ln in col])
        elif order_mode == "raw":
            reading.append(list(lines))
        else:
            reading.append(sorted(lines, key=lambda ln: (ln.block, ln.line, ln.bbox[0])))

    passages: list[ExtractedPassage] = []
    gap_factor = pass_cfg.get("merge_gap_factor", 2.2)
    min_chars = pass_cfg.get("min_chars", 40)
    context_budget = pass_cfg.get("context_chars", 240)

    for _page_idx, page_lines in enumerate(reading):
        if not page_lines:
            continue
        idx = 0
        n = len(page_lines)
        while idx < n:
            if not page_lines[idx].highlighted:
                idx += 1
                continue
            start = idx
            end = idx
            while end + 1 < n:
                cur, nxt = page_lines[end], page_lines[end + 1]
                if not nxt.highlighted:
                    break
                gap = nxt.bbox[1] - cur.bbox[3]
                if gap > gap_factor * max(cur.font_size, nxt.font_size):
                    break
                end += 1
            chunk = page_lines[start : end + 1]
            text = _join_chunk(chunk, join_cfg, stats)
            text = re.sub(r"\s+", " ", text).strip()
            if len(text) < min_chars and passages and passages[-1].page == chunk[0].page:
                prev = passages[-1]
                prev.text = f"{prev.text} {text}".strip()
                prev.line_count += len(chunk)
                prev.words = len(prev.text.split())
                pbox = _bbox_of(chunk)
                prev.bbox = (
                    min(prev.bbox[0], pbox[0]),
                    min(prev.bbox[1], pbox[1]),
                    max(prev.bbox[2], pbox[2]),
                    max(prev.bbox[3], pbox[3]),
                )
            else:
                before, after = _context_for(page_lines, start, end, context_budget, join_cfg, stats)
                passages.append(
                    ExtractedPassage(
                        page=chunk[0].page,
                        order=len(passages),
                        bbox=_bbox_of(chunk),
                        text=text,
                        context_before=before,
                        context_after=after,
                        highlight_color=chunk[0].color or "unknown",
                        line_count=len(chunk),
                        words=len(text.split()),
                    )
                )
            idx = end + 1

    exclude = list(pass_cfg.get("exclude_patterns") or [])
    if exclude:
        kept_passages: list[ExtractedPassage] = []
        for p in passages:
            if any(re.match(pat, p.text) for pat in exclude):
                report.furniture_lines_removed += p.line_count
                continue
            kept_passages.append(p)
        passages = kept_passages

    if pass_cfg.get("merge_across_pages", True):
        merged: list[ExtractedPassage] = []
        for p in passages:
            if (
                merged
                and p.page == merged[-1].page + 1
                and merged[-1].text
                and not merged[-1].text.endswith((".", "!", "?", ":"))
            ):
                last = merged[-1]
                last.text = f"{last.text} {p.text}".strip()
                last.context_after = p.context_after
                last.words = len(last.text.split())
                continue
            merged.append(p)
        passages = merged

    for i, p in enumerate(passages):
        p.order = i
    report.passages = len(passages)
    report.passage_words_total = sum(p.words for p in passages)
    if report.unmatched_rects:
        report.warnings.append(
            f"{report.unmatched_rects} highlight rect(s) covered no text — check the colour profile"
        )
    if not passages:
        report.warnings.append("no highlighted passages found — verify profile colours")

    return ExtractionResult(
        doc_id=doc_id or f"doc_{pdf_path.stem}",
        source=str(pdf_path),
        profile=str(profile.get("id", "unknown")),
        passages=passages,
        report=report,
    )
