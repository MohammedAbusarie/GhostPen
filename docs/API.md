# Ghost Pen v1 Agent-Facing API Contract

## 1. Conventions

- **Base Path & Format**: All endpoints live under `/v1` and accept/emit `application/json; charset=utf-8` (except `POST /v1/documents/ingest` when sent as `multipart/form-data`, and `GET /v1/jobs/{job_id}/events` which streams `text/event-stream`).
- **Success Envelope**:
  ```json
  {"ok": true, "data": {}, "meta": {"request_id": "req_01JB8K4M9Z3R7Y2X1V0N6P5Q4W", "revision": 4}}
  ```
- **Error Envelope**:
  ```json
  {"ok": false, "error": {"code": "E_CONFLICT", "message": "Illegal state transition", "retryable": false, "details": {"from": "completed", "to": "dispatching"}, "request_id": "req_01JB8K4M9Z3R7Y2X1V0N6P5Q4W"}}
  ```
- **Identifiers & Monotonic Ordering**: `<prefix>_<ULID>` where `<ULID>` is a 26-char Crockford Base32 string (`48-bit ms + 80-bit randomness`). Prefixes: `doc_`, `pas_`, `seg_`, `job_`, `bat_`, `itm_`, `req_`, `edt_`, `apr_`, `acc_`, `crd_`, `prv_`, `exp_`, `evt_`, `rsv_`. Lexicographic ULID order is the sole sort key (`SPEC-00 §2`); never sort by `created_at`.
- **Time Format**: UTC ISO-8601 with millisecond precision and `Z` suffix (`YYYY-MM-DDTHH:MM:SS.sssZ`).
- **Authentication & Scopes**: `Authorization: Bearer <token>`. Scopes: `read` (all `GET` plus `POST /v1/providers/{id}/health`), `write` (document, passage, job, batch, approval mutations), `admin` (config reload, providers, accounts, credentials, quota budgets), `agent` (tool bridge; enforces the underlying route's scope).
- **Idempotency**: Every quota-spending or state-creating `POST` accepts `Idempotency-Key: <string>` (`1..128` ASCII chars). The server stores `(key, scope, request_hash, response, status, created_at, expires_at)` in `idempotency` and replays the stored response for **24 hours**. Reusing a key with a different canonical body SHA-256 hash returns `409 E_IDEMPOTENCY`.
- **Optimistic Concurrency**: Every mutating endpoint on a versioned aggregate (`jobs`, `passages`/`approvals`, `exports`, `config_revisions`) accepts `If-Match: "<revision>"` (integer). A mismatch returns `412 E_PRECONDITION`.
- **Pagination**: Cursor-based via `order_after=<ULID>` and `limit=<int>` (default `50`, max `200`). Collection endpoints return `{"items": [...], "next_order_after": "<ULID>|null"}` inside `data`.
- **Rate & Diagnostic Headers**: Responses carry `X-Request-Id`, `X-Config-Revision`, `X-RateLimit-Limit`, `X-RateLimit-Remaining`, `X-RateLimit-Reset` (UTC epoch seconds), and `Retry-After` (seconds, on `429`/`503`).

## 2. Endpoint Reference

### 2.1 Health & Meta

#### `GET /v1/health` — Liveness, SQLite WAL status, schema version, and process uptime.
- **Auth**: `read` | **Params**: none | **Request Body**: none | **Errors**: `E_INTERNAL` | **Notes**: Idempotent probe.
- **Response (`200`)**: `{"ok": true, "data": {"ok": true, "version": "0.1.0", "db_schema": 1, "uptime_s": 1482.4}, "meta": {"request_id": "req_01JB8K01A0B1C2D3E4F5G6H7J8", "revision": 3}}`

#### `GET /v1/config` — Return composed runtime configuration, SHA-256 digest, active revision, and secret-redacted rows.
- **Auth**: `read` | **Params**: none | **Request Body**: none | **Errors**: `E_AUTH`, `E_FORBIDDEN` | **Notes**: Redacts keys matching `*key*`, `*token*`, `*secret*`, `*password*`, `*authorization*` (`SPEC-00 §10`).
- **Response (`200`)**: `{"ok": true, "data": {"revision": 3, "digest": "8f4b2e9c1a7d6f3e0b5c4a2d9e8f7a6b5c4d3e2f1a0b9c8d7e6f5a4b3c2d1e0f", "budgets": {"default": {"job_max": {"value": 20000, "unit": "words", "hard_stop": true}, "request_max": {"value": 2500, "unit": "words", "hard_stop": true}}}, "providers": [{"id": "mock.local", "kind": "mock", "enabled": true}], "accounts": [{"id": "acc_01JB8K02M1N2P3Q4R5S6T7V8W9", "provider_id": "mock.local", "credential_id": "***"}], "ingest": {"turnitin_ai": {"profile": "turnitin_ai"}}, "evaluators": {"default": {"score_threshold_pass": 0.7}}, "postedit": {"default": {"max_token_replace": 3}}}, "meta": {"request_id": "req_01JB8K02A0B1C2D3E4F5G6H7J8", "revision": 3}}`

#### `POST /v1/config/reload` — Atomically reload all YAML files under `config/` and append a row to `config_revisions` (`CT-04`).
- **Auth**: `admin` | **Body**: `{"validate_only"?: bool}` | **Request**: `{"validate_only": false}` | **Errors**: `E_VALIDATION`, `E_FORBIDDEN`, `E_PRECONDITION` | **Notes**: Bumps `revision` iff the composed SHA-256 digest changed.
- **Response (`200`)**: `{"ok": true, "data": {"revision": 4, "changed": ["config/budgets.yaml", "config/providers/mock.yaml"]}, "meta": {"request_id": "req_01JB8K03A0B1C2D3E4F5G6H7J8", "revision": 4}}`

#### `GET /v1/config/revision` — Poll the active configuration revision and SHA-256 digest.
- **Auth**: `read` | **Params**: none | **Request Body**: none | **Errors**: `E_AUTH` | **Notes**: Used by agents to detect hot-reloaded capabilities or tool schema changes.
- **Response (`200`)**: `{"ok": true, "data": {"revision": 4, "digest": "9a1c3d5e7f0b2d4a6c8e0f1a2b3c4d5e6f7a8b9c0d1e2f3a4b5c6d7e8f9a0b1c", "at": "2026-11-21T09:15:00.120Z"}, "meta": {"request_id": "req_01JB8K04A0B1C2D3E4F5G6H7J8", "revision": 4}}`

### 2.2 Documents & Passages

#### `POST /v1/documents/ingest` — Extract highlighted passages from a PDF and split each passage into sentence segments.
- **Auth**: `write` | **Headers**: `Idempotency-Key` | **Body**: `multipart/form-data` (`file`, `profile: str`, `kind?: str`) OR JSON `{path: str, profile: str, kind?: str}` | **Errors**: `E_VALIDATION`, `E_NOT_FOUND`, `E_IDEMPOTENCY` | **Notes**: Creates `documents`, `passages` (`approval_state="draft"`), and `segments` (`status="pending"`).
- **Request**: `{"path": "fixtures/paper_a_v5_humanized_opus.pdf", "profile": "turnitin_ai", "kind": "ai_writing"}`
- **Response (`202`)**: `{"ok": true, "data": {"doc_id": "doc_01JB8K10H2J3K4M5N6P7Q8R9S0", "passages": 24, "words": 1704, "report": {"pages": 16, "highlight_rects": 245, "unmatched_rects": 0, "furniture_lines_removed": 100, "hyphens_repaired": 0, "artifacts_repaired": 0, "passages": 24, "flagged_words": 1777, "passage_words_total": 1704, "warnings": []}}, "meta": {"request_id": "req_01JB8K10A0B1C2D3E4F5G6H7J8", "revision": 1}}`

#### `GET /v1/documents/{doc_id}` — Fetch document metadata and its PDF extraction report.
- **Auth**: `read` | **Path**: `doc_id: DocId` | **Request Body**: none | **Errors**: `E_NOT_FOUND`.
- **Response (`200`)**: `{"ok": true, "data": {"id": "doc_01JB8K10H2J3K4M5N6P7Q8R9S0", "source": "fixtures/paper_a_v5_humanized_opus.pdf", "kind": "ai_writing", "profile": "turnitin_ai", "pages": 16, "created_at": "2026-11-21T09:16:02.010Z", "extraction_report": {"pages": 16, "passages": 24, "passage_words_total": 1704}}, "meta": {"request_id": "req_01JB8K11A0B1C2D3E4F5G6H7J8", "revision": 1}}`

#### `GET /v1/documents/{doc_id}/passages` — List a document's passages filtered by page, segment status, and ULID cursor.
- **Auth**: `read` | **Path**: `doc_id: DocId` | **Query**: `page?: int>=1`, `status?: SegmentStatus`, `order_after?: PasId`, `limit?: 1..200` | **Errors**: `E_NOT_FOUND`, `E_VALIDATION`.
- **Response (`200`)**: `{"ok": true, "data": {"items": [{"id": "pas_01JB8K10P1A2B3C4D5E6F7G8H9", "doc_id": "doc_01JB8K10H2J3K4M5N6P7Q8R9S0", "order": 0, "page": 3, "bbox": [46.8, 382.62, 299.05, 508.62], "text": "Person re-identification (Re-ID) is the task of finding the same pedestrian again in images taken by different, non-overlapping cameras, a problem that comes up constantly in surveillance and public-safety systems [1].", "refined_text": null, "context_before": "I. INTRODUCTION", "context_after": "Occlusion hurts both the global and the local parts...", "highlight": {"color": "ai_flag", "rgb": [0.0, 0.75, 0.85], "extractor": "filled_rects", "confidence": 1.0}, "segments": [{"id": "seg_01JB8K10S1A2B3C4D5E6F7G8H9", "passage_id": "pas_01JB8K10P1A2B3C4D5E6F7G8H9", "order": 0, "text": "Person re-identification (Re-ID) is the task of finding the same pedestrian again in images taken by different, non-overlapping cameras, a problem that comes up constantly in surveillance and public-safety systems [1].", "char_span": [0, 218], "status": "pending", "score": null, "reasons": [], "rerun_count": 0}]}], "next_order_after": "pas_01JB8K10P1A2B3C4D5E6F7G8H9"}, "meta": {"request_id": "req_01JB8K12A0B1C2D3E4F5G6H7J8", "revision": 1}}`

#### `GET /v1/passages/{passage_id}` — Fetch one passage with its ordered `segments`.
- **Auth**: `read` | **Path**: `passage_id: PasId` | **Request Body**: none | **Errors**: `E_NOT_FOUND`.
- **Response (`200`)**: `{"ok": true, "data": {"id": "pas_01JB8K10P1A2B3C4D5E6F7G8H9", "doc_id": "doc_01JB8K10H2J3K4M5N6P7Q8R9S0", "order": 0, "page": 3, "bbox": [46.8, 382.62, 299.05, 508.62], "text": "Person re-identification (Re-ID) is the task of finding the same pedestrian again [1].", "refined_text": null, "context_before": "I. INTRODUCTION", "context_after": "Occlusion hurts...", "highlight": {"color": "ai_flag", "rgb": [0.0, 0.75, 0.85], "extractor": "filled_rects", "confidence": 1.0}, "segments": [{"id": "seg_01JB8K10S1A2B3C4D5E6F7G8H9", "passage_id": "pas_01JB8K10P1A2B3C4D5E6F7G8H9", "order": 0, "text": "Person re-identification (Re-ID) is the task of finding the same pedestrian again [1].", "char_span": [0, 86], "status": "pending", "score": null, "reasons": [], "rerun_count": 0}]}, "meta": {"request_id": "req_01JB8K12B0B1C2D3E4F5G6H7J8", "revision": 1}}`

#### `POST /v1/passages/{passage_id}/rerun` — Plan a selective segment-level rerun batch for a passage (`SPEC-00 §8`).
- **Auth**: `write` | **Path**: `passage_id: PasId` | **Headers**: `Idempotency-Key` (req), `If-Match` | **Body**: `{selector: {only_flagged?: bool, score_below?: float, segment_ids?: list[SegId]}, provider_id?: str, account_id?: AccId}` | **Errors**: `E_NOT_FOUND`, `E_VALIDATION`, `E_QUOTA_EXCEEDED`, `E_BUDGET_LOCKED`, `E_CONFLICT`, `E_IDEMPOTENCY`, `E_PRECONDITION` | **Notes**: Increments `segments.rerun_count` and plans a `task="rerun"` batch; refuses with `E_CONFLICT` when `rerun_count >= max_reruns_per_segment`.
- **Request**: `{"selector": {"only_flagged": true, "score_below": 0.6, "segment_ids": ["seg_01JB8K10S1A2B3C4D5E6F7G8H9"]}, "provider_id": "mock.local", "account_id": "acc_01JB8K02M1N2P3Q4R5S6T7V8W9"}`
- **Response (`202`)**: `{"ok": true, "data": {"passage_id": "pas_01JB8K10P1A2B3C4D5E6F7G8H9", "batch_id": "bat_01JB8K25B1A2B3C4D5E6F7G8H9", "selected_segments": ["seg_01JB8K10S1A2B3C4D5E6F7G8H9"], "estimated_words": 34}, "meta": {"request_id": "req_01JB8K13A0B1C2D3E4F5G6H7J8", "revision": 2}}`

### 2.3 Jobs

#### `POST /v1/jobs` — Create a refinement job, verify capabilities and budgets (`SPEC-00 §4.3`), and pack batches (`CT-07`).
- **Auth**: `write` | **Headers**: `Idempotency-Key` (req) | **Query**: `allow_overage?: bool` (default `false`, audited as `budget.overage_allowed`) | **Body**: `{doc_id: DocId, provider_id: str, account_id: AccId, options?: dict}` | **Errors**: `E_NOT_FOUND`, `E_UNSUPPORTED_CAPABILITY`, `E_BUDGET_LOCKED`, `E_IDEMPOTENCY`, `E_VALIDATION`.
- **Request**: `{"doc_id": "doc_01JB8K10H2J3K4M5N6P7Q8R9S0", "provider_id": "mock.local", "account_id": "acc_01JB8K02M1N2P3Q4R5S6T7V8W9", "options": {"target_style": "academic_ieee", "auto_dispatch": false, "evaluator": "default"}}`
- **Response (`202`)**: `{"ok": true, "data": {"id": "job_01JB8K20J1A2B3C4D5E6F7G8H9", "doc_id": "doc_01JB8K10H2J3K4M5N6P7Q8R9S0", "provider_id": "mock.local", "account_id": "acc_01JB8K02M1N2P3Q4R5S6T7V8W9", "state": "dispatching", "revision": 1, "options": {"target_style": "academic_ieee", "auto_dispatch": false, "evaluator": "default"}, "estimate": {"words": 1704, "tokens": 2280, "units": 1704.0, "cost": 0.0, "currency": "USD", "unknown": false, "basis": "provider.estimate"}, "batches_planned": 1, "error": null, "created_at": "2026-11-21T09:17:00.000Z", "updated_at": "2026-11-21T09:17:00.050Z"}, "meta": {"request_id": "req_01JB8K20A0B1C2D3E4F5G6H7J8", "revision": 1}}`

#### `GET /v1/jobs/{job_id}` — Poll job state, batch state counts, approval state counts, and terminal error.
- **Auth**: `read` | **Path**: `job_id: JobId` | **Request Body**: none | **Errors**: `E_NOT_FOUND`.
- **Response (`200`)**: `{"ok": true, "data": {"id": "job_01JB8K20J1A2B3C4D5E6F7G8H9", "doc_id": "doc_01JB8K10H2J3K4M5N6P7Q8R9S0", "provider_id": "mock.local", "account_id": "acc_01JB8K02M1N2P3Q4R5S6T7V8W9", "state": "awaiting_approval", "revision": 5, "options": {"target_style": "academic_ieee"}, "batches": {"planned": 0, "dispatched": 0, "completed": 1, "needs_recovery": 0, "failed": 0}, "approvals": {"proposed": 24, "approved": 0}, "error": null, "created_at": "2026-11-21T09:17:00.000Z", "updated_at": "2026-11-21T09:17:12.400Z"}, "meta": {"request_id": "req_01JB8K21A0B1C2D3E4F5G6H7J8", "revision": 5}}`

#### `GET /v1/jobs/{job_id}/events` — Stream append-only `job_events` rows as Server-Sent Events (`text/event-stream`).
- **Auth**: `read` | **Path**: `job_id: JobId` | **Query**: `since?: int>=0` (default `0`, or `Last-Event-ID` header) | **Errors**: `E_NOT_FOUND` | **Notes**: Frame format and event catalogue in §4.

#### `POST /v1/jobs/{job_id}/cancel` — Cancel an active job, release all `held` reservations, and transition to `cancelled`.
- **Auth**: `write` | **Path**: `job_id: JobId` | **Headers**: `If-Match`, `Idempotency-Key` | **Body**: `{"reason"?: str}` | **Request**: `{"reason": "operator_abort"}` | **Errors**: `E_NOT_FOUND`, `E_CONFLICT`, `E_PRECONDITION`.
- **Response (`200`)**: `{"ok": true, "data": {"id": "job_01JB8K20J1A2B3C4D5E6F7G8H9", "state": "cancelled", "released_reservations": 1, "revision": 6}, "meta": {"request_id": "req_01JB8K22A0B1C2D3E4F5G6H7J8", "revision": 6}}`

#### `POST /v1/jobs/{job_id}/replan` — Re-pack uncompleted batches against reloaded capabilities or a new `provider_id` (`CT-04`, `CT-06`).
- **Auth**: `write` | **Path**: `job_id: JobId` | **Headers**: `If-Match`, `Idempotency-Key` | **Body**: `{"provider_id"?: str}` | **Request**: `{"provider_id": "mock.local"}` | **Errors**: `E_NOT_FOUND`, `E_CONFLICT`, `E_UNSUPPORTED_CAPABILITY`, `E_BUDGET_LOCKED`, `E_PRECONDITION`.
- **Response (`200`)**: `{"ok": true, "data": {"id": "job_01JB8K20J1A2B3C4D5E6F7G8H9", "state": "dispatching", "provider_id": "mock.local", "batches_planned": 2, "revision": 7}, "meta": {"request_id": "req_01JB8K23A0B1C2D3E4F5G6H7J8", "revision": 7}}`

#### `POST /v1/jobs/{job_id}/export` — Render approved passages into an output file and transition the job to `completed` (`SPEC-00 §9`).
- **Auth**: `write` | **Path**: `job_id: JobId` | **Headers**: `If-Match`, `Idempotency-Key` | **Body**: `{format: "json"|"markdown"|"docx"|"pdf_overlay", out_path?: str}` | **Request**: `{"format": "json", "out_path": "exports/paper_a_refined.json"}` | **Errors**: `E_APPROVAL_REQUIRED`, `E_CONFLICT`, `E_NOT_FOUND`, `E_PRECONDITION`, `E_VALIDATION`.
- **Response (`200`)**: `{"ok": true, "data": {"export_id": "exp_01JB8K50E1A2B3C4D5E6F7G8H9", "job_id": "job_01JB8K20J1A2B3C4D5E6F7G8H9", "state": "completed", "format": "json", "path": "exports/paper_a_refined.json", "passages_exported": 24, "created_at": "2026-11-21T09:20:00.000Z"}, "meta": {"request_id": "req_01JB8K24A0B1C2D3E4F5G6H7J8", "revision": 8}}`

### 2.4 Batches

#### `GET /v1/batches` — List batches for a job in deterministic packing order.
- **Auth**: `read` | **Query**: `job_id: JobId` (req), `state?: BatchState`, `order_after?: BatId`, `limit?: 1..200` | **Errors**: `E_VALIDATION`, `E_NOT_FOUND`.
- **Response (`200`)**: `{"ok": true, "data": {"items": [{"id": "bat_01JB8K20B1A2B3C4D5E6F7G8H9", "job_id": "job_01JB8K20J1A2B3C4D5E6F7G8H9", "provider_id": "mock.local", "account_id": "acc_01JB8K02M1N2P3Q4R5S6T7V8W9", "state": "planned", "words": 1704, "attempts": 0, "request_id": null, "created_at": "2026-11-21T09:17:00.040Z", "items": [{"id": "itm_01JB8K20M1A2B3C4D5E6F7G8H9", "batch_id": "bat_01JB8K20B1A2B3C4D5E6F7G8H9", "passage_id": "pas_01JB8K10P1A2B3C4D5E6F7G8H9", "segment_ids": ["seg_01JB8K10S1A2B3C4D5E6F7G8H9"], "words": 97, "escaped_delimiters": 0, "order": 0}]}], "next_order_after": null}, "meta": {"request_id": "req_01JB8K30A0B1C2D3E4F5G6H7J8", "revision": 1}}`

#### `GET /v1/batches/{batch_id}` — Fetch a single batch, its `BatchItem` list, last `request_id`, and `IntegrityReport`.
- **Auth**: `read` | **Path**: `batch_id: BatId` | **Request Body**: none | **Errors**: `E_NOT_FOUND`.
- **Response (`200`)**: `{"ok": true, "data": {"id": "bat_01JB8K20B1A2B3C4D5E6F7G8H9", "job_id": "job_01JB8K20J1A2B3C4D5E6F7G8H9", "provider_id": "mock.local", "account_id": "acc_01JB8K02M1N2P3Q4R5S6T7V8W9", "state": "completed", "words": 1704, "attempts": 1, "request_id": "req_01JB8K31R1A2B3C4D5E6F7G8H9", "created_at": "2026-11-21T09:17:00.040Z", "items": [], "integrity": {"expected": 24, "recovered": 24, "missing": [], "duplicated": [], "unexpected": [], "order_ok": true, "checksum_ok": true, "strategy": "structural", "notes": []}}, "meta": {"request_id": "req_01JB8K30B0B1C2D3E4F5G8H9J0", "revision": 4}}`

#### `POST /v1/batches/{batch_id}/dispatch` — Reserve quota, pack items with escaped delimiters, call `provider.refine()`, verify reassembly integrity, reconcile usage, and run evaluation + post-edit (`CT-08..CT-16`).
- **Auth**: `write` | **Path**: `batch_id: BatId` | **Headers**: `Idempotency-Key` (req) | **Request**: `{}` | **Errors**: `E_NOT_FOUND`, `E_CONFLICT`, `E_QUOTA_EXCEEDED`, `E_RATE_LIMITED`, `E_PROVIDER_UNAVAILABLE`, `E_PROVIDER_UPSTREAM`, `E_PROVIDER_SCHEMA`, `E_DELIMITER_INTEGRITY`, `E_IDEMPOTENCY` | **Notes**: On `E_DELIMITER_INTEGRITY`, reservation is committed (upstream work ran) and batch enters `needs_recovery`.
- **Response (`200`)**: `{"ok": true, "data": {"batch_id": "bat_01JB8K20B1A2B3C4D5E6F7G8H9", "state": "completed", "request_id": "req_01JB8K31R1A2B3C4D5E6F7G8H9", "reservation_id": "rsv_01JB8K31V1A2B3C4D5E6F7G8H9", "usage": {"words_in": 1704, "words_out": 1688, "tokens_in": 2280, "tokens_out": 2250, "units_billed": 1704.0, "cost": 0.0, "currency": "USD", "latency_ms": 18.5}, "integrity": {"expected": 24, "recovered": 24, "missing": [], "duplicated": [], "unexpected": [], "order_ok": true, "checksum_ok": true, "strategy": "structural", "notes": []}}, "meta": {"request_id": "req_01JB8K31A0B1C2D3E4F5G6H7J8", "revision": 4}}`

#### `POST /v1/batches/{batch_id}/recover` — Reassemble a `needs_recovery` batch without re-calling the provider (`CT-09`).
- **Auth**: `write` | **Path**: `batch_id: BatId` | **Headers**: `Idempotency-Key` | **Body**: `{strategy: "structural"|"count"|"semantic"}` (`structural` $\to$ `structural_resync`, `count` $\to$ `count_based_split`, `semantic` $\to$ `semantic_realignment`) | **Request**: `{"strategy": "structural"}` | **Errors**: `E_NOT_FOUND`, `E_CONFLICT`, `E_DELIMITER_INTEGRITY`, `E_VALIDATION`.
- **Response (`200`)**: `{"ok": true, "data": {"batch_id": "bat_01JB8K20B1A2B3C4D5E6F7G8H9", "state": "completed", "integrity": {"expected": 24, "recovered": 24, "missing": [], "duplicated": [], "unexpected": [], "order_ok": true, "checksum_ok": true, "strategy": "structural_resync", "notes": ["repaired_by:structural_resync"]}}, "meta": {"request_id": "req_01JB8K32A0B1C2D3E4F5G6H7J8", "revision": 5}}`

### 2.5 Approval

#### `GET /v1/passages/{passage_id}/approval` — Fetch the `ApprovalPayload` (`original`, `refined`, `edited`, `hunks`, `edits`, `guardrail_report`, `state`, `revision`).
- **Auth**: `read` | **Path**: `passage_id: PasId` | **Request Body**: none | **Errors**: `E_NOT_FOUND`.
- **Response (`200`)**: `{"ok": true, "data": {"passage_id": "pas_01JB8K10P1A2B3C4D5E6F7G8H9", "original": "Person re-identification (Re-ID) is the task of finding the same pedestrian again [1].", "refined": "Person re-identification (Re-ID) seeks to match the same pedestrian across cameras [1].", "edited": "Person re-identification (Re-ID) seeks to match the same pedestrian across cameras [1].", "hunks": [{"kind": "replace", "before": "is the task of finding", "after": "seeks to match", "edit_id": "edt_01JB8K40E1A2B3C4D5E6F7G8H9"}], "edits": [{"id": "edt_01JB8K40E1A2B3C4D5E6F7G8H9", "segment_id": "seg_01JB8K10S1A2B3C4D5E6F7G8H9", "op": "replace_token", "span": [33, 55], "before": "is the task of finding", "after": "seeks to match", "reason_code": "CLARITY", "justification": "Tightens verb phrase without altering citation [1].", "risk": "low"}], "guardrail_report": {"accepted": ["edt_01JB8K40E1A2B3C4D5E6F7G8H9"], "rejected": [], "warnings": [], "would_be_rewrite": false}, "state": "proposed", "revision": 2}, "meta": {"request_id": "req_01JB8K40A0B1C2D3E4F5G6H7J8", "revision": 2}}`

#### `POST /v1/passages/{passage_id}/approval/decide` — Record a human or agent approval decision on a passage (`SPEC-00 §9`).
- **Auth**: `write` | **Path**: `passage_id: PasId` | **Headers**: `If-Match: "<revision>"` (req), `Idempotency-Key` | **Body**: `{decision: "approved"|"partially_approved"|"rejected"|"rerun_requested", edit_ids?: list[EditId]}` | **Request**: `{"decision": "partially_approved", "edit_ids": ["edt_01JB8K40E1A2B3C4D5E6F7G8H9"]}` | **Errors**: `E_NOT_FOUND`, `E_PRECONDITION`, `E_CONFLICT`, `E_VALIDATION`, `E_GUARDRAIL_VIOLATION` | **Notes**: `edit_ids` is required when `decision == "partially_approved"`.
- **Response (`200`)**: `{"ok": true, "data": {"approval_id": "apr_01JB8K41A1A2B3C4D5E6F7G8H9", "passage_id": "pas_01JB8K10P1A2B3C4D5E6F7G8H9", "state": "partially_approved", "accepted_edit_ids": ["edt_01JB8K40E1A2B3C4D5E6F7G8H9"], "revision": 3, "decided_at": "2026-11-21T09:19:00.000Z"}, "meta": {"request_id": "req_01JB8K41A0B1C2D3E4F5G6H7J8", "revision": 3}}`

### 2.6 Providers, Accounts & Quota

#### `GET /v1/providers` & `POST /v1/providers` — List registered providers or register a new provider row at runtime (`CT-02`, `CT-05`).
- **Auth**: `read` (`GET`), `admin` (`POST`) | **Headers**: `Idempotency-Key` (`POST`) | **Errors**: `E_VALIDATION`, `E_CONFLICT`, `E_FORBIDDEN`.
- **`POST` Request**: `{"id": "local.vllm", "kind": "local_openai_compatible", "version": "0.1.0", "enabled": true, "priority": 50, "config": {"base_url": "http://127.0.0.1:8000/v1"}, "capabilities": {"wire_format": "xml_tags", "max_words_per_request": 2000, "max_tokens_per_request": 4096, "max_items_per_request": 20}}`
- **`POST` Response (`201`)**: `{"ok": true, "data": {"id": "local.vllm", "kind": "local_openai_compatible", "version": "0.1.0", "enabled": true, "priority": 50, "config": {"base_url": "http://127.0.0.1:8000/v1"}, "capabilities": {"wire_format": "xml_tags", "max_words_per_request": 2000, "max_tokens_per_request": 4096, "max_items_per_request": 20}, "created_at": "2026-11-21T09:15:00.000Z", "updated_at": "2026-11-21T09:15:00.000Z", "notes": ""}, "meta": {"request_id": "req_01JB8K59A0B1C2D3E4F5G6H7J8", "revision": 5}}` (`GET` returns `200` with `{"items": [ProviderRecord, ...], "next_order_after": null}`).

#### `GET /v1/providers/{id}`, `PATCH /v1/providers/{id}`, `DELETE /v1/providers/{id}` — Inspect, update, or delete a provider (`CT-05`).
- **Auth**: `read` (`GET`), `admin` (`PATCH`, `DELETE`) | **Path**: `id: str` | **Errors**: `E_NOT_FOUND`, `E_VALIDATION`, `E_FORBIDDEN` | **Notes**: `DELETE` marks dependent non-terminal jobs `failed` with `E_UNSUPPORTED_CAPABILITY` (`CT-05`).
- **`PATCH` Request**: `{"priority": 80, "capabilities": {"max_words_per_request": 1500}}` (`200` returns updated `ProviderRecord`).
- **`DELETE` Response (`200`)**: `{"ok": true, "data": {"id": "local.vllm", "deleted": true, "disabled_jobs": 0}, "meta": {"request_id": "req_01JB8K60A0B1C2D3E4F5G6H7J8", "revision": 5}}`

#### `POST /v1/providers/{id}/health` & `POST /v1/providers/{id}/enable` — Probe adapter `health()` or toggle `enabled`.
- **Auth**: `read` (`health`), `admin` (`enable`) | **Path**: `id: str` | **`enable` Request**: `{"enabled": true}` | **Errors**: `E_NOT_FOUND`, `E_PROVIDER_UNAVAILABLE`, `E_FORBIDDEN`.
- **`health` Response (`200`)**: `{"ok": true, "data": {"provider_id": "mock.local", "ok": true, "latency_ms": 0.4, "checked_at": "2026-11-21T09:15:30.000Z", "detail": "mock ready"}, "meta": {"request_id": "req_01JB8K61A0B1C2D3E4F5G6H7J8", "revision": 5}}`
- **`enable` Response (`200`)**: `{"ok": true, "data": {"id": "mock.local", "enabled": true, "updated_at": "2026-11-21T09:15:31.000Z"}, "meta": {"request_id": "req_01JB8K62A0B1C2D3E4F5G6H7J8", "revision": 5}}`

#### `GET /v1/accounts`, `POST /v1/accounts`, `PATCH /v1/accounts/{id}`, `DELETE /v1/accounts/{id}` — List, create, update, or remove provider billing accounts.
- **Auth**: `read` (`GET`), `admin` (`POST`, `PATCH`, `DELETE`) | **Path**: `id: AccId` (`PATCH`/`DELETE`) | **Errors**: `E_NOT_FOUND`, `E_VALIDATION`, `E_CONFLICT`, `E_FORBIDDEN`.
- **`POST` Request**: `{"provider_id": "mock.local", "label": "ci-mock", "plan": "free", "limits": {"words_per_request": 2500}, "enabled": true}`
- **`POST` Response (`201`)**: `{"ok": true, "data": {"id": "acc_01JB8K02M1N2P3Q4R5S6T7V8W9", "provider_id": "mock.local", "label": "ci-mock", "credential_id": null, "plan": "free", "limits": {"words_per_request": 2500}, "enabled": true, "created_at": "2026-11-21T09:15:00.000Z", "notes": ""}, "meta": {"request_id": "req_01JB8K65A0B1C2D3E4F5G6H7J8", "revision": 5}}` (`GET` returns `{"items": [Account, ...]}`; `DELETE` returns `{"id": "acc_01JB...", "deleted": true}`).

#### `POST /v1/accounts/{id}/credentials` & `POST /v1/accounts/{id}/credentials/rotate` — Write-only AES-256-GCM credential storage and key rotation (`SPEC-00 §10`).
- **Auth**: `admin` | **Path**: `id: AccId` | **Body**: `{label: str, secret: dict[str, Any]}` (`rotate` accepts `{secret?: dict[str, Any]}` to re-key with a fresh 12-byte nonce) | **Request**: `{"label": "primary-api-key", "secret": {"api_key": "sk-test-fixture-only-4321"}}` | **Errors**: `E_NOT_FOUND`, `E_VALIDATION`, `E_AUTH`, `E_FORBIDDEN`.
- **Response (`201` on create / `200` on rotate)**: `{"ok": true, "data": {"crd_id": "crd_01JB8K70C1A2B3C4D5E6F7G8H9", "account_id": "acc_01JB8K02M1N2P3Q4R5S6T7V8W9", "hint": "4321", "key_fingerprint": "4a8b1c9d", "rotated_at": "2026-11-21T09:16:00.000Z"}, "meta": {"request_id": "req_01JB8K70A0B1C2D3E4F5G6H7J8", "revision": 5}}`

#### `GET /v1/quota/usage`, `GET /v1/quota/limits`, `PUT /v1/quota/budgets` — Query SQL ledger views (`v_usage_*`), inspect hierarchical caps, or upsert a budget cap (`SPEC-00 §4`).
- **Auth**: `read` (`GET`), `admin` (`PUT`) | **`usage` Query**: `account_id?: AccId`, `provider_id?: str`, `period: "day"|"month"` | **`budgets` Body**: `{scope: str, scope_id: str, period: str, value: float, unit: "words"|"tokens"|"cost"|"requests", hard_stop: bool}` | **Errors**: `E_VALIDATION`, `E_FORBIDDEN`.
- **`PUT /v1/quota/budgets` Request**: `{"scope": "account", "scope_id": "acc_01JB8K02M1N2P3Q4R5S6T7V8W9", "period": "daily", "value": 50000.0, "unit": "words", "hard_stop": true}`
- **`GET /v1/quota/usage` Response (`200`)**: `{"ok": true, "data": {"period": "day", "period_key": "2026-11-21", "account_id": "acc_01JB8K02M1N2P3Q4R5S6T7V8W9", "provider_id": "mock.local", "requests": 1, "words_in": 1704, "words_out": 1688, "tokens_in": 2280, "tokens_out": 2250, "units_billed": 1704.0, "cost": 0.0}, "meta": {"request_id": "req_01JB8K71A0B1C2D3E4F5G6H7J8", "revision": 5}}`
- **`GET /v1/quota/limits` Response (`200`)**: `{"ok": true, "data": {"tiers": ["guardrail_hard", "provider_window", "account_daily", "account_monthly", "job_max", "global_monthly"], "budgets": [{"scope": "account", "scope_id": "acc_01JB8K02M1N2P3Q4R5S6T7V8W9", "period": "daily", "value": 50000.0, "unit": "words", "hard_stop": true, "updated_at": "2026-11-21T09:16:10.000Z"}]}, "meta": {"request_id": "req_01JB8K72A0B1C2D3E4F5G6H7J8", "revision": 5}}`

### 2.7 Agent Tool Bridge

#### `GET /v1/agent/tools` — Return provider-neutral tool definitions generated from the REST Pydantic models (`SPEC-00 §11`).
- **Auth**: `agent` or `read` | **Params**: none | **Errors**: `E_AUTH` | **Response (`200`)**: See §6.

#### `POST /v1/agent/tools/{tool_name}/call` — Invoke a tool by name with `{"arguments": {...}}` and receive the standard Ghost Pen envelope.
- **Auth**: `agent` | **Path**: `tool_name: str` | **Headers**: `Idempotency-Key`, `If-Match` | **Request**: `{"arguments": {"provider_id": "mock.local"}}` | **Errors**: `E_NOT_FOUND` (unknown tool) or any error code emitted by the mapped route.

## 3. State Machines

### 3.1 Job, Batch, and Approval Lifecycle Diagrams

```mermaid
stateDiagram-v2
    direction LR
    [*] --> created: POST /v1/jobs
    created --> planning: planner starts
    planning --> dispatching: batches persisted
    dispatching --> evaluating: POST /v1/batches/{id}/dispatch
    evaluating --> post_editing: segments scored
    post_editing --> awaiting_approval: GuardrailValidator ok
    awaiting_approval --> dispatching: POST /v1/passages/{id}/rerun
    awaiting_approval --> exporting: POST /v1/jobs/{id}/export
    exporting --> completed: artifact written
    planning --> failed: E_BUDGET_LOCKED / capability error
    dispatching --> failed: unrecoverable batch failure
    evaluating --> failed: evaluator error
    post_editing --> failed: E_GUARDRAIL_VIOLATION (fatal)
    failed --> planning: POST /v1/jobs/{id}/replan
    created --> cancelled: POST /v1/jobs/{id}/cancel
    planning --> cancelled: POST /v1/jobs/{id}/cancel
    dispatching --> cancelled: POST /v1/jobs/{id}/cancel
    awaiting_approval --> cancelled: POST /v1/jobs/{id}/cancel
```

```mermaid
stateDiagram-v2
    direction LR
    state "Batch Lifecycle" as B {
        [*] --> planned: job planning
        planned --> dispatched: POST /v1/batches/{id}/dispatch
        dispatched --> completed: IntegrityReport.ok
        dispatched --> needs_recovery: E_DELIMITER_INTEGRITY
        needs_recovery --> completed: POST /v1/batches/{id}/recover
        needs_recovery --> failed: recovery exhausted
        dispatched --> failed: upstream fatal
    }
    state "Approval Lifecycle" as A {
        [*] --> draft: passage ingested
        draft --> proposed: post_editing done
        proposed --> approved: decide(approved)
        proposed --> partially_approved: decide(partially_approved)
        proposed --> rejected: decide(rejected)
        proposed --> rerun_requested: decide(rerun_requested)
        rerun_requested --> proposed: rerun completed
        approved --> exported: POST /v1/jobs/{id}/export
        partially_approved --> exported: POST /v1/jobs/{id}/export
    }
```

### 3.2 Transition & Illegal-Attempt Table

| Aggregate | From State | To State | Driving Endpoint / Trigger | Illegal Attempt Error |
|---|---|---|---|---|
| `Job` | `created` | `planning` $\to$ `dispatching` | `POST /v1/jobs` (inline planner) | `402 E_BUDGET_LOCKED`, `400 E_UNSUPPORTED_CAPABILITY` |
| `Job` | `dispatching` | `evaluating` $\to$ `post_editing` $\to$ `awaiting_approval` | `POST /v1/batches/{batch_id}/dispatch` (when all batches reach `completed`) | `409 E_CONFLICT` (`details: {"from": "<state>", "to": "dispatching"}`) |
| `Job` | `awaiting_approval` | `dispatching` | `POST /v1/passages/{passage_id}/rerun` | `409 E_CONFLICT` (if `completed`/`cancelled` or `rerun_count` cap hit) |
| `Job` | `awaiting_approval` | `exporting` $\to$ `completed` | `POST /v1/jobs/{job_id}/export` | `409 E_APPROVAL_REQUIRED` (any passage not `approved`/`partially_approved`) |
| `Job` | `failed` \| `dispatching` | `planning` $\to$ `dispatching` | `POST /v1/jobs/{job_id}/replan` | `409 E_CONFLICT` (if `completed` or `cancelled`) |
| `Job` | non-terminal | `cancelled` | `POST /v1/jobs/{job_id}/cancel` | `409 E_CONFLICT` (if `completed` or `cancelled`) |
| `Batch` | `planned` | `dispatched` $\to$ `completed` \| `needs_recovery` \| `failed` | `POST /v1/batches/{batch_id}/dispatch` | `409 E_CONFLICT` (if `completed`), `502 E_DELIMITER_INTEGRITY` |
| `Batch` | `needs_recovery` | `completed` \| `failed` | `POST /v1/batches/{batch_id}/recover` | `409 E_CONFLICT` (if state $\neq$ `needs_recovery`), `502 E_DELIMITER_INTEGRITY` |
| `Approval` | `draft` \| `rerun_requested` | `proposed` | `GuardrailValidator` finishes after batch evaluation | `422 E_GUARDRAIL_VIOLATION` |
| `Approval` | `proposed` | `approved` \| `partially_approved` \| `rejected` \| `rerun_requested` | `POST /v1/passages/{passage_id}/approval/decide` | `412 E_PRECONDITION` (stale `If-Match`), `409 E_CONFLICT` (if `exported`) |
| `Approval` | `approved` \| `partially_approved` | `exported` | `POST /v1/jobs/{job_id}/export` | `409 E_APPROVAL_REQUIRED` |

## 4. Long-Running Work & SSE Event Catalogue

Routes that initiate asynchronous or multi-stage work (`POST /v1/documents/ingest`, `POST /v1/jobs`, `POST /v1/passages/{passage_id}/rerun`) return `202 Accepted`. Agents either poll `GET /v1/jobs/{job_id}` or stream `GET /v1/jobs/{job_id}/events?since=<seq>`. Each SSE event frame emits `id: <seq>`, `event: <type>`, and `data: {"seq": <int>, "at": "<ISO-8601>", "type": "<type>", "payload": {...}}`:

| Event `type` | Trigger | `payload` Shape (JSON) |
|---|---|---|
| `job.created` | `POST /v1/jobs` persisted job row | `{"job_id": "job_01JB8K20J1A2B3C4D5E6F7G8H9", "doc_id": "doc_01JB8K10H2J3K4M5N6P7Q8R9S0", "provider_id": "mock.local", "account_id": "acc_01JB8K02M1N2P3Q4R5S6T7V8W9", "estimate": {"words": 1704, "cost": 0.0}}` |
| `batch.planned` | Planner packed batch (`CT-07`, `CT-08`) | `{"batch_id": "bat_01JB8K20B1A2B3C4D5E6F7G8H9", "items": 24, "words": 1704, "wire_format": "xml_tags"}` |
| `quota.reserved` | `QuotaLedger.reserve()` wrote `held` row | `{"reservation_id": "rsv_01JB8K31V1A2B3C4D5E6F7G8H9", "batch_id": "bat_01JB8K20B1A2B3C4D5E6F7G8H9", "words": 1704, "cost": 0.0, "expires_at": "2026-11-21T09:32:00.000Z"}` |
| `provider.called` | `provider.refine()` returned & ledger reconciled | `{"request_id": "req_01JB8K31R1A2B3C4D5E6F7G8H9", "batch_id": "bat_01JB8K20B1A2B3C4D5E6F7G8H9", "words_in": 1704, "words_out": 1688, "latency_ms": 18.5, "outcome": "succeeded"}` |
| `integrity.repaired` | `Reassembler` recovered wire framing (`CT-09`) | `{"batch_id": "bat_01JB8K20B1A2B3C4D5E6F7G8H9", "strategy": "structural_resync", "expected": 24, "recovered": 24, "notes": ["repaired_by:structural_resync"]}` |
| `segments.evaluated` | Evaluator plugin + offline heuristics ran | `{"batch_id": "bat_01JB8K20B1A2B3C4D5E6F7G8H9", "passed": 82, "flagged": 8, "failed": 0, "mean_score": 0.88}` |
| `edits.proposed` | `GuardrailValidator` validated `MicroEdit`s (`CT-12..16`) | `{"passage_id": "pas_01JB8K10P1A2B3C4D5E6F7G8H9", "approval_id": "apr_01JB8K41A1A2B3C4D5E6F7G8H9", "accepted": 1, "rejected": 0, "would_be_rewrite": false}` |
| `approval.decided` | `POST /v1/passages/{id}/approval/decide` committed | `{"passage_id": "pas_01JB8K10P1A2B3C4D5E6F7G8H9", "approval_id": "apr_01JB8K41A1A2B3C4D5E6F7G8H9", "state": "approved", "accepted_edits": 1, "revision": 3}` |
| `export.written` | `POST /v1/jobs/{id}/export` wrote artifact | `{"export_id": "exp_01JB8K50E1A2B3C4D5E6F7G8H9", "format": "json", "path": "exports/paper_a_refined.json", "passages": 24}` |
| `job.failed` | Terminal failure persisted with recovery action (`CT-06`) | `{"code": "E_DELIMITER_INTEGRITY", "message": "Response violated delimiter integrity invariants", "retryable": true, "recovery_action": "replan", "batch_id": "bat_01JB8K20B1A2B3C4D5E6F7G8H9"}` |

## 5. Error Catalogue (`SPEC-00 §7`)

Every error response carries `error.code`, `error.http_status`, `error.retryable`, `error.request_id`, and a structured `error.details` object matching `src/aesp/core/errors.py`:

| Code | HTTP | Retryable | Meaning | Exact `error.details` Object for Agent Branching |
|---|---|---|---|---|
| `E_VALIDATION` | 422 | `false` | Payload failed schema validation | `{"issues": [{"field": "period", "level": "error", "message": "must be 'day' or 'month'"}]}` |
| `E_AUTH` | 401 | `false` | Missing/invalid API key or undecryptable vault key | `{"credential_id": "crd_01JB8K70C1A2B3C4D5E6F7G8H9", "expected_fingerprint": "4a8b1c9d", "actual_fingerprint": "9f0e1d2c"}` |
| `E_FORBIDDEN` | 403 | `false` | Key lacks scope for this operation | `{"required_scope": "admin", "granted_scopes": ["read", "write"]}` |
| `E_NOT_FOUND` | 404 | `false` | Unknown entity id | `{"kind": "passage", "id": "pas_01JB8K10P1A2B3C4D5E6F7G8H9"}` |
| `E_CONFLICT` | 409 | `false` | Illegal state transition or duplicate entity | `{"from": "completed", "to": "dispatching", "entity": "job", "id": "job_01JB8K20J1A2B3C4D5E6F7G8H9"}` |
| `E_IDEMPOTENCY` | 409 | `false` | Same `Idempotency-Key` with different payload hash | `{"key": "idem-job-01", "scope": "POST /v1/jobs", "expected_hash": "sha256:aa11...", "actual_hash": "sha256:bb22..."}` |
| `E_UNSUPPORTED_CAPABILITY` | 400 | `false` | Provider/account cannot satisfy request | `{"provider_id": "mock.local", "capability": "streaming", "requested": true, "supported": false}` |
| `E_QUOTA_EXCEEDED` | 429 | `true` | Next request would breach an active budget cap | `{"scope": "account_daily", "limit": 50000.0, "used": 49100.0, "requested": 1704.0, "unit": "words"}` |
| `E_BUDGET_LOCKED` | 402 | `false` | Job estimate breaches a cap; needs `allow_overage=true` | `{"scope": "job_max", "limit": 20000.0, "used": 0.0, "requested": 24500.0, "unit": "words"}` |
| `E_RATE_LIMITED` | 429 | `true` | Provider RPM or concurrency window saturated | `{"provider_id": "mock.local", "window": "requests_per_minute", "limit": 60, "used": 60, "retry_after_s": 12}` |
| `E_PROVIDER_UNAVAILABLE` | 503 | `true` | Health check failed or circuit open | `{"provider_id": "mock.local", "detail": "connection refused", "checked_at": "2026-11-21T09:15:30.000Z"}` |
| `E_PROVIDER_UPSTREAM` | 502 | `true`* | Provider returned an unusable or 5xx response | `{"provider_id": "mock.local", "request_id": "req_01JB8K31R1A2B3C4D5E6F7G8H9", "upstream_status": 503, "recovery_action": "retry"}` (*adapter classifier overrides `retryable`) |
| `E_PROVIDER_SCHEMA` | 502 | `false` | Response violated adapter wire schema | `{"provider_id": "mock.local", "request_id": "req_01JB8K31R1A2B3C4D5E6F7G8H9", "wire_format": "json_array", "violation": "missing_items_key"}` |
| `E_DELIMITER_INTEGRITY` | 502 | `true` | Reassembly mismatch (`IntegrityReport`) | `{"integrity": {"expected": 24, "recovered": 22, "missing": ["itm_01JB8K20M1A2B3C4D5E6F7G8H9"], "duplicated": [], "unexpected": [], "order_ok": true, "checksum_ok": false, "strategy": "structural", "notes": []}}` |
| `E_GUARDRAIL_VIOLATION` | 422 | `false` | Proposed edit broke `SPEC-00 §9` rules | `{"rule": "CT-15", "segment_id": "seg_01JB8K10S1A2B3C4D5E6F7G8H9", "token_similarity": 0.58, "min_similarity": 0.72, "would_be_rewrite": true}` |
| `E_APPROVAL_REQUIRED` | 409 | `false` | Export attempted before all passages approved | `{"job_id": "job_01JB8K20J1A2B3C4D5E6F7G8H9", "unapproved_passage_ids": ["pas_01JB8K10P1A2B3C4D5E6F7G8H9"], "counts": {"proposed": 1, "approved": 23}}` |
| `E_PRECONDITION` | 412 | `false` | `If-Match` revision mismatch | `{"entity": "approval", "id": "apr_01JB8K41A1A2B3C4D5E6F7G8H9", "expected_revision": 2, "actual_revision": 3}` |
| `E_INTERNAL` | 500 | `true` | Unexpected error; always carries `request_id` | `{"component": "dispatcher", "recovery_action": "retry"}` |

## 6. Agent Tool-Calling Schema

### 6.1 Provider-Neutral Definition & 1:1 Wire Mappings

`GET /v1/agent/tools` returns `data.tools`, an array of provider-neutral tool definitions generated directly from Ghost Pen's Pydantic models (`SPEC-00 §11`):
```json
{"name": "create_job", "description": "Create a refinement job for an ingested document and plan batches.", "input_schema": {"type": "object", "required": ["doc_id", "provider_id", "account_id"], "properties": {"doc_id": {"type": "string", "pattern": "^doc_[0-9A-HJKMNP-TV-Z]{26}$"}, "provider_id": {"type": "string"}, "account_id": {"type": "string", "pattern": "^acc_[0-9A-HJKMNP-TV-Z]{26}$"}, "options": {"type": "object"}}, "additionalProperties": false}, "returns": {"type": "object", "required": ["id", "state", "batches_planned", "estimate"], "properties": {"id": {"type": "string"}, "state": {"type": "string"}, "batches_planned": {"type": "integer"}, "estimate": {"type": "object"}}}, "examples": [{"arguments": {"doc_id": "doc_01JB8K10H2J3K4M5N6P7Q8R9S0", "provider_id": "mock.local", "account_id": "acc_01JB8K02M1N2P3Q4R5S6T7V8W9", "options": {"target_style": "academic_ieee"}}}], "version": "1.0.0", "deprecated": false}
```
- **OpenAI `tools`**: `{"type": "function", "function": {"name": t.name, "description": t.description, "parameters": t.input_schema, "strict": true}}`.
- **Anthropic `tools`**: `{"name": t.name, "description": t.description, "input_schema": t.input_schema}`.
- **MCP `tools/list`**: `{"name": t.name, "description": t.description, "inputSchema": t.input_schema, "outputSchema": t.returns}`.

### 6.2 Core Agent Tool Catalogue (12 Tools)

| Tool `name` | Mapped Route | `input_schema` Properties (`*` = required) | `returns` Shape (`data`) |
|---|---|---|---|
| `ingest_document` | `POST /v1/documents/ingest` | `path*`: `str`, `profile*`: `str`, `kind`: `str` | `{doc_id, passages, words, report}` |
| `list_passages` | `GET /v1/documents/{doc_id}/passages` | `doc_id*`: `DocId`, `page`: `int`, `status`: `SegmentStatus`, `order_after`: `PasId`, `limit`: `int` | `{items: [Passage], next_order_after}` |
| `create_job` | `POST /v1/jobs` | `doc_id*`: `DocId`, `provider_id*`: `str`, `account_id*`: `AccId`, `options`: `object`, `allow_overage`: `bool` | `{id, state, revision, estimate, batches_planned}` |
| `get_job` | `GET /v1/jobs/{job_id}` | `job_id*`: `JobId` | `{id, state, revision, batches, approvals, error}` |
| `dispatch_batch` | `POST /v1/batches/{batch_id}/dispatch` | `batch_id*`: `BatId` | `{batch_id, state, request_id, reservation_id, usage, integrity}` |
| `recover_batch` | `POST /v1/batches/{batch_id}/recover` | `batch_id*`: `BatId`, `strategy*`: `"structural"\|"count"\|"semantic"` | `{batch_id, state, integrity}` |
| `rerun_passages` | `POST /v1/passages/{passage_id}/rerun` | `passage_id*`: `PasId`, `selector*`: `{only_flagged?, score_below?, segment_ids?}`, `provider_id`: `str`, `account_id`: `AccId` | `{passage_id, batch_id, selected_segments, estimated_words}` |
| `get_approval` | `GET /v1/passages/{passage_id}/approval` | `passage_id*`: `PasId` | `ApprovalPayload` (`original`, `refined`, `edited`, `hunks`, `edits`, `guardrail_report`, `state`, `revision`) |
| `decide_approval` | `POST /v1/passages/{passage_id}/approval/decide` | `passage_id*`: `PasId`, `decision*`: `ApprovalState`, `revision*`: `int`, `edit_ids`: `list[EditId]` | `{approval_id, passage_id, state, accepted_edit_ids, revision, decided_at}` |
| `export_job` | `POST /v1/jobs/{job_id}/export` | `job_id*`: `JobId`, `format*`: `"json"\|"markdown"\|"docx"\|"pdf_overlay"`, `out_path`: `str` | `{export_id, job_id, state, format, path, passages_exported}` |
| `provider_health` | `POST /v1/providers/{id}/health` | `provider_id*`: `str` | `{provider_id, ok, latency_ms, checked_at, detail}` |
| `quota_usage` | `GET /v1/quota/usage` | `period*`: `"day"\|"month"`, `account_id`: `AccId`, `provider_id`: `str` | `{period, period_key, account_id, provider_id, requests, words_in, words_out, cost}` |

### 6.3 Worked Multi-Step Agent Transcript (PDF Path $\to$ Approved Export)

Each entry shows the agent request to `POST /v1/agent/tools/{tool}/call` and the observed envelope:
```json
[
  {"step": 1, "tool": "provider_health", "request": {"arguments": {"provider_id": "mock.local"}}, "response": {"ok": true, "data": {"provider_id": "mock.local", "ok": true, "latency_ms": 0.3, "checked_at": "2026-11-21T09:15:00.000Z", "detail": "mock ready"}, "meta": {"request_id": "req_01JB8K80A0B1C2D3E4F5G6H7J1", "revision": 1}}},
  {"step": 2, "tool": "quota_usage", "request": {"arguments": {"account_id": "acc_01JB8K02M1N2P3Q4R5S6T7V8W9", "provider_id": "mock.local", "period": "day"}}, "response": {"ok": true, "data": {"period": "day", "period_key": "2026-11-21", "account_id": "acc_01JB8K02M1N2P3Q4R5S6T7V8W9", "provider_id": "mock.local", "requests": 0, "words_in": 0, "words_out": 0, "cost": 0.0}, "meta": {"request_id": "req_01JB8K80A0B1C2D3E4F5G6H7J2", "revision": 1}}},
  {"step": 3, "tool": "ingest_document", "request": {"arguments": {"path": "fixtures/paper_a_v5_humanized_opus.pdf", "profile": "turnitin_ai", "kind": "ai_writing"}}, "response": {"ok": true, "data": {"doc_id": "doc_01JB8K10H2J3K4M5N6P7Q8R9S0", "passages": 24, "words": 1704, "report": {"pages": 16, "passages": 24, "passage_words_total": 1704}}, "meta": {"request_id": "req_01JB8K80A0B1C2D3E4F5G6H7J3", "revision": 1}}},
  {"step": 4, "tool": "create_job", "request": {"arguments": {"doc_id": "doc_01JB8K10H2J3K4M5N6P7Q8R9S0", "provider_id": "mock.local", "account_id": "acc_01JB8K02M1N2P3Q4R5S6T7V8W9", "options": {"target_style": "academic_ieee"}}}, "response": {"ok": true, "data": {"id": "job_01JB8K20J1A2B3C4D5E6F7G8H9", "state": "dispatching", "revision": 1, "batches_planned": 1, "estimate": {"words": 1704, "cost": 0.0}}, "meta": {"request_id": "req_01JB8K80A0B1C2D3E4F5G6H7J4", "revision": 2}}},
  {"step": 5, "tool": "dispatch_batch", "request": {"arguments": {"batch_id": "bat_01JB8K20B1A2B3C4D5E6F7G8H9"}}, "response": {"ok": true, "data": {"batch_id": "bat_01JB8K20B1A2B3C4D5E6F7G8H9", "state": "needs_recovery", "request_id": "req_01JB8K31R1A2B3C4D5E6F7G8H9", "integrity": {"expected": 24, "recovered": 23, "missing": ["itm_01JB8K20M1A2B3C4D5E6F7G8H9"], "order_ok": true, "checksum_ok": true}}, "meta": {"request_id": "req_01JB8K80A0B1C2D3E4F5G6H7J5", "revision": 3}}},
  {"step": 6, "tool": "recover_batch", "request": {"arguments": {"batch_id": "bat_01JB8K20B1A2B3C4D5E6F7G8H9", "strategy": "structural"}}, "response": {"ok": true, "data": {"batch_id": "bat_01JB8K20B1A2B3C4D5E6F7G8H9", "state": "completed", "integrity": {"expected": 24, "recovered": 24, "missing": [], "order_ok": true, "checksum_ok": true, "strategy": "structural_resync"}}, "meta": {"request_id": "req_01JB8K80A0B1C2D3E4F5G6H7J6", "revision": 4}}},
  {"step": 7, "tool": "list_passages", "request": {"arguments": {"doc_id": "doc_01JB8K10H2J3K4M5N6P7Q8R9S0", "status": "flagged"}}, "response": {"ok": true, "data": {"items": [{"id": "pas_01JB8K10P1A2B3C4D5E6F7G8H9", "order": 0, "page": 3, "segments": [{"id": "seg_01JB8K10S1A2B3C4D5E6F7G8H9", "status": "flagged", "score": 0.42, "reasons": ["repeated_3gram"], "rerun_count": 0}]}], "next_order_after": null}, "meta": {"request_id": "req_01JB8K80A0B1C2D3E4F5G6H7J7", "revision": 4}}},
  {"step": 8, "tool": "rerun_passages", "request": {"arguments": {"passage_id": "pas_01JB8K10P1A2B3C4D5E6F7G8H9", "selector": {"only_flagged": true}}}, "response": {"ok": true, "data": {"passage_id": "pas_01JB8K10P1A2B3C4D5E6F7G8H9", "batch_id": "bat_01JB8K25B1A2B3C4D5E6F7G8H9", "selected_segments": ["seg_01JB8K10S1A2B3C4D5E6F7G8H9"], "estimated_words": 34}, "meta": {"request_id": "req_01JB8K80A0B1C2D3E4F5G6H7J8", "revision": 5}}},
  {"step": 9, "tool": "dispatch_batch", "request": {"arguments": {"batch_id": "bat_01JB8K25B1A2B3C4D5E6F7G8H9"}}, "response": {"ok": true, "data": {"batch_id": "bat_01JB8K25B1A2B3C4D5E6F7G8H9", "state": "completed", "request_id": "req_01JB8K35R1A2B3C4D5E6F7G8H9", "integrity": {"expected": 1, "recovered": 1, "order_ok": true, "checksum_ok": true}}, "meta": {"request_id": "req_01JB8K80A0B1C2D3E4F5G6H7J9", "revision": 6}}},
  {"step": 10, "tool": "get_job", "request": {"arguments": {"job_id": "job_01JB8K20J1A2B3C4D5E6F7G8H9"}}, "response": {"ok": true, "data": {"id": "job_01JB8K20J1A2B3C4D5E6F7G8H9", "state": "awaiting_approval", "revision": 6, "batches": {"completed": 2}, "approvals": {"proposed": 1, "approved": 23}, "error": null}, "meta": {"request_id": "req_01JB8K80A0B1C2D3E4F5G6H7K0", "revision": 6}}},
  {"step": 11, "tool": "get_approval", "request": {"arguments": {"passage_id": "pas_01JB8K10P1A2B3C4D5E6F7G8H9"}}, "response": {"ok": true, "data": {"passage_id": "pas_01JB8K10P1A2B3C4D5E6F7G8H9", "state": "proposed", "revision": 2, "edits": [{"id": "edt_01JB8K40E1A2B3C4D5E6F7G8H9", "op": "replace_token", "risk": "low"}], "guardrail_report": {"accepted": ["edt_01JB8K40E1A2B3C4D5E6F7G8H9"], "rejected": [], "would_be_rewrite": false}}, "meta": {"request_id": "req_01JB8K80A0B1C2D3E4F5G6H7K1", "revision": 6}}},
  {"step": 12, "tool": "decide_approval", "request": {"arguments": {"passage_id": "pas_01JB8K10P1A2B3C4D5E6F7G8H9", "decision": "approved", "revision": 2}}, "response": {"ok": true, "data": {"approval_id": "apr_01JB8K41A1A2B3C4D5E6F7G8H9", "passage_id": "pas_01JB8K10P1A2B3C4D5E6F7G8H9", "state": "approved", "revision": 3}, "meta": {"request_id": "req_01JB8K80A0B1C2D3E4F5G6H7K2", "revision": 7}}},
  {"step": 13, "tool": "export_job", "request": {"arguments": {"job_id": "job_01JB8K20J1A2B3C4D5E6F7G8H9", "format": "json", "out_path": "exports/paper_a_refined.json"}}, "response": {"ok": true, "data": {"export_id": "exp_01JB8K50E1A2B3C4D5E6F7G8H9", "job_id": "job_01JB8K20J1A2B3C4D5E6F7G8H9", "state": "completed", "format": "json", "path": "exports/paper_a_refined.json", "passages_exported": 24}, "meta": {"request_id": "req_01JB8K80A0B1C2D3E4F5G6H7K3", "revision": 8}}}
]
```

## 7. Versioning & Compatibility

- **Additive-Only Rule in `/v1`**: Response payloads, SSE events, and tool `returns` schemas may add optional keys at any time; agents must ignore unknown fields. Existing field names, types, ULID prefixes, and `ErrorCode` values in `/v1` are immutable (`SPEC-00 §7`).
- **`/v2` Trigger Conditions**: A `/v2` namespace is introduced **only** if (a) a new required property is added to an existing request or tool input schema, (b) an existing response property is removed or changes type, (c) a state machine removes a documented transition edge, or (d) an `ErrorCode` changes HTTP status or retryability semantics.
- **Deprecation Headers**: Endpoints or tool fields scheduled for sunset emit RFC 8594 headers `Deprecation: true`, `Sunset: <HTTP-date>` (minimum 90 days notice), and `Link: </v2/...>; rel="successor-version"`.
- **Tool Schema Change Announcement to Agents**:
  1. Every tool object in `GET /v1/agent/tools` includes `"version": "<semver>"`, `"deprecated": bool`, and `"sunset_at": "<ISO-8601>|null"`.
  2. Any hot reload (`POST /v1/config/reload`) or plugin registration that alters tool schemas increments `X-Config-Revision` and `meta.revision`.
  3. Agents key their tool cache by `X-Config-Revision` (or poll `GET /v1/config/revision`) and re-fetch `GET /v1/agent/tools` whenever the revision advances.
