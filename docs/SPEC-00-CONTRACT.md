# SPEC-00 — Contract of Invariants

This specification is authored by the orchestrator and is **binding** for every module, document
and test in AESP. Typing `CT-xx` refers to a contract test that must exist.

---

## 1. Extension-first principles (CT-01 … CT-06)

| # | Invariant | Enforcement |
|---|---|---|
| CT-01 | **Provider-agnostic core.** No module outside `src/aesp/providers/` may reference a provider id, product name, endpoint, price or payload shape. The core only knows `RefinementProvider`. | `tests/test_no_provider_names.py` greps `src/` for a denylist read from `config/forbidden_terms.yaml`. |
| CT-02 | **Registry over enum.** Provider kinds are discovered at runtime from (a) Python entry points in group `aesp.providers`, (b) YAML adapters in `config/providers/*.yaml`, (c) rows in the `providers` table. Adding a provider = adding data or a plugin, **never** editing core code. | `tests/test_registry.py` registers a provider in a tmp dir at runtime and calls it. |
| CT-03 | **Capability negotiation, not capability assumptions.** Every adapter publishes a `ProviderCapabilities` document (limits, wire format, supports_* flags, pricing). The planner reads capabilities; it never assumes them. | `tests/test_capabilities.py` |
| CT-04 | **Total configurability.** Every numeric limit, model name, endpoint, timeout, retry policy, prompt template and guardrail threshold is data (config table/file), reloadable **without restart** (`POST /v1/config/reload`). | `tests/test_hot_reload.py` changes a limit and observes the next batch shrink. |
| CT-05 | **Add / remove / update at runtime.** Providers, accounts, evaluators, post-edit rules and exporters support create / update / disable / delete through the API and survive restart. Deleting a provider disables dependent jobs with `E_UNSUPPORTED_CAPABILITY`, never crashes. | `tests/test_lifecycle.py` |
| CT-06 | **No dead ends.** Any hard failure path must terminate in a persisted state with a machine-readable error and a recovery action (`retry`, `replan`, `escalate`, `abandon`) recorded in `job_events`. | `tests/test_terminal_states.py` |

## 2. Identity and temporal format

- `DocId` `doc_<ULID>`, `PasId` `pas_<ULID>` (highlighted passage), `SegId` `seg_<ULID>` (sentence-level
  unit inside a passage), `BatId` `bat_<ULID>`, `ItemId` `itm_<ULID>`, `JobId` `job_<ULID>`,
  `ReqId` `req_<ULID>`, `EditId` `edt_<ULID>`, `AprId` `apr_<ULID>`, `AccId` `acc_<ULID>`.
- ULID: 48-bit ms timestamp + 80-bit randomness, Crockford base32, 26 chars, lexicographically sortable.
- All timestamps are `datetime` in UTC, serialized `YYYY-MM-DDTHH:MM:SS.sssZ`.
- **Monotonic ordering** is guaranteed by ULID alone; never by `created_at` in a sort.

## 3. Provider contract

```python
class RefinementProvider(Protocol):
    id: str                      # "provider.variant" e.g. "official.rewrite", "local.ollama"
    version: str                 # adapter semver
    def capabilities(self) -> ProviderCapabilities: ...
    def validate_config(self, cfg: Mapping[str, Any]) -> list[ConfigIssue]: ...
    async def refine(self, request: RefineRequest) -> RefineResponse: ...
    def estimate(self, request: RefineRequest) -> UsageEstimate: ...
    async def health(self) -> ProviderHealth: ...
```

`ProviderCapabilities` (all fields data-driven, never hardcoded):

```yaml
{{{
wire_format: xml_tags | tagged_numeric | json_array | opaque_uuid | custom
max_words_per_request: 3000
max_tokens_per_request: 4096
max_items_per_request: 40
rate_limit: {requests_per_minute: 60, concurrent: 4, burst: 8}
pricing: {unit: words, per_unit: 0.00002, currency: USD, min_charge: 0.0}
supports: {json_mode: true, segment_status: true, streaming: false, temperature: true, system_prompt: true}
delimiters: {item_open: "<AESP_ITEM id=\"{id}\">", item_close: "</AESP_ITEM>", batch_open: "...", batch_close: "..."}
retry: {max_attempts: 4, backoff: exponential_jitter, retry_on: [429, 500, 502, 503, 504, timeout]}
}}}
```

Rules:

- `RefineRequest` / `RefineResponse` are **the only** cross-boundary types (§5). An adapter may not
  leak vendor SDK objects upward.
- Adapters translate vendor errors into `AespError` codes (§7). An unrecognised vendor error becomes
  `E_PROVIDER_UPSTREAM` with `retryable` decided by the adapter's own classifier.
- Every adapter ships a `fixtures/<provider-id>/*.json` golden pair (request/response) used by tests.

## 4. Quota and budget model

1. **Reserve → call → reconcile.** Before dispatch, `QuotaLedger.reserve(estimate)` writes a
   `reservations` row in state `held`. After the response, `reconcile(actual)` moves it to
   `committed` (or `released` on failure). A crashed run leaves `held` rows that a sweeper releases
   after `reservation_ttl` (default 15 min).
2. **Caps are hierarchical**: `guardrail_hard` (per-request), `provider_window` (RPM/concurrency),
   `account_daily`, `account_monthly`, `job_max`, `global_monthly`. The most restrictive wins.
3. **Enforcement points**: `POST /v1/batches/{id}/dispatch` refuses with `E_QUOTA_EXCEEDED` when the
   next request would breach any cap; `POST /v1/jobs` refuses with `E_BUDGET_LOCKED` when the job's
   estimate alone breaches a cap (`?allow_overage=true` is the only override, and it is audited).
4. **Accounting truth** is the `usage_ledger` table: one row per request with `provider_id`,
   `account_id`, `job_id`, `batch_id`, `words_in/out`, `tokens_in/out`, `units_billed`, `cost`,
   `currency`, `latency_ms`, `outcome`. Aggregations are SQL views, never recomputed in Python.
5. **Estimation before spending.** `estimate()` is mandatory; if an adapter cannot estimate, it
   returns `UsageEstimate(unknown=True)` and the planner uses `chars/4.2` heuristics plus the
   account's observed `words_per_unit` rolling average.

## 5. Cross-boundary types (source of truth for docs)

```python
class Passage(BaseModel):
    id: PasId; doc_id: DocId; order: int
    page: int; bbox: [float, float, float, float]
    text: str; refined_text: str | None
    context_before: str; context_after: str
    highlight: HighlightMeta       # color hex, extractor, confidence
    segments: list[Segment]

class Segment(BaseModel):
    id: SegId; passage_id: PasId; order: int
    text: str; char_span: [int, int]
    status: Literal["pending","passed","flagged","refined","failed","skipped"]
    score: float | None; reasons: list[str]

class RefineRequest(BaseModel):
    batch_id: BatId; provider_id: str; account_id: AccId
    task: Literal["refine","evaluate","rerun"]
    instructions: str              # rendered from a template id + variables
    items: list[RefineItem]        # id, text, context_before, context_after, target_style
    wire: WireSpec                 # resolved from capabilities; recorded for audit

class RefineResponse(BaseModel):
    batch_id: BatId; provider_id: str; request_id: ReqId
    items: list[RefineItemResult]  # item_id, refined_text, segments, raw_span
    usage: Usage; raw: str; integrity: IntegrityReport
```

## 6. Batching invariants (CT-07 … CT-11)

| # | Invariant |
|---|---|
| CT-07 | A batch never exceeds `min(capabilities.max_words_per_request, account.words_per_request, guardrail_hard)`. Packing is first-fit-decreasing on word count with order restored after packing. |
| CT-08 | Item ids inside the wire are the `ItemId`s from the database; the mapping `batch_item.item_id ↔ wire id` is persisted **before** dispatch, so a crash is recoverable. |
| CT-09 | Reassembly must succeed or fail **loudly**: `IntegrityReport{expected, recovered, missing[], duplicated[], order_ok, checksum_ok}`; anything other than `expected == recovered` raises `E_DELIMITER_INTEGRITY` and marks the batch `needs_recovery`. |
| CT-10 | Every literal delimiter-like sequence in source text is escaped before packing (`‹‹` form) and un-escaped on reassembly; the number of escapes is stored per item and verified. |
| CT-11 | A refinement may never change the number of `ItemId`s, nor attach text to an id that was not in the request. Extra ids ⇒ whole response rejected. |

## 7. Error taxonomy (exhaustive; codes are stable API)

| Code | HTTP | Retryable | Meaning |
|---|---|---|---|
| `E_VALIDATION` | 422 | no | Payload failed schema validation; `details.issues[]` |
| `E_AUTH` | 401 | no | Missing/invalid API key or account credential |
| `E_FORBIDDEN` | 403 | no | Key lacks the scope for this operation |
| `E_NOT_FOUND` | 404 | no | Unknown id |
| `E_CONFLICT` | 409 | no | Illegal state transition (`details.from`, `details.to`) |
| `E_IDEMPOTENCY` | 409 | no | Same `Idempotency-Key` with a different body |
| `E_UNSUPPORTED_CAPABILITY` | 400 | no | Provider/account cannot satisfy the request |
| `E_QUOTA_EXCEEDED` | 429 | yes | Next request would breach a cap; `details.scope` |
| `E_BUDGET_LOCKED` | 402 | no | Job estimate breaches a cap; needs `allow_overage` |
| `E_RATE_LIMITED` | 429 | yes | Provider window saturated; `Retry-After` |
| `E_PROVIDER_UNAVAILABLE` | 503 | yes | Health check failed / circuit open |
| `E_PROVIDER_UPSTREAM` | 502 | maybe | Provider returned an unusable response |
| `E_PROVIDER_SCHEMA` | 502 | no | Response violated the adapter's schema (vendor change) |
| `E_DELIMITER_INTEGRITY` | 502 | yes | Reassembly mismatch; see `IntegrityReport` |
| `E_GUARDRAIL_VIOLATION` | 422 | no | A proposed edit broke §9 rules |
| `E_APPROVAL_REQUIRED` | 409 | no | Export attempted before approval |
| `E_PRECONDITION` | 412 | no | ETag / revision mismatch |
| `E_INTERNAL` | 500 | maybe | Unexpected; always carries `request_id` |

## 8. Segment-level evaluation

- Statuses are normalised to `pending|passed|flagged|refined|failed|skipped`. Unknown provider
  labels are mapped by an **evaluator plugin** (`config/evaluators/*.yaml`), never by `if/elif` in core.
- A passage is `flagged` if any of its segments is `flagged`.
- `POST /v1/passages/{id}/rerun` and `POST /v1/batches/{id}/rerun` accept an explicit
  `selector` (`{"segment_ids": [...]}` / `{"only_flagged": true}` / `{"score_below": 0.6}`) so quota
  is only spent on what needs work.
- Rerun policies are data: `max_reruns_per_segment`, `escalate_after`, `fallback_provider_id`.

## 9. Post-edit guardrails (CT-12 … CT-16)

The post-edit agent output is a list of `MicroEdit` operations over the refined draft:

```python
class MicroEdit(BaseModel):
    id: EditId; segment_id: SegId
    op: Literal["replace_token","insert_token","delete_token","fix_punctuation","fix_capitalisation"]
    span: [int, int]                # char offsets into refined draft
    before: str; after: str
    reason_code: Literal["GRAMMAR","TECH_TERM","FACTUAL_ACCURACY","CLARITY","TYPO"]
    justification: str              # <= 240 chars, must reference the observable problem
    risk: Literal["low","medium","high"]
```

Hard rules, validated by `GuardrailValidator` **after** the model speaks and **before** the user sees it:

| # | Rule |
|---|---|
| CT-12 | `replace_token` changes ≤ 3 tokens and ≤ 24% of the segment's tokens; `before`/`after` must differ. |
| CT-13 | Sentence count, sentence order and sentence boundaries are unchanged; no edit may contain `.!?` that is not present in `before` at the same relative position (except `fix_punctuation`). |
| CT-14 | Numeric tokens, citations `[12]`, URLs, emails, code identifiers and proper nouns from the original are immutable unless `reason_code=FACTUAL_ACCURACY` **and** `risk=high`, which forces human approval and a highlighted warning. |
| CT-15 | A whole-sentence rewrite (token-level similarity < 0.72, or any `replace_span` covering > 60% of the segment) is rejected with `E_GUARDRAIL_VIOLATION` and reported as `would_be_rewrite=true` for human adjudication; the draft is left untouched. |
| CT-16 | Violations never silently drop: each rejected edit is stored in `rejected_edits` with the rule id, and the approval payload carries `guardrail_report`. |

Approval workflow states: `draft → proposed → (approved | partially_approved | rejected | rerun_requested) → exported`.
Export is refused until every passage is `approved`/`partially_approved` (`E_APPROVAL_REQUIRED`).

## 10. Persistence (SQLite, WAL, one file, no ORM in hot paths)

Tables: `documents`, `passages`, `segments`, `jobs`, `batches`, `batch_items`, `requests`,
`usage_ledger`, `reservations`, `providers`, `accounts`, `credentials`, `budgets`, `edits`,
`rejected_edits`, `approvals`, `exports`, `job_events`, `idempotency`, `config_revisions`.

- Every mutation writes a `job_events` row (`job_id`, `at`, `type`, `payload_json`) — the audit trail
  is append-only; a trigger forbids UPDATE/DELETE on it.
- Credentials are **never** stored in plaintext: `credentials.secret_ciphertext` is AES-256-GCM with a
  key from `AESP_MASTER_KEY` (env) or the OS keychain; `accounts` stores only metadata + `credential_id`.
  Logs redact by key name (`*key*, *token*, *secret*, *password*, *authorization`).

## 11. API shape (agent-facing)

- Base path `/v1`. JSON only. Every response is `{"ok":true,"data":…,"meta":{"request_id","revision"}}`
  or `{"ok":false,"error":{"code","message","retryable","details","request_id"}}`.
- Long operations return `202` with a `job_id` and a poll/stream handle
  (`GET /v1/jobs/{id}`, `GET /v1/jobs/{id}/events` as SSE).
- Idempotency: `Idempotency-Key` header on every POST that spends quota; the stored response is replayed
  for 24 h.
- Every mutating endpoint accepts `If-Match: <revision>` on the aggregate it touches.
- A `GET /v1/agent/tools` endpoint returns OpenAI/Anthropic/MCP-compatible tool definitions generated
  **from the same Pydantic models** as the REST API, so an agent can call Ghost Pen as a tool with no
  hand-written schema drift.

## 12. What "done" means for any module

1. Typed public API + docstring describing failure modes.
2. Contract tests CT-xx listed above for that layer.
3. No global mutable state; dependencies injected via an explicit `Context`.
4. Idempotent side effects; every external call logged to `requests`.
5. Failure produces a terminal state with a recovery action.
