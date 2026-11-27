# Ghost Pen — Architecture

This document is the blueprint for building and operating the Automated Editorial & Style-Refinement Pipeline (Ghost Pen). Every component, table, error code, and numeric rule below is binding under [SPEC-00-CONTRACT.md](SPEC-00-CONTRACT.md).

---

## 1. Purpose and the Three Invariants

Ghost Pen extracts highlighted passages from analytical report PDFs (e.g., AI-writing or similarity reports), packs them into quota-respecting batches, routes them through pluggable refinement providers, evaluates outputs at sentence (`Segment`) granularity, proposes constrained micro-edits, and enforces human approval before export.

Three architectural invariants govern every line of code:

1. **Provider-agnostic core (`CT-01`, `CT-02`, `CT-03`).** No module outside `src/aesp/providers/` may import, name, or branch on a specific vendor, endpoint, pricing unit, or payload shape (`tests/test_no_provider_names.py` and `tests/test_core_contract.py` enforce this against `config/forbidden_terms.yaml`). Providers are runtime rows loaded from entry points, YAML files, and the `providers` SQLite table. The planner and orchestrator interact exclusively with the `RefinementProvider` protocol and its data-driven `ProviderCapabilities` descriptor.
2. **Quota-before-spend (`SPEC-00 §4`, `CT-07`).** No external provider call is dispatched without an active `held` row in `reservations`. Caps are evaluated hierarchically (`guardrail_hard`, `provider_window`, `account_daily`, `account_monthly`, `job_max`, `global_monthly`); the most restrictive cap wins. Every completed or failed request reconciles its reservation into `usage_ledger`.
3. **Traceability everywhere (`SPEC-00 §2`, `§10`, `CT-06`, `CT-08`, `CT-16`).** Every entity carries a lexicographically sortable ULID (`<prefix>_<26-char Crockford base32>`, 30 chars total). Every rewritten word traces back to a PDF page and bounding box (`passages.bbox`), a character offset (`segments.span_start..span_end`), a persisted wire mapping (`batch_items.wire_id`), an immutable audit payload (`requests.raw_request` / `raw_response`), a guardrail check (`edits` / `rejected_edits`), an approval revision (`approvals`), and an append-only event stream (`job_events`, protected by SQLite `BEFORE UPDATE` and `BEFORE DELETE` triggers).

---

## 2. Context Diagram

Providers, accounts, ingest profiles, evaluators, and budgets are data rows stored in `config/**/*.yaml` and SQLite—never hardcoded imports in the application core.

```mermaid
flowchart LR
    Client["Agent / CLI / UI"]
    API["FastAPI (/v1 REST + SSE + /v1/agent/tools)"]
    Orch["Job Orchestrator & Worker"]

    subgraph CorePipeline["Pipeline Services (Provider-Agnostic)"]
        Ingest["Ingest Engine"]
        Planner["Batch Planner & Wire Codec"]
        Reg["Provider Registry"]
        Eval["Segment Evaluator"]
        Post["Post-Editor & GuardrailValidator"]
        Appr["Approval & Export Engine"]
    end

    subgraph Storage["Single-Node Persistence"]
        DB[("SQLite (WAL Mode)\n20 Domain Tables + meta")]
        Vault[("Credential Vault\nAES-256-GCM")]
        Cfg[("ConfigStore\nconfig/**/*.yaml")]
    end

    subgraph External["External Providers (Configured as Data Rows)"]
        P1["mock.local\n(kind: mock)"]
        P2["official.default\n(kind: http_json)"]
        P3["local.openai_compatible\n(kind: openai_compatible)"]
    end

    Client <-->|"JSON / SSE / Idempotency-Key"| API
    API <--> Orch
    Orch --> Ingest
    Orch --> Planner
    Orch --> Reg
    Orch --> Eval
    Orch --> Post
    Orch --> Appr

    Ingest <--> DB
    Planner <--> DB
    Reg <--> DB
    Reg <--> Vault
    Eval <--> DB
    Post <--> DB
    Appr <--> DB

    Cfg -.->|"Hot reload (SHA-256 digest)"| Orch
    Cfg -.->|"Provider / Ingest / Budget rows"| Reg

    Reg -->|"RefineRequest / RefineResponse"| P1
    Reg -->|"HTTPS + Bearer/Header/Query"| P2
    Reg -->|"HTTP :11434/v1"| P3
```

---

## 3. Component Diagram

Every layer lives under `src/aesp/<layer>/` and receives dependencies through an explicit `Context(db, config, clock, request_id, extras, on_event)` container (`src/aesp/core/context.py`)—never via module-level globals.

```mermaid
flowchart TB
    subgraph api["src/aesp/api & cli"]
        REST["FastAPI Router (/v1/*)"]
        Tools["Agent Tool Schema Generator (/v1/agent/tools)"]
        CLI["CLI Runner (aesp.cli)"]
    end

    subgraph core["src/aesp/core"]
        Models["Pydantic v2 StrictModels (models.py)"]
        Errors["AespError Taxonomy (errors.py)"]
        IDs["Crockford Base32 ULID Generator (ids.py)"]
        Ctx["Context & Clock Container (context.py)"]
        CfgStore["ConfigStore & Digest Tracker (config.py)"]
    end

    subgraph ingest["src/aesp/ingest"]
        PDF["PDF Highlight Extractor (pdf_highlights.py)"]
        SegSplit["Sentence Splitter & Offset Mapper (segments.py)"]
    end

    subgraph plan["src/aesp/batch & plan"]
        Packer["BatchPlanner (batch/planner.py)"]
        Wire["WireCodec & Escaper (batch/wire.py)"]
        Orchestrator["Async Job State Machine"]
    end

    subgraph quota["src/aesp/quota & secrets"]
        Ledger["QuotaLedger & Hierarchical Cap Evaluator"]
        Sweeper["Expired Reservation Sweeper"]
        SecretVault["AES-256-GCM Credential Vault"]
    end

    subgraph providers["src/aesp/providers"]
        Registry["ProviderRegistry & Health Cache (registry.py)"]
        Adapters["Builtin & Entry-Point Adapters (builtin/*.py)"]
    end

    subgraph evaluate["src/aesp/evaluate"]
        Norm["Status Label Normaliser"]
        Selector["Selective Rerun Planner"]
    end

    subgraph postedit["src/aesp/postedit & export"]
        MicroAgent["Micro-Edit Proposer"]
        Guardrails["GuardrailValidator (CT-12..CT-16)"]
        Approval["Approval Diff & Revision Manager"]
        Exporter["Artifact Exporter"]
    end

    subgraph store["src/aesp/core/db.py"]
        SQLite[("SQLite WAL Database")]
    end

    subgraph plugins["Entry-Point & YAML Plugins"]
        EPProv["aesp.providers"]
        EPEval["aesp.evaluators"]
        EPExp["aesp.exporters"]
    end

    REST --> Orchestrator
    Tools --> Models
    CLI --> Orchestrator
    Orchestrator --> PDF
    PDF --> SegSplit
    Orchestrator --> Packer
    Packer --> Wire
    Orchestrator --> Ledger
    Orchestrator --> Registry
    Registry --> SecretVault
    Registry --> Adapters
    EPProv -.-> Registry
    EPEval -.-> Norm
    EPExp -.-> Exporter
    Orchestrator --> Norm
    Norm --> Selector
    Orchestrator --> MicroAgent
    MicroAgent --> Guardrails
    Guardrails --> Approval
    Approval --> Exporter
    Orchestrator --> SQLite
    Ledger --> SQLite
    CfgStore --> Registry
```

| Layer / Component | Single-Line Responsibility | Extension Point (Entry Point or Config) |
|---|---|---|
| `core.models` | Defines strict cross-boundary Pydantic v2 schemas (`Passage`, `Segment`, `RefineRequest`, `RefineResponse`, `MicroEdit`). | Schema-driven; reflected automatically by `GET /v1/agent/tools`. |
| `core.config` (`ConfigStore`) | Loads `config/**/*.yaml`, computes SHA-256 tree digests, and atomically swaps configuration revisions on reload. | `POST /v1/config/reload` + `config_revisions` table. |
| `core.db` (`Database`) | Manages single-file SQLite WAL connections, `BEGIN IMMEDIATE` transactions, and append-only `job_events` triggers. | Schema migrations tracked via `meta(key='schema_version')`. |
| `ingest.pdf_highlights` | Extracts highlighted rectangles, strips repeated margin furniture, restores reading order, and attaches context windows. | `config/ingest/*.yaml` (e.g., `turnitin_ai.yaml`). |
| `ingest.segments` | Splits passage prose into sentence `Segment`s with exact `(start, stop)` character spans and abbreviation guards. | `segmentation` block in `config/ingest/*.yaml`. |
| `batch.planner` (`BatchPlanner`) | Packs items using First-Fit-Decreasing (FFD) by word count under capability, account, and guardrail caps (`CT-07`). | `config/budgets.yaml` + `ProviderCapabilities` + `accounts.limits`. |
| `batch.wire` (`WireCodec`) | Encodes items with salted delimiters, escapes literal collisions (`‹`, `‹‹`), and verifies reassembly (`IntegrityReport`). | `capabilities.wire_format` and `capabilities.delimiters`. |
| `quota.QuotaLedger` | Evaluates 6-tier hierarchical budgets, holds pre-call reservations, and commits post-call actuals to `usage_ledger`. | `config/budgets.yaml` and `budgets` SQLite table. |
| `secrets.SecretVault` | Encrypts and decrypts credentials with AES-256-GCM (HKDF key from `AESP_MASTER_KEY` or `0600` key file) and enforces redaction. | `AESP_MASTER_KEY` env var / key file + `credentials` table. |
| `providers.ProviderRegistry` | Discovers, validates, prioritizes, and hot-reloads provider instances across plugins, YAML files, and DB rows. | Entry-point group `aesp.providers`, `config/providers/*.yaml`, `providers` table. |
| `evaluate.Norm` | Maps vendor-specific segment labels and scores onto canonical `SegmentStatus` values and selects flagged segments for rerun. | Entry-point group `aesp.evaluators` + `config/evaluators/*.yaml`. |
| `postedit.GuardrailValidator` | Validates proposed `MicroEdit`s against token-count, punctuation, immutable-token, and similarity rules (`CT-12..CT-16`). | `config/postedit/*.yaml`. |
| `export.Exporter` | Serializes fully approved passages and audit manifests into target output formats when all passages pass approval. | Entry-point group `aesp.exporters`. |
| `api.REST` | Exposes `/v1` JSON endpoints, `Idempotency-Key` replay, `If-Match` optimistic locking, SSE event streams, and MCP/OpenAI tools. | `config/api.yaml`. |

---

## 4. End-to-End Data Flow

The sequence below traces a document from PDF ingest to approved export, annotating the exact SQLite tables mutated at each hop and the recovery branch when wire delimiter integrity fails (`CT-08`, `CT-09`).

```mermaid
sequenceDiagram
    autonumber
    actor User as Agent / Human
    participant API as FastAPI / Orchestrator
    participant Ing as Ingest & Segmenter
    participant Plan as BatchPlanner & WireCodec
    participant Quota as QuotaLedger
    participant Prov as Provider Adapter
    participant Eval as Evaluator & Post-Editor
    participant DB as SQLite (WAL)

    User->>API: POST /v1/documents (PDF + profile=turnitin_ai)
    API->>Ing: extract(pdf_path, profile) & segments_for_passage()
    Ing->>DB: INSERT documents, passages (bbox, ord, context), segments (span_start, span_end)
    API-->>User: 201 Created (doc_id, extraction_report)

    User->>API: POST /v1/jobs (doc_id, provider_id, account_id, Idempotency-Key)
    API->>Plan: FFD pack passages under min(provider, account, guardrail_hard)
    Plan->>Quota: estimate() total job cost against budgets
    Quota->>DB: SELECT budgets, usage_ledger, reservations
    API->>DB: INSERT jobs (state=planning), batches (state=planned), batch_items (wire_id, escaped_delimiters), job_events
    API-->>User: 202 Accepted (job_id)

    loop For each planned Batch
        API->>DB: INSERT requests (outcome=pending, payload_hash, raw_request), UPDATE batches (state=dispatched), INSERT job_events
        API->>Quota: reserve(estimate)
        Quota->>DB: INSERT reservations (state=held, expires_at=now+15m)
        API->>Prov: refine(RefineRequest with WireSpec & escaped delimiters)
        Prov-->>API: RefineResponse (items, usage, raw, IntegrityReport)

        alt IntegrityReport.ok == true
            API->>Quota: reconcile(actual_usage)
            Quota->>DB: UPDATE reservations (state=committed), INSERT usage_ledger
            API->>DB: UPDATE requests (outcome=ok, raw_response, integrity), UPDATE batches (state=completed), INSERT job_events
        else IntegrityReport.ok == false (E_DELIMITER_INTEGRITY)
            API->>Quota: reconcile(failed_or_partial)
            Quota->>DB: UPDATE reservations (state=committed or released), INSERT usage_ledger (outcome=integrity_error)
            API->>DB: UPDATE requests (outcome=error, error_code=E_DELIMITER_INTEGRITY), UPDATE batches (state=needs_recovery), INSERT job_events
            Note over API,Plan: Recovery branch: split batch into smaller items or switch wire_format / fallback_provider_id and re-dispatch
        end
    end

    API->>Eval: Normalise segment statuses (config/evaluators/*.yaml)
    Eval->>DB: UPDATE segments (status, score, reasons), UPDATE passages (refined_text), INSERT job_events

    opt Any segment status == flagged and rerun_count < max_reruns_per_segment
        API->>Plan: Pack selective rerun batch (only_flagged=true)
        Plan->>DB: INSERT batches, batch_items (segment_ids), UPDATE segments (rerun_count+1), INSERT job_events
        Note over API,Prov: Runs reserve -> refine(task=rerun) -> reconcile -> splice refined sentences via map_offsets()
    end

    API->>Eval: Propose MicroEdits & run GuardrailValidator (CT-12..CT-16)
    Eval->>DB: INSERT edits (state=proposed), INSERT rejected_edits (rule, payload), INSERT approvals (state=proposed), UPDATE jobs (state=awaiting_approval), INSERT job_events

    User->>API: POST /v1/passages/{id}/approval (If-Match: revision, decision=approved)
    API->>DB: UPDATE approvals (state=approved, decided_by, decided_at), UPDATE passages (approval_state=approved, revision+1), INSERT job_events

    User->>API: POST /v1/jobs/{id}/export (format=json_export)
    API->>DB: Verify all passages in (approved, partially_approved); INSERT exports (manifest), UPDATE passages (approval_state=exported), UPDATE jobs (state=completed), INSERT job_events
    API-->>User: 200 OK (export_id, path, manifest)
```

---

## 5. Runtime Topology and Crash Recovery

Ghost Pen runs as a **single OS process** hosting an async FastAPI event loop alongside an in-process async worker task, backed by a single SQLite database file in **WAL (Write-Ahead Logging)** mode (`PRAGMA journal_mode=WAL`, `PRAGMA foreign_keys=ON`, `PRAGMA busy_timeout=5000`).

### Single-Writer Discipline
No ORM is used in hot paths (`SPEC-00 §10`). Reads execute concurrently across WAL snapshots. Every state mutation runs inside an explicit `with db.transaction():` context block that issues `BEGIN IMMEDIATE` (`src/aesp/core/db.py:346`). `BEGIN IMMEDIATE` acquires the write lock at transaction start rather than on the first `INSERT`/`UPDATE`, preventing mid-transaction `SQLITE_BUSY` deadlocks between HTTP handlers, the background job worker, and the reservation sweeper.

### Why the Crash-Safe Dispatch Order is Mandatory
Every external provider call executes in four strictly ordered phases:
1. **Persist intent:** Write `batches` / `batch_items` (including `wire_id` and `escaped_delimiters`, `CT-08`) and insert a `requests` row with `payload_hash`, `raw_request`, and `started_at`, plus a `job_events` row.
2. **Reserve quota:** Call `QuotaLedger.reserve(estimate)` inside `BEGIN IMMEDIATE` to verify caps against `SUM(usage_ledger) + SUM(reservations WHERE state='held')` and insert a `reservations` row (`state='held'`, `expires_at = now + reservation_ttl`, default 15 minutes).
3. **Call provider:** Execute `await provider.refine(request)` outside the SQLite write transaction so network I/O never blocks database writers.
4. **Reconcile:** Inside a new `BEGIN IMMEDIATE` transaction, transition `reservations.state` to `'committed'` (or `'released'` if no upstream spend occurred), insert the immutable `usage_ledger` row, update `requests` (`raw_response`, `integrity`, `outcome`, `finished_at`), advance `batches.state`, and append `job_events`.

**Why this order prevents budget leaks and orphan work:**
- *Crash before step 2:* The batch is `planned`; no quota is held and no network call was made. On restart, the worker resumes planning/dispatch.
- *Crash between step 2 and step 3:* A `held` reservation exists without a completed `requests` row. Two concurrent requests could never race past a budget cap because the reservation was committed to disk before the socket opened. After `reservation_ttl` (15 min), the sweeper transitions stale `held` rows to `released` and records a `job_events` recovery action.
- *Crash during step 3 or before step 4 commits:* The `requests` row has `finished_at IS NULL` and `batch_items.wire_id` is already on disk. Upon restart, the recovery worker inspects unfinished `requests` and `held` reservations, marks the attempt for deterministic `retry` or `replan` (`CT-06`), and guarantees that no passage loses its wire mapping or silently double-spends without an audit trail.

---

## 6. Extension Catalogue

Every variation point below can be added without modifying a single line in `src/aesp/core/`:

| Extension Kind | Where It Lives | Contract Implemented | Proof / Gate Test |
|---|---|---|---|
| **Provider kind** | Entry point `aesp.providers` in `pyproject.toml`, `config/providers/*.yaml`, or `POST /v1/providers` (`providers` table). | `RefinementProvider` protocol (`capabilities`, `validate_config`, `refine`, `estimate`, `health`) + `fixtures/<provider-id>/*.json`. | `tests/test_registry.py`, `tests/test_capabilities.py`, `tests/test_no_provider_names.py` (`CT-01..CT-03`). |
| **Ingest profile** | `config/ingest/<profile>.yaml` (loaded by `ConfigStore.ingest_profile`). | Declarative YAML schema: `highlight` (mode, RGB palette, tolerances, cover thresholds), `layout`, `furniture`, `passages`, `segmentation`. | `tests/test_ingest_highlights.py` against `fixtures/paper_a_v5_humanized_opus.pdf` verifying report counts. |
| **Evaluator label map** | `config/evaluators/<name>.yaml` or entry point `aesp.evaluators`. | Maps vendor-specific segment labels/scores to `SegmentStatus` (`pending`, `passed`, `flagged`, `refined`, `failed`, `skipped`). | Unit/contract tests verifying unknown labels map cleanly without `if/elif` in core (`SPEC-00 §8`). |
| **Post-edit policy** | `config/postedit/<name>.yaml`. | Configures token replacement thresholds, similarity floors, immutable patterns, and prompt templates enforced by `GuardrailValidator`. | Guardrail contract tests (`CT-12..CT-16`) verifying rejected edits land in `rejected_edits`. |
| **Exporter** | Entry point `aesp.exporters` (e.g., `json_export = "aesp.export.json_export:JsonExporter"`). | Exporter protocol consuming approved `Passage` rows + audit history and writing an `exports` row with `manifest`. | Lifecycle & export gate test verifying `E_APPROVAL_REQUIRED` (409) before approval and clean manifest after. |
| **Budget rule** | `config/budgets.yaml` or `budgets` SQLite table via API (`scope`, `scope_id`, `period`, `limit_value`, `unit`, `hard_stop`). | 6-tier hierarchy evaluated by `QuotaLedger` prior to job creation (`E_BUDGET_LOCKED`) and batch dispatch (`E_QUOTA_EXCEEDED`). | `tests/test_hot_reload.py` (`CT-04`) and quota enforcement tests. |
| **Wire format** | `capabilities.wire_format` + `capabilities.delimiters` in provider config (`xml_tags`, `tagged_numeric`, `json_array`, `opaque_uuid`, `custom`). | `WireCodec` (`src/aesp/batch/wire.py`) encoder/decoder with `‹` / `‹‹` collision escaping and `IntegrityReport` verification (`CT-08..CT-11`). | Batch reassembly and corruption recovery tests (`E_DELIMITER_INTEGRITY` on missing/extra IDs). |

---

## 7. Non-Goals and Deliberate Limits

| Deliberate Limit / Non-Goal | Why It Is Excluded Now | Concrete Upgrade Path |
|---|---|---|
| **No multi-tenant web UI or RBAC auth server** | Ghost Pen is a local/single-team editorial engine and agent tool server; multi-tenant auth adds operational bloat without improving refinement accuracy. | Put an authenticating reverse proxy (OIDC/JWT) in front of FastAPI and scope `documents`, `jobs`, and `accounts` by a `tenant_id` column in SQLite/Postgres. |
| **No vector database or RAG index** | Highlighted passages carry explicit document coordinates (`page`, `bbox`) and deterministic surrounding text (`context_before`, `context_after` up to 240 chars). | If cross-document style memory is needed, attach a read-only style-exemplar lookup plugin that injects matched examples into `RefineItem.instructions`. |
| **No distributed message queue (Celery/Kafka/Redis)** | A single async worker + SQLite WAL easily saturates typical provider rate limits (30–120 RPM) with zero broker maintenance. | Replace the in-process worker loop with an external worker claiming `batches` rows via `UPDATE ... RETURNING` on PostgreSQL `SKIP LOCKED`. |
| **No automatic PDF binary-patching** | Modifying typeset PDFs in-place breaks kerning, line wraps, and two-column academic floats. | Export structured JSON/DOCX patches via an `aesp.exporters` plugin keyed by `passages.page`, `bbox`, and `order` for LaTeX/Word source application. |
| **No autonomous sentence rewriting in post-edit** | Post-editing exists only for surgical fixes; full rewrites belong to the primary refinement loop under quota control. | When `GuardrailValidator` flags `would_be_rewrite=true` (`CT-15`), route the passage back through `POST /v1/passages/{id}/rerun` rather than relaxing `CT-12..CT-15`. |

---

## 8. Numbers: Text-Extraction Reality Check and Batch Sizing

Running `src/aesp/ingest/pdf_highlights.py` with `config/ingest/turnitin_ai.yaml` against the checked-in 16-page IEEE two-column fixture `fixtures/paper_a_v5_humanized_opus.pdf` produces `fixtures/paper_a_highlights.json` with the following exact measurements:

| Metric (`fixtures/paper_a_highlights.json`) | Value | Architectural Implication |
|---|---|---|
| `pages` | **16** | Multi-page, two-column academic layout ordered via `reading_order: content_stream`. |
| `highlight_rects` | **245** | Individual cyan (`rgb: [0.32, 0.78, 0.86]`, `ai_flag`) filled sub-line/line rectangles drawn behind text. |
| `unmatched_rects` | **0** | 100% of highlight rectangles matched words at `word_cover_threshold: 0.55`. |
| `furniture_lines_removed` | **100** | Page headers, footers, Submission IDs, and margin noise stripped before passage merging. |
| `flagged_words` (raw word boxes) | **1,777** | Total word bounding boxes intersecting highlight rectangles prior to furniture/exclusion filtering. |
| `passages` | **24** | Merged contiguous highlighted blocks (`merge_gap_factor: 2.2`, `min_chars: 40`, `merge_across_pages: true`). |
| `passage_words_total` | **1,704** | Total billable words across the 24 extracted passages (min: **7** words in passage `order: 17`; max: **170** words in passage `order: 6`; mean: **71.0** words/passage). |
| `hyphens_repaired` / `artifacts_repaired` | **0 / 0** | Clean Unicode extraction with `dehyphenate: false` preserving domain compounds (`non-overlapping`, `parsing-guided`). |

### What 24 Passages / 1,704 Words Mean for Batch Counts (`CT-07`)

`BatchPlanner.plan()` (`src/aesp/batch/planner.py`) packs passages using **First-Fit-Decreasing (FFD)** on word count subject to:
`effective_word_cap = min(capabilities.max_words_per_request, account.words_per_request, guardrail_hard)`
and `effective_item_cap = min(capabilities.max_items_per_request, account.items_per_request, guardrail_items)`, restoring canonical document `order` (`0..23`) inside each batch after packing.

1. **At 2,500 words/request** (e.g., `official.default` in `config/providers/official_http.yaml`: `max_words_per_request: 2500`, `max_items_per_request: 25`, and `config/budgets.yaml` `request_max: 2500`):
   - Total words (`1,704`) $\le 2,500$ and total items (`24`) $\le 25$.
   - **Result: 1 batch (1 request)** containing all 24 passages (`1,704` words, 68.16% of word cap, 96% of item cap). At `$0.00002`/word, the estimated and reserved cost for the entire paper is **`$0.03408`**.
2. **At 600 words/request** (e.g., a restrictive subscription tier or tight guardrail cap with `max_words_per_request: 600`, `max_items_per_request: 20`):
   - Lower bound is $\lceil 1,704 / 600 \rceil = 3$ batches.
   - Sorting the 24 passages descending (`170, 145, 141, 138, 113, 102, 97, 86, 73, 66, 65, 60, 59, 58, 49, 49, 44, 43, 41, 31, 27, 21, 19, 7` words) and applying FFD packs them into **3 batches (3 requests)**:
     - **Batch 1:** `170 + 145 + 141 + 138 + 7 = 601` exceeds `600`, so FFD places `170 + 145 + 141 + 138 = 594` words (4 passages: orders `2, 6, 14, 16`).
     - **Batch 2:** `113 + 102 + 97 + 86 + 73 + 66 + 60 = 597` words (7 passages: orders `0, 5, 7, 8, 11, 15, 18`).
     - **Batch 3:** `65 + 59 + 58 + 49 + 49 + 44 + 43 + 41 + 31 + 27 + 21 + 19 + 7 = 513` words (13 passages: orders `1, 3, 4, 9, 10, 12, 13, 17, 19, 20, 21, 22, 23`).
   - Total: `594 + 597 + 513 = 1,704` words across **3 requests**, with every batch $\le 600$ words and $\le 20$ items, and zero split passages.
