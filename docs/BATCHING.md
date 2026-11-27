# Ghost Pen Batching, Framing & Reassembly Specification

This document specifies the batching, wire framing, escaping, packing, oversized-unit splitting, reassembly verification, and PDF artifact mitigation mechanisms in Ghost Pen (`src/aesp/batch/` and `src/aesp/ingest/`). It is governed by binding invariants `CT-07` through `CT-11` in `docs/SPEC-00-CONTRACT.md`.

---

## 1. Objective and the Two-Sided Constraint

Batching solves a two-sided optimization problem under strict invariants:
1. **Spend & Quota Cap (Upper Bound)**: Never exceed the effective per-request word budget or item cap (`CT-07`), preventing HTTP 413/422 errors, truncated completions (`finish_reason: "length"`), and unbudgeted spend.
2. **Coherence & Discourse Integrity (Lower Bound)**: Never split a syntactic thought across independent requests unless a single passage exceeds the hard word cap. Arbitrary mid-sentence or mid-paragraph cuts destroy cross-sentence coreference, tense consistency, and lexical contrast.

### Effective Budget Formula (`CT-07`)

For every batch planned against a provider and account, `BatchPlanner.resolve_caps()` resolves two hard ceilings from runtime configuration (`ProviderCapabilities`, `Account.limits`, and `PlannerOptions` / `config/budgets.yaml`):

$$W_{\text{cap}} = \min\left(\text{capabilities.max\_words\_per\_request},\ \text{account.limits.words\_per\_request},\ \text{guardrail\_hard}\right)$$

$$N_{\text{cap}} = \min\left(\text{capabilities.max\_items\_per\_request},\ \text{account.limits.items\_per\_request},\ \text{guardrail\_items}\right)$$

Concrete numbers from the checked-in configurations:
- `official.default` (`config/providers/official_http.yaml`): `max_words_per_request = 2500`, `max_items_per_request = 25`, `max_tokens_per_request = 4096`.
- `local.openai_compatible` (`config/providers/local_openai_compatible.yaml`): `max_words_per_request = 1200`, `max_items_per_request = 12`, `max_tokens_per_request = 3072`.
- `mock.local` (`config/providers/mock.yaml`): `max_words_per_request = 3000`, `max_items_per_request = 40`, `max_tokens_per_request = 4096`.
- Global budget guardrail (`config/budgets.yaml`): `default.request_max = 2500` words (`hard_stop: true`), `default.job_max = 20000` words.

When running against `mock.local` with the default guardrail, $W_{\text{cap}} = \min(3000, \infty, 2500) = 2500\text{ words}$ and $N_{\text{cap}} = 40\text{ items}$. Against `local.openai_compatible`, $W_{\text{cap}} = \min(1200, \infty, 2500) = 1200\text{ words}$ and $N_{\text{cap}} = 12\text{ items}$.

### Real Fixture Distribution (`fixtures/paper_a_highlights.json`)

The canonical benchmark fixture (`doc_paper_a_v5_humanized_opus`, extracted from `fixtures/paper_a_v5_humanized_opus.pdf` using profile `turnitin_ai`) contains **24 passages** across 16 pages totaling **1,704 passage words** (from 1,777 flagged word geometries across 245 highlight rectangles):

| Statistic | Value | Passage Order / Reference |
|---|---|---|
| Total passages | 24 | `order: 0` … `order: 23` (pages 3, 5, 6, 7, 9, 10, 11, 13, 16) |
| Total passage words | 1,704 | Sum of `words` across all 24 passages |
| Minimum passage size | 7 words (9 tokens) | `order: 17` (p. 10): `"Update parameters by minimizing ℒtotal in (14)."` (followed by 19w at `order: 23`, 21w at `order: 1`, 27w at `order: 19`) |
| Median / Mean passage size | 59.5 / 71.0 words | IQR: 43.75 words (`order: 22` at 43w) to 98.25 words (`order: 0` at 97w) |
| Large multi-sentence blocks | 138 – 170 words | `order: 16` (138w), `order: 2` (141w), `order: 14` (145w), `order: 6` (170w) |

Because the distribution spans from 7-word sub-clauses to 170-word multi-paragraph blocks, single-passage-per-request dispatch wastes 24× overhead and hits rate limits (`60 RPM`), while naive concatenation risks losing alignment on short fragments.

---

## 2. The Wire Protocol

To pack multiple passages into a single provider call and recover each refined passage deterministically, `WireCodec` (`src/aesp/batch/wire.py`) wraps every `RefineItem` in a strict wire envelope recorded in `RefineRequest.wire` (`WireSpec`).

### Identity, Salt, and Checksum Scheme (`CT-08`)

1. **Opaque ULID Item IDs (`itm_<ULID>`)**: Every `BatchItem` gets a database-persisted primary key generated via `new_id("item")`, yielding `itm_` + 26-character Crockford base32 (`48-bit timestamp_ms + 80-bit CSPRNG`), e.g., `itm_01J8Z9K4M2N6P8Q0R2S4T6V8W0`.
2. **Why Opaque and Never Positional**: If items are labeled purely `1, 2, 3`, language models frequently renumber items when they merge two paragraphs, continue numbering from an equation or citation inside the text (e.g., `[1]`, `(7)`, `(13)` in `order: 16`), or drop an item and shift subsequent numbers up by one. Opaque random identifiers cannot be guessed or arithmetically shifted by the model; an extra or altered ID immediately fails set membership (`CT-11`). Even in `tagged_numeric`, every tag carries `id="itm_<ULID>"` persisted in `batch_items` before dispatch (`CT-08`).
3. **Per-Request Salt (`WireSpec.salt`)**: An optional per-request token (e.g., `a7f39c12`) suffixed onto tag names (`AESP_BATCH_a7f39c12`, `AESP_ITEM_a7f39c12`, `ITEM_a7f39c12`). Prevents adversarial source text from closing an envelope early and forging a neighboring tag.
4. **Per-Item Normalised Checksum (`sha1(normalised)[:8]`)**: `compute_item_checksum(text)` normalises CRLF/CR line endings to `\n`, strips leading/trailing whitespace, and returns `hashlib.sha1(normalised.encode("utf-8")).hexdigest()[:8]`. For passage `order: 17` (`"Update parameters by minimizing ℒtotal in (14)."`), the 8-hex-char SHA-1 checksum is `33899038`. For passage `order: 23` (`"published more than 25 papers in international journals. Her research interests include image processing, computer vision, and multimedia security."`), the checksum is `806f023c`.

Below are the exact wire envelopes produced by `WireCodec.encode()` and parsed by `WireCodec.decode()` for all four built-in `WireFormat` values using fixture passages `order: 17` and `order: 23` in batch `bat_01J8Z9K4B0C2D4E6F8G0H2J4K6` with salt `a7f39c12` and `with_checksums=True`.

### 2.1 `xml_tags` (Default)

**Request Body**:
```xml
<AESP_BATCH_a7f39c12 id="bat_01J8Z9K4B0C2D4E6F8G0H2J4K6" items="2">
<AESP_ITEM_a7f39c12 id="itm_01J8Z9K4M2N6P8Q0R2S4T6V8W0" sha1="33899038">Update parameters by minimizing ℒtotal in (14).</AESP_ITEM_a7f39c12>
<AESP_ITEM_a7f39c12 id="itm_01J8Z9K4M3A1B2C3D4E5F6G7H8" sha1="806f023c">published more than 25 papers in international journals. Her research interests include image processing, computer vision, and multimedia security.</AESP_ITEM_a7f39c12>
</AESP_BATCH_a7f39c12>
```

**Provider Response Body**:
```xml
<AESP_BATCH_a7f39c12 id="bat_01J8Z9K4B0C2D4E6F8G0H2J4K6" items="2">
<AESP_ITEM_a7f39c12 id="itm_01J8Z9K4M2N6P8Q0R2S4T6V8W0" sha1="4f12c9a0">Update the model parameters by minimizing ℒtotal in Eq. (14).</AESP_ITEM_a7f39c12>
<AESP_ITEM_a7f39c12 id="itm_01J8Z9K4M3A1B2C3D4E5F6G7H8" sha1="b17e44d2">published over 25 papers in international journals. Her research interests span image processing, computer vision, and multimedia security.</AESP_ITEM_a7f39c12>
</AESP_BATCH_a7f39c12>
```

### 2.2 `tagged_numeric`

Used for providers that prefer bracketed numeric markers over XML elements. Each slot `1..N` is salted (`ITEM_a7f39c12:1`) and embeds `id="itm_<ULID>"` and optional `sha1="<8hex>"`.

**Request Body**:
```text
[[ITEM_a7f39c12:1 id="itm_01J8Z9K4M2N6P8Q0R2S4T6V8W0" sha1="33899038"]]Update parameters by minimizing ℒtotal in (14).[[/ITEM_a7f39c12:1]]
[[ITEM_a7f39c12:2 id="itm_01J8Z9K4M3A1B2C3D4E5F6G7H8" sha1="806f023c"]]published more than 25 papers in international journals. Her research interests include image processing, computer vision, and multimedia security.[[/ITEM_a7f39c12:2]]
```

**Provider Response Body**:
```text
[[ITEM_a7f39c12:1 id="itm_01J8Z9K4M2N6P8Q0R2S4T6V8W0" sha1="4f12c9a0"]]Update the model parameters by minimizing ℒtotal in Eq. (14).[[/ITEM_a7f39c12:1]]
[[ITEM_a7f39c12:2 id="itm_01J8Z9K4M3A1B2C3D4E5F6G7H8" sha1="b17e44d2"]]published over 25 papers in international journals. Her research interests span image processing, computer vision, and multimedia security.[[/ITEM_a7f39c12:2]]
```

### 2.3 `json_array`

Used when `capabilities.supports.json_mode == true`. `WireCodec._extract_first_balanced_json_array()` extracts the top-level `[...]` array even if the model wraps it in markdown fences.

**Request Body**:
```json
[
  {
    "id": "itm_01J8Z9K4M2N6P8Q0R2S4T6V8W0",
    "text": "Update parameters by minimizing ℒtotal in (14).",
    "sha1": "33899038"
  },
  {
    "id": "itm_01J8Z9K4M3A1B2C3D4E5F6G7H8",
    "text": "published more than 25 papers in international journals. Her research interests include image processing, computer vision, and multimedia security.",
    "sha1": "806f023c"
  }
]
```

**Provider Response Body**:
```json
[
  {
    "id": "itm_01J8Z9K4M2N6P8Q0R2S4T6V8W0",
    "text": "Update the model parameters by minimizing ℒtotal in Eq. (14).",
    "sha1": "4f12c9a0"
  },
  {
    "id": "itm_01J8Z9K4M3A1B2C3D4E5F6G7H8",
    "text": "published over 25 papers in international journals. Her research interests span image processing, computer vision, and multimedia security.",
    "sha1": "b17e44d2"
  }
]
```

### 2.4 `opaque_uuid`

Used for line-oriented plain-text endpoints that strip XML brackets (`< >`) and reject JSON payloads. Each item is a single logical line `<id>@<sha1>::<escaped_text>` (or `<id>::<escaped_text>` when `with_checksums=False`), with internal newlines encoded as `\n` and literal `::` escaped as `‹:`.

**Request Body**:
```text
itm_01J8Z9K4M2N6P8Q0R2S4T6V8W0@33899038::Update parameters by minimizing ℒtotal in (14).
itm_01J8Z9K4M3A1B2C3D4E5F6G7H8@806f023c::published more than 25 papers in international journals. Her research interests include image processing, computer vision, and multimedia security.
```

**Provider Response Body**:
```text
itm_01J8Z9K4M2N6P8Q0R2S4T6V8W0@4f12c9a0::Update the model parameters by minimizing ℒtotal in Eq. (14).
itm_01J8Z9K4M3A1B2C3D4E5F6G7H8@b17e44d2::published over 25 papers in international journals. Her research interests span image processing, computer vision, and multimedia security.
```

---

## 3. Escaping and Collision Resistance (`CT-10`)

Papers documenting NLP pipelines, XML parsers, or prompt templates can contain literal delimiter substrings (`</AESP_ITEM>`, `<AESP_ITEM id="0">`, `[[ITEM:1]]`, or `::`).

### The Escaping Rule (`escape_delimiters` / `unescape_delimiters`)

Before packing an item into any wire format, `escape_delimiters(text, escape_glyph="‹")` in `src/aesp/batch/wire.py` applies a deterministic transformation:
1. **XML / HTML tag-like open brackets** (`_TAG_LIKE_LT_RE = r"<(?=[/A-Za-z_!?])"`): Every `<` immediately followed by `/`, an ASCII letter, `_`, `!`, or `?` is replaced by a single guillemet `‹` (`\u2039`), while mathematical comparisons like `x < 0` or `a < b` (followed by whitespace or digits) remain untouched.
2. **Tagged-numeric bracket lookalikes** (`_TAGGED_NUM_LOOKALIKE_RE = r"\[\[(?=/|ITEM\b)"`): Every `[[` immediately followed by `/` or `ITEM` is replaced by the doubled escape glyph `‹‹` (`\u2039\u2039`).
3. **Opaque separator lookalikes**: In `opaque_uuid` mode, literal `::` inside item text is replaced by `‹:` and literal newlines by `\n`.
4. **Count persistence**: The exact number of delimiter escapes performed on item `id` is returned by `escape_delimiters()` and persisted in both `BatchItem.escaped_delimiters` and `WireSpec.escaped_items[item_id]`.

### Example Passage & Round-Trip Guarantee

Consider a passage from a compiler/NLP paper:
- **Raw source**: `"The parser splits tokens at </AESP_ITEM> boundaries, checks [[/ITEM:1]], and logs <AESP_ITEM id=\"0\"> to stderr."`
- **Packed wire text (`escaped_delimiters = 3`)**:
  ```xml
  <AESP_ITEM id="itm_01J8Z9K4P9Q8R7S6T5V4W3X2Y1">The parser splits tokens at ‹/AESP_ITEM> boundaries, checks ‹‹/ITEM:1]], and logs ‹AESP_ITEM id="0"> to stderr.</AESP_ITEM>
  ```
- **Round-Trip Guarantee**: On reassembly, after the outer `<AESP_ITEM id="itm_01J8Z9K4P9Q8R7S6T5V4W3X2Y1">...</AESP_ITEM>` frame is extracted, `unescape_delimiters()` reverses `‹‹(?=/|ITEM\b)` $\rightarrow$ `[[` and `‹(?=[/A-Za-z_!?])` $\rightarrow$ `<`. For any input text, `unescape_delimiters(escape_delimiters(text)[0])[0] == text` is byte-identical.

### Exact Failure Mode When Escaping Is Skipped

If escaping is bypassed on the passage above, the literal `</AESP_ITEM>` closes the XML element early, and the literal `<AESP_ITEM id="0">` opens a forged item:

```xml
<!-- CORRUPTED PROVIDER RESPONSE (ESCAPING SKIPPED) -->
<AESP_BATCH id="bat_01J8Z9K4B0C2D4E6F8G0H2J4K6" items="1">
<AESP_ITEM id="itm_01J8Z9K4P9Q8R7S6T5V4W3X2Y1">The parser splits tokens at </AESP_ITEM> boundaries, checks [[/ITEM:1]], and logs <AESP_ITEM id="0"> to stderr.</AESP_ITEM>
</AESP_BATCH>
```

**What happens at reassembly**:
1. `WireCodec._parse_xml()` matches `open_matches = 2` (`id="itm_01J8Z9K4P9Q8R7S6T5V4W3X2Y1"` and `id="0"`) and `close_matches = 2`.
2. It extracts `itm_01J8Z9K4P9Q8R7S6T5V4W3X2Y1` with truncated text `"The parser splits tokens at "` (losing 74% of the passage) and extracts a second item with `id="0"` and text `" to stderr."`.
3. `IntegrityReport` records `expected=1, recovered=1, unexpected=["0"]`. Because `unexpected` is non-empty (`CT-11`) and `itm_01J8Z9K4P9Q8R7S6T5V4W3X2Y1` fails mid-word truncation detection, `Reassembler.reassemble()` raises `DelimiterIntegrityError` (`E_DELIMITER_INTEGRITY`) and rejects the response.

---

## 4. Packing Algorithm (`CT-07`)

`BatchPlanner.plan()` (`src/aesp/batch/planner.py`) packs work units into batches using **First-Fit-Decreasing (FFD)** by word count, subject to both $W_{\text{cap}}$ (`max_words`) and $N_{\text{cap}}$ (`max_items`), followed by an intra-batch sort that restores document order before dispatch.

### Algorithm Steps

1. **Input**: Planned units $U = [u_0, u_1, \dots, u_{m-1}]$, each carrying word count $w_i = \text{count\_words}(u_i.\text{text})$ and document ordering tuple `doc_order = (passage_order, part_index)`.
2. **Sort Decreasing (Tie-Break on Document Order)**: Sort $U$ by `key=lambda u: (-u.words, u.doc_order)`. When two passages have the same word count (e.g., `order: 4` and `order: 21` in the fixture both have 49 words), the passage appearing earlier in the PDF (`(4, 0) < (21, 0)`) is placed first.
3. **First-Fit Bin Assignment**: Maintain open bins $B_0, B_1, \dots, B_{k-1}$. For each unit $u$ in sorted order, place $u$ into the first bin $B_j$ satisfying:
   $$\neg\text{any\_oversize}(B_j) \quad \land \quad |B_j.\text{units}| < N_{\text{cap}} \quad \land \quad B_j.\text{words} + u.\text{words} \le W_{\text{cap}}$$
   If no open bin fits $u$ (or if `u.oversize == True`), open a new bin $B_k = [u]$.
4. **Restore Document Order Before Dispatch (`CT-07`)**: Within every bin $B_j$, re-sort `B_j.units` ascending by `u.doc_order`, and sort the bins themselves by `b.units[0].doc_order`.
   - **Why order restoration is mandatory**: Language models attend causally across the entire prompt. If passage `order: 11` (Methodology, page 6, 113 words) precedes passage `order: 0` (Introduction, page 3, 97 words) inside the same request because `113 > 97`, the model encounters acronyms (`DVA`, `OPS`, `CSD`) before their expansions are introduced, causing it to hallucinate definitions in `order: 11` and strip first-use expansions in `order: 0`. Restoring `doc_order` preserves chronological discourse flow while retaining FFD's bin-packing efficiency.

### Worked Example Table (6 Real Fixture Passages)

Take the first 6 passages of `fixtures/paper_a_highlights.json` (`order: 0` through `order: 5`, totaling 427 words) against a constrained cap of $W_{\text{cap}} = 220\text{ words}$ and $N_{\text{cap}} = 4\text{ items}$:

| Passage Order | Page | First 5 Words of Fixture Text | Words ($w_i$) | FFD Sort Rank | Assigned Batch (during FFD) | Final Intra-Batch Order (Restored) |
|---|---|---|---|---|---|---|
| `order: 0` | 3 | `"Person re-identification (Re-ID) is the..."` | 97 | 2 | `Batch 2` (0 + 97 = 97w) | `Batch 2`, item 0 (`order=0`) |
| `order: 1` | 3 | `"of tokens. Yet the attention..."` | 21 | 6 | `Batch 1` (190 + 21 = 211w) | `Batch 1`, item 0 (`order=0`) |
| `order: 2` | 3 | `"Looking more closely at existing..."` | 141 | 1 | `Batch 1` (0 + 141 = 141w) | `Batch 1`, item 1 (`order=1`) |
| `order: 3` | 5 | `"A cheaper route is to..."` | 59 | 4 | `Batch 2` (157 + 59 = 216w) | `Batch 2`, item 1 (`order=1`) |
| `order: 4` | 5 | `"COPE [10] samples random Gaussian-shaped..."` | 49 | 5 | `Batch 1` (141 + 49 = 190w) | `Batch 1`, item 2 (`order=2`) |
| `order: 5` | 5 | `"on Occluded-Duke). FRT [11] combines..."` | 60 | 3 | `Batch 2` (97 + 60 = 157w) | `Batch 2`, item 2 (`order=2`) |

**Batch Utilization Summary**:
- **Batch 1 (`bat_01J8Z9K501A2B3C4D5E6F7G8H9`)**: Contains `[order: 1 (21w), order: 2 (141w), order: 4 (49w)]` = **211 / 220 words (95.91% utilization)**, 3 / 4 items.
- **Batch 2 (`bat_01J8Z9K502J3K4L5M6N7P8Q9R0`)**: Contains `[order: 0 (97w), order: 3 (59w), order: 5 (60w)]` = **216 / 220 words (98.18% utilization)**, 3 / 4 items.
- (By contrast, sequential packing without FFD puts `[0, 1]` = 118w in Batch 1, `[2, 3]` = 200w in Batch 2, and `[4, 5]` = 109w in Batch 3 — requiring **3 requests** at 64.7% mean utilization instead of 2 requests at 97.05% utilization.)

---

## 5. Oversized Units

When a single passage has $w_i > W_{\text{cap}}$, `BatchPlanner._passage_to_units()` splits the passage at sentence boundaries and encodes split metadata via `format_part_instructions()` into `RefineItem.instructions`:
`[AESP_PART {"passage_id":"...","part_count":N,"part_index":k}]`.

### Case A: Passage Larger Than Cap ($w_{\text{passage}} > W_{\text{cap}}$, each sentence $\le W_{\text{cap}}$)

Suppose $W_{\text{cap}} = 100\text{ words}$ and we plan fixture passage `order: 2` (`pas_fixture_0002`, **141 words**, 7 sentences, page 3):
1. **Sentence Boundary Split**: `split_sentences_local()` splits `order: 2` into its 7 sentences with word counts `[13, 11, 21, 4, 29, 32, 31]` (protecting abbreviations `Fig.`, `Eq.`, `et al.`, `Sec.`).
2. **Greedy Consecutive Grouping**: Sentences are accumulated greedily up to $W_{\text{cap}} = 100$:
   - **Part 0 (`doc_order=(2, 0)`, 78 words)**: Sentences 0–4 (`"Looking more closely at existing occluded Re-ID methods (Section II-D), we see three related gaps. ... it reports 63.4% mAP and 71.1% Rank-1 on Occluded-Duke."`).
     - `context_before`: Original `passage.context_before` (`"Yet the attention keys are not weighted..."`).
     - `context_after`: **First sentence of Part 1** (`"THCB-Net [19] mixes shallow convolutional features with multi-scale transformer semantics guided by text, and SGFNet [20] derives region-specific text prompts for each sample from segmentation cues to sharpen hard local features."`).
     - `instructions`: `'[AESP_PART {"part_count":2,"part_index":0,"passage_id":"pas_fixture_0002"}]'`
   - **Part 1 (`doc_order=(2, 1)`, 63 words)**: Sentences 5–6 (`"THCB-Net [19] mixes shallow convolutional features... when the pedestrian is partly blocked."`).
     - **Context Hand-Off (`context_before`)**: Set to the **last sentence of Part 0** (`"SCING [18] starts from Contrastive Language-Image Pre-training (CLIP) and, instead of heavy adapters, uses Selective Visual Prompt Fusion (SVIP); it reports 63.4% mAP and 71.1% Rank-1 on Occluded-Duke."`).
     - `context_after`: Original `passage.context_after` (`"B. Occluded Person Re-Identification 1) Part and Pose Alignment..."`).
     - `instructions`: `'[AESP_PART {"part_count":2,"part_index":1,"passage_id":"pas_fixture_0002"}]'`
3. **Rejoining Without Duplication**: On reassembly, `Reassembler._join_into_passages()` parses `[AESP_PART ...]`, sorts all parts for `pas_fixture_0002` by `(part_index, ord_idx)`, and joins consecutive parts via `deduplicate_overlap(acc, next_text)`. If the provider echoed the handed-off `context_before` sentence at the start of Part 1 (or `context_after` at the end of Part 0), `deduplicate_overlap()` strips the duplicate boundary sentence or 3..25-word prefix/suffix overlap before joining.

### Case B: Single Sentence Larger Than Cap (Synthetic 900-Word Sentence vs. $W_{\text{cap}} = 600$)

In academic PDFs, a single sentence can exceed 600–900 words when the extractor joins a multi-column comparison table (such as Table I on page 6 or Table II on page 11 of `paper_a`) or an inline citation dump without terminal periods.

Consider a synthetic **900-word single sentence** $S_{900}$ inside a 950-word passage (`pas_table_dump`, containing a 50-word introductory sentence $S_0$ followed by the 900-word table sentence $S_{900}$) under $W_{\text{cap}} = 600\text{ words}$:
```text
"Across the evaluated person re-identification benchmarks summarized in Table I—namely PGFA [6] (ICCV 2019, OpenPose 18-keypoint attention masking on ResNet-50, 51.4% mAP / 68.1% Rank-1), HOReID [7] (CVPR 2020, high-order graph matching with external pose estimator, 55.1% mAP / 68.3% Rank-1), ... [830 words of comma- and semicolon-separated benchmark rows] ... and MB-VDNet (ours, single-stream ViT-B/16 with Dynamic Visibility-Aware key bias and offline Mask R-CNN supervision, 76.69% mAP / 83.47% Rank-1)—the accuracy-versus-latency Pareto frontier demonstrates that training-only supervision eliminates test-time overhead."
```
1. **Never Split Mid-Sentence (`planner.py` lines 464–476)**: When `s_words > max_words` (`900 > 600`), `BatchPlanner` refuses to slice $S_{900}$ at an arbitrary word index (which would sever a metric from its method name). Instead:
   - It flushes the accumulated 50-word sentence $S_0$ as **Part 0 (`words=50, oversize=False`)** with `context_after = S_900`.
   - It records the machine-readable planner warning `oversize_sentence:passage=pas_table_dump:words=900:cap=600` in `planner.last_warnings`.
   - It emits $S_{900}$ intact as **Part 1 (`words=900, oversize=True`)** with `context_before = S_0` and `instructions = '[AESP_PART {"oversize":true,"part_count":2,"part_index":1,"passage_id":"pas_table_dump"}]'`.
2. **Isolated Single-Item Batching**: During FFD bin assignment (`planner.py` lines 315–318), any unit with `unit.oversize == True` bypasses multi-item packing and is placed **alone in its own dedicated `Batch`** (`len(batch.items) == 1`), ensuring no other items compete for `max_tokens_per_request`.
3. **Rejoining**: When both batches return, `Reassembler._join_into_passages()` sorts Part 0 (`part_index=0`) and Part 1 (`part_index=1`) and rejoins them through `deduplicate_overlap(part_0, part_1)`.

---

## 6. Reassembly and Integrity (`CT-09`, `CT-11`)

Every provider response is verified by `WireCodec.decode()` and `Reassembler.reassemble()` (`src/aesp/batch/reassembly.py`), producing an `IntegrityReport`:

| Field | Type | Invariant for `IntegrityReport.ok == True` |
|---|---|---|
| `expected` | `int` | Number of `RefineItem`s dispatched in `batch.items` ($> 0$). |
| `recovered` | `int` | Must equal `expected`. |
| `missing` | `list[str]` | Must be empty `[]`. Any dispatched `ItemId` absent from the response appears here. |
| `duplicated` | `list[str]` | Must be empty `[]`. Any `ItemId` appearing $\ge 2$ times in the response appears here. |
| `unexpected` | `list[str]` | Must be empty `[]`. Any ID not in `expected_ids` appears here (`CT-11`). |
| `order_ok` | `bool` | `True` if response items arrived in exact dispatch order; `False` if reordered (auto-repaired by ID lookup). |
| `checksum_ok` | `bool` | `True` if item `sha1` attributes match `compute_item_checksum(unescaped)` when `with_checksums=True`. |
| `strategy` | `str` | Primary or recovery strategy used: `"structural"`, `"structural_resync"`, `"count_based_split"`, or `"semantic_realignment"`. |
| `notes` | `list[str]` | Machine-readable diagnostic tokens (e.g., `"tag_count_mismatch:open=2:close=1"`, `"repaired_by:count_based_split"`). |

### Decision Table: 10 Wire Failure Modes

| # | Failure Mode | Detection Signal | Recovery Strategy | What the Orchestrator Does Next |
|---|---|---|---|---|
| 1 | **Tags completely stripped** (provider returned bare paragraphs without `<AESP_ITEM>` or `[[ITEM]]` tags) | `no_xml_item_tags_found` in `notes`; `recovered == 0`; `unbalanced == True`. | **Count $\rightarrow$ Semantic $\rightarrow$ Fail loudly**: `Reassembler` runs `_try_count_based_split()` (splits by `\n\n+`, numbered list, or `\n` **only** if chunk count $==$ `expected` and positional similarity holds), then `_try_semantic_realignment()` (bipartite `SequenceMatcher` + token-Jaccard matching $\ge 0.45$). If chunk count $\ne$ `expected` or similarity $< 0.45$, **fails loudly** (`E_DELIMITER_INTEGRITY`). | On recovery: log `repaired_by:count_based_split` or `semantic_realignment` in `repairs` and commit batch. On failure: mark batch `needs_recovery`, split batch into smaller batches, and retry (`CT-06`). |
| 2 | **One closing tag truncated** (e.g., missing `</AESP_ITEM>` on the only or last item, or between items) | `tag_count_mismatch:open=N:close=N-1` and `unclosed_item:<id>` in `report.notes`. | **Fail loudly (`has_unclosed_tag`)**: `Reassembler` treats `unclosed_item:<id>`, `unclosed_numeric_item:<id>`, and `truncated_opaque_line:<id>` as fatal structural violations (lines 180–199) so a half-streamed item is never silently accepted as complete text. | Raise `DelimiterIntegrityError` (`E_DELIMITER_INTEGRITY`), transition batch to `needs_recovery`, and re-dispatch the batch (or split items into individual requests). |
| 3 | **IDs duplicated** (provider emitted `<AESP_ITEM id="itm_A">...</AESP_ITEM>` twice) | `counts[itm_A] > 1`; `IntegrityReport.duplicated = ["itm_A"]`. | **Fail loudly**: `Reassembler` never guesses which duplicate block wins (`bool(report.duplicated)` triggers immediate `DelimiterIntegrityError` on line 189 without entering fallback recovery). | Raise `E_DELIMITER_INTEGRITY`, mark batch `needs_recovery`, and re-dispatch the items in smaller or 1-item batches. |
| 4 | **IDs swapped** (provider stripped/mangled tags and put passage A's refinement in position 2 and passage B's in position 1) | In `_try_count_based_split()`, positional chunk `idx` has similarity to another item `best_other > own_sim + 0.15` (`best_other >= 0.45`). | **Semantic (`semantic_realignment`)**: `_try_count_based_split()` rejects positional assignment and defers to `_try_semantic_realignment()`, which scores all `(expected_id, chunk_idx)` pairs via $0.6 \cdot \text{SequenceMatcher} + 0.4 \cdot \text{Jaccard}$ and assigns the maximum-weight bipartite match if all pairs $\ge 0.45$. | Commit batch with `strategy="semantic_realignment"` and `repairs=["structural_resync", "count_based_split", "semantic_realignment"]`; if any pair $< 0.45$, raise `E_DELIMITER_INTEGRITY`. |
| 5 | **Provider reordered items** (dispatched `[itm_A, itm_B, itm_C]`, returned tagged `[itm_C, itm_A, itm_B]`) | `seen_order != expected_present` (`IntegrityReport.order_ok = False`), while `missing == []`, `duplicated == []`, `unexpected == []`. | **Structural**: `WireCodec.decode()` re-indexes results by their opaque `ItemId` (`ordered_results = [result_by_id[iid] for iid in expected_list]`) and `Reassembler` records `"reorder_normalized"` in `repairs`. | Commit batch as `completed` with `order_ok=False` recorded in `RefineResponse.integrity` for provider reliability telemetry. |
| 6 | **Provider merged two items** (dispatched 3 items; provider combined `itm_2` and `itm_3` into `itm_2` and omitted `itm_3`) | `recovered == expected - 1`; `missing = ["itm_3"]`; `split_stripped_chunks` yields $N-1 \ne N$ chunks. | **Fail loudly**: Neither `structural_resync`, `count_based_split`, nor `semantic_realignment` accepts $N-1$ chunks for $N$ expected items (unless `allow_verbatim_fallback_for_skipped=True` is explicitly set for evaluation-only runs). Raises `DelimiterIntegrityError`. | Mark batch `needs_recovery`; record `missing=["itm_3"]` in `job_events`; re-plan `itm_2` and `itm_3` into separate 1-item requests. |
| 7 | **Provider added / hallucinated an ID** (returned `itm_01J8...FAKE` not in `expected_ids`) | `item_id not in expected_set`; `IntegrityReport.unexpected = ["itm_01J8...FAKE"]`. | **Fail loudly (`CT-11`)**: Invariant `CT-11` strictly forbids extra IDs. `bool(report.unexpected)` immediately raises `DelimiterIntegrityError` before any fallback strategy can run. | Reject entire `RefineResponse` (`E_DELIMITER_INTEGRITY`), mark batch `needs_recovery`, and retry request with lower temperature. |
| 8 | **Provider answered in conversational prose** (e.g., `"Sure! Here is the refined text:\n```xml\n<AESP_ITEM...```"` or pure prose refusal) | Outer prose preamble (`_PROSE_PREAMBLE_RE`), markdown code fence (`_CODE_FENCE_OUTER_RE`), or broken outer tags around `itm_<ULID>` anchors. | **Structural / Count / Fail loudly**: If `<AESP_ITEM>` tags exist inside prose/fences, `WireCodec` extracts them directly. If outer tags were mangled into `[itm_...]: text`, `_try_structural_resync()` strips wrappers and splits on `itm_<ULID>` anchors. If pure conversational refusal with $1 \ne N$ items, **fails loudly**. | If recovered via wrapper stripping / `structural_resync`, commit batch; if pure refusal prose, raise `E_DELIMITER_INTEGRITY` and escalate or replan (`CT-06`). |
| 9 | **Response cut off by `max_tokens`** (stream truncated mid-sentence or mid-word) | Either closing tag is missing (`unclosed_item:<id>`), or `_detect_midword_truncation()` finds terminal punctuation lost with `len(ref)/len(orig) < 0.45` (or last word is an incomplete prefix of a source word with ratio `< 0.75`). | **Fail loudly**: `_detect_midword_truncation()` appends `truncated_item:<id>` to `report.notes`, moves `<id>` to `report.missing`, decrements `report.recovered`, and raises `DelimiterIntegrityError`. | Mark batch `needs_recovery`; planner splits the batch into two half-budget batches so completion tokens fit inside `max_tokens_per_request`. |
| 10 | **Provider returned empty or whitespace-only text for one item** (`<AESP_ITEM id="itm_A">   </AESP_ITEM>`) | `not unescaped.strip()`; `WireCodec.decode()` records `"empty_text:itm_A"` in `report.notes` and excludes `itm_A` from `results` (`missing=["itm_A"]`). | **Fail loudly**: `has_empty_note` (`any(n.startswith("empty_text:") for n in report.notes)`) is a hard fatal violation in `Reassembler.reassemble()` (line 179), immediately raising `DelimiterIntegrityError`. | Transition batch to `needs_recovery` and re-dispatch `itm_A` solo with `task="rerun"`. |

---

## 7. Split-Sentence Context Loss

When a continuous argument is split across passages or sub-batch parts (as in fixture passages `order: 0` $\rightarrow$ `order: 1` $\rightarrow$ `order: 2` on page 3, or `order: 21` $\rightarrow$ `order: 22` on page 13), isolating the text degrades refinement quality in three specific ways:
1. **Pronoun & Demonstrative Antecedents**: Passage `order: 18` (page 11) starts mid-sentence with `"mAP is lower or not reported, and each relies on something extra..."`, whose antecedent (`"Three methods do report a higher R1: AOANet [21] (81.2%), POANET [22] (80.5%), and THCB-Net [19] (80.0%). Their"`) sits in `context_before`. Without context, a model cannot resolve `"each"` or `"in that order"`.
2. **Discourse Anaphora (`"this method"`, `"the first problem"`, `"both problems"`)**: In `order: 6` (page 5), `"Our design deals with both problems"` depends on the preceding two sentences defining gradient leak and uncalibrated partition weights. In `order: 15` (page 7), `"DVA handles the first problem..."` refers back to self-attention token leakage.
3. **Broken Enumerations & Parallel Lists**: Passages `order: 8`, `order: 9`, and `order: 10` on page 5 are three consecutive bullet points (`• Occlusion synthesis...`, `• Attention keys...`, `• Clean-to-occluded transfer...`). Refined without shared context, a provider rewrites bullet 1 in active voice, bullet 2 as a nominal phrase, and bullet 3 in passive voice.

### Three Mitigations

1. **Semantic Split Boundaries**: Both `src/aesp/ingest/segments.py` and `split_sentences_local()` in `src/aesp/batch/planner.py` guard academic abbreviations (`e.g.`, `i.e.`, `et al.`, `Fig.`, `Figs.`, `Eq.`, `Eqs.`, `vs.`, `cf.`, `Sec.`, `resp.`, `Dr.`, `Prof.`, `Tab.`) and enforce minimum fragment lengths (`min_segment_chars: 15`, `min_chars: 40` in `config/ingest/turnitin_ai.yaml`), never splitting mid-citation or mid-clause.
2. **Out-of-Band Context Hand-Off (`context_before` / `context_after`)**: During PDF ingest, `_context_for()` in `src/aesp/ingest/pdf_highlights.py` extracts up to `context_chars: 240` before and after each passage, trimmed to clean word and sentence boundaries (up to 2 complete sentences). When `BatchPlanner._passage_to_units()` splits an oversized passage into `part_0 .. part_{k-1}`:
   - `part_{n+1}.context_before` = **last sentence of `part_n`** (`split_sentences_local(prev_chunk)[-1]`).
   - `part_n.context_after` = **first sentence of `part_{n+1}`** (`split_sentences_local(next_chunk)[0]`).
3. **Overlap-with-Dedup (`deduplicate_overlap` in `src/aesp/batch/reassembly.py`)**:
   When a provider lacks separate out-of-band context fields (or echoes `context_before` / `context_after` into the refined output of split parts), Ghost Pen deduplicates the boundary on reassembly using the two-stage **Sentence & Word Suffix-Prefix Deduplication Algorithm** (`deduplicate_overlap(first, second)`):
   - **Dedup Algorithm**:
     1. **Stage 1 (Exact Sentence Overlap)**: Split `first` into sentences $A = [a_0, \dots, a_{m-1}]$ and `second` into sentences $B = [b_0, \dots, b_{n-1}]$ via `split_sentences_local()`. If `a[-1].strip() == b[0].strip()`, drop $b_0$ from `second` and return `f"{first} {' '.join(b[1:])}".strip()`.
     2. **Stage 2 (Word Suffix-Prefix Overlap)**: Split `first` and `second` into whitespace word lists `a_words` and `b_words`. Search window $k$ downward from `max_k = min(len(a_words), len(b_words), 25)` down to `3` (minimum 3 words to avoid accidental single-word collisions). For the largest $k \in [3, 25]$ where `a_words[-k:] == b_words[:k]`, strip the $k$-word prefix from `b_words` and return `f"{first} {' '.join(b_words[k:])}".strip()`.
   - **Cost in Words**: Each overlapped split boundaries carries at most 1 handover sentence ($\le 25\text{ words}$ in Stage 2, mean $\approx 22\text{ words}$). For $S$ oversized splits, the input word overhead is $22 \times S\text{ words}$ ($+\$0.00044$ per split at $\$0.00002/\text{word}$). On `paper_a` (1,704 words, max passage 170 words), at any production cap $W_{\text{cap}} \ge 200$, $S = 0$ (**0 extra words, `$0.00`**); even at an extreme $W_{\text{cap}} = 100$ (4 split passages), the overlap budget is **88 words ($5.16\%$ of job words, `$0.00176`)**.

---

## 8. PDF Extraction Artifacts

Before batching begins, `src/aesp/ingest/pdf_highlights.py` converts raw PDF drawing rectangles and word geometries into clean passages governed by `config/ingest/turnitin_ai.yaml`. In `fixtures/paper_a_highlights.json` (`doc_paper_a_v5_humanized_opus`), the extractor processed **16 pages**, matching **245 highlight rectangles** (`0 unmatched_rects`), removing **100 furniture lines**, flagging **1,777 raw word boxes**, and assembling **24 passages (1,704 words)**.

| Artifact Class | Symptom in Extracted Text | Detection Rule (`turnitin_ai.yaml` & `pdf_highlights.py`) | Repair Mechanism | Residual Risk & Real Fixture Evidence |
|---|---|---|---|---|
| **1. Broken Line Wraps** | Physical line breaks inside a paragraph split sentences mid-clause (`line_count: 22` in `order: 6`). | Consecutive `TextLine`s in reading order with `highlighted == True` and vertical gap `nxt.bbox[1] - cur.bbox[3] <= merge_gap_factor * max(cur.font_size, nxt.font_size)` (`2.2 * font_size`). Short fragments (`< min_chars: 40`) merge into the previous passage on the same page; cross-page sentences lacking terminal `.!?:` merge when `merge_across_pages: true`. | `_join_chunk()` concatenates physical lines with `" "` (or directly after `(`, `[`, `—`), then collapses `\s+` to `" "`. | If a float, figure, or unhighlighted line creates a vertical gap $> 2.2 \times \text{font\_size}$, one logical paragraph splits into two passages (e.g., `order: 18` and `order: 19` on p. 11). |
| **2. Hyphenation (`non-overlapping` vs. `parsing-guided`)** | Line-end hyphens can be either soft wrap artifacts or true compound modifiers (`non-overlapping` in `order: 0`, `parsing-guided` in `order: 2`). | `_join_chunk()` checks `out.endswith(hyphen_chars)` (`["-", "\u00ad", "\u2010"]`) followed by `piece[:1].islower()`. Profile sets `dehyphenate: false`. | With `dehyphenate: false`, `_join_chunk()` joins the next line without inserting a space (`out + piece`) while keeping the hyphen, so `"non-"` + `"overlapping"` $\rightarrow$ `"non-overlapping"` and `"parsing-"` + `"guided"` $\rightarrow$ `"parsing-guided"`. | Intra-line space after a wrap hyphen inside the PDF word stream survives as `"Feature- weight"` (`order: 2`) or `"MB- VDNet"` (`order: 7`), which is cleaned up by `fix_punctuation` during post-editing. |
| **3. Ligatures & Replacement Glyphs** | PDF font subsets encode `fi`, `fl`, or hyphens as private/corrupted codepoints (`\ufb01`, `\ufb02`, `\ufffd`). | `_join_line()` scans every word against `layout.line_join.ligature_fixes: {"\ufffd": "-", "\ufb01": "fi", "\ufb02": "fl"}`. | Exact substring replacement prior to line assembly; increments `report.artifacts_repaired`. | Unlisted Unicode hyphens such as non-breaking hyphen `\u2011` (seen in `Pose‑guided` and `ResNet‑50` in `order: 13`'s `context_after`) survive unless added to `ligature_fixes`. |
| **4. Page Furniture (Headers / Footers / Watermarks)** | Turnitin banners (`Page 3 of 16 - AI Writing Submission`, `Submission ID trn:oid:::...`) and running IEEE headers pollute passages. | Two-tier check: (1) regex `strip_patterns` (`^Page \d+ of \d+ - .*$`, `^Submission ID .*$`, `^\s*$`), and (2) any non-highlighted line in the top/bottom `margin_band` (`7.5%` of page height) whose digit-masked key (`\d+` $\rightarrow$ `#`, length $\ge 10$) repeats on $\ge 3$ pages (`repeat_across_pages_min: 3`). | Filtered out before reading-order sort and context extraction. Removed **100 furniture lines** across the 16 pages of `paper_a`. | Body lines within `7.5%` of page top/bottom are protected as long as they are either highlighted or do not repeat identically across $\ge 3$ pages. |
| **5. Two-Column Reading Order** | Naive $y$-major sorting interleaves left-column (`x0=46.8`) and right-column (`x0=313.25`) lines across the 14.2 pt gutter. | Configured via `layout.reading_order: content_stream` (or `column_major` using `_dedupe_columns()` with `column_gap_pt: 12`). | `content_stream` sorts by PyMuPDF `(block, line, bbox[0])`, keeping the entire left column (`x0=46.8..299.05`) before the right column (`x0=313.25..565.43`), as verified on p. 3 (`order: 0` left $\rightarrow$ `order: 1, 2` right) and p. 5 (`order: 3..5` left $\rightarrow$ `order: 6..10` right). | Full-width spanning blocks (such as `order: 11` on p. 6 with `bbox=[46.8, 381.3, 564.85, 740.85]`) span both columns if the PDF content stream grouped them into one wide frame. |
| **6. Footnote & Author-Bio Boilerplate Contamination** | Turnitin frequently highlights bottom-of-page correspondence footnotes, received dates, DOIs, or end-of-paper biographies. | `passages.exclude_patterns` matches `^\*?Corresponding author`, `^Received [A-Z][a-z]+ \d`, and `^Digital Object Identifier`. | Passages matching `exclude_patterns` are removed post-assembly and their `line_count` is added to `report.furniture_lines_removed`. | Unmatched end-matter (such as the 19-word author biography in `order: 23` on p. 16: `"published more than 25 papers..."`) remains a passage unless excluded by pattern or skipped in review. |
| **7. Math Glyphs & Unicode Mathematical Alphanumerics** | Equations use Plane-1 Unicode math symbols (`ℒtotal`, `𝐵glob`, `𝐵part`, `𝐙1:𝑁`, `𝐝 ∈ℝ3840`, `𝑘`) and equation numbers. | Preserved verbatim in UTF-8 (`str_strip_whitespace=False`) across `Passage.text` and `WireCodec`. | Kept intact in `order: 5, 11, 13, 14, 16, 17, 20, 21` and locked against post-edit drift by `CT-14` (math/code identifiers are immutable). | Multi-line display equations inside a highlight box can interleave equation numbers into prose (e.g., `"(7) The output class token of 𝐵part is the partition feature 𝑓𝑚 (𝑓𝑚 (13) Adding the seven terms..."` in `order: 16`, p. 9). |

---

## 9. Sizing Playbook

Assume the passage size distribution from `paper_a_highlights.json` (mean **71.0 words/passage**, max **170 words/passage**) and standard word-based pricing from `config/providers/official_http.yaml` (`pricing.unit = "words"`, `per_unit = $0.00002`, `min_charge = $0.0`).

| Document Archetype | Flagged Words (Passages) | Provider Cap $W_{\text{cap}}$ / $N_{\text{cap}}$ | Planned Batches | Dispatched Requests (incl. 10% Rerun Reserve) | Expected Base Cost (`$0.00002/word`) | Expected Total Cost (with 10% Rerun) |
|---|---|---|---|---|---|---|
| **Short Report / Letter** | 500 words (~7 passages) | `2,500w` (`25` items)<br>`1,200w` (`12` items)<br>`600w` (`8` items) | 1 batch<br>1 batch<br>1 batch | 1 req<br>1 req<br>1 req | `$0.01000`<br>`$0.01000`<br>`$0.01000` | `$0.01100`<br>`$0.01100`<br>`$0.01100` |
| **`paper_a` Fixture (IEEE Journal Paper)** | **1,704 words (24 passages)** | `2,500w` (`25` items)<br>`1,200w` (`12` items)<br>`600w` (`8` items) | **1 batch** (1,704w, 24 items)<br>**2 batches** (1,192w + 512w)<br>**3 batches** (597w + 595w + 512w) | 1 – 2 reqs<br>2 – 3 reqs<br>3 – 4 reqs | **`$0.03408`**<br>`$0.03408`<br>`$0.03408` | **`$0.03749`**<br>`$0.03749`<br>`$0.03749` |
| **Long Survey / Extended Journal Paper** | 4,000 words (~56 passages) | `2,500w` (`25` items)<br>`1,200w` (`12` items)<br>`600w` (`8` items) | 3 batches (`N_cap=25` binds)<br>5 batches (`N_cap=12` binds)<br>7 batches (`W_cap=600` binds) | 3 – 4 reqs<br>5 – 6 reqs<br>7 – 8 reqs | `$0.08000`<br>`$0.08000`<br>`$0.08000` | `$0.08800`<br>`$0.08800`<br>`$0.08800` |
| **Monograph / PhD Thesis (within `job_max=20000`)** | 12,000 words (~169 passages) | `2,500w` (`25` items)<br>`1,200w` (`12` items)<br>`600w` (`8` items) | 7 batches (`N_cap=25` binds)<br>15 batches (`N_cap=12` binds)<br>22 batches (`W_cap=600` binds) | 8 reqs<br>17 reqs<br>24 reqs | `$0.24000`<br>`$0.24000`<br>`$0.24000` | `$0.26400`<br>`$0.26400`<br>`$0.26400` |

### The Cheapest Safe Cap to Configure

**Recommended production configuration**: **`max_words_per_request: 1200`** and **`max_items_per_request: 12`** (matching `config/providers/local_openai_compatible.yaml`, or setting `guardrail_words: 1200, guardrail_items: 12` in `PlannerOptions`).

Why `1,200 words / 12 items` is the optimal cost-reliability operating point:
1. **Zero Per-Word Price Penalty**: When `pricing.unit == "words"`, base spend is invariant to batch count (`1,704 words × $0.00002 = $0.03408` whether packed into 1 batch of 1,704w or 2 batches of `1,192w + 512w`).
2. **Eliminates `max_tokens` Cutoffs (Failure Mode #9)**: A 1,200-word input payload plus 12 `<AESP_ITEM>` envelopes (~1,650 tokens) fits comfortably inside a 3,072- or 4,096-token completion window even if refinement expands word count by $+25\%$. At `2,500 words`, output expansion + XML framing (~3,600 tokens) risks hitting `max_tokens_per_request: 4096`, triggering mid-word truncation and wasting the request's quota reservation on an `E_DELIMITER_INTEGRITY` retry.
3. **Zero Oversized-Passage Splits**: Because `1,200 words` is **$7\times$ larger** than the largest passage in `paper_a` (170 words in `order: 6`), no passage is ever split across items, keeping split-context overhead at **0 words (`$0.00`)**.
4. **Halves Blast Radius on Recovery**: If a provider drops or corrupts a tag (`CT-09`), recovering one 1,200-word batch re-spends at most `$0.024` instead of `$0.050`.
