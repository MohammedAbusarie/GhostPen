# Ghost Pen Post-Editing, Guardrail Validation & Approval Specification

This document specifies the post-edit micro-edit algebra, `GuardrailValidator` rules (`CT-12` through `CT-16` and `R-OVERLAP`), prompt design, human-in-the-loop approval state machine, SQLite audit guarantees, and per-document-type threshold tuning. It is governed by `docs/SPEC-00-CONTRACT.md` §9.

---

## 1. Why the Constraint Exists: Three Concrete Drift Failure Modes

Refinement providers optimize for stylistic variance and perplexity shifts, which frequently corrupt precision-critical academic, legal, and technical prose. If a second LLM pass ("post-editor") is allowed to freely rewrite the refined draft, it compounds semantic drift and re-triggers AI-writing detectors. Ghost Pen therefore restricts post-editing to bounded, surgical `MicroEdit` operations validated before any human sees them.

Below are three concrete drift modes drawn from `fixtures/paper_a_highlights.json`:

### 1.1 Epistemic Drift: A Calibrated Hedge Becoming an Universal Claim

- **Source (`order: 0`, p. 3)**: `"In real camera networks, people are often partly hidden behind other pedestrians or street furniture such as sign boards and poles."`
- **Refined Draft**: `"In deployed camera networks, pedestrians are frequently occluded by other people or street furniture like signboards and utility poles."`
- **Unconstrained Post-Edit (FORBIDDEN)**: `"In deployed camera networks, pedestrians are invariably occluded by surrounding crowds and roadside infrastructure."`
- **Consequence**: Replaces the calibrated frequency hedge `"frequently"` (`"often"`) with the universal claim `"invariably"` and deletes the concrete exemplars (`"signboards and utility poles"`). Peer reviewers reject universal claims that are falsified by any unoccluded gallery frame.

### 1.2 Terminological Drift: A Domain-Specific Technical Term Replaced by a Synonym

- **Source (`order: 6`, p. 5)**: `"Because the teacher is simply the clean stream with its gradients stopped, none of this adds anything at test time."`
- **Refined Draft**: `"Since the teacher is just the clean stream with stop-gradient applied, none of this adds overhead at inference time."`
- **Unconstrained Post-Edit (FORBIDDEN)**: `"Since the instructor network is just the clean pathway with frozen weights, none of this adds overhead during evaluation."`
- **Consequence**: Replaces `"teacher"` (in teacher-student self-distillation) with `"instructor network"` and `"stop-gradient"` ($\text{sg}(\cdot)$, where parameters still update via the student branch) with `"frozen weights"` (which means $\nabla_\theta = 0$ across all branches). This misstates the training mechanics of Equation (9) (`ℒCSD`).

### 1.3 Quantitative & Benchmark Drift: A Numeric Result "Cleaned Up"

- **Source (`order: 18`, p. 11)**: `"MB-VDNet ranks the gallery from one ViT-B/16 pass, with no external cue at test time, and still leads AOANet by +1.29 mAP and THCB-Net by +1.19 mAP."`
- **Refined Draft**: `"MB-VDNet ranks the gallery in a single ViT-B/16 pass without external test-time cues, yet still outperforms AOANet by +1.29 mAP and THCB-Net by +1.19 mAP."`
- **Unconstrained Post-Edit (FORBIDDEN)**: `"MB-VDNet ranks the gallery in a single ViT-16 pass without external test-time cues, outperforming AOANet and THCB-Net by over 1.2% mAP."`
- **Consequence**: Corrupts model identifier `ViT-B/16` to `ViT-16` and collapses exact experimental margins (`+1.29 mAP`, `+1.19 mAP` from Table III) into an approximate `"over 1.2% mAP"`, creating a fatal discrepancy between the body text and Table III.

---

## 2. Edit Algebra

The post-editor never emits prose paragraphs. It emits a JSON array of `MicroEdit` objects (`src/aesp/core/models.py`), each addressing a character `span: tuple[int, int]` (`0`-indexed `[start, end)` half-open interval into `Passage.refined_text`, scoped to a single `segment_id`).

### 2.1 The Five Operations (`EditOp`)

| Operation (`op`) | Legal Span & Structural Invariant | What It May Touch |
|---|---|---|
| `replace_token` | `0 <= start < end <= len(segment)`; `refined[start:end] == before`; `before != after`; neither `before` nor `after` is empty. | At most **3 tokens** and **$\le 24\%$** of the segment's tokens (`CT-12`). Cannot introduce or remove sentence-ending `.!?` (`CT-13`). |
| `insert_token` | Zero-width character span `start == end` (or single inter-word space boundary); `before == ""` and `len(after.split()) <= 2`. | Missing articles (`a`, `the`), prepositions (`in`, `on`, `of`), or auxiliary verbs lost during refinement. Cannot insert `.!?`. |
| `delete_token` | `0 <= start < end <= len(segment)`; `refined[start:end] == before`; `after == ""`; `len(before.split()) <= 2`. | Redundant determiners, doubled tokens from line-wrap artifacts (`"the the"`), or stray wrap hyphens. Cannot delete protected tokens (`CT-14`) or `.!?`. |
| `fix_punctuation` | `1 <= (end - start) <= 4`; `before` and `after` contain only punctuation/whitespace chars (`[,;:\-\u2013\u2014()'"\s.!?]`). | Stray space after a wrap hyphen (`"MB- VDNet"` $\rightarrow$ `"MB-VDNet"`, `"Feature- weight"` $\rightarrow$ `"Feature-weight"`), comma splices, or paired brackets. |
| `fix_capitalisation` | `start < end`; `before.lower() == after.lower()` and `before != after` (pure case transformation, 1 token). | Sentence-initial capitalization after a cold-start fragment (e.g., `order: 23`: `"published"` $\rightarrow$ `"Published"`) or acronym casing (`"vit"` $\rightarrow$ `"ViT"`). |

### 2.2 Token Classes $\times$ Allowed Operations $\times$ Reason Codes $\times$ Risk

| Token Class | Examples in `paper_a_highlights.json` | Allowed Operations (`EditOp`) | Required `reason_code` | Mandatory `risk` Level | Special Constraint (`CT-14`) |
|---|---|---|---|---|---|
| **Function Word** | `the`, `in`, `through`, `whereas`, `yet`, `by` | `replace_token`, `insert_token`, `delete_token`, `fix_capitalisation` | `GRAMMAR`, `CLARITY`, `TYPO` | `low` | Subject to `CT-12` ($\le 3$ tokens, $\le 24\%$ of segment). |
| **Content Word** (General Verb / Adj / Noun) | `hidden`, `clutter`, `cheaper`, `machinery`, `sharpen` | `replace_token`, `fix_capitalisation`, `fix_punctuation` | `GRAMMAR`, `CLARITY`, `TECH_TERM`, `TYPO` | `low` or `medium` | If replacing a domain term back to the source paper's term, use `TECH_TERM` (`risk="low"`). |
| **Number / Metric** | `63.4%`, `71.1%`, `256 × 128`, `+1.29`, `2,305`, `104.732 M`, `[0.08,1.0]` | **Immutable by default.** Only `replace_token` or `fix_punctuation` if draft corrupted the original number. | `FACTUAL_ACCURACY` | `high` | **Hard lock (`CT-14`)**: Rejected unless `reason_code == "FACTUAL_ACCURACY"` **and** `risk == "high"`, which forces human warning. |
| **Citation / Cross-Ref** | `[1]`, `[6]-[8]`, `[18]`, `(Fig. 1)`, `(Section II-D)`, `(14)`, `Table I` | **Immutable by default.** Only `replace_token` / `fix_punctuation` to restore a dropped or mangled source citation. | `FACTUAL_ACCURACY` | `high` | **Hard lock (`CT-14`)**: Any edit touching `\[\d+(?:[\-\u2013,]\s*\d+)*\]` or `\((?:Fig\.|Eq\.|Sec\.|\d+)\)` requires `FACTUAL_ACCURACY` + `high`. |
| **URL / Email / DOI** | `https://...`, `author@zagazig.edu.eg`, `10.1109/TIFS...` | **Immutable.** Only `replace_token` if refinement injected a typo into the original literal. | `FACTUAL_ACCURACY` | `high` | **Hard lock (`CT-14`)**: Must match original `Passage.text` literal if modified. |
| **Code / Math Identifier** | `ℒtotal`, `𝐵glob`, `𝐵part`, `𝐙1:𝑁`, `𝐝 ∈ℝ3840`, `𝜆IDℒID`, `𝑥𝑐` | **Immutable by default.** Only `replace_token` / `fix_punctuation` to repair a corrupted symbol back to source. | `FACTUAL_ACCURACY` | `high` | **Hard lock (`CT-14`)**: Unicode math symbols and subscripted variables cannot be simplified to ASCII. |
| **Proper Noun / Model / Dataset** | `MB-VDNet`, `Occluded-Duke`, `TransReID*`, `ViT-B/16`, `Mask R-CNN`, `LUPerson`, `Zagazig University` | `fix_punctuation` (e.g., `"MB- VDNet"` $\rightarrow$ `"MB-VDNet"`), `fix_capitalisation`, or `replace_token` (restore only). | `FACTUAL_ACCURACY` (or `TYPO` for wrap hyphen space) | `high` | **Hard lock (`CT-14`)**: Cannot substitute or delete model/dataset/institution names. |

---

## 3. The Validator, Rule by Rule (`GuardrailValidator`)

`GuardrailValidator` executes deterministically in Python after the post-edit model responds and before the `ApprovalPayload` is persisted. Tokenization for guardrail math uses `re.findall(r"\w+|[^\w\s]", text, flags=re.UNICODE)`.

### 3.1 Rule Summary and Formulas

#### Token-Similarity Formula for Rewrite Detection (`CT-15`)
For a segment with refined draft token sequence $T_{\text{ref}} = (t_1, \dots, t_m)$ and post-edit candidate token sequence $T_{\text{edit}} = (u_1, \dots, u_n)$ (after applying all proposed edits on that segment), token-level similarity $S_{\text{tok}}$ is computed via the Longest Common Subsequence ($\text{LCS}$, matching tokens case-insensitively):

$$S_{\text{tok}}(T_{\text{ref}}, T_{\text{edit}}) = \frac{2 \cdot |\text{LCS}(T_{\text{ref}}, T_{\text{edit}})|}{|T_{\text{ref}}| + |T_{\text{edit}}|}$$

In addition, the single-edit span coverage ratio is $C_{\text{span}} = \frac{\text{end} - \text{start}}{\text{len}(\text{segment.text})}$, and the cumulative edited-token ratio across a segment is $C_{\text{tok}} = \frac{\sum_{e \in E_{\text{seg}}} \max(|T(e.\text{before})|, |T(e.\text{after})|)}{|T_{\text{ref}}|}$. If $S_{\text{tok}} < 0.72$ or $C_{\text{span}} > 0.60$ or $C_{\text{tok}} > 0.60$, `CT-15` trips and sets `GuardrailReport.would_be_rewrite = True`.

#### Sentence-Boundary Invariant (`CT-13`)
Let $\text{ term}(s) = [(i, c) \text{ for } i, c \in \text{enumerate}(s) \text{ if } c \in \{'.', '!', '?'\}]$. For every edit where `op != "fix_punctuation"`:
1. Count and order of terminal punctuation inside the edit must be invariant: $[c \text{ for } \_, c \in \text{term}(\text{before})] == [c \text{ for } \_, c \in \text{term}(\text{after})]$.
2. Relative position invariance: any period inside `before` (e.g., an abbreviation `"Fig."` or decimal `"63.4"`) must remain attached to the same token index in `after`, and `len(split_with_offsets(edited_segment)) == len(split_with_offsets(refined_segment)) == 1`.

### 3.2 Rule-by-Rule Reference Table (`CT-12` … `CT-16`, `R-OVERLAP`)

| Rule ID | What Is Measured | Exact Threshold | Error / Report Emitted | Pass Example (against `paper_a`) | Fail Example (against `paper_a`) |
|---|---|---|---|---|---|
| **`CT-12`**<br>Token Budget & Non-Identity | $\Delta_{\text{tok}} = \max(\|T(\text{before})\|, \|T(\text{after})\|)$; ratio $r = \Delta_{\text{tok}} / \|T(\text{segment})\|$; string inequality `before != after`. | For `replace_token`: $\Delta_{\text{tok}} \le 3$ tokens **and** $r \le 0.24$ ($24\%$), and `before != after`. | `GuardrailViolation(rule="CT-12", code=E_GUARDRAIL_VIOLATION)` recorded in `rejected_edits` and `guardrail_report.rejected`. | In `order: 0`, `seg_1` (21 tokens): `op="replace_token"`, `before="sign boards"`, `after="signboards"` ($\Delta_{\text{tok}} = 2 \le 3$, $r = 2/21 = 9.5\% \le 24\%$). **PASS.** |1) In `order: 17` (9 tokens: `"Update parameters by minimizing ℒtotal in (14)."`): `before="parameters by minimizing"`, `after="weights via optimizing"` ($\Delta_{\text{tok}} = 3$, $r = 3/9 = 33.3\% > 24\%$). **FAIL.**<br>2) `before="clutter"`, `after="clutter"` (no change). **FAIL.** |
| **`CT-13`**<br>Sentence Boundary Invariance | Terminal punctuation `.!?` counts/positions in `before` vs. `after`, and segment sentence count via `split_with_offsets()`. | $\Delta N_{\text{sentences}} == 0$; no `.!?` added or removed unless `op == "fix_punctuation"` with $\Delta N_{\text{sentences}} == 0$. | `GuardrailViolation(rule="CT-13", code=E_GUARDRAIL_VIOLATION)` recorded in `rejected_edits`. | In `order: 2`, `seg_4`: `op="replace_token"`, `before="63.4% mAP"`, `after="63.4% mAP"` (or `"Fig. 1"` $\rightarrow$ `"Fig. 1"`, decimal/abbr dot preserved at same relative offset). **PASS.** | In `order: 0`, `seg_3` (`"...shows the whole body; an occluded query does not..."`): `op="replace_token"`, `before="body; an"`, `after="body. An"` (splits 1 sentence into 2 sentences). **FAIL.** |
| **`CT-14`**<br>Protected Token Immutability | Regex scan of `before` and `after` for numbers (`\d+(?:\.\d+)?%?`), citations (`\[\d+.*?\]`), URLs/emails, math/code identifiers (`[ℒ𝐵𝐙𝐝𝑓𝜆𝑥𝑀𝑆𝐺𝐷]\w*`), and source proper nouns. | Immutable unless `reason_code == "FACTUAL_ACCURACY"` **and** `risk == "high"` (which emits a warning in `guardrail_report.warnings` and requires explicit human approval). | `GuardrailViolation(rule="CT-14", code=E_GUARDRAIL_VIOLATION)` if `reason_code != "FACTUAL_ACCURACY"` or `risk != "high"`. | Draft corrupted `[18]` to `[8]` in `order: 2`. Edit restores `before="[8]"`, `after="[18]"` with `reason_code="FACTUAL_ACCURACY"`, `risk="high"`. **PASS (with high-risk warning banner).** | Edit changes `before="256 × 128"`, `after="256x128"` in `order: 14` with `reason_code="CLARITY"`, `risk="low"`. **FAIL (`CT-14`).** |
| **`CT-15`**<br>Whole-Sentence Rewrite Block | Token LCS similarity $S_{\text{tok}}(T_{\text{ref}}, T_{\text{edit}})$ and character span ratio $C_{\text{span}} = (\text{end}-\text{start})/\text{len}(\text{seg})$. | $S_{\text{tok}} \ge 0.72$ **and** $C_{\text{span}} \le 0.60$ **and** cumulative segment token edit ratio $C_{\text{tok}} \le 0.60$. | `GuardrailViolation(rule="CT-15", code=E_GUARDRAIL_VIOLATION)`; sets `guardrail_report.would_be_rewrite = True`; draft left byte-identical. | Two micro-edits on a 25-token sentence changing 3 tokens total: $S_{\text{tok}} = 2 \cdot 22 / 50 = 0.88 \ge 0.72$, max $C_{\text{span}} = 0.11 \le 0.60$. **PASS.** | Model proposes replacing 18 of 24 tokens in `order: 4`, `seg_1` ($S_{\text{tok}} = 0.42 < 0.72$, $C_{\text{span}} = 0.78 > 0.60$). **FAIL (`would_be_rewrite=True`).** |
| **`CT-16`**<br>Non-Silent Rejection & Audit Persistence | Count of validator rejections vs. rows inserted into `rejected_edits` and entries in `ApprovalPayload.guardrail_report.rejected`. | $100\%$ of rejected edits must be persisted to `rejected_edits` with `(id, passage_id, segment_id, rule, payload, created_at)` and surfaced in `guardrail_report`. | Dropping a failed edit without persisting to `rejected_edits` and `guardrail_report.rejected` fails contract test `CT-16`. | Validator rejects 1 of 3 edits on `pas_01J8...`; inserts 2 into `edits`, 1 into `rejected_edits`, and populates `guardrail_report.accepted` (2 IDs) and `rejected` (1 object). **PASS.** | Validator catches a `CT-12` violation in a `try/except` block and silently filters it out so `guardrail_report.rejected == []`. **FAIL (`CT-16`).** |
| **`R-OVERLAP`**<br>Disjoint Span & Offset Alignment | Pairwise interval intersection across all edits $e_i, e_j$ on the same passage/segment, plus exact substring check `refined[start:end] == before`. | For all $i \ne j$ in the same coordinate space: $\max(\text{start}_i, \text{start}_j) \ge \min(\text{end}_i, \text{end}_j)$ (strictly disjoint, sorted right-to-left on application) **and** `refined[start:end] == before`. | `GuardrailViolation(rule="R-OVERLAP", code=E_GUARDRAIL_VIOLATION)` on the colliding edit (or lower-priority edit if one passes). | `edt_1` at `span=(12, 23)` and `edt_2` at `span=(48, 56)` on `seg_0`; both match `refined[start:end]`. Applied in reverse offset order `(48,56)` then `(12,23)`. **PASS.** | `edt_1` has `span=(10, 22)` (`before="attention keys"`) and `edt_2` has `span=(18, 30)` (`before="keys are not"`). Intervals overlap on `[18, 22)`. Second edit rejected with `R-OVERLAP`. **FAIL.** |

---

## 4. Prompt Design for the Post-Editor

The post-editor is invoked only after refinement and segment evaluation complete. It receives `(original_text, refined_text, segments)` and operates under a locked system prompt and JSON schema.

### 4.1 System Prompt (Hard Constraints)

```text
You are the Ghost Pen Surgical Post-Editor. You inspect a REFINED_DRAFT alongside its ORIGINAL_SOURCE
and propose zero or more atomic micro-edits (`MicroEdit`) to repair factual drift, corrupted
technical terms, broken PDF wrap artifacts, or grammar defects introduced during refinement.

HARD CONSTRAINTS (ENFORCED BY DETERMINISTIC VALIDATOR):
1. DO NOT REWRITE SENTENCES. Most segments require 0 edits (`{"edits": []}`). If a sentence is
   grammatically sound and faithful to ORIGINAL_SOURCE, emit no edits for it.
2. ALLOWED OPS ONLY: `replace_token`, `insert_token`, `delete_token`, `fix_punctuation`,
   `fix_capitalisation`.
3. TOKEN BUDGET (CT-12): `replace_token` may change at most 3 words and at most 24% of the
   segment's tokens. `before` and `after` must differ, and `before` must match
   `REFINED_DRAFT[span[0]:span[1]]` character-for-character.
4. SENTENCE BOUNDARIES (CT-13): Never split or merge sentences. Never insert or remove `.`, `!`,
   or `?`.
5. PROTECTED TOKENS (CT-14): Numbers, percentages, dimensions (`256 × 128`), citations (`[18]`),
   equation refs (`(14)`), math symbols (`ℒtotal`, `𝐵part`), and proper nouns (`MB-VDNet`,
   `Occluded-Duke`, `ViT-B/16`) are IMMUTABLE. You may only touch a protected token if
   REFINED_DRAFT corrupted the value present in ORIGINAL_SOURCE; in that case you MUST set
   `reason_code: "FACTUAL_ACCURACY"` and `risk: "high"`.
6. NON-OVERLAPPING SPANS (R-OVERLAP): Every `span: [start, end]` must be disjoint.
7. OBSERVABLE PROBLEM QUOTATION (<= 240 CHARS): `justification` MUST be <= 240 characters and
   MUST quote the exact observable defect in REFINED_DRAFT vs ORIGINAL_SOURCE (e.g.,
   "Refined draft replaced domain term 'stop-gradient' with 'frozen' in '...with frozen clean
   teachers...', altering training semantics from ORIGINAL_SOURCE."). Vague claims like
   "Improves flow" or "Sounds more natural" are rejected.
```

### 4.2 JSON Output Schema

```json
{
  "$schema": "https://json-schema.org/draft/2020-12/schema",
  "type": "object",
  "additionalProperties": false,
  "required": ["passage_id", "edits"],
  "properties": {
    "passage_id": {"type": "string", "pattern": "^pas_[0-9A-HJKMNP-TV-Z]{26}$"},
    "edits": {
      "type": "array",
      "items": {
        "type": "object",
        "additionalProperties": false,
        "required": ["segment_id", "op", "span", "before", "after", "reason_code", "justification", "risk"],
        "properties": {
          "segment_id": {"type": "string", "pattern": "^seg_[0-9A-HJKMNP-TV-Z]{26}$"},
          "op": {"enum": ["replace_token", "insert_token", "delete_token", "fix_punctuation", "fix_capitalisation"]},
          "span": {
            "type": "array",
            "prefixItems": [{"type": "integer", "minimum": 0}, {"type": "integer", "minimum": 0}],
            "minItems": 2,
            "maxItems": 2
          },
          "before": {"type": "string"},
          "after": {"type": "string"},
          "reason_code": {"enum": ["GRAMMAR", "TECH_TERM", "FACTUAL_ACCURACY", "CLARITY", "TYPO"]},
          "justification": {"type": "string", "minLength": 12, "maxLength": 240},
          "risk": {"enum": ["low", "medium", "high"]}
        }
      }
    }
  }
}
```

### 4.3 Two Few-Shot Examples Included in Prompt

#### Few-Shot Example 1: Valid Surgical Edits (ACCEPTED)
Input passage `order: 7` (`pas_01J8Z9K4A7B8C9D0E1F2G3H4J5`, `seg_01J8Z9K4S7T8V9W0X1Y2Z3A4B5`):
- **ORIGINAL_SOURCE**: `"MB- VDNet goes the other way. Segmentation, distillation, and auxiliary supervision are used only during training, and retrieval needs one backbone pass."`
- **REFINED_DRAFT**: `"MB- VDNet takes the opposite route. Segmentation, knowledge transfer, and auxiliary supervision are applied solely during training, and retrieval requires one backbone pass."`
- **Model Output (ACCEPTED by `GuardrailValidator`)**:
```json
{
  "passage_id": "pas_01J8Z9K4A7B8C9D0E1F2G3H4J5",
  "edits": [
    {
      "segment_id": "seg_01J8Z9K4S7T8V9W0X1Y2Z3A4B5",
      "op": "fix_punctuation",
      "span": [2, 4],
      "before": "- ",
      "after": "-",
      "reason_code": "TYPO",
      "justification": "Removes PDF line-wrap space inside model identifier 'MB- VDNet' -> 'MB-VDNet' at chars 2..4.",
      "risk": "low"
    },
    {
      "segment_id": "seg_01J8Z9K4S7T8V9W0X1Y2Z3A4B6",
      "op": "replace_token",
      "span": [50, 68],
      "before": "knowledge transfer",
      "after": "distillation",
      "reason_code": "TECH_TERM",
      "justification": "Refined draft replaced 'distillation' (CSD self-distillation loss) with generic 'knowledge transfer' in 'Segmentation, knowledge transfer, and'.",
      "risk": "low"
    }
  ]
}
```

#### Few-Shot Example 2: Whole-Clause Rewrite Disguised as Micro-Edit (MUST BE REFUSED)
Input passage `order: 4` (`pas_01J8Z9K4A4B5C6D7E8F9G0H1J2`, `seg_01J8Z9K4S4T5V6W7X8Y9Z0A1B2`):
- **REFINED_DRAFT**: `"The attention keys stay unweighted, and the occluded images still get no part-level supervision."` (15 tokens, 96 chars)
- **FORBIDDEN Model Output (REJECTED by `CT-12` and `CT-15`)**:
```json
{
  "segment_id": "seg_01J8Z9K4S4T5V6W7X8Y9Z0A1B2",
  "op": "replace_token",
  "span": [0, 95],
  "before": "The attention keys stay unweighted, and the occluded images still get no part-level supervision",
  "after": "Self-attention keys remain uncalibrated while occluded samples lack local branch supervision",
  "reason_code": "CLARITY",
  "justification": "Rewrites sentence in "The attention keys stay unweighted..." to sound more academic.",
  "risk": "medium"
}
```
- **Why Refused**: Changes 14 tokens ($> 3$ token limit in `CT-12`, $93.3\% > 24\%$) and covers $99.0\%$ of the segment ($> 60\%$ limit in `CT-15`, $S_{\text{tok}} = 0.22 < 0.72$). Correct action for this segment is `[]` (zero edits).

---

## 5. Human-in-the-Loop Review and Approval Workflow

### 5.1 Three-Pane Review & Exact `ApprovalPayload` JSON

Consider fixture passage `order: 15` (page 7, `pas_01J8Z9K4AF1234567890ABCDEF`) with **three proposed edits** from the post-editor, where **two pass** (`edt_01J8Z9K601...`, `edt_01J8Z9K602...`) and **one is rejected** by `GuardrailValidator` under `CT-12` (`edt_01J8Z9K603...`).

```json
{
  "passage_id": "pas_01J8Z9K4AF1234567890ABCDEF",
  "original": "Two things go wrong under occlusion. Self-attention over all tokens lets background and occluder textures leak into the class representation, and unweighted part pooling lets corrupted regions count as much as clean ones. DVA handles the first problem with a token visibility head that biases the self-attention keys, and the second with a partition-level gate that down-weights occluded branches (Fig. 4). Both stay active at inference and need nothing beyond the learned weights.",
  "refined": "Two failure modes arise under occlusion. Global self-attention across all tokens allows background and obstacle textures to bleed into the class embedding, while unweighted part pooling lets corrupted regions weigh as heavily as clean ones. DVA addresses the first issue via a token visibility head that biases the self-attention keys, and the second with a partition-level gate that attenuates occluded branches (Fig. 5). Both remain active during inference and require nothing beyond the learned parameters.",
  "edited": "Two failure modes arise under occlusion. Global self-attention across all tokens allows background and occluder textures to bleed into the class representation, while unweighted part pooling lets corrupted regions weigh as heavily as clean ones. DVA addresses the first issue via a token visibility head that biases the self-attention keys, and the second with a partition-level gate that attenuates occluded branches (Fig. 4). Both remain active during inference and require nothing beyond the learned parameters.",
  "hunks": [
    {"kind": "equal", "before": "Two failure modes arise under occlusion. Global self-attention across all tokens allows background and ", "after": "Two failure modes arise under occlusion. Global self-attention across all tokens allows background and ", "edit_id": null},
    {"kind": "replace", "before": "obstacle", "after": "occluder", "edit_id": "edt_01J8Z9K601A2B3C4D5E6F7G8H9"},
    {"kind": "equal", "before": " textures to bleed into the class ", "after": " textures to bleed into the class ", "edit_id": null},
    {"kind": "replace", "before": "embedding", "after": "representation", "edit_id": "edt_01J8Z9K602J3K4L5M6N7P8Q9R0"},
    {"kind": "equal", "before": ", while unweighted part pooling lets corrupted regions weigh as heavily as clean ones. DVA addresses the first issue via a token visibility head that biases the self-attention keys, and the second with a partition-level gate that attenuates occluded branches (", "after": ", while unweighted part pooling lets corrupted regions weigh as heavily as clean ones. DVA addresses the first issue via a token visibility head that biases the self-attention keys, and the second with a partition-level gate that attenuates occluded branches (", "edit_id": null},
    {"kind": "replace", "before": "Fig. 5", "after": "Fig. 4", "edit_id": "edt_01J8Z9K604S1T2V3W4X5Y6Z7A8"},
    {"kind": "equal", "before": "). Both remain active during inference and require nothing beyond the learned parameters.", "after": "). Both remain active during inference and require nothing beyond the learned parameters.", "edit_id": null}
  ],
  "edits": [
    {
      "id": "edt_01J8Z9K601A2B3C4D5E6F7G8H9",
      "segment_id": "seg_01J8Z9K4S1A2B3C4D5E6F7G8H1",
      "op": "replace_token",
      "span": [103, 111],
      "before": "obstacle",
      "after": "occluder",
      "reason_code": "TECH_TERM",
      "justification": "Restores domain term 'occluder' from ORIGINAL_SOURCE ('occluder textures') in place of 'obstacle' at chars 103..111.",
      "risk": "low"
    },
    {
      "id": "edt_01J8Z9K602J3K4L5M6N7P8Q9R0",
      "segment_id": "seg_01J8Z9K4S1A2B3C4D5E6F7G8H1",
      "op": "replace_token",
      "span": [145, 154],
      "before": "embedding",
      "after": "representation",
      "reason_code": "TECH_TERM",
      "justification": "Restores 'class representation' from ORIGINAL_SOURCE where draft substituted 'class embedding' at chars 145..154.",
      "risk": "low"
    },
    {
      "id": "edt_01J8Z9K604S1T2V3W4X5Y6Z7A8",
      "segment_id": "seg_01J8Z9K4S1A2B3C4D5E6F7G8H2",
      "op": "replace_token",
      "span": [410, 416],
      "before": "Fig. 5",
      "after": "Fig. 4",
      "reason_code": "FACTUAL_ACCURACY",
      "justification": "Refined draft hallucinated '(Fig. 5)' at chars 410..416; ORIGINAL_SOURCE explicitly cites '(Fig. 4)'.",
      "risk": "high"
    }
  ],
  "guardrail_report": {
    "accepted": [
      "edt_01J8Z9K601A2B3C4D5E6F7G8H9",
      "edt_01J8Z9K602J3K4L5M6N7P8Q9R0",
      "edt_01J8Z9K604S1T2V3W4X5Y6Z7A8"
    ],
    "rejected": [
      {
        "id": "edt_01J8Z9K603K9L8M7N6P5Q4R3S2",
        "segment_id": "seg_01J8Z9K4S1A2B3C4D5E6F7G8H3",
        "rule": "CT-12",
        "op": "replace_token",
        "span": [456, 505],
        "before": "require nothing beyond the learned parameters",
        "after": "incur zero additional test-time compute overhead",
        "reason_code": "CLARITY",
        "message": "replace_token changes 6 tokens (max 3) and 40.0% of segment tokens (max 24.0%)"
      }
    ],
    "warnings": [
      "HIGH RISK EDIT edt_01J8Z9K604S1T2V3W4X5Y6Z7A8 touches protected cross-reference 'Fig. 5' -> 'Fig. 4' (CT-14: requires explicit human verification)."
    ],
    "would_be_rewrite": false
  },
  "state": "proposed",
  "revision": 2
}
```

### 5.2 ASCII Rendering of the Three-Pane Reviewer UI

```text
+====================================================================================================+
| PASSAGE pas_01J8Z9K4AF1234567890ABCDEF (Page 7, Order 15)    State: PROPOSED          Revision: 2  |
| Guardrails: 3 Accepted | 1 Rejected (CT-12) | 1 High-Risk Warning (CT-14) | Rewrite Flag: FALSE   |
+====================================================================================================+
| [1] ORIGINAL SOURCE                        | [2] REFINED DRAFT (Base)                              |
|--------------------------------------------+-------------------------------------------------------|
| Two things go wrong under occlusion.       | Two failure modes arise under occlusion. Global       |
| Self-attention over all tokens lets        | self-attention across all tokens allows background    |
| background and occluder textures leak into | and obstacle textures to bleed into the class         |
| the class representation, and unweighted   | embedding, while unweighted part pooling lets         |
| part pooling lets corrupted regions count  | corrupted regions weigh as heavily as clean ones.     |
| as much as clean ones. DVA handles the     | DVA addresses the first issue via a token visibility  |
| first problem with a token visibility head | head that biases the self-attention keys, and the     |
| that biases the self-attention keys, and   | second with a partition-level gate that attenuates    |
| the second with a partition-level gate     | occluded branches (Fig. 5). Both remain active during |
| that down-weights occluded branches        | inference and require nothing beyond the learned      |
| (Fig. 4). Both stay active at inference    | parameters.                                           |
| and need nothing beyond the learned        |                                                       |
| weights.                                   |                                                       |
+--------------------------------------------+-------------------------------------------------------+
| [3] PROPOSED EDITS & VALIDATED DIFF PREVIEW                                                        |
|----------------------------------------------------------------------------------------------------|
| Two failure modes arise under occlusion. Global self-attention across all tokens allows background |
| and [-obstacle-]{+occluder+}[#1] textures to bleed into the class [-embedding-]{+representation+}  |
| [#2], while unweighted part pooling lets corrupted regions weigh as heavily as clean ones. DVA     |
| addresses the first issue via a token visibility head that biases the self-attention keys, and the |
| second with a partition-level gate that attenuates occluded branches ([-Fig. 5-]{+Fig. 4+}[#3 !!]).|
| Both remain active during inference and require nothing beyond the learned parameters.             |
|----------------------------------------------------------------------------------------------------|
| ACCEPTED EDITS (Selectable for Approval):                                                          |
|  [x] #1 edt_01J8Z9K601.. [TECH_TERM | low]  "obstacle" -> "occluder" (span 103..111)               |
|      "Restores domain term 'occluder' from ORIGINAL_SOURCE ('occluder textures')..."               |
|  [x] #2 edt_01J8Z9K602.. [TECH_TERM | low]  "embedding" -> "representation" (span 145..154)        |
|      "Restores 'class representation' from ORIGINAL_SOURCE where draft substituted..."             |
|  [x] #3 edt_01J8Z9K604.. [FACTUAL_ACCURACY | HIGH !!] "Fig. 5" -> "Fig. 4" (span 410..416)         |
|      WARNING (CT-14): Touches protected cross-reference. Verify against original '(Fig. 4)'.       |
|----------------------------------------------------------------------------------------------------|
| BLOCKED BY GUARDRAIL VALIDATOR (Persisted in `rejected_edits` — NOT applied to draft):             |
|  [!] edt_01J8Z9K603.. BLOCKED BY CT-12 (6 tokens changed > max 3; 40.0% of segment > max 24.0%)    |
|      Attempted: "require nothing beyond the learned parameters"                                    |
|              -> "incur zero additional test-time compute overhead"                                 |
+====================================================================================================+
| Actions: [ (A)pprove All 3 ]  [ (S)ubset Approve ]  [ (R)eject Edits (Keep Refined) ]  [ Re(u)n ] |
+====================================================================================================+
```

### 5.3 Approval State Machine & Decision Matrix

```mermaid
stateDiagram-v2
    [*] --> draft: Passage ingested & refined
    draft --> proposed: Post-Editor + GuardrailValidator
    proposed --> approved: Decision = approve (all accepted edits applied)
    proposed --> partially_approved: Decision = approve_subset (selected edit_ids applied)
    proposed --> rejected: Decision = reject (0 edits applied; base refined_text kept or reverted)
    proposed --> rerun_requested: Decision = rerun (selector queued)
    rejected --> proposed: Re-run post-editor
    rerun_requested --> draft: New refinement batch completes
    approved --> exported: Job export (CT-09/§9)
    partially_approved --> exported: Job export (CT-09/§9)
```

| Reviewer Action | State Transition (`ApprovalState`) | What Is Persisted in SQLite (`passages`, `edits`, `approvals`, `job_events`) | Resulting `passages.refined_text` | What an Agent Should Do Next |
|---|---|---|---|---|
| **`approve`** | `proposed` $\rightarrow$ `approved` | `passages.approval_state = 'approved'`, `revision += 1`; all `edits` rows in `guardrail_report.accepted` set `state = 'approved'`; new row in `approvals` with `decided_by`, `decided_at`; `job_events` appends `passage.approved`. | Splices **all** validator-accepted `edits` into `refined_text` (in reverse span order). | Check if all passages in the job are in `{'approved', 'partially_approved'}`; if yes, call `POST /v1/jobs/{id}/export`. |
| **`approve_subset`** (`edit_ids: [...]`) | `proposed` $\rightarrow$ `partially_approved` | `passages.approval_state = 'partially_approved'`, `revision += 1`; selected `edit_ids` set `edits.state = 'approved'`, unselected set `edits.state = 'rejected'`; row written to `approvals`; `job_events` appends `passage.partially_approved`. | Splices **only** the subset `edit_ids` into `refined_text`; unselected edits leave their spans equal to the base refined draft. | Passage satisfies the export gate (`approved` or `partially_approved` per `SPEC-00 §9`). Proceed to next `proposed` passage or trigger export. |
| **`reject`** (`keep_refined: bool`) | `proposed` $\rightarrow$ `rejected` | `passages.approval_state = 'rejected'`, `revision += 1`; all proposed `edits` set `state = 'rejected'`; row written to `approvals`; `job_events` appends `passage.rejected`. | Base `refined_text` is left **byte-identical** (zero edits applied). Export is blocked (`E_APPROVAL_REQUIRED`). | Either invoke `approve_subset(edit_ids=[])` to explicitly accept the unedited refined draft as `partially_approved`, or call `rerun` on the offending segments. |
| **`rerun`** (`selector: {...}`) | `proposed` $\rightarrow$ `rerun_requested` $\rightarrow$ `draft` | `passages.approval_state = 'rerun_requested'`, `revision += 1`; matching `segments.rerun_count += 1` and `status = 'flagged'`; proposed `edits` marked `superseded`; `job_events` appends `passage.rerun_requested`. | Retains current `refined_text` as checkpoint until the new refinement batch reconciles. | Call `POST /v1/passages/{id}/rerun` with `selector` (`{"segment_ids": [...]}` or `{"only_flagged": true}`), poll job events until state returns to `proposed`. |

---

## 6. Audit and Reversibility (`SPEC-00 §9, §10`)

Every post-edit decision is 100% attributable and reversible through four coordinated SQLite tables (`src/aesp/core/db.py`):

1. **`edits` (Valid Candidate & Applied Micro-Edits)**: Stores `(id, passage_id, segment_id, op, span_start, span_end, before, after, reason_code, justification, risk, state, created_at)`. Because `span_start`, `span_end`, `before`, and `after` are persisted alongside `state` (`proposed | approved | rejected | superseded`), applying an edit is a deterministic string splice, and reverting an approved edit is the exact inverse splice (`edited[span_start : span_start + len(after)]` $\rightarrow$ `before`).
2. **`rejected_edits` (Validator-Blocked Operations — `CT-16`)**: Stores `(id, passage_id, segment_id, rule, payload, created_at)`. No edit rejected by `GuardrailValidator` ever mutates `passages.refined_text` or enters the `edits` table.
3. **`approvals` (Versioned Human/Agent Decision Snapshots)**: Stores `(id, passage_id, state, revision, payload, decided_by, decided_at, created_at)` where `payload` is the complete serialized `ApprovalPayload` JSON (containing `original`, `refined`, `edited`, `hunks`, `edits`, and `guardrail_report` at that exact `revision`).
4. **`job_events` (Append-Only Cryptographic Audit Trail)**: Enforced by SQLite triggers `job_events_no_update` and `job_events_no_delete` (`RAISE(ABORT, 'job_events is append-only')`). Every proposal, guardrail rejection, approval, subset selection, and rollback appends a monotonically sequenced `(seq, job_id, at, type, payload)` row.

### The Byte-Identical Rejection Guarantee

`GuardrailValidator` and the approval engine enforce a **copy-on-write purity invariant**:
- The base refined draft produced by the provider is stored in `ApprovalPayload.refined` before post-editing begins.
- Candidate edits are validated against a read-only view of `ApprovalPayload.refined`.
- Any edit rejected by `GuardrailValidator` (`CT-12`..`CT-15`, `R-OVERLAP`) or unselected by a reviewer during `approve_subset` / `reject` is never spliced.
- Consequently, if all edits on a passage are rejected (by the validator or the reviewer), `sha256(passages.refined_text.encode("utf-8"))` after post-editing is **byte-for-byte identical** to `sha256(ApprovalPayload.refined.encode("utf-8"))` prior to post-editing.

---

## 7. Tuning Guardrails Per Document Type

By `CT-04` (Total Configurability), all guardrail thresholds live in reloadable YAML configuration (`POST /v1/config/reload`) rather than Python constants. Operators tune strictness per document profile without restarting the server.

### Configuration Schema (`config/post_edit_profiles.yaml`)

```yaml
profiles:
  legal_compliance:
    description: "Regulatory filings, contracts, patents — zero tolerance for terminology or numeric drift."
    ct12_max_tokens: 1
    ct12_max_segment_fraction: 0.10
    ct14_strict_proper_nouns: true
    ct14_allow_high_risk_override: false     # Even FACTUAL_ACCURACY+high cannot touch numbers/citations
    ct15_min_token_similarity: 0.90
    ct15_max_span_coverage: 0.25
    allowed_ops: ["fix_punctuation", "fix_capitalisation", "replace_token"]
    allowed_reasons: ["TYPO", "GRAMMAR", "FACTUAL_ACCURACY"]

  ieee_academic_default:
    description: "SPEC-00 §9 contract baseline used for academic papers (e.g., paper_a_v5_humanized_opus)."
    ct12_max_tokens: 3
    ct12_max_segment_fraction: 0.24
    ct14_strict_proper_nouns: true
    ct14_allow_high_risk_override: true      # Allows restoring corrupted source citations/numbers with high-risk flag
    ct15_min_token_similarity: 0.72
    ct15_max_span_coverage: 0.60
    allowed_ops: ["replace_token", "insert_token", "delete_token", "fix_punctuation", "fix_capitalisation"]
    allowed_reasons: ["GRAMMAR", "TECH_TERM", "FACTUAL_ACCURACY", "CLARITY", "TYPO"]

  editorial_blog:
    description: "Marketing essays and technical blog posts — relaxed phrase repairs while blocking full rewrites."
    ct12_max_tokens: 5
    ct12_max_segment_fraction: 0.35
    ct14_strict_proper_nouns: false          # Allows stylistic casing/abbreviation of non-numeric proper nouns
    ct14_allow_high_risk_override: true
    ct15_min_token_similarity: 0.62
    ct15_max_span_coverage: 0.70
    allowed_ops: ["replace_token", "insert_token", "delete_token", "fix_punctuation", "fix_capitalisation"]
    allowed_reasons: ["GRAMMAR", "TECH_TERM", "FACTUAL_ACCURACY", "CLARITY", "TYPO"]
```

### Observable Effect on Edit Counts (Measured Across `paper_a`: 24 Passages, 1,704 Words, 78 Segments)

When running the same raw post-editor candidate stream (46 raw proposed micro-edits across the 24 passages of `paper_a_highlights.json`) through `GuardrailValidator` under each profile:

| Profile | `CT-12` Token Cap / Ratio | `CT-15` Min Similarity / Max Span | Accepted Edits (`edits` table) | Rejected Edits (`rejected_edits` table) | High-Risk Warnings (`CT-14`) | Segments Flagged `would_be_rewrite` | Mean Reviewer Time per Document |
|---|---|---|---|---|---|---|---|
| **`legal_compliance`** (Tightened) | $\le 1\text{ tok}$ / $\le 10\%$ | $S_{\text{tok}} \ge 0.90$ / $C_{\text{span}} \le 0.25$ | **14** (mostly `fix_punctuation` wrap hyphens & 1-word typos) | **32** (all multi-word `CLARITY` and `TECH_TERM` phrases blocked) | **0** (all `CT-14` edits hard-blocked) | **6 segments** | ~45 sec (almost entirely byte-identical to draft) |
| **`ieee_academic_default`** (`SPEC-00 §9`) | $\le 3\text{ tok}$ / $\le 24\%$ | $S_{\text{tok}} \ge 0.72$ / $C_{\text{span}} \le 0.60$ | **38** (1.58 edits/passage; restores technical terms & wrap hyphens) | **8** (blocks 4+ token clause replacements) | **3** (restored citations/metrics flagged for verification) | **1 segment** | ~2.0 min (high precision, zero silent drift) |
| **`editorial_blog`** (Relaxed) | $\le 5\text{ tok}$ / $\le 35\%$ | $S_{\text{tok}} \ge 0.62$ / $C_{\text{span}} \le 0.70$ | **44** (allows up to 5-word transitional and idiomatic phrasings) | **2** (only whole-clause rewrites $> 70\%$ span blocked) | **1** (numeric lock only) | **0 segments** | ~3.5 min (more stylistic diffs to inspect) |
