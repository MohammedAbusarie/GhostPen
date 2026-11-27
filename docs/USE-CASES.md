# USE-CASES — Editorial Workflows & Product-Fit Profiles

This document defines four canonical Ghost Pen editorial workflows, each analyzed with a symmetric
nine-part specification, followed by a cross-cutting comparison matrix and an ROI-ordered backlog
of batching, evaluation, and post-editing improvements. All numbers reference
`docs/SPEC-00-CONTRACT.md`, the shipped provider kinds (`http_json`, `openai_compatible`, `mock`)
in `config/providers/*.yaml`, and `fixtures/paper_a_highlights.json` (24 passages, 1,704 passage
words across 16 pages; mean 71.0 words; min 7 whitespace-delimited words / 9 tokens at `order=17`,
19 words at `order=23`, 21 words at `order=1`; max 170 words at `order=6`, 145 words at `order=14`,
141 words at `order=2`).

---

## Workflow A: AI-Flag Remediation on a 10,000-Word IEEE-Style Paper

### 1. Document Profile
- **Length & Flagged Share:** 10,000 words across 16 two-column pages; 24 flagged passages totaling
  1,704 passage words (1,777 raw flagged words before furniture/hyphen normalization) = **17.04%**
  of the paper (`fixtures/paper_a_highlights.json`).
- **Structure:** IEEE double-column layout with section headers (`I. INTRODUCTION`, `III. METHODOLOGY`),
  inline math (`\mathcal{L}_{\text{total}} = \lambda_{\text{ID}}\mathcal{L}_{\text{ID}} + \dots`,
  `\mathbf{d} \in \mathbb{R}^{3840}`), algorithm blocks (`order=17`), comparative tables, and an
  author biography (`order=23`).
- **Citation & Metric Density:** 32 bracketed IEEE citations (`[1]`, `[6]-[8]`, `[18]`) and exact
  benchmark metrics (`63.4% mAP`, `71.1% Rank-1`, `+1.29 mAP`, `104.732 M parameters`).
- **Artifact Asymmetry & Acceptable Risk:** **Zero tolerance** for altered citations, equations,
  numbers, or defined acronyms (`MB-VDNet`, `MOS`, `DVA`, `OPS`, `CSD`, `CCML`). Crucially, the
  ingested PDF (`turnitin_ai` profile) is a **reviewer artifact** with painted rectangles and report
  furniture—**not** the editable manuscript. Therefore, `passages.page`, `passages.bbox`,
  `passages.context_before`, and `passages.context_after` (240 chars each) must survive all the way
  to the `.docx` patch/manifest export so each approved passage can be anchored back into the
  author's LaTeX or Word source without misplacing a single equation or column wrap.

### 2. What "Good" Means for This Author
The author needs the 24 highlighted spans rephrased so they clear the journal's automated screening
threshold on resubmission while reading like idiomatic computer-vision prose. Every equation
variable (`B_{\text{glob}}`, `B_{\text{part}}`, `G_h \times G_w = 22 \times 11`), every bracketed
reference (`[1]`–`[32]`), and every experimental margin (`+5.09 over DOA [25]`) must remain bit-for-bit
identical to the draft. The deliverable is a coordinate-indexed approval diff and `.docx` change
sheet that the corresponding author can review in under 15 minutes and paste directly into the
master manuscript.

### 3. Provider Mix + Why
- **Primary refinement & segment evaluation:** `http_json` (`official.default`, capabilities:
  `wire_format: xml_tags`, `supports.segment_status: true`, `supports.json_mode: true`,
  `max_words_per_request: 2500`, `max_items_per_request: 25`, `$0.00002/word`). Chosen because native
  `segment_status` returns per-sentence pass/flag scores in the same round-trip, avoiding a second
  evaluation pass over dense technical prose.
- **Pre-flight dry run:** `mock` (`mock.local`, `$0.00/word`) to verify delimiter escaping on math
  tokens (`<`, `>`) before spending quota.
- **Not used for primary pass:** `openai_compatible` (`local.openai_compatible`) lacks
  `supports.segment_status` (`false`) and caps items at 12, which would force multi-batch splitting.

### 4. Batch Plan
- **Effective Caps (CT-07):** `min(capabilities.max_words_per_request=2500, account.words_per_request=2500, guardrail_hard=2500) = 2,500 words`; `max_items_per_request = 25 items`.
- **Packing Math (First-Fit-Decreasing on word count, order restored after packing):**
  - **Initial Pass:** $N = 24 \le 25$, $W = 1,704 \le 2,500$ $\rightarrow$ **1 batch** (`bat_01`), **1 request**, **24 items**, **1,704 words**.
  - **Targeted Rerun (expected 20% segment flag rate):** ~15 of 74 segments (~341 words across 6 passages) remain `flagged` $\rightarrow$ **1 batch** (`bat_02`), **1 request**, **6 items**, **341 words**.
  - **Total Expected Usage:** **2 requests**, **$1,704 + 341 = 2,045$ words** billed ($2,045 \times \$0.00002 = \$0.0409$).

### 5. Evaluation Policy
- **Flag Condition (SPEC-00 §8):** Evaluator plugin maps provider segment labels to `SegmentStatus`.
  Any segment with `status == "flagged"` or `score < 0.70` marks its parent passage `flagged`.
- **Rerun Selector:** `POST /v1/batches/{id}/rerun` with `selector: {"only_flagged": true, "score_below": 0.70}`.
  Only the failing `segment_ids` are re-packed; `passed` segments inside the same passage are frozen
  as read-only context.
- **Escalation:** `max_reruns_per_segment: 2`, `escalate_after: 2`. If a segment fails twice (common
  on equation-heavy lines like `order=16` or `order=17`), status moves to `skipped` and is routed to
  human post-edit rather than burning a third request.

### 6. Post-Edit Policy
- **Allowed `reason_code`s:** `TECH_TERM`, `GRAMMAR`, `CLARITY`, `TYPO`. `FACTUAL_ACCURACY` is
  allowed **only** with `risk="high"` to restore a mangled metric or citation (CT-14).
- **Guardrail Thresholds (CT-12 … CT-15):** `replace_token` $\le 3$ tokens and $\le 24\%$ of segment
  tokens; token-level similarity $\ge 0.72$; span coverage $\le 60\%$ (else rejected into
  `rejected_edits` with `would_be_rewrite=true`). Citations `[1]`–`[32]`, numbers (`63.4%`, `2,305`),
  and symbols (`\mathcal{L}`, `ViT-B/16`) are immutable under CT-14.
- **What the Human Must See:** Full `ApprovalPayload` showing `(page, bbox)`, `context_before`,
  `context_after`, three-way text (`original`, `refined`, `edited`), `DiffHunk` list, and any
  `rejected_edits` recorded by `GuardrailValidator`.

### 7. Approval UX
- **Reviewer:** First author or corresponding author.
- **Granularity:** Per-passage approval (`approvals.state` $\in$ `{approved, partially_approved, rejected, rerun_requested}`).
- **Expected Volume & Time:** ~12 micro-edits per 1,000 flagged words (~20 micro-edits across the
  1,704-word job). At ~25 seconds per passage across 24 passages, total review time is **10 minutes**.

### 8. Failure Modes & Mitigations
| Failure Mode | Root Cause in Profile | Mitigation |
|---|---|---|
| Math/inequality corrupts XML wire tags | `<` or `>` in math (`area >= 3%`, `d \in R^{3840}`) parsed as tag boundary | CT-10 pre-pack delimiter escaping (`‹‹` form) + `batch_items.escaped_delimiters` count verification on unpack. |
| Column-wrap sentence truncation | Passage starts mid-sentence (`order=1`: `"of tokens. Yet..."`, `order=5`: `"on Occluded-Duke)."`) | Pack `context_before` and `context_after` (240 chars) in `RefineItem` so the provider sees sentence boundaries without rewriting unflagged text. |
| Provider alters mAP/Rank-1 numbers | Generative drift on dense numeric comparisons (`order=18`, `order=19`) | CT-14 immutable numeric/citation check rejects the edit or generates a `FACTUAL_ACCURACY` (`risk=high`) micro-edit restoring the exact token. |

### 9. Three Concrete Optimisations That Matter Most
1. **Batching — Skip micro-fragments dominated by math (`min_refine_alpha_words`):** Passage `order=17` is 7 words (`"Update parameters by minimizing L_total in (14)."`). Adding a planner filter `min_alpha_words: 10` in `config/ingest/turnitin_ai.yaml` auto-marks algorithm pseudo-code lines as `skipped` before packing, eliminating high-failure items and saving 100% of their rerun cycles.
2. **Evaluation — Context-locked segment rerun packing:** When rerunning a single flagged sentence inside a 170-word passage (`order=6`), pack only the flagged `SegId` as the mutable `RefineItem.text` and move its adjacent `passed` sibling segments into `context_before`/`context_after`. This cuts rerun word spend on multi-sentence passages by **55%–70%**.
3. **Post-Editing — Automated CT-14 numeric/citation snap-back rule:** Before calling the LLM post-editor, run a deterministic regex alignment comparing ordered numeric/citation tokens in `Passage.text` vs `Passage.refined_text` (`[18]`, `63.4%`, `104.732`). Automatically emit a `replace_token` `MicroEdit` (`reason_code="FACTUAL_ACCURACY"`, `risk="high"`) for any single-token drift, eliminating manual re-typing of drifted numbers.

---

## Workflow B: Supervisor-Driven Thesis Chapter Revision

### 1. Document Profile
- **Length & Flagged Share:** 18,000-word doctoral thesis chapter across 5 iterative drafts; 48
  short, scattered flagged fragments totaling **2,160 words** (12% of chapter; mean 45 words, with
  14 fragments of 7–21 words / 9–23 tokens—modeled on fixture passages `order=17` [7 words / 9 tokens: `"Update parameters by minimizing ℒtotal in (14)."`], `order=23` [19w],
  `order=1` [21w], and `order=19` [27w]).
- **Structure:** Single-column `.docx` / PDF with heavy supervisor margin comments, cross-chapter
  section references (`Section II-D`, `Fig. 6`), and a mandatory thesis glossary.
- **Citation & Term Density:** Medium citation density (author-year and numbered), high density of
  locked supervisor terminology (defined domain terms that must never be synonym-swapped).
- **Acceptable Risk:** Low tolerance for terminology drift; moderate tolerance for stylistic
  variation across paragraphs, provided supervisor-mandated phrases remain intact.

### 2. What "Good" Means for This Author
The PhD candidate needs dozens of short, choppy flagged fragments smoothed out between supervisor
review rounds without triggering a fresh wave of supervisor comments complaining that locked domain
terms were replaced with generic synonyms. The candidate wants to run local iterations cheaply on a
workstation during drafts 1–4, then run a single high-accuracy hosted pass on draft 5 with every
glossary term protected.

### 3. Provider Mix + Why
- **Drafts 1–4 (iterative smoothing) & initial pass:** `openai_compatible` (`local.openai_compatible`,
  `$0.00/word`, `max_words_per_request: 1200`, `max_items_per_request: 12`, `concurrent: 1`). Zero
  marginal cost across 5 drafts makes up for slower single-concurrency throughput.
- **Segment evaluation & Draft 5 escalations:** `http_json` (`official.default`,
  `supports.segment_status: true`, `supports.json_mode: true`, `$0.00002/word`). Used as
  `fallback_provider_id` because `local.openai_compatible` has `supports.segment_status: false`.

### 4. Batch Plan
- **Effective Caps on `local.openai_compatible` (CT-07):** `max_words_per_request = 1,200 words`,
  **`max_items_per_request = 12 items`** (item cap binds first because mean passage length is 45
  words: $12 \times 45 = 540 \text{ words} < 1,200$).
- **Packing Math (48 items, 2,160 words):**
  - **Initial Pass (`local.openai_compatible`):** $\lceil 48 / 12 \rceil =$ **4 batches** (`bat_01`..`bat_04`), **4 requests**, 12 items/batch (~540w/batch), **2,160 words** ($0.00).
  - **Evaluation Pass (`official.default`, `task="evaluate"`):** 48 items under `max_items_per_request=25` $\rightarrow$ **2 batches** (25 items/1,125w + 23 items/1,035w), **2 requests**, **2,160 words** ($0.0432).
  - **Escalated Rerun (`official.default`, `task="rerun"` on 25% flagged segments):** 14 short segments (~420 words across 12 passages) $\rightarrow$ **1 batch**, **1 request**, **420 words** ($0.0084).
  - **Total Expected Usage (per draft):** **7 requests**, **4,740 words processed** (2,580 billed on `official.default` = **$0.0516**).

### 5. Evaluation Policy
- **Flag Condition:** Since `local.openai_compatible` lacks native `segment_status`, a dedicated
  `task="evaluate"` request runs against `official.default` (or a local classifier plugin). Any
  segment with `score < 0.65` or glossary violation is `flagged`.
- **Rerun Selector:** `selector: {"only_flagged": true, "score_below": 0.65}`.
- **Escalation:** `max_reruns_per_segment: 2`, `escalate_after: 1`,
  `fallback_provider_id: "official.default"`. After 1 local failure, the segment immediately
  escalates to `official.default`.

### 6. Post-Edit Policy
- **Allowed `reason_code`s:** `TECH_TERM` (primary—enforces supervisor glossary), `GRAMMAR`,
  `CLARITY`, `TYPO`.
- **Thresholds:** Standard CT-12 ($\le 3$ tokens, $\le 24\%$ of segment). On a 9-word fragment,
  $24\%$ is $\lfloor 2.16 \rfloor = 2$ tokens—preventing the post-editor from rewriting short
  fragments under the guise of a micro-edit.
- **What the Human Must See:** Side-by-side diff highlighting every `TECH_TERM` enforcement and any
  short fragment where a 3-token edit breached the 24% CT-12 ceiling (`rejected_edits`).

### 7. Approval UX
- **Reviewer:** Thesis author first; exported `.docx` with tracked micro-edits sent to supervisor.
- **Granularity:** Per-passage approval, filtered by `reason_code=TECH_TERM` first.
- **Expected Volume & Time:** ~18 micro-edits per 1,000 words (~39 edits across 2,160 words). Review
  takes **15 minutes** per draft across 48 short passages.

### 8. Failure Modes & Mitigations
| Failure Mode | Root Cause in Profile | Mitigation |
|---|---|---|
| Context starvation on 7–21 word fragments | Short highlights (`order=1`: 21w, `order=17`: 7w) lack subject/verb context | Increase ingest `passages.min_chars` from `40` to `120` and `merge_gap_factor` from `2.2` to `3.5` to coalesce adjacent fragments, and supply 240-char `context_before`/`after`. |
| CT-12 rejects valid fixes on 9-word segments | $\le 24\%$ of 9 tokens allows only 2 tokens per `replace_token` op | Split multi-word glossary restorations into atomic single-token `MicroEdit` operations or route to `rerun_requested` with glossary constraint in `RefineItem.instructions`. |
| Synonym drift on locked thesis terms | Local model paraphrases defined terms | Inject glossary denylist into `RefineItem.instructions` and configure post-edit rule to emit `TECH_TERM` micro-edits restoring exact glossary tokens. |

### 9. Three Concrete Optimisations That Matter Most
1. **Batching — Coalesce short adjacent fragments at ingest (`merge_gap_factor` + `min_chars`):** Raising `passages.min_chars: 140` and `passages.merge_gap_factor: 3.5` in the thesis ingest profile merges same-column neighbors (e.g., `order=1` [21w] and `order=2` [141w], or `order=8,9,10` on page 5), shrinking item count from 48 to ~28 and cutting `local.openai_compatible` batches from 4 to **3** (-25% request overhead).
2. **Evaluation — Glossary regex pre-evaluator before paid evaluation:** Run a zero-cost deterministic glossary check in the evaluator plugin before dispatching `task="evaluate"`. Any segment that drops a required glossary token is immediately marked `status="flagged"`, `reasons=["GLOSSARY_DRIFT"]` without spending `official.default` evaluation quota.
3. **Post-Editing — Token-floor exception on `TECH_TERM` in `config/postedit/thesis.yaml`:** Allow `replace_token` with `reason_code="TECH_TERM"` to replace up to 3 tokens when restoring a compound glossary noun phrase (e.g., `"Vision Transformer"` or `"Selective Visual Prompt Fusion"`) even on segments of 9–12 tokens, while keeping the strict 24% cap for `CLARITY` and `GRAMMAR`.

---

## Workflow C: Multi-Author Compliance / SOP Pack

### 1. Document Profile
- **Length & Flagged Share:** 25,000-word Standard Operating Procedure (SOP) and regulatory
  compliance pack co-authored by 6 engineers; 40 flagged passages totaling **3,200 words** (12.8% of
  pack; mean 80 words, range 35–160 words).
- **Structure:** Numbered hierarchical clauses (`Clause 4.2.1`, `SOP-QA-019 §3.4`), mandatory modal
  verbs (`SHALL`, `MUST`, `SHALL NOT`), hazard tables, and sign-off blocks.
- **Citation & Numeric Density:** Citations are normative clause IDs (`[ISO-9001:2015 §8.5.1]`,
  `[21 CFR 11.10(a)]`); numbers are binding legal/engineering thresholds (`±0.05 mm`, `180 s`,
  `≥ 99.95%`).
- **Acceptable Risk:** **Near-zero.** Altering `SHALL` to `should` or `180 s` to `three minutes` is
  a compliance breach. Post-edit freedom must be near-zero; every change requires dual sign-off.

### 2. What "Good" Means for This Author
The compliance lead needs multi-author boilerplate and AI-assisted draft clauses harmonized into
uniform, clear procedural English so the pack passes internal quality gates without altering a
single normative obligation, tolerance value, or regulatory cross-reference. If a sentence cannot
be refined without touching a modal verb or a legal threshold, Ghost Pen must leave it untouched and flag
it for manual legal drafting.

### 3. Provider Mix + Why
- **Primary refinement & evaluation:** `http_json` (`official.default`, `wire_format: xml_tags`,
  `supports.json_mode: true`, `supports.segment_status: true`, `temperature: 0.2`,
  `max_words_per_request: 2500`, `max_items_per_request: 25`). Chosen for deterministic low-temperature
  compliance with system prompts and strict XML tag preservation.
- **Local air-gapped alternative (when regulated data cannot leave premises):** `openai_compatible`
  (`local.openai_compatible`) pointed at an on-prem vLLM gateway (`http://127.0.0.1:11434/v1`).
  (Batch math below uses `official.default` with `request_max: 2000` words guardrail).

### 4. Batch Plan
- **Effective Caps (CT-07):** `capabilities.max_words_per_request = 2,500`, `capabilities.max_items_per_request = 25`,
  tightened by job budget `guardrail_hard = 2,000 words` per request to prevent truncation on long
  regulatory clauses.
- **Packing Math (40 passages, 3,200 words):**
  - **Initial Pass:** First-Fit-Decreasing packs 22 items (**1,980 words**) into `bat_01` and 18 items (**1,220 words**) into `bat_02` $\rightarrow$ **2 batches**, **2 requests**, **40 items**, **3,200 words**.
  - **Targeted Rerun (strict 10% rerun allowance on non-normative segments only):** 5 items, **380 words** in **1 batch** (`bat_03`).
  - **Total Expected Usage:** **3 requests**, **$3,200 + 380 = 3,580$ words** ($3,580 \times \$0.00002 = \$0.0716$).

### 5. Evaluation Policy
- **Flag Condition:** Segment is `flagged` if `score < 0.80` **or** if the compliance evaluator
  detects modal verb drift (`SHALL`/`MUST`/`MAY` count mismatch between source and refined segment).
- **Rerun Selector:** `selector: {"only_flagged": true, "score_below": 0.80}` excluding segments
  tagged `NORMATIVE_LOCK`.
- **Escalation:** `max_reruns_per_segment: 1`, `escalate_after: 1`. Single rerun maximum; if a clause
  still flags or violates a normative token, it immediately transitions to `skipped` for manual
  compliance officer review.

### 6. Post-Edit Policy
- **Allowed `reason_code`s:** **Only** `TYPO`, `GRAMMAR`, and `TECH_TERM` (`fix_punctuation`,
  `fix_capitalisation`, or 1-token `replace_token`). `CLARITY` is **disabled** (prevents stylistic
  drift). `FACTUAL_ACCURACY` is **disabled** (the post-editor is never trusted to "fix" a legal
  value; any numeric/clause drift forces immediate rejection of the refined segment).
- **Thresholds:** Tighten CT-12 via `config/postedit/compliance.yaml` to `max_tokens_replaced: 1`
  and `max_segment_fraction: 0.10`; CT-15 similarity threshold raised from `0.72` to `0.88`.
- **What the Human Must See:** Full clause ID, `original` vs `refined` vs `edited`, an explicit badge
  confirming `CT-14 numeric/citation parity = PASS`, and `approvals.decided_by` audit capture.

### 7. Approval UX
- **Reviewer:** Compliance Officer / QA Lead (mandatory role-based `decided_by` recorded in `approvals`).
- **Granularity:** Per-passage mandatory explicit approval (`partially_approved` requires explicit
  per-edit accept/reject in `ApprovalPayload`). Bulk "approve all" is disabled.
- **Expected Volume & Time:** $\le 3$ micro-edits per 1,000 words (~10 micro-edits across 3,200
  words). Because the reviewer verifies every refined clause against CT-14 parity, review takes ~45
  seconds per passage across 40 passages = **30 minutes**.

### 8. Failure Modes & Mitigations
| Failure Mode | Root Cause in Profile | Mitigation |
|---|---|---|
| Modal verb weakening (`SHALL` $\rightarrow$ `must` or `should`) | Provider softens repetitive legal imperatives | Treat `SHALL`, `SHALL NOT`, `MUST`, `MAY` as immutable proper-noun/identifier tokens under CT-14; any change triggers `E_GUARDRAIL_VIOLATION`. |
| Clause cross-reference corruption (`§8.5.1(b)`) | Tokenizer splits section symbols and parentheticals | Add regex pattern `(?:\bSOP-[A-Z0-9-]+|\§\d+(?:\.\d+)*\([a-z0-9]+\))` to CT-14 immutable token matcher. |
| Unapproved export attempt by automated pipeline | Downstream CI script calls export before QA sign-off | SPEC-00 §9 enforces `E_APPROVAL_REQUIRED` (HTTP 409) until every passage in `passages` has `approval_state IN ('approved', 'partially_approved')`. |

### 9. Three Concrete Optimisations That Matter Most
1. **Batching — Pre-pack normative token escaping (`CT-10` / `CT-14` placeholder shielding):** Wrap
   immutable legal values (`±0.05 mm`, `SOP-QA-019 §3.4`, `SHALL NOT`) in read-only inline anchor
   spans before packing `RefineItem.text`. The provider cannot alter shielded spans, cutting
   CT-14 rejection reruns to near zero.
2. **Evaluation — Deontic modal parity gate in the evaluator plugin:** Add a deterministic check in
   `config/evaluators/compliance.yaml` comparing the ordered sequence of `{SHALL, SHALL NOT, MUST,
   MUST NOT, MAY, SHOULD}` between source and refined segment. Mismatch sets `status="failed"`
   immediately without calling a paid evaluator.
3. **Post-Editing — Strict zero-rewrite profile (`similarity >= 0.88`, `max_tokens: 1`):** Configure
   `config/postedit/compliance.yaml` to reject `CLARITY` edits and enforce a 1-token cap on
   `replace_token`. This shrinks human post-edit review load to $\le 3$ edits/1k words while
   guaranteeing `job_events` has a complete regulatory audit trail.

---

## Workflow D: Long-Form Marketing / Technical Blog

### 1. Document Profile
- **Length & Flagged Share:** 6,000-word technical product deep-dive and tutorial series; 35 flagged
  passages totaling **3,500 words** (58.3% of document; mean 100 words, range 40–180 words).
- **Structure:** H2/H3 Markdown or `.docx` sections, callout boxes, fenced code snippets, CTAs, and
  repeated brand boilerplate (product taglines, disclaimer footers).
- **Citation & Identifier Density:** Inline code identifiers (`RefineRequest`, `POST /v1/jobs`,
  `--profile turnitin_ai`), product URLs, and benchmark numbers; no academic `[12]` citations.
- **Acceptable Risk:** High tolerance for stylistic restructuring and lively cadence; zero tolerance
  for broken CLI flags, code identifiers, or URLs (protected by CT-14).

### 2. What "Good" Means for This Author
The content engineer wants 3,500 words of stiff, template-sounding product prose transformed into
punchy, high-burstiness technical storytelling that matches the brand voice guide, while keeping
every CLI command, URL, and API identifier intact. Speed and low cost per word matter far more than
preserving the original clause structure, and the editor wants to approve whole H2 sections at a
glance rather than clicking through 35 individual passages.

### 3. Provider Mix + Why
- **Primary bulk refinement (Tier 1 — cheap/free):** `openai_compatible` (`local.openai_compatible`,
  `$0.00/word`, `max_words_per_request: 1200`, `max_items_per_request: 12`, `temperature: 0.7`).
  Handles 100% of the initial 3,500-word draft at zero API cost.
- **Escalation & voice-polish reruns (Tier 2 — hosted):** `http_json` (`official.default`,
  `$0.00002/word`, `max_words_per_request: 2500`, `max_items_per_request: 25`,
  `supports.segment_status: true`). Used only for segments that remain flagged after two local passes.

### 4. Batch Plan
- **Effective Caps (CT-07):** Tier 1 (`local.openai_compatible`): `max_words_per_request = 1,200`,
  `max_items_per_request = 12`. Tier 2 (`official.default`): `max_words_per_request = 2,500`,
  `max_items_per_request = 25`.
- **Packing Math (35 passages, 3,500 words, mean 100w):**
  - **Initial Pass (Tier 1, `local.openai_compatible`):** Word cap (1,200w) binds at 11–12 items/batch $\rightarrow$ **3 batches** (`bat_01`: 12 items/1,190w; `bat_02`: 12 items/1,180w; `bat_03`: 11 items/1,130w), **3 requests**, **3,500 words** ($0.00).
  - **Rerun 1 (Tier 1, `local.openai_compatible`, 35% flag rate = 1,225w across 14 items):** **2 batches** (8 items/725w + 6 items/500w), **2 requests**, **1,225 words** ($0.00).
  - **Rerun 2 Escalation (Tier 2, `official.default`, remaining 15% = 525w across 6 items):** **1 batch**, **1 request**, **525 words** ($0.0105).
  - **Total Expected Usage:** **6 requests**, **5,250 words processed** (only **525 words** billed on `official.default` = **$0.0105**).

### 5. Evaluation Policy
- **Flag Condition:** Segment is `flagged` if `score < 0.55` or burstiness/cadence score falls below
  brand profile threshold.
- **Rerun Selector:** `selector: {"only_flagged": true, "score_below": 0.55}`.
- **Escalation:** `max_reruns_per_segment: 3`, `escalate_after: 2`,
  `fallback_provider_id: "official.default"`. High rerun tolerance: 2 free local reruns before
  spending hosted quota on the 3rd attempt.

### 6. Post-Edit Policy
- **Allowed `reason_code`s:** `CLARITY`, `GRAMMAR`, `TYPO`, `TECH_TERM` (all low/medium risk auto-staged).
- **Thresholds:** Standard CT-12 ($\le 3$ tokens, $\le 24\%$), CT-13 (sentence boundaries preserved
  in post-edit), CT-14 (code identifiers like `RefineRequest`, URLs, and CLI flags immutable),
  CT-15 (similarity $\ge 0.72$).
- **What the Human Must See:** Collapsed H2 section diff showing `original` vs `edited` with
  `low`-risk `CLARITY`/`TYPO` micro-edits pre-selected for acceptance and only `medium`/`high`-risk
  or `rejected_edits` expanded by default.

### 7. Approval UX
- **Reviewer:** Managing Editor or Developer Advocate.
- **Granularity:** Per-section batch approval (maps H2 section groups to batch `POST /v1/passages/{id}/approve`
  calls across the 5–7 passages in that section), with one-click override on any flagged hunk.
- **Expected Volume & Time:** ~22 micro-edits per 1,000 words (~77 edits across 3,500 words). With
  per-section grouping across 6 H2 sections (~1 minute per section), total review time is **6 minutes**.

### 8. Failure Modes & Mitigations
| Failure Mode | Root Cause in Profile | Mitigation |
|---|---|---|
| Repeated boilerplate rephrased inconsistently | CTA blocks and product taglines appear 4–6 times across the post | Add `passages.exclude_patterns` in `config/ingest/blog.yaml` for standard footer boilerplate, or deduplicate identical `RefineItem.text` hashes before packing. |
| Inline code identifiers mangled (`--profile` $\rightarrow$ `-profile`) | Local model normalizes double-hyphens or camelCase identifiers | CT-14 code-identifier guardrail rejects edits that touch backticked spans or camelCase/snake_case tokens. |
| Local server timeout on 1,200-word batch | Single-GPU queue saturation (`concurrent: 1`, `timeout_s: 180`) | Circuit breaker + `RetryPolicy(max_attempts=3, backoff="linear", base_ms=250)` with fallback to `official.default` via `POST /v1/jobs/{id}/replan`. |

### 9. Three Concrete Optimisations That Matter Most
1. **Batching — Content-hash deduplication of repeated boilerplate across items:** Before FFD
   packing, hash normalized `Passage.text` (`sha256`). If 4 CTA passages share the same hash, pack
   only **1** representative `RefineItem` into the wire payload and fan out the resulting
   `RefineItemResult` to all 4 `passage_id`s on unpack. Cuts boilerplate word spend by **75%**.
2. **Evaluation — Tiered cascade (`local.openai_compatible` $\rightarrow$ `official.default`):** Set
   `escalate_after: 2` and `fallback_provider_id: "official.default"` so 85% of segments clear on
   the $0.00 local provider and only the stubborn 15% touch the paid `http_json` provider, reducing
   hosted word spend from 3,500 words to **525 words** (-85% cost).
3. **Post-Editing — Auto-stage low-risk `TYPO`/`GRAMMAR` micro-edits in section approval payloads:**
   Pre-mark `MicroEdit` rows with `risk="low"` and `reason_code IN ("TYPO", "GRAMMAR")` as
   default-accepted in the section-level approval view while keeping `Approve Section` explicitly
   human-triggered (preserving SPEC-00 §9 `E_APPROVAL_REQUIRED`). Cuts editor review time from 18
   minutes to **6 minutes**.

---

## Cross-Cutting Comparison & Engineering Priorities

### Workflow Comparison Matrix

| Dimension | A. IEEE Paper (10k w / 1,704w flagged) | B. Thesis Chapter (18k w / 2,160w flagged) | C. Compliance / SOP Pack (25k w / 3,200w flagged) | D. Technical Blog (6k w / 3,500w flagged) |
|---|---|---|---|---|
| **Primary / Fallback Kind** | `http_json` (`official.default`) | `openai_compatible` $\rightarrow$ `http_json` | `http_json` (or on-prem `openai_compatible`) | `openai_compatible` $\rightarrow$ `http_json` |
| **Effective Cap (Words / Items)** | 2,500 words / 25 items | 1,200 words / 12 items (Tier 1) | 2,000 words (`guardrail_hard`) / 25 items | 1,200w / 12 items (T1) $\rightarrow$ 2,500w / 25 items (T2) |
| **Batches (Init + Eval/Rerun)** | 2 batches (1 init + 1 rerun) | 7 batches (4 init + 2 eval + 1 rerun) | 3 batches (2 init + 1 rerun) | 6 batches (3 init + 2 local rerun + 1 hosted rerun) |
| **Words Processed / Billed** | 2,045w / 2,045w ($0.0409) | 4,740w / 2,580w billed ($0.0516) | 3,580w / 3,580w ($0.0716) | 5,250w / 525w billed ($0.0105) |
| **Rerun Policy** | `only_flagged`, `score<0.70`, `max=2`, skip after 2 | `only_flagged`, `score<0.65`, `max=2`, escalate after 1 | `only_flagged`, `score<0.80`, `max=1`, skip on modal drift | `only_flagged`, `score<0.55`, `max=3`, escalate after 2 |
| **Post-Edit Strictness** | High: CT-14 locks `[1]`–`[32]`, math, metrics; `FACTUAL_ACCURACY` requires `risk=high` | Medium-High: `TECH_TERM` locks supervisor glossary; 24% token cap binds on 9w fragments | Maximum (near-zero): Only 1-token `TYPO`/`GRAMMAR`/`TECH_TERM`; `CLARITY` disabled; sim $\ge 0.88$ | Moderate: All 5 `reason_code`s active; CT-14 protects CLI flags, URLs, and code identifiers |
| **Approval Granularity** | Per-passage with PDF `(page, bbox)` + 240-char context | Per-passage, sorted by `TECH_TERM` edits first | Per-passage + explicit per-edit sign-off (`decided_by` required) | Per-H2-section batch approval with low-risk edits pre-selected |

### What to Change First (Ordered by Money & Reviewer Time Saved per Engineering Hour)

1. **Context-Locked Segment Rerun Packing (Evaluation / Batching — ~3 eng hrs):** When
   `POST /v1/batches/{id}/rerun` runs with `selector: {"only_flagged": true}`, pack only the flagged
   `Segment.text` as the billed `RefineItem.text` and shift `passed` sibling segments in the same
   passage into `context_before`/`context_after`. **Yield:** Cuts rerun word billing by **55%–70%**
   across all four workflows (saving ~1,100 billed words per 10,000-word paper/pack).
2. **Tiered Provider Escalation via `escalate_after` + `fallback_provider_id` (Evaluation — ~4 eng hrs):**
   Route initial refinement and Rerun 1 through `local.openai_compatible` (`$0.00/w`) and escalate
   only segments with `rerun_count >= escalate_after` to `official.default` (`$0.00002/w`). **Yield:**
   Cuts paid API spend by **75%–85%** on Workflows B and D with zero quality loss on the final pass.
3. **Deterministic Pre-Evaluator Gate for CT-14 & Glossary/Modal Parity (Evaluation — ~3 eng hrs):**
   Run regex parity checks (numbers, `[12]` citations, `SHALL`/`MUST` modals, glossary terms) locally
   before dispatching paid `task="evaluate"` or LLM post-edit calls. **Yield:** Eliminates 100% of
   paid evaluation calls on deterministically broken segments and prevents compliance regressions in
   Workflows A, B, and C.
4. **Ingest Fragment Coalescing & Math Micro-Fragment Skipping (Batching / Ingest — ~2 eng hrs):**
   Add `min_alpha_words: 10` (auto-skip pure equation lines like `order=17` [7w]) and tune
   `merge_gap_factor: 3.5` for short fragments (`order=1` [21w], `order=19` [27w]). **Yield:** Reduces
   batch count by **20%–25%** on cap-constrained providers (`max_items=12`) and eliminates futile
   reruns on 7-word equation lines.
5. **Content-Hash Deduplication of Repeated Passages (Batching — ~2 eng hrs):** Deduplicate identical
   `RefineItem.text` payloads within a job before packing and fan out the refined result across
   matching `batch_items`. **Yield:** Saves **10%–25%** of total words on compliance packs (repeated
   warnings) and blog posts (repeated CTAs).
