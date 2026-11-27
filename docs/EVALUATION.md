# Ghost Pen Segment-Level Evaluation & Selective Rerun Specification

## 1. Why Segment-Level Evaluation

Refining and evaluating at the document or batch level wastes quota whenever a localized defect occurs. Ghost Pen refines highlighted passages as cohesive units to preserve cross-sentence discourse, but splits every passage into sentence-level `Segment` rows (`seg_<ULID>`, carrying stable `[span_start, span_end]` character offsets via `src/aesp/ingest/segments.py`) for evaluation and selective splice reruns.

### 1.1 Fixture Arithmetic (`fixtures/paper_a_highlights.json`)

| Granularity | Count in Fixture | Mean Size | Single-Failure Rerun Cost | Cost vs Full Batch (`2,500` words) | Cost vs Full Doc (`1,704` words) |
|---|---|---|---|---|---|
| **Request / Batch cap** | `1` batch | `2,500` words (`request_max`) | `2,500` words | `100.0%` (baseline) | `146.7%` |
| **Document (all highlights)** | `1` document (`16` pages) | `1,704` passage words (`1,777` raw flagged words) | `1,704` words | `68.2%` | `100.0%` |
| **Passage (`pas_<ULID>`)** | `24` passages | `71.0` words (`~3.75` sentences) | `71` words (`21..141` range) | `2.84%` (`97.2%` saved) | `4.17%` (`95.8%` saved) |
| **Segment (`seg_<ULID>`)** | `90` sentences | `18.9` words (`~115` chars) | `19` words (`1` sentence) | **`0.76%` (`99.2%` saved)** | **`1.11%` (`98.9%` saved)** |

- **Arithmetic proof**: In `paper_a_v5_humanized_opus.pdf`, the extractor yields **`24` passages** containing **`1,704` words** across **`~90` sentences** (`1,704 / 90 = 18.93` words/sentence; `1,704 / 24 = 71.0` words/passage).
- If **1 sentence** is flagged after initial refinement, a `2,500`-word batch rerun spends **`131.6×`** more words (`2,500` vs `19` words, saving **`99.24%`**), and a full-document rerun spends **`89.7×`** more words (`1,704` vs `19` words, saving **`98.89%`**). Even within a single large passage (`141` words on page 3, order 2), splicing the single flagged sentence via `map_offsets` saves **`86.5%`** of the passage's words (`19` vs `141`).

---

## 2. Status Normalisation

Every segment verdict is normalised to `SegmentStatus` (`pending | passed | flagged | refined | failed | skipped`). Core code never uses `if/elif` chains on vendor labels (`SPEC-00 §8`, `CT-01`); instead, evaluator plugins under `config/evaluators/*.yaml` define the label map and missing/unknown fallbacks.

### 2.1 Evaluator Plugin File Format (`config/evaluators/default.yaml`)

```yaml
id: default
version: 1
default_on_unknown_label: flagged
default_on_missing_segment: flagged
default_on_empty_response: pending
score_threshold_pass: 0.70
label_map:
  pass: passed
  passed: passed
  ok: passed
  human: passed
  clean: passed
  natural: passed
  flag: flagged
  flagged: flagged
  review: flagged
  needs_work: flagged
  synthetic: flagged
  robotic: flagged
  refined: refined
  rewritten: refined
  fail: failed
  failed: failed
  error: failed
  skip: skipped
  skipped: skipped
  unchanged: skipped
```

### 2.2 Provider-Label $\to$ `SegmentStatus` Map

| Normalized `SegmentStatus` | Configured Provider Labels (lowercased, trimmed) | Fallback / Score Rule | Downstream Effect |
|---|---|---|---|
| `passed` | `pass`, `passed`, `ok`, `human`, `clean`, `natural` | `score >= 0.70` and `0` offline heuristic hits | Eligible for post-edit & approval |
| `flagged` | `flag`, `flagged`, `review`, `needs_work`, `synthetic`, `robotic`, *`<unknown_label>`*, *`<missing_segment>`* | `score < 0.70` or $\ge 1$ offline heuristic hit | Sets `Passage.flagged = True`; matched by `only_flagged: true` |
| `refined` | `refined`, `rewritten` | Emitted by `task="refine"` / `"rerun"` before evaluation | Transitions job to `evaluating` |
| `failed` | `fail`, `failed`, `error` | Adapter error or corrupt segment span | Triggers batch recovery or escalation |
| `skipped` | `skip`, `skipped`, `unchanged` | Segment excluded by selector or locked by citation/code rule | Preserved verbatim |
| `pending` | `pending`, *`<empty_response>`* | Initial state at ingest, or provider returned empty body | Queued for evaluation / retry |

### 2.3 Supported Wire Response Shapes

1. **Inline Markers**: Segment tags embedded inside `<AESP_ITEM>` prose:
   `<AESP_SEG id="seg_01JB8K10S1A2B3C4D5E6F7G8H9" status="pass" score="0.91" reasons="">Refined sentence [1].</AESP_SEG>`
2. **JSON Block**: Structured JSON object/array returned in `json_mode` or wrapped in markdown/prose:
   `{"segments": [{"id": "seg_01JB8K10S1A2B3C4D5E6F7G8H9", "status": "pass", "score": 0.91, "reasons": []}]}`

### 2.4 Six Worked Parsing Examples

#### Example 1 — Fenced JSON Block (` ```json ... ``` `)
- **Raw Provider Output**:
  ````text
  ```json
  {"segments": [
    {"id": "seg_01JB8K10S1A2B3C4D5E6F7G8H9", "status": "clean", "score": 0.92, "reasons": []},
    {"id": "seg_01JB8K10S2A2B3C4D5E6F7G8H9", "status": "review", "score": 0.48, "reasons": ["monotone_cadence"]}
  ]}
  ```
  ````
- **Parsed & Normalised Output**:
  ```json
  [
    {"id": "seg_01JB8K10S1A2B3C4D5E6F7G8H9", "status": "passed", "score": 0.92, "reasons": []},
    {"id": "seg_01JB8K10S2A2B3C4D5E6F7G8H9", "status": "flagged", "score": 0.48, "reasons": ["monotone_cadence"]}
  ]
  ```

#### Example 2 — Prose-Wrapped JSON
- **Raw Provider Output**:
  ```text
  Here is the segment evaluation you requested:
  {"segments": [{"id": "seg_01JB8K10S1A2B3C4D5E6F7G8H9", "status": "ok", "score": 0.85, "reasons": []}]}
  Let me know if you need another pass.
  ```
- **Parsed & Normalised Output** (preamble/postamble stripped, balanced `{...}` decoded):
  ```json
  [{"id": "seg_01JB8K10S1A2B3C4D5E6F7G8H9", "status": "passed", "score": 0.85, "reasons": []}]
  ```

#### Example 3 — Unknown Label (`"borderline_cadence"`)
- **Raw Provider Output**:
  ```json
  {"segments": [{"id": "seg_01JB8K10S1A2B3C4D5E6F7G8H9", "status": "borderline_cadence", "score": 0.79, "reasons": []}]}
  ```
- **Parsed & Normalised Output** (`default_on_unknown_label: flagged` overrides `score >= 0.70` and records the unmapped label in `reasons`):
  ```json
  [{"id": "seg_01JB8K10S1A2B3C4D5E6F7G8H9", "status": "flagged", "score": 0.79, "reasons": ["unknown_label:borderline_cadence"]}]
  ```

#### Example 4 — Unknown ID (`seg_99ZZZZZZZZZZZZZZZZZZZZZZZZ`)
- **Raw Provider Output**:
  ```json
  {"segments": [
    {"id": "seg_01JB8K10S1A2B3C4D5E6F7G8H9", "status": "pass", "score": 0.90, "reasons": []},
    {"id": "seg_99ZZZZZZZZZZZZZZZZZZZZZZZZ", "status": "pass", "score": 0.95, "reasons": []}
  ]}
  ```
- **Parsed & Normalised Output** (`CT-11`: extra/unknown IDs are never attached and reject the response with `E_DELIMITER_INTEGRITY`):
  ```json
  {"ok": false, "error": {"code": "E_DELIMITER_INTEGRITY", "message": "Response violated delimiter integrity invariants", "retryable": true, "details": {"integrity": {"expected": 1, "recovered": 1, "missing": [], "duplicated": [], "unexpected": ["seg_99ZZZZZZZZZZZZZZZZZZZZZZZZ"], "order_ok": true, "checksum_ok": true, "strategy": "structural", "notes": []}}, "request_id": "req_01JB8K31R1A2B3C4D5E6F7G8H9"}}
  ```

#### Example 5 — Partial Coverage (1 of 2 Requested Segments Returned)
- **Raw Provider Output** (request sent `seg_01JB8K10S1A2B3C4D5E6F7G8H9` and `seg_01JB8K10S2A2B3C4D5E6F7G8H9`):
  ```json
  {"segments": [{"id": "seg_01JB8K10S1A2B3C4D5E6F7G8H9", "status": "pass", "score": 0.91, "reasons": []}]}
  ```
- **Parsed & Normalised Output** (`default_on_missing_segment: flagged` prevents unverified segments from silently passing):
  ```json
  [
    {"id": "seg_01JB8K10S1A2B3C4D5E6F7G8H9", "status": "passed", "score": 0.91, "reasons": []},
    {"id": "seg_01JB8K10S2A2B3C4D5E6F7G8H9", "status": "flagged", "score": null, "reasons": ["missing_from_evaluator_response"]}
  ]
  ```

#### Example 6 — Provider Answers Nothing (`""` or Whitespace)
- **Raw Provider Output**: `""`
- **Parsed & Normalised Output** (`default_on_empty_response: pending`; raises `E_PROVIDER_UPSTREAM` with `retryable: true`):
  ```json
  [
    {"id": "seg_01JB8K10S1A2B3C4D5E6F7G8H9", "status": "pending", "score": null, "reasons": ["empty_provider_response"]},
    {"id": "seg_01JB8K10S2A2B3C4D5E6F7G8H9", "status": "pending", "score": null, "reasons": ["empty_provider_response"]}
  ]
  ```

---

## 3. Quality Signal Beyond the Provider (Offline Heuristics)

Provider scores are combined with deterministic, zero-network offline heuristics evaluated on every refined passage ($N$ sentences with word lengths $L_1, \dots, L_N$) and segment ($W$ words). **Every threshold, acronym allowlist, and phrase list is configuration (`config/evaluators/*.yaml`), never hardcoded in Python (`CT-04`).**

| Heuristic (`reason` code) | Formula | Default Config Threshold | Threshold Rationale |
|---|---|---|---|
| **1. Sentence-Length Variance** (`low_burstiness`) | $\sigma_L = \sqrt{\frac{1}{N}\sum_{i=1}^{N}(L_i - \bar{L})^2}$ for passages with $N \ge 3$ | Flag if $\sigma_L < 4.5$ words (or $CV = \sigma_L / \bar{L} < 0.22$) | Unedited LLM prose clusters around uniform sentence lengths ($\sigma_L \approx 2..3$). Human technical writing alternates concise claims with multi-clause evidence ($\sigma_L \ge 5$). |
| **2. Repeated 3-Gram Ratio** (`repeated_3gram`) | $R_3 = 1 - \frac{\|\text{unique}(G_3)\|}{\|G_3\|}$, where $G_3$ is the multiset of lowercased word 3-grams ($\|G_3\| = W - 2$) | Flag if $R_3 > 0.12$ (for $W \ge 20$) | Detects mechanical phrasing loops ("in order to", "as well as the") within a passage while tolerating single-word domain terms (`Re-ID`, `token`). |
| **3. Sentence Too Long** (`sentence_too_long`) | $L_i = \text{word\_count}(s_i)$ | Flag if $L_i > 42$ words (or $> 280$ chars) | Catches run-on clauses produced when a model concatenates sentences to evade cadence detectors, degrading readability and risking `CT-13` boundary faults. |
| **4. All-Caps Ratio** (`excess_all_caps`) | $R_{\text{caps}} = \frac{\|\{t \in \text{tokens}(s_i) : \|t\| \ge 2 \land t.\text{isupper}() \land t \notin \mathcal{A}_{\text{config}}\}\|}{W}$ | Flag if $R_{\text{caps}} > 0.15$ | Flags leaked section headers (`I. INTRODUCTION`), shouting, or garbled token casing while exempting configured domain acronyms $\mathcal{A}_{\text{config}}$ (`CLIP`, `ViT`, `JPM`, `OSNet`). |
| **5. Configured Phrase List** (`banned_phrase:<id>`) | $M(s_i) = \sum_{p \in \mathcal{P}_{\text{config}}} \mathbb{I}[\text{regex}(p)\text{ matches } s_i]$ | Flag if $M(s_i) \ge 1$ | **Config data (`config/evaluators/phrases.yaml`), never code.** Flags stock transitional filler (`"delve into"`, `"plays a pivotal role"`, `"it is worth noting"`) hot-reloadable per discipline via `POST /v1/config/reload`. |

**Conjunctive Gate**: A segment receives `status = "passed"` iff the normalized provider status is `passed`, `score >= score_threshold_pass`, **and** zero offline heuristics fire. Any heuristic hit downgrades the segment to `flagged` and appends its reason code.

---

## 4. Rerun Economics, Escalation Policy & Budget Guard

### 4.1 Selector Economics (Fixture Benchmark: 24 Passages, 90 Segments, 1,704 Words)

For a typical post-refinement evaluation where **8 segments** (`152` words) across **6 passages** (`426` words) are flagged and **5 of those segments** (`95` words) have `score < 0.60`:

| Selector Type | Selector JSON (`POST /v1/passages/{id}/rerun`) | Scope Selected | Words Billed | Cost Saved vs 1,704-Word Doc | Cost Saved vs 2,500-Word Batch |
|---|---|---|---|---|---|
| **`only_flagged`** | `{"only_flagged": true}` | All `8` flagged segments | `152` words | **`91.1%` saved** (`1,552` words) | **`93.9%` saved** (`2,348` words) |
| **`score_below`** | `{"score_below": 0.60}` | Worst `5` low-scoring segments | `95` words | **`94.4%` saved** (`1,609` words) | **`96.2%` saved** (`2,405` words) |
| **Explicit `segment_ids`** | `{"segment_ids": ["seg_01JB8K10S1A2B3C4D5E6F7G8H9"]}` | `1` targeted segment | `19` words | **`98.9%` saved** (`1,685` words) | **`99.2%` saved** (`2,481` words) |
| **Passage IDs** | `{"passage_ids": ["pas_01JB8K10P1A2B3C4D5E6F7G8H9", ...]}` | All `23` segments in the `6` passages | `426` words | **`75.0%` saved** (`1,278` words) | **`83.0%` saved** (`2,074` words) |

### 4.2 Escalation Policy (`config/evaluators/default.yaml`)

```yaml
rerun_policy:
  max_reruns_per_segment: 3
  escalate_after: 2
  fallback_provider_id: local.secondary
  temperature_step: 0.10
```

1. **Reruns `1..escalate_after` (`rerun_count <= 2`)**: Dispatch `task="rerun"` to the job's primary `provider_id`, injecting the segment's `reasons` into the prompt template and stepping temperature by `+temperature_step`.
2. **Escalation (`rerun_count == escalate_after + 1`, i.e., attempt 3)**: Route the rerun batch to `fallback_provider_id` (after verifying capability compatibility and health) so a different model family resolves the stubborn span.
3. **Terminal Cap (`rerun_count >= max_reruns_per_segment`)**: Refuse further automated reruns with `409 E_CONFLICT` (`details: {"segment_id": "seg_01JB8K10S1A2B3C4D5E6F7G8H9", "rerun_count": 3, "max_reruns_per_segment": 3, "recovery_action": "human_post_edit"}`) and advance the passage to `awaiting_approval` with a `GuardrailReport.warnings` entry (`CT-06`).

### 4.3 Budget Guard (`SPEC-00 §4`)

Before planning or dispatching any rerun batch:
1. The planner computes `estimate = provider.estimate(rerun_request)` over only the selected segments.
2. `QuotaLedger` checks `used + held + estimate` against all hierarchical caps (`guardrail_hard` / `request_max`, `provider_window`, `account_daily`, `account_monthly`, `job_max`, `global_monthly`).
3. If the rerun plan breaches `job_max` or any hard-stop cap (`hard_stop: true`), the server **refuses the plan before calling the provider**, returning `402 E_BUDGET_LOCKED` (at planning/replan time, overridable only by audited `?allow_overage=true`) or `429 E_QUOTA_EXCEEDED` (at `POST /v1/batches/{id}/dispatch`).

---

## 5. Feedback Loop (SQL View & Provider Selection Rule)

Every segment verdict is stored in `segments` (`status`, `score`, `reasons`, `rerun_count`) and joined through `batch_items`, `batches`, and `usage_ledger`. No machine-learning runtime is needed: after $N$ completed jobs, the planner queries an SQL view to rank providers by empirical first-pass yield.

### 5.1 SQL View (`v_provider_quality_stats`)

```sql
CREATE VIEW IF NOT EXISTS v_provider_quality_stats AS
SELECT
  b.provider_id                                                               AS provider_id,
  COUNT(DISTINCT b.job_id)                                                    AS completed_jobs,
  COUNT(s.id)                                                                 AS evaluated_segments,
  SUM(CASE WHEN s.status = 'passed' AND s.rerun_count = 0 THEN 1 ELSE 0 END)  AS first_pass_segments,
  ROUND(
    1.0 * SUM(CASE WHEN s.status = 'passed' AND s.rerun_count = 0 THEN 1 ELSE 0 END)
    / NULLIF(COUNT(s.id), 0),
    4
  )                                                                           AS first_pass_rate,
  ROUND(AVG(COALESCE(s.score, 0.0)), 4)                                       AS mean_score,
  ROUND(AVG(s.rerun_count), 4)                                                AS mean_reruns,
  ROUND(
    1.0 * COALESCE(SUM(u.cost), 0.0)
    / NULLIF(SUM(CASE WHEN s.status = 'passed' THEN bi.words ELSE 0 END), 0),
    6
  )                                                                           AS cost_per_passed_word
FROM batches b
JOIN jobs j             ON j.id = b.job_id AND j.state = 'completed'
JOIN batch_items bi     ON bi.batch_id = b.id
JOIN segments s         ON s.passage_id = bi.passage_id
LEFT JOIN usage_ledger u ON u.batch_id = b.id
GROUP BY b.provider_id;
```

### 5.2 Provider Selection Decision Rule

Configured via `feedback: {min_jobs: 5, min_first_pass_rate: 0.60}` in `config/evaluators/default.yaml`:
1. **Cold Start (`completed_jobs < N`)**: Select among enabled, healthy, capability-compatible providers by static `providers.priority DESC`.
2. **Empirical Selection (`completed_jobs >= N`)**: Exclude providers with `first_pass_rate < min_first_pass_rate`, then pick the candidate maximizing:
   $$\text{SelectionScore}(p) = 0.65 \cdot \text{first\_pass\_rate}(p) + 0.25 \cdot \text{mean\_score}(p) - 0.10 \cdot \min\bigl(1.0,\ \text{mean\_reruns}(p)\bigr)$$
   Ties break by lowest `cost_per_passed_word`, then `providers.priority DESC`.

---

## 6. Anti-Patterns

- **Re-evaluating `passed` segments**: Re-sending segments that already achieved `status == "passed"` wastes evaluation quota and invites stochastic regressions. Selectors must filter them out.
- **Trusting provider scores blindly**: Providers frequently return self-scores $\ge 0.90$ while still emitting flat sentence-length variance ($\sigma_L < 3$) or stock transitional clichés. Always gate `passed` on the conjunction of provider status and the §3 offline heuristics.
- **Re-running a whole passage because one sentence failed**: Re-generating a `141`-word passage to fix one `19`-word sentence wastes `86.5%` of the word budget and risks mutating immutable citations (`[18]`, `[19]`) in neighboring passed sentences. Always splice-replace at the segment's `char_span` via `map_offsets`.
- **Evaluating with the same provider that produced the text (self-consistency bias)**: A model prefers its own token distribution and under-flags its own synthetic cadence. Route `task="evaluate"` to a distinct evaluator provider or rely on the deterministic §3 offline heuristics.
- **Unbounded rerun loops**: Retrying a stubborn sentence indefinitely without a cap drains daily quota (`E_QUOTA_EXCEEDED`). Enforce `max_reruns_per_segment`, escalate to `fallback_provider_id` after `escalate_after`, and hand off to human post-edit approval (`CT-06`).
