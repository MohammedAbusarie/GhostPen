"""Deterministic guardrails for constrained post-editing (SPEC-00 §9, CT-12 … CT-16).

This module is pure and offline: no model call, no network, no write. It turns a candidate
:class:`~aesp.core.models.MicroEdit` stream into a
:class:`~aesp.core.models.GuardrailReport` and, when the caller asks for it, into a spliced
draft string.

Design notes
------------
* **The unit of measurement is the enclosing sentence.** :class:`ApprovalPayload` carries no
  per-segment char offsets (``MicroEdit.segment_id`` is opaque here), so every ratio in CT-12
  and CT-15 is computed against the sentence of the refined draft that contains the edit span.
  A refined draft that is itself one sentence therefore behaves exactly like the SPEC's
  "segment" formulation.
* **Copy-on-write.** :func:`GuardrailValidator.validate` never mutates the refined draft and
  never mutates the edits it is given; :func:`GuardrailValidator.apply` only receives edits the
  validator already accepted. A rejected edit can therefore never touch a byte of the draft.
* **No silent drops (CT-16).** Every rejection is materialised as a record containing at least
  ``{"edit_id", "rule", "detail"}``; there is no ``except`` clause around the rule chain.

Rule ids
--------
``CT-12`` token budget, ``CT-13`` sentence boundaries, ``CT-14`` protected tokens,
``CT-15`` rewrite detection, ``CT-16`` non-silent rejection (a report invariant, not a check),
``R-OVERLAP`` span collision, ``R-SPAN`` offsets/``before`` do not match the draft,
``R-OP`` operation shape (per SPEC-00 §9 / docs/POST-EDIT.md §2.1).

Failure modes
-------------
* ``load_policy`` raises :class:`~aesp.core.errors.GuardrailViolation` (rule ``R-POLICY``) when
  the YAML file exists but is unreadable or is not a mapping.
* :meth:`GuardrailValidator.validate` never raises for bad input: every unusable edit becomes a
  rejection record, because a post-edit model must not be able to crash the pipeline.
* :meth:`GuardrailValidator.apply` is total: it skips any edit whose ``before`` no longer matches
  the text at its span, which also makes a second application a no-op.
"""

from __future__ import annotations

import copy
import hashlib
import re
from collections.abc import Iterator, Mapping, Sequence
from pathlib import Path
from typing import Any

import yaml

from aesp.core.errors import AespError, ErrorCode, GuardrailViolation
from aesp.core.models import (
    ApprovalPayload,
    ApprovalState,
    GuardrailReport,
    MicroEdit,
    Passage,
    Segment,
)

# --------------------------------------------------------------------------------------
# Rule ids
# --------------------------------------------------------------------------------------

RULE_CT12 = "CT-12"
RULE_CT13 = "CT-13"
RULE_CT14 = "CT-14"
RULE_CT15 = "CT-15"
RULE_OVERLAP = "R-OVERLAP"
RULE_SPAN = "R-SPAN"
RULE_OP = "R-OP"

TERMINATORS = ".!?"

ALLOWED_OPS: tuple[str, ...] = (
    "replace_token",
    "insert_token",
    "delete_token",
    "fix_punctuation",
    "fix_capitalisation",
)
ALLOWED_REASONS: tuple[str, ...] = ("GRAMMAR", "TECH_TERM", "FACTUAL_ACCURACY", "CLARITY", "TYPO")

_PUNCTUATION_ONLY_RE = re.compile(r"^[,;:\-\u2013\u2014()'\"\s.!?]+$")

# --------------------------------------------------------------------------------------
# Tokenisation and similarity
# --------------------------------------------------------------------------------------

_TOKEN_RE = re.compile(r"\w+|[^\w\s]", re.UNICODE)


def tokens(text: str) -> list[str]:
    """Split ``text`` into word/punctuation tokens (SPEC: ``\\w+|[^\\w\\s]``, Unicode)."""

    return _TOKEN_RE.findall(text)


def _lcs_len(left: Sequence[str], right: Sequence[str]) -> int:
    """Length of the longest common subsequence of two token sequences."""

    if not left or not right:
        return 0
    previous = [0] * (len(right) + 1)
    for item in left:
        current = [0] * (len(right) + 1)
        for index, other in enumerate(right, start=1):
            if item == other:
                current[index] = previous[index - 1] + 1
            else:
                current[index] = max(previous[index], current[index - 1])
        previous = current
    return previous[-1]


def token_similarity(before: str, after: str) -> float:
    """Return ``2*LCS/(|A|+|B|)`` over case-folded tokens; ``1.0`` for two empty strings."""

    left = [t.casefold() for t in tokens(before)]
    right = [t.casefold() for t in tokens(after)]
    if not left and not right:
        return 1.0
    return 2.0 * _lcs_len(left, right) / (len(left) + len(right))


# --------------------------------------------------------------------------------------
# Sentence segmentation
# --------------------------------------------------------------------------------------

_ABBREVIATIONS = frozenset(
    {
        "al",
        "approx",
        "cf",
        "eq",
        "eqs",
        "fig",
        "figs",
        "no",
        "ref",
        "refs",
        "resp",
        "sec",
        "tab",
        "vs",
    }
)


def _is_real_terminator(text: str, index: int) -> bool:
    """True when ``text[index]`` ends a sentence rather than a decimal or an abbreviation."""

    char = text[index]
    if char != ".":
        return True
    previous = text[index - 1] if index > 0 else ""
    cursor = index + 1
    while cursor < len(text) and text[cursor].isspace():
        cursor += 1
    following = text[cursor] if cursor < len(text) else ""
    if previous.isdigit() and following.isdigit():
        return False
    start = index - 1
    while start >= 0 and text[start].isalnum():
        start -= 1
    word = text[start + 1 : index]
    if word and word.casefold() in _ABBREVIATIONS:
        return False
    return not (word and len(word) <= 3 and word[0].isupper() and following.isdigit())


def sentence_spans(text: str) -> list[tuple[int, int]]:
    """Return ``[start, end)`` spans of sentences, keeping trailing whitespace attached."""

    spans: list[tuple[int, int]] = []
    start = 0
    index = 0
    length = len(text)
    while index < length:
        if text[index] in TERMINATORS and _is_real_terminator(text, index):
            cursor = index + 1
            while cursor < length and text[cursor] in "\"')]}":
                cursor += 1
            if cursor >= length or text[cursor].isspace():
                while cursor < length and text[cursor].isspace():
                    cursor += 1
                spans.append((start, cursor))
                start = cursor
            index = cursor
            continue
        index += 1
    if start < length:
        spans.append((start, length))
    return spans or [(0, length)]


def _enclosing(
    refined: str,
    edit: MicroEdit,
    spans: Sequence[tuple[int, int]] | None = None,
) -> tuple[int, int]:
    """Span of the sentence that contains ``edit.span[0]`` (last sentence as fallback)."""

    bounds = list(spans) if spans is not None else sentence_spans(refined)
    position = max(0, min(edit.span[0], len(refined)))
    for start, end in bounds:
        if start <= position < end:
            return (start, end)
    return bounds[-1]


def _splice(unit: str, edit: MicroEdit, offset: int) -> str:
    """Apply ``edit`` inside ``unit`` (which starts at ``offset`` in the whole draft)."""

    start = max(0, min(edit.span[0] - offset, len(unit)))
    end = max(start, min(edit.span[1] - offset, len(unit)))
    return unit[:start] + edit.after + unit[end:]


# --------------------------------------------------------------------------------------
# Protected-token classification (CT-14)
# --------------------------------------------------------------------------------------

_NUMBER_RE = re.compile(r"[+\-\u2212]?\d+(?:[.,]\d+)*(?:\s*%)?")
_DIMENSION_RE = re.compile(r"\d+\s*[×xX]\s*\d+")
_CITATION_RE = re.compile(r"\[\d+(?:\s*[\-\u2013,]\s*\d+)*\]")
_XREF_RE = re.compile(
    r"\((?:Fig\.?|Figs\.?|Eq\.?|Eqs\.?|Sec\.?|Section|Tab\.?|Table|Alg\.?|Algorithm)"
    r"\s*[IVXLC\d]+(?:[-\u2013][A-Z\d]+)?\)"
    r"|\b(?:Fig\.?|Figs\.?|Eq\.?|Eqs\.?|Sec\.?|Section|Tab\.?|Table)"
    r"\s+[IVXLC\d]+(?:[-\u2013][A-Z\d]+)?\b"
    r"|\(\d{1,3}\)"
)
_URL_RE = re.compile(r"https?://[^\s)\]}>,]+")
_EMAIL_RE = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")
_DOI_RE = re.compile(r"\b10\.\d{4,9}/[-._;()/:A-Za-z0-9]+")
_SNAKE_RE = re.compile(r"\b[A-Za-z][A-Za-z0-9]*_[A-Za-z0-9_]+\b")
_DOTTED_RE = re.compile(r"\b(?:[A-Za-z_]\w*\.){2,}[A-Za-z_]\w*\b")
_CAMEL_RE = re.compile(r"\b[a-z]+(?:[A-Z][a-z0-9]*)+\b")
_MATH_RE = re.compile(r"[ℒ𝐵𝐙𝐝𝑓𝜆𝑔𝑆𝐷𝑀𝑁𝑇𝑃𝐼𝑅𝐾𝑊𝑉𝑈𝑌𝑋𝑾𝑯]\w*")
_CAP_RE = re.compile(r"\b[A-Z][A-Za-z0-9]*(?:[-/][A-Za-z0-9]+)*\b")

_PROTECTED_RES: tuple[re.Pattern[str], ...] = (
    _DIMENSION_RE,
    _CITATION_RE,
    _XREF_RE,
    _URL_RE,
    _EMAIL_RE,
    _DOI_RE,
    _SNAKE_RE,
    _DOTTED_RE,
    _CAMEL_RE,
    _MATH_RE,
    _NUMBER_RE,
)


def proper_nouns(original: str) -> frozenset[str]:
    """Capitalised tokens from ``original`` that are not merely sentence-initial.

    Sentence-initial words are skipped because English capitalises them for positional
    reasons; a word that also appears mid-sentence in the source is treated as a proper noun
    and becomes immutable under CT-14.
    """

    found: set[str] = set()
    for start, end in sentence_spans(original):
        sentence = original[start:end]
        matches = list(_CAP_RE.finditer(sentence))
        for position, match in enumerate(matches):
            if position == 0 and match.start() == 0:
                continue
            found.add(match.group(0))
    return frozenset(found)


def protected_tokens(text: str, proper: frozenset[str] | set[str] | None = None) -> frozenset[str]:
    """Return the protected literals (numbers, citations, URLs, identifiers, proper nouns)."""

    found: set[str] = set()
    for pattern in _PROTECTED_RES:
        found.update(pattern.findall(text))
    if proper:
        for match in _CAP_RE.finditer(text):
            if match.group(0) in proper:
                found.add(match.group(0))
    return frozenset(found)


# --------------------------------------------------------------------------------------
# Deterministic identifiers
# --------------------------------------------------------------------------------------

_CROCKFORD = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"


def deterministic_id(prefix: str, *parts: object) -> str:
    """Return ``prefix_`` + 26 Crockford base32 chars derived from ``parts``.

    Deliberately content-addressed instead of time-ordered: replaying the same post-edit output
    yields the same edit ids, which keeps approval payloads and audit rows stable.
    """

    digest = hashlib.sha256("\x1f".join(str(part) for part in parts).encode("utf-8")).digest()
    body = "".join(_CROCKFORD[byte & 0x1F] for byte in digest[:26])
    return f"{prefix}_{body}"


# --------------------------------------------------------------------------------------
# Policy
# --------------------------------------------------------------------------------------

SYSTEM_PROMPT = """You are the AESP Surgical Post-Editor. You inspect a REFINED_DRAFT alongside \
its ORIGINAL_SOURCE and propose zero or more atomic micro-edits that repair factual drift, \
corrupted technical terms, broken PDF wrap artifacts, or grammar defects introduced during \
refinement. You never restyle prose that is already sound, and you never rewrite a sentence."""

USER_PROMPT = """TASK: propose micro-edits for one passage.

PASSAGE_ID: {{passage_id}}

ORIGINAL_SOURCE (authority for facts, numbers, citations, terminology):
<<<
{{original}}
>>>

REFINED_DRAFT (the only text your char offsets may address):
<<<
{{refined}}
>>>

SEGMENTS:
{{segments}}

LIMITS: at most {{max_edits_per_segment}} edits per segment; justification at most \
{{max_justification_chars}} characters and it must quote the observable defect.

RESPONSE SCHEMA (additional properties are forbidden):
{{schema}}

Return ONE JSON object and nothing else. If nothing is safely fixable, return {"edits": []}."""

DEFAULT_RULES: list[dict[str, str]] = [
    {
        "id": "CT-12",
        "text": "replace_token changes at most {{max_tokens_per_edit}} tokens and at most "
        "{{max_change_ratio:.0%}} of the sentence's tokens; before and after must differ and "
        "before must equal REFINED_DRAFT[span[0]:span[1]] exactly.",
    },
    {
        "id": "CT-13",
        "text": "Never split or merge sentences and never add or remove '.', '!' or '?' "
        "(except op=fix_punctuation with an unchanged sentence count).",
    },
    {
        "id": "CT-14",
        "text": "Numbers, percentages, dimensions, citations, cross-references, URLs, emails, "
        "DOIs, code identifiers and proper nouns from ORIGINAL_SOURCE are immutable; touching "
        "one requires reason_code=FACTUAL_ACCURACY with risk=high.",
    },
    {
        "id": "CT-15",
        "text": "A whole-sentence rewrite is refused: token similarity must stay >= "
        "{{min_similarity}} and one edit may cover at most {{max_span_ratio:.0%}} of the "
        "sentence.",
    },
    {
        "id": "R-OVERLAP",
        "text": "All spans must be disjoint and before-edits must be applied right to left.",
    },
]

RESPONSE_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "required": ["passage_id", "edits"],
    "properties": {
        "passage_id": {"type": "string"},
        "edits": {
            "type": "array",
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": [
                    "segment_id",
                    "op",
                    "span",
                    "before",
                    "after",
                    "reason_code",
                    "justification",
                    "risk",
                ],
                "properties": {
                    "segment_id": {"type": "string"},
                    "op": {"enum": list(ALLOWED_OPS)},
                    "span": {
                        "type": "array",
                        "items": {"type": "integer", "minimum": 0},
                        "minItems": 2,
                        "maxItems": 2,
                    },
                    "before": {"type": "string"},
                    "after": {"type": "string"},
                    "reason_code": {"enum": list(ALLOWED_REASONS)},
                    "justification": {"type": "string"},
                    "risk": {"enum": ["low", "medium", "high"]},
                },
            },
        },
    },
}

DEFAULT_POLICY: dict[str, Any] = {
    "version": 1,
    "max_tokens_per_edit": 3,
    "max_change_ratio": 0.24,
    "min_similarity": 0.72,
    "max_span_ratio": 0.60,
    "max_cumulative_token_ratio": 0.60,
    "max_edits_per_segment": 4,
    "min_similarity_tokens": 4,
    "min_justification_chars": 12,
    "max_justification_chars": 240,
    "allow_high_risk_protected_edits": True,
    "allowed_ops": list(ALLOWED_OPS),
    "allowed_reasons": list(ALLOWED_REASONS),
    "system_prompt": SYSTEM_PROMPT,
    "user_prompt": USER_PROMPT,
    "rules": copy.deepcopy(DEFAULT_RULES),
    "response_schema": copy.deepcopy(RESPONSE_SCHEMA),
}

_EXPORTABLE_STATES = frozenset(
    {ApprovalState.APPROVED, ApprovalState.PARTIALLY_APPROVED, ApprovalState.EXPORTED}
)


def repo_root() -> Path:
    """Return the repository root, found by walking up to the directory holding pyproject.toml."""

    here = Path(__file__).resolve()
    for parent in here.parents:
        if (parent / "pyproject.toml").is_file():
            return parent
    return Path.cwd()


DEFAULT_POLICY_PATH: Path = repo_root() / "config" / "postedit" / "default.yaml"


def default_policy() -> dict[str, Any]:
    """Return the baked-in default policy (a deep copy; callers may mutate it freely)."""

    return copy.deepcopy(DEFAULT_POLICY)


def merge_policy(policy: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """Deep-merge ``policy`` over :data:`DEFAULT_POLICY` so partial overrides stay valid."""

    merged = copy.deepcopy(DEFAULT_POLICY)
    if not policy:
        return merged
    for key, value in policy.items():
        if isinstance(value, Mapping) and isinstance(merged.get(key), dict):
            merged[key].update(copy.deepcopy(dict(value)))
        else:
            merged[key] = copy.deepcopy(value)
    return merged


def load_policy(path: str | Path | None = None) -> dict[str, Any]:
    """Load a post-edit policy from YAML, falling back to :func:`default_policy`.

    ``path=None`` means ``config/postedit/default.yaml`` in the repository. A missing file is
    not an error (the baked defaults are authoritative); a file that exists but cannot be parsed
    raises :class:`~aesp.core.errors.GuardrailViolation` with rule ``R-POLICY`` so a broken
    tuning edit fails loudly instead of silently reverting to defaults.
    """

    target = Path(path) if path is not None else DEFAULT_POLICY_PATH
    try:
        if not target.is_file():
            return default_policy()
        raw_text = target.read_text(encoding="utf-8")
    except OSError as exc:
        raise GuardrailViolation(
            "R-POLICY", f"cannot read post-edit policy {target}: {exc}", path=str(target)
        ) from exc
    try:
        raw = yaml.safe_load(raw_text) if raw_text.strip() else None
    except yaml.YAMLError as exc:
        raise GuardrailViolation(
            "R-POLICY", f"cannot parse post-edit policy {target}: {exc}", path=str(target)
        ) from exc
    if raw is None:
        return default_policy()
    if not isinstance(raw, Mapping):
        raise GuardrailViolation(
            "R-POLICY",
            f"post-edit policy {target} must be a mapping, got {type(raw).__name__}",
            path=str(target),
        )
    return merge_policy(raw)


def assert_exportable(payloads: Sequence[ApprovalPayload]) -> None:
    """Raise ``E_APPROVAL_REQUIRED`` unless every payload is approved/partially approved/exported.

    Failure mode: a payload still in ``draft``, ``proposed``, ``rejected`` or
    ``rerun_requested`` blocks the whole export — the check is all-or-nothing so a job can never
    be exported half-reviewed.
    """

    blocked = [
        {"passage_id": payload.passage_id, "state": str(payload.state)}
        for payload in payloads
        if payload.state not in _EXPORTABLE_STATES
    ]
    if blocked:
        raise AespError(
            ErrorCode.E_APPROVAL_REQUIRED,
            "export requires every passage to be approved or partially_approved",
            details={"blocked": blocked},
        )


# --------------------------------------------------------------------------------------
# Validator
# --------------------------------------------------------------------------------------


def _spans_conflict(left: tuple[int, int], right: tuple[int, int]) -> bool:
    """True when two half-open spans collide (zero-width spans collide only with each other)."""

    l_start, l_end = left
    r_start, r_end = right
    if l_start == l_end and r_start == r_end:
        return l_start == r_start
    if l_start == l_end:
        return r_start < l_start < r_end
    if r_start == r_end:
        return l_start < r_start < l_end
    return l_start < r_end and r_start < l_end


class GuardrailValidator:
    """Enforce CT-12 … CT-16 (and R-OVERLAP/R-SPAN/R-OP) on candidate micro-edits.

    The validator is stateless per call: the same ``(passage, refined, edits)`` triple always
    produces the same report. Every rule is exposed as a ``check_*`` method returning either
    ``None`` (pass) or a rejection record, so each rule can be exercised in isolation.
    """

    def __init__(self, policy: Mapping[str, Any] | None = None) -> None:
        self.policy: dict[str, Any] = merge_policy(policy)

    # -- public --------------------------------------------------------------------
    def validate(
        self,
        passage: Passage,
        refined: str,
        edits: Sequence[MicroEdit],
    ) -> GuardrailReport:
        """Validate candidate edits and return a report; never raises for malformed edits.

        Each edit is checked in a fixed rule order (``R-SPAN`` → ``R-OP`` → ``CT-12`` →
        ``CT-13`` → ``CT-14`` → ``CT-15``); the first failing rule is recorded and the edit is
        dropped from ``accepted``. Survivors then go through ``R-OVERLAP`` (the later colliding
        edit loses) and a cumulative ``CT-15`` budget check per sentence. Any CT-15 rejection
        sets ``would_be_rewrite=True`` for human adjudication.
        """

        report = GuardrailReport()
        spans = sentence_spans(refined)
        proper = proper_nouns(passage.text)
        accepted: list[MicroEdit] = []

        for edit in edits:
            record, rewrite, warning = self._check_one(edit, refined, spans, proper)
            if record is not None:
                report.rejected.append(record)
                report.would_be_rewrite = report.would_be_rewrite or rewrite
                continue
            if warning:
                report.warnings.append(warning)
            clash = next((other for other in accepted if _spans_conflict(other.span, edit.span)), None)
            if clash is not None:
                report.rejected.append(
                    self._record(
                        edit,
                        RULE_OVERLAP,
                        f"span {list(edit.span)} collides with accepted edit {clash.id} "
                        f"span {list(clash.span)}",
                    )
                )
                continue
            accepted.append(edit)

        accepted, extra, rewrite = self._apply_cumulative_budget(accepted, refined, spans)
        report.rejected.extend(extra)
        report.would_be_rewrite = report.would_be_rewrite or rewrite
        report.accepted = [edit.id for edit in accepted]
        return report

    def apply(self, refined: str, accepted_edits: Sequence[MicroEdit]) -> str:
        """Splice ``accepted_edits`` into ``refined`` right-to-left and return the new string.

        Failure modes: an edit whose ``before`` no longer matches the text at its span (a stale
        or overlapping neighbour) is skipped rather than corrupting the draft, and an edit whose
        span is out of range is skipped as well. Consequently a second application of the same
        edit list is a no-op, and ``apply(refined, [])`` returns ``refined`` byte-for-byte.
        """

        text = refined
        ordered = sorted(accepted_edits, key=lambda edit: (edit.span[0], edit.span[1]), reverse=True)
        for edit in ordered:
            start, end = edit.span
            if start < 0 or end < start or end > len(text):
                continue
            if text[start:end] != edit.before:
                continue
            text = text[:start] + edit.after + text[end:]
        return text

    # -- individual rules ----------------------------------------------------------
    def check_span(
        self,
        edit: MicroEdit,
        refined: str,
        spans: Sequence[tuple[int, int]] | None = None,
    ) -> dict[str, Any] | None:
        """R-SPAN: offsets must address the draft and ``before`` must match it literally."""

        start, end = edit.span
        if start < 0 or end < start or end > len(refined):
            return self._record(
                edit, RULE_SPAN, f"span {list(edit.span)} is outside the draft (len {len(refined)})"
            )
        if refined[start:end] != edit.before:
            return self._record(
                edit,
                RULE_SPAN,
                f"before {edit.before!r} does not match draft[{start}:{end}] "
                f"= {refined[start:end]!r}",
            )
        return None

    def check_op(self, edit: MicroEdit) -> dict[str, Any] | None:
        """R-OP: per-operation shape from docs/POST-EDIT.md §2.1."""

        if edit.op not in ALLOWED_OPS:
            return self._record(edit, RULE_OP, f"unknown op {edit.op!r}")
        if edit.op == "insert_token":
            if edit.before != "" or not edit.after.strip() or len(edit.after.split()) > 2:
                return self._record(
                    edit,
                    RULE_OP,
                    "insert_token needs before='' and 1..2 inserted tokens",
                )
            return None
        if edit.op == "delete_token":
            if edit.after != "" or not edit.before.strip() or len(edit.before.split()) > 2:
                return self._record(
                    edit, RULE_OP, "delete_token needs after='' and 1..2 deleted tokens"
                )
            return None
        if edit.op == "fix_punctuation":
            width = edit.span[1] - edit.span[0]
            if not 1 <= width <= 4:
                return self._record(edit, RULE_OP, f"fix_punctuation width {width} not in 1..4")
            if not (_PUNCTUATION_ONLY_RE.match(edit.before) and _PUNCTUATION_ONLY_RE.match(edit.after)):
                return self._record(
                    edit, RULE_OP, "fix_punctuation may only touch punctuation/whitespace"
                )
            return None
        if edit.op == "fix_capitalisation" and edit.before.casefold() != edit.after.casefold():
            return self._record(
                edit, RULE_OP, "fix_capitalisation must be a pure case transformation"
            )
        return None

    def check_ct12(
        self,
        edit: MicroEdit,
        refined: str,
        spans: Sequence[tuple[int, int]] | None = None,
    ) -> dict[str, Any] | None:
        """CT-12: ``replace_token`` moves ≤ max tokens and ≤ max ratio; identity is refused."""

        if edit.before == edit.after:
            return self._record(edit, RULE_CT12, "before and after are identical")
        if edit.op != "replace_token":
            return None
        delta = max(len(tokens(edit.before)), len(tokens(edit.after)))
        unit_size = self._unit_tokens(refined, edit, spans)
        max_tokens = int(self.policy["max_tokens_per_edit"])
        max_ratio = float(self.policy["max_change_ratio"])
        ratio = delta / unit_size if unit_size else 1.0
        if delta > max_tokens:
            return self._record(
                edit, RULE_CT12, f"replace_token changes {delta} tokens (max {max_tokens})"
            )
        if ratio > max_ratio:
            return self._record(
                edit,
                RULE_CT12,
                f"replace_token changes {ratio:.1%} of the unit's {unit_size} tokens "
                f"(max {max_ratio:.0%})",
            )
        return None

    def check_ct13(
        self,
        edit: MicroEdit,
        refined: str,
        spans: Sequence[tuple[int, int]] | None = None,
    ) -> dict[str, Any] | None:
        """CT-13: sentence count, order and boundaries are invariant, and no edit crosses one."""

        start, end = _enclosing(refined, edit, spans)
        unit = refined[start:end]
        before_terms = [char for char in edit.before if char in TERMINATORS]
        after_terms = [char for char in edit.after if char in TERMINATORS]
        if edit.op != "fix_punctuation" and before_terms != after_terms:
            return self._record(
                edit,
                RULE_CT13,
                f"edit changes sentence terminators {before_terms} -> {after_terms}",
            )
        edited_unit = _splice(unit, edit, start)
        if len(sentence_spans(edited_unit)) != len(sentence_spans(unit)):
            return self._record(edit, RULE_CT13, "edit changes the sentence count of its sentence")
        if not (start <= edit.span[0] and edit.span[1] <= end):
            return self._record(edit, RULE_CT13, "edit spans a sentence boundary")
        return None

    def protected_change(self, edit: MicroEdit, proper: frozenset[str] | set[str]) -> set[str]:
        """Return the protected literals whose presence the edit alters."""

        before = protected_tokens(edit.before, proper)
        after = protected_tokens(edit.after, proper)
        if edit.op == "fix_capitalisation":
            before = frozenset(item.casefold() for item in before)
            after = frozenset(item.casefold() for item in after)
        return set(before ^ after)

    def check_ct14(self, edit: MicroEdit, proper: frozenset[str] | set[str]) -> dict[str, Any] | None:
        """CT-14: protected literals only move with ``FACTUAL_ACCURACY`` + ``risk=high``."""

        touched = self.protected_change(edit, proper)
        if not touched:
            return None
        if not (edit.reason_code == "FACTUAL_ACCURACY" and edit.risk == "high"):
            return self._record(
                edit,
                RULE_CT14,
                f"touches protected literal(s) {sorted(touched)} without "
                "reason_code=FACTUAL_ACCURACY and risk=high",
            )
        if not bool(self.policy.get("allow_high_risk_protected_edits", True)):
            return self._record(
                edit,
                RULE_CT14,
                f"policy forbids high-risk overrides for protected literal(s) {sorted(touched)}",
            )
        return None

    def check_ct15(
        self,
        edit: MicroEdit,
        refined: str,
        spans: Sequence[tuple[int, int]] | None = None,
    ) -> dict[str, Any] | None:
        """CT-15: span coverage and token similarity must both stay inside the policy."""

        start, end = _enclosing(refined, edit, spans)
        unit = refined[start:end]
        max_span = float(self.policy["max_span_ratio"])
        span_ratio = (edit.span[1] - edit.span[0]) / max(len(unit), 1)
        if span_ratio > max_span:
            return self._record(
                edit,
                RULE_CT15,
                f"edit covers {span_ratio:.1%} of its sentence (max {max_span:.0%}): "
                "this would be a rewrite",
            )
        if not unit.strip() or not (start <= edit.span[0] and edit.span[1] <= end):
            return None
        similarity = token_similarity(unit, _splice(unit, edit, start))
        min_similarity = float(self.policy["min_similarity"])
        floor = int(self.policy["min_similarity_tokens"])
        if len(tokens(unit)) >= floor and similarity < min_similarity:
            return self._record(
                edit,
                RULE_CT15,
                f"token similarity {similarity:.3f} < {min_similarity:.2f}: this would rewrite "
                "the sentence",
            )
        return None

    # -- internals -----------------------------------------------------------------
    def _check_one(
        self,
        edit: MicroEdit,
        refined: str,
        spans: Sequence[tuple[int, int]],
        proper: frozenset[str],
    ) -> tuple[dict[str, Any] | None, bool, str | None]:
        record = self.check_span(edit, refined, spans)
        if record is None:
            record = self.check_op(edit)
        if record is None:
            record = self.check_ct12(edit, refined, spans)
        if record is None:
            record = self.check_ct13(edit, refined, spans)
        if record is not None:
            return record, False, None
        touched = self.protected_change(edit, proper)
        record = self.check_ct14(edit, proper)
        if record is not None:
            return record, False, None
        warning = None
        if touched:
            warning = (
                f"HIGH RISK EDIT {edit.id} touches protected literal(s) {sorted(touched)} "
                f"({edit.before!r} -> {edit.after!r}); CT-14 requires explicit human verification."
            )
        record = self.check_ct15(edit, refined, spans)
        if record is not None:
            return record, True, None
        return None, False, warning

    def _unit_tokens(
        self,
        refined: str,
        edit: MicroEdit,
        spans: Sequence[tuple[int, int]] | None,
    ) -> int:
        start, end = _enclosing(refined, edit, spans)
        size = len(tokens(refined[start:end]))
        return size if size else len(tokens(refined))

    def _apply_cumulative_budget(
        self,
        accepted: Sequence[MicroEdit],
        refined: str,
        spans: Sequence[tuple[int, int]],
    ) -> tuple[list[MicroEdit], list[dict[str, Any]], bool]:
        groups: dict[tuple[int, int], list[MicroEdit]] = {}
        for edit in accepted:
            groups.setdefault(_enclosing(refined, edit, spans), []).append(edit)
        kept: list[MicroEdit] = []
        rejected: list[dict[str, Any]] = []
        rewrite = False
        limit = float(self.policy["max_cumulative_token_ratio"])
        for (start, end), group in groups.items():
            unit_size = max(len(tokens(refined[start:end])), 1)
            changed = sum(
                max(len(tokens(edit.before)), len(tokens(edit.after))) for edit in group
            )
            ratio = changed / unit_size
            if ratio > limit:
                rewrite = True
                for edit in group:
                    rejected.append(
                        self._record(
                            edit,
                            RULE_CT15,
                            f"cumulative edits change {ratio:.1%} of the sentence's {unit_size} "
                            f"tokens (max {limit:.0%})",
                        )
                    )
                continue
            kept.extend(group)
        order = {edit.id: index for index, edit in enumerate(accepted)}
        kept.sort(key=lambda edit: order[edit.id])
        return kept, rejected, rewrite

    def _record(self, edit: MicroEdit, rule: str, detail: str) -> dict[str, Any]:
        """Build the CT-16 rejection record (never a bare string, never silent)."""

        return {
            "edit_id": edit.id,
            "id": edit.id,
            "segment_id": edit.segment_id,
            "rule": rule,
            "detail": detail,
            "message": detail,
            "op": str(edit.op),
            "span": [int(edit.span[0]), int(edit.span[1])],
            "before": edit.before,
            "after": edit.after,
            "reason_code": str(edit.reason_code),
        }


# --------------------------------------------------------------------------------------
# Deterministic offline editor
# --------------------------------------------------------------------------------------

_DOUBLE_SPACE_RE = re.compile(r" {2,4}")
_MISSING_SPACE_AFTER_COMMA_RE = re.compile(r"(?<=[A-Za-z]),(?=[A-Za-z])")
_SPACE_BEFORE_PUNCT_RE = re.compile(r" +([,.;:!?])")


class DeterministicEditor:
    """A tiny offline post-editor used when no model is available.

    It proposes **at most one** micro-edit per passage and only for defects that are provably
    mechanical: a short run of repeated spaces, a missing space after a comma between two words,
    or a space before punctuation. Every candidate is re-validated with
    :class:`GuardrailValidator` before being returned, so callers can rely on
    ``validate(passage, refined, editor.propose(passage, refined)).clean``.

    Failure modes: returns ``[]`` when nothing is safely fixable, when the only candidate is
    rejected by a guardrail, and for passages whose refined draft is empty.
    """

    def __init__(self, policy: Mapping[str, Any] | None = None) -> None:
        self.policy = merge_policy(policy)
        self.validator = GuardrailValidator(self.policy)

    def propose(self, passage: Passage, refined: str) -> list[MicroEdit]:
        """Return zero or one guardrail-safe :class:`MicroEdit` addressing ``refined``."""

        if not refined:
            return []
        for candidate in self._candidates(passage, refined):
            if self.validator.validate(passage, refined, [candidate]).accepted:
                return [candidate]
        return []

    def _candidates(self, passage: Passage, refined: str) -> Iterator[MicroEdit]:
        match = _DOUBLE_SPACE_RE.search(refined)
        if match is not None:
            yield self._edit(
                passage,
                refined,
                match.start(),
                match.end(),
                match.group(0),
                " ",
                "fix_punctuation",
                "TYPO",
                f"Collapses {len(match.group(0))} consecutive spaces at chars "
                f"{match.start()}..{match.end()} left by refinement or PDF extraction.",
            )
        match = _MISSING_SPACE_AFTER_COMMA_RE.search(refined)
        if match is not None:
            position = match.start() + 1
            yield self._edit(
                passage,
                refined,
                position,
                position,
                "",
                " ",
                "insert_token",
                "GRAMMAR",
                f"Inserts the missing space after the comma at char {position} in "
                f"{refined[max(0, position - 12) : position + 12]!r}.",
            )
        match = _SPACE_BEFORE_PUNCT_RE.search(refined)
        if match is not None:
            yield self._edit(
                passage,
                refined,
                match.start(),
                match.end(),
                match.group(0),
                match.group(1),
                "fix_punctuation",
                "TYPO",
                f"Removes the stray space before {match.group(1)!r} at chars "
                f"{match.start()}..{match.end()}.",
            )

    def _edit(
        self,
        passage: Passage,
        refined: str,
        start: int,
        end: int,
        before: str,
        after: str,
        op: str,
        reason: str,
        justification: str,
    ) -> MicroEdit:
        return MicroEdit.model_validate(
            {
                "id": deterministic_id("edt", passage.id, op, start, end, before, after),
                "segment_id": self._segment_id(passage, start),
                "op": op,
                "span": (start, end),
                "before": before,
                "after": after,
                "reason_code": reason,
                "justification": justification[: int(self.policy["max_justification_chars"])],
                "risk": "low",
            }
        )

    @staticmethod
    def _segment_id(passage: Passage, offset: int) -> str:
        for segment in passage.segments:
            start, end = segment.char_span
            if start <= offset < end:
                return segment.id
        if passage.segments:
            return passage.segments[0].id
        return deterministic_id("seg", passage.id)


def segment_label(segment: Segment) -> str:
    """Render one segment as a single prompt line (used by :mod:`aesp.postedit.prompts`)."""

    return (
        f"- {segment.id} [{segment.status}] chars {segment.char_span[0]}..{segment.char_span[1]}: "
        f"{segment.text}"
    )
