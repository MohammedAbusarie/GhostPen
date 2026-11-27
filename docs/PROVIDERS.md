# Ghost Pen — Provider Layer Specification

This document specifies the provider layer of Ghost Pen (`src/aesp/providers/`, `config/providers/*.yaml`, and the `providers`, `accounts`, and `credentials` SQLite tables). It enforces [SPEC-00-CONTRACT.md](SPEC-00-CONTRACT.md) invariants `CT-01` through `CT-06`.

---

## 1. The `RefinementProvider` Interface

No module outside `src/aesp/providers/` may import a vendor SDK, hardcode an endpoint, or inspect vendor response shapes (`CT-01`). Every adapter implements the `RefinementProvider` protocol (`SPEC-00 §3`, `src/aesp/providers/base.py:67`):

```python
from collections.abc import Mapping
from typing import Any, Protocol, runtime_checkable
from aesp.core.models import (
    ConfigIssue,
    ProviderCapabilities,
    ProviderHealth,
    RefineRequest,
    RefineResponse,
    UsageEstimate,
)

@runtime_checkable
class RefinementProvider(Protocol):
    id: str       # "<provider>.<variant>" e.g. "mock.local", "official.default"
    version: str  # adapter semver, e.g. "0.1.0"

    def capabilities(self) -> ProviderCapabilities: ...
    def validate_config(self, cfg: Mapping[str, Any]) -> list[ConfigIssue]: ...
    async def refine(self, request: RefineRequest) -> RefineResponse: ...
    def estimate(self, request: RefineRequest) -> UsageEstimate: ...
    async def health(self) -> ProviderHealth: ...
```

### Five Mandatory Adapter Rules
1. **No vendor objects escaping (`SPEC-00 §3`).** `RefineRequest` and `RefineResponse` (`src/aesp/core/models.py`) are the *only* types that cross the adapter boundary. HTTP responses, vendor SDK dataclasses, and raw JSON dictionaries are converted inside `refine()` before returning.
2. **All errors mapped to `AespError` codes (`SPEC-00 §7`).** An adapter catches `httpx.HTTPError`, timeout exceptions, and vendor error payloads and raises an `AespError(code, message, retryable=..., details=...)`. Unrecognised vendor errors map to `E_PROVIDER_UPSTREAM` with `retryable` determined by the adapter's classifier.
3. **`estimate()` is mandatory (`SPEC-00 §4.5`).** `QuotaLedger.reserve()` calls `provider.estimate(request)` before every dispatch. `BaseProvider.estimate()` computes units from `capabilities().pricing.unit` (`words`, `tokens`, `characters`, or `requests`) and uses `max(words, round(chars / 4.2))` for token estimation. If an adapter cannot compute exact units locally, it returns `UsageEstimate(unknown=True)`, causing the planner to apply `chars / 4.2` plus the account's rolling `words_per_unit` average.
4. **Capability honesty (`CT-03`).** `capabilities()` returns the exact limits and feature flags configured on the provider row. If an adapter declares `supports.segment_status = False`, it leaves `RefineItemResult.segments` empty so the downstream evaluator plugin runs instead.
5. **Idempotency and golden fixtures.** `refine()` must be safe to retry on transient faults without mutating shared adapter state. Every adapter ships a golden request/response pair under `fixtures/<provider-id>/*.json` used by offline contract tests.

---

## 2. `ProviderCapabilities` Reference

Defined in `src/aesp/core/models.py:176`, every field in `ProviderCapabilities` is data-driven:

| Field | Type & Default | How the Planner / Orchestrator Consumes It | What Breaks When Wrong |
|---|---|---|---|
| `wire_format` | `WireFormat` (`"xml_tags"`) | Selects the wire codec (`xml_tags`, `tagged_numeric`, `json_array`, `opaque_uuid`, `custom`) used to pack `RefineItem`s into a single prompt payload. | Model strips or mangles unfamiliar tags, triggering `E_DELIMITER_INTEGRITY` on reassembly. |
| `max_words_per_request` | `int` (`2000`) | Forms the upper bound `min(capabilities.max_words_per_request, account.words_per_request, guardrail_hard)` for FFD batch packing (`CT-07`). | Too high: vendor rejects payload with HTTP 400/413 (`E_PROVIDER_UPSTREAM`) or truncates output. Too low: inflates request count. |
| `max_tokens_per_request` | `int` (`4096`) | Caps total prompt + completion token budget (`RefineRequest.max_output_tokens`). | Context-window overflow or mid-item truncation (`finish_reason == "length"` → `E_DELIMITER_INTEGRITY`). |
| `max_items_per_request` | `int` (`20`) | Hard ceiling on `len(batch.items)` per batch regardless of how small each item is. | High item density degrades LLM instruction-following across delimiters, dropping later `ItemId`s. |
| `rate_limit` | `RateLimit` (`rpm=0, concurrent=1, burst=1`) | Governs the token-bucket limiter and concurrency semaphore in the dispatcher (`0` RPM = unlimited). | Setting above vendor tier causes HTTP 429 storms (`E_RATE_LIMITED`) and opens the circuit breaker. |
| `pricing` | `Pricing` (`unit="words", per_unit=0.0, currency="USD", min_charge=0.0`) | Used by `estimate()` and `QuotaLedger` to compute `UsageEstimate.cost` and `usage_ledger.cost`. | Under-estimation lets jobs bypass `cost_monthly` caps; over-estimation prematurely triggers `E_BUDGET_LOCKED` (402). |
| `supports.json_mode` | `bool` (`False`) | Enables structured JSON response mode when `wire_format == "json_array"`. | Sending `response_format={"type": "json_object"}` to an unsupported endpoint fails with HTTP 400. |
| `supports.segment_status` | `bool` (`False`) | Tells the evaluator whether the provider returns inline per-sentence statuses inside `RefineItemResult.segments`. | If `True` when vendor omits statuses, segments remain `PENDING` instead of invoking the fallback evaluator. |
| `supports.streaming` | `bool` (`False`) | Allows chunked streaming transport inside the adapter while still returning a complete `RefineResponse`. | Stream parser fails if the endpoint only returns unary JSON. |
| `supports.temperature` | `bool` (`False`) | Permits passing `RefineRequest.temperature` to the upstream request template. | Reasoning models that forbid `temperature` reject the HTTP call with 400 (`E_UNSUPPORTED_CAPABILITY`). |
| `supports.system_prompt` | `bool` (`False`) | Separates `RefineRequest.instructions` into a `system` message role instead of prepending to `user`. | Endpoints without a `system` role reject the message array (`E_PROVIDER_SCHEMA`). |
| `delimiters` | `DelimiterSpec` (`<AESP_ITEM id="{id}">...</AESP_ITEM>`) | Templates for `batch_open`, `batch_close`, `item_open`, and `item_close` recorded in `WireSpec`. | Mismatched open/close templates or missing `{id}` placeholders make reassembly impossible (`CT-09`). |
| `retry` | `RetryPolicy` (`max_attempts=4, backoff="exponential_jitter", base_ms=500`) | Controls per-request retry count, backoff curve (`none`, `linear`, `exponential_jitter`), and `retry_on` triggers. | Retrying non-idempotent or 4xx errors wastes quota; `max_attempts=1` aborts on transient blips. |
| `models` / `default_model` | `list[str]` (`[]`) / `str \| None` (`None`) | Validates `RefineRequest.model` in `ProviderRegistry.resolve_for()` and supplies the fallback model ID. | Requesting a model absent from `models` raises `E_UNSUPPORTED_CAPABILITY` (400). |
| `notes` | `str` (`""`) | Human/operator documentation and runtime discovery provenance tag (e.g., `[source=yaml]` or `[source=db]`). | No runtime breakage; diagnostic metadata only. |

### Copy-Paste YAML Examples

#### 1. Shipped `mock` (`config/providers/mock.yaml`)
```yaml
- id: mock.local
  kind: mock
  version: 0.1.0
  enabled: true
  priority: 100
  notes: Deterministic offline provider used by tests and `aesp selftest`.
  config:
    latency_ms: 0
    fail_rate: 0.0
  capabilities:
    wire_format: xml_tags
    max_words_per_request: 3000
    max_tokens_per_request: 4096
    max_items_per_request: 40
    rate_limit: {requests_per_minute: 120, concurrent: 8, burst: 16}
    pricing: {unit: words, per_unit: 0.0, currency: USD}
    supports: {json_mode: true, segment_status: true, streaming: false, temperature: false, system_prompt: true}
    retry: {max_attempts: 2, backoff: linear, base_ms: 10}
```

#### 2. Shipped `http_json` (`config/providers/official_http.yaml`)
```yaml
- id: official.default
  kind: http_json
  version: 0.1.0
  enabled: false
  priority: 10
  notes: Placeholder row; enable after filling credentials and endpoints.
  config:
    endpoint: "https://[PROVIDER_HOST]/v1/refine"
    method: POST
    auth:
      type: bearer
      credential_id: crd_placeholder
      header_name: Authorization
      prefix: "Bearer "
    request:
      template:
        model: "[MODEL_ID]"
        temperature: 0.4
        max_tokens: 2048
        messages:
          - {role: system, content: "{{instructions}}"}
          - {role: user, content: "{{wire_payload}}"}
      json_paths:
        text: "choices[0].message.content"
        usage_prompt: "usage.prompt_tokens"
        usage_completion: "usage.completion_tokens"
        finish_reason: "choices[0].finish_reason"
    response:
      error_paths: ["error.code", "error.message"]
      success_status: [200]
  capabilities:
    wire_format: xml_tags
    max_words_per_request: 2500
    max_tokens_per_request: 4096
    max_items_per_request: 25
    rate_limit: {requests_per_minute: 60, concurrent: 4, burst: 8}
    pricing: {unit: words, per_unit: 0.00002, currency: USD, min_charge: 0.0}
    supports: {json_mode: true, segment_status: true, streaming: false, temperature: true, system_prompt: true}
    retry: {max_attempts: 4, backoff: exponential_jitter, base_ms: 500}
```

#### 3. Shipped `openai_compatible` (`config/providers/local_openai_compatible.yaml`)
```yaml
- id: local.openai_compatible
  kind: openai_compatible
  version: 0.1.0
  enabled: false
  priority: 50
  notes: Point base_url at any OpenAI-compatible local server.
  config:
    base_url: "http://127.0.0.1:11434/v1"
    model: "[LOCAL_MODEL_ID]"
    api_key_env: AESP_LOCAL_KEY
    timeout_s: 180
  capabilities:
    wire_format: xml_tags
    max_words_per_request: 1200
    max_tokens_per_request: 3072
    max_items_per_request: 12
    rate_limit: {requests_per_minute: 30, concurrent: 1, burst: 2}
    pricing: {unit: words, per_unit: 0.0, currency: USD}
    supports: {json_mode: false, segment_status: false, streaming: true, temperature: true, system_prompt: true}
    retry: {max_attempts: 3, backoff: linear, base_ms: 250}
```

#### 4. Fictional Fourth Vendor Row (`acme.academic_v2` — Data Only, Zero Code Changes)
Adding a new vendor with a custom header, custom JSON layout, and tagged numeric delimiters requires only a YAML row (reusing `kind: http_json`):
```yaml
- id: acme.academic_v2
  kind: http_json
  version: 0.1.0
  enabled: true
  priority: 25
  notes: Fictional vendor row added purely via configuration data.
  config:
    endpoint: "https://api.acme-editorial.example/v2/rephrase"
    method: POST
    auth:
      type: header
      credential_id: crd_01J8Z9K4M2N3P4Q5R6S7T8U9V0
      header_name: X-Acme-Key
      prefix: ""
    request:
      template:
        engine: "academic-pro-v2"
        guidance: "{{instructions}}"
        payload: "{{wire_payload}}"
      json_paths:
        text: "result.document.body"
        usage_prompt: "meta.billed_words_in"
        usage_completion: "meta.billed_words_out"
        finish_reason: "result.status"
    response:
      error_paths: ["fault.code", "fault.detail"]
      success_status: [200, 201]
  capabilities:
    wire_format: tagged_numeric
    max_words_per_request: 1500
    max_tokens_per_request: 3500
    max_items_per_request: 15
    delimiters:
      batch_open: "[[BATCH:{id}:{n}]]"
      batch_close: "[[/BATCH]]"
      item_open: "[[ITEM:{id}]]"
      item_close: "[[/ITEM]]"
    rate_limit: {requests_per_minute: 45, concurrent: 2, burst: 4}
    pricing: {unit: words, per_unit: 0.000035, currency: USD, min_charge: 0.01}
    supports: {json_mode: false, segment_status: false, streaming: false, temperature: false, system_prompt: true}
    retry: {max_attempts: 3, backoff: exponential_jitter, base_ms: 400}
```

---

## 3. Registry Resolution and Hot Reload

`ProviderRegistry` (`src/aesp/providers/registry.py`) discovers adapter implementations (**kinds**) and configured provider instances (**rows**) from three sources (`CT-02`, `CT-04`, `CT-05`):

1. **Python entry points (`pyproject.toml` group `aesp.providers`):** Registers adapter factories keyed by `kind` (e.g., `mock`, `http_json`, `openai_compatible`, plus any 3rd-party pip-installed plugins). If an entry point exposes a default `provider_id`, it seeds a baseline record (`[source=entry_point]`).
2. **YAML configuration (`config/providers/*.yaml`):** Loaded via `ConfigStore.providers()`. Defines baseline `ProviderRecord` rows committed to version control (`[source=yaml]`).
3. **Database rows (`providers` SQLite table):** Created or mutated at runtime via `ProviderRegistry.upsert()` / `POST /v1/providers` (`[source=db]`).

### Precedence, Duplicate IDs, and Hot Reload
- **Timestamp-aware precedence (`DB vs. YAML > Entry-Point`):** During `ProviderRegistry.discover()`, entry points are loaded first, then YAML rows overwrite matching entry-point defaults, and finally SQLite `providers` rows are merged. When the same `id` exists in both YAML and the `providers` table, **DB wins over YAML if and only if `db_record.updated_at > yaml_record.updated_at`** (`src/aesp/providers/registry.py:231`). The winning source is recorded in `record.config["_source"]` and tagged as `[source=db]` or `[source=yaml]` in `record.notes`, and is queryable via `registry.source_of(provider_id)`.
- **Hot reload (`POST /v1/config/reload`):** Calls `ConfigStore.reload()`, recomputes the SHA-256 digest of `config/**/*.yaml`, increments `ConfigStore.revision` when changed, writes an audit row to `config_revisions`, and invokes `registry.discover()`. Cached provider instances and health entries are cleared so the very next batch planned or dispatched observes the updated capabilities (`tests/test_hot_reload.py`).
- **Unknown `kind` staging vs. instantiation:** Discovery and `upsert()` never crash on an unknown `kind` (allowing staging of custom or not-yet-installed plugins). Calling `registry.get(id)`, `capabilities(id)`, `health(id)`, or `resolve_for()` for an unknown `kind` raises `UnsupportedCapabilityError` (`E_UNSUPPORTED_CAPABILITY`, HTTP 400) with `details.kind`.

### Registry Resolution Decision Table

| Condition | Registry / API Behaviour | Error Code & HTTP Status | Impact on Dependent Jobs |
|---|---|---|---|
| `id` defined in YAML only | Instantiates adapter for `row.kind` with YAML `config` and `capabilities` (`[source=yaml]`). | `200 OK` | Eligible for planning and dispatch. |
| `id` in both YAML and `providers` table (`db.updated_at > yaml.updated_at`) | SQLite `providers` row overrides YAML fields (`[source=db]`). | `200 OK` | Uses DB-overridden capabilities immediately. |
| `id` in both YAML and `providers` table (`yaml.updated_at >= db.updated_at`) | Newer YAML edit overrides stale DB row (`[source=yaml]`). | `200 OK` | Uses freshly reloaded YAML configuration. |
| Unknown `id` requested via `get(id)` or `get_record(id)` | Lookup fails immediately. | `E_NOT_FOUND` (`404`) | Job creation/dispatch rejected. |
| Unknown `kind` (no factory in `aesp.providers` or `register_kind`) | Allowed at `discover()` / `upsert()`; rejected when instantiated or queried for capabilities/health. | `E_UNSUPPORTED_CAPABILITY` (`400`, `details.kind`) | Excluded from automatic `resolve_for()`; explicit use fails cleanly. |
| Row has `enabled: false` | Kept in `list(enabled_only=False)`; excluded from `resolve_for()`; `get(id)` refuses instantiation. | `E_UNSUPPORTED_CAPABILITY` (`400`, `details.enabled=False`) | Dependent jobs cannot dispatch; routed to `replan`. |
| Provider deleted via `registry.remove(id)` / `DELETE /v1/providers/{id}` | Row deleted from `providers`; non-terminal jobs in `jobs` are marked `state='failed'` with `recovery_action='replan'` (`CT-05`). | `E_UNSUPPORTED_CAPABILITY` (`400`) recorded on dependent jobs | Appends `job.provider_removed` to `job_events`; never crashes. |
| Capability mismatch in `resolve_for(job_requirements)` | Checks `wire_format`, `min_words_per_request`, `min_tokens_per_request`, `min_items_per_request`, `max_per_unit_cost`, `model`, and `supports` flags. | `E_UNSUPPORTED_CAPABILITY` (`400`, `details.requirements`) | Job records `job_events` with recovery action `replan` (`CT-06`). |

---

## 4. Accounts, Plans, and the Credential Vault

A single provider (`providers.id`) can have **many accounts** (`accounts.id`, `acc_<ULID>`), representing distinct subscription tiers, team keys, or quota pools.

### Separation of Metadata and Secrets (`SPEC-00 §10`)
- **`accounts` table:** Stores `id`, `provider_id`, `label`, `credential_id`, `plan`, `enabled`, and `limits` JSON (e.g., `{"words_per_request": 1000, "daily_words": 50000, "monthly_words": 400000}`). It **never** stores raw keys.
- **`credentials` table:** Stores `id` (`crd_<ULID>`), `provider_id`, `label`, `ciphertext` (BLOB), `nonce` (12-byte GCM IV BLOB), `key_fingerprint` (SHA-256 prefix of the derived encryption key), `hint` (last 4 characters, e.g., `"...9xQ2"`), `created_at`, and `rotated_at`.
- **Encryption scheme:** Secrets are encrypted using **AES-256-GCM** (`cryptography`). The 256-bit key is derived via **HKDF-SHA256** from `AESP_MASTER_KEY` (environment variable) or a local key file with strict `0600` permissions. The credential's `id` and `provider_id` are bound as AES-GCM Additional Authenticated Data (AAD) so ciphertext cannot be transplanted across rows.
- **Rotation:** `POST /v1/accounts/{id}/credentials` (or rotating an existing `crd_<ULID>`) writes a new `ciphertext` + fresh 96-bit `nonce`, updates `hint` and `rotated_at`, and updates `accounts.credential_id` inside a single `BEGIN IMMEDIATE` transaction.
- **Redaction rules:** `redact_headers()` (`src/aesp/providers/base.py:29`), log formatters, `requests.raw_request`, error payloads, and SSE events scrub any key matching `(key|token|secret|password|authorization)` (case-insensitive), replacing the value with `"***"`. API responses for credentials expose only `id`, `hint` (last four chars), `key_fingerprint`, and timestamps.

### Zero-Restart Onboarding Sequence via REST API (`CT-05`)

An operator or agent can onboard a brand-new vendor, account, and secret at runtime without touching code or restarting the server:

```mermaid
sequenceDiagram
    autonumber
    actor Op as Operator / Agent
    participant API as FastAPI (/v1)
    participant Reg as ProviderRegistry
    participant Vault as SecretVault (AES-256-GCM)
    participant DB as SQLite (WAL)
    participant Ext as Vendor Endpoint

    Op->>API: POST /v1/providers {id: "vendor.fast", kind: "http_json", config: {...}, capabilities: {...}}
    API->>Reg: validate_config(cfg) & upsert(record)
    Reg->>DB: INSERT INTO providers (...)
    API-->>Op: 201 Created {ok: true, data: {id: "vendor.fast", revision: 1}}

    Op->>API: POST /v1/accounts {provider_id: "vendor.fast", label: "pro-tier-1", plan: "pro", limits: {words_per_request: 2000, daily_words: 50000}}
    API->>DB: INSERT INTO accounts (id="acc_01J...", provider_id="vendor.fast", ...)
    API-->>Op: 201 Created {ok: true, data: {id: "acc_01J...", credential_id: null}}

    Op->>API: POST /v1/accounts/acc_01J.../credentials {label: "primary-key", secret: "sk-live-8841aBcDeFgH9xQ2"}
    API->>Vault: HKDF(AESP_MASTER_KEY) -> AES-256-GCM.encrypt(secret, aad=crd_id|provider_id)
    Vault->>DB: INSERT INTO credentials (id="crd_01J...", ciphertext, nonce, key_fingerprint, hint="...9xQ2")
    Vault->>DB: UPDATE accounts SET credential_id="crd_01J..." WHERE id="acc_01J..."
    API-->>Op: 201 Created {ok: true, data: {credential_id: "crd_01J...", hint: "...9xQ2"}}

    Op->>API: POST /v1/providers/vendor.fast/health {account_id: "acc_01J..."}
    API->>Reg: health("vendor.fast", force_refresh=True)
    Reg->>Vault: credential_resolver("crd_01J...") in-memory only
    Reg->>Ext: Probe endpoint with Bearer credential
    Ext-->>Reg: 200 OK (latency: 84ms)
    API-->>Op: 200 OK {ok: true, data: {ok: true, latency_ms: 84.0, checked_at: "...Z"}}
```

---

## 5. Resilience to Provider Change (Worked Examples)

Because capabilities, wire formats, and JSON extraction paths are declarative data, vendor changes are absorbed by editing YAML or PATCHing the provider row—**zero Python files outside config change**.

### Case A: Vendor Doubles Price, Renames JSON Output Field, and Halves Word Cap
Suppose `official.default` doubles its price from `$0.00002` to `$0.00004`/word, renames its response field from `choices[0].message.content` to `data.rewritten_text`, and slashes its word cap from `2,500` to `1,250` words/request.

```diff
--- a/config/providers/official_http.yaml
+++ b/config/providers/official_http.yaml
@@ -25,13 +25,13 @@
           - {role: system, content: "{{instructions}}"}
           - {role: user, content: "{{wire_payload}}"}
       json_paths:
-        text: "choices[0].message.content"
+        text: "data.rewritten_text"
         usage_prompt: "usage.prompt_tokens"
         usage_completion: "usage.completion_tokens"
         finish_reason: "choices[0].finish_reason"
@@ -34,8 +34,8 @@
   capabilities:
     wire_format: xml_tags
-    max_words_per_request: 2500
+    max_words_per_request: 1250
     max_tokens_per_request: 4096
     max_items_per_request: 25
     rate_limit: {requests_per_minute: 60, concurrent: 4, burst: 8}
-    pricing: {unit: words, per_unit: 0.00002, currency: USD, min_charge: 0.0}
+    pricing: {unit: words, per_unit: 0.00004, currency: USD, min_charge: 0.0}
```
**Proof no other module changes:** Calling `POST /v1/config/reload` updates `ConfigStore`. On the 1,704-word fixture (`fixtures/paper_a_highlights.json`), `BatchPlanner.plan()` reads `max_words_per_request: 1250` and automatically packs the 24 passages into **2 FFD batches** (1,246 words + 458 words) instead of 1; `QuotaLedger` reserves `$0.06816` instead of `$0.03408`; and `HttpJsonProvider` resolves `data.rewritten_text` via `resolve_json_path()`.

### Case B: Vendor Switches from XML Tags to JSON Array Output (Wire Format Change)
If a vendor fine-tunes its model to return a JSON array of `[{"id": "itm_...", "text": "..."}]` instead of `<AESP_ITEM id="...">` tags:

```diff
--- a/config/providers/official_http.yaml
+++ b/config/providers/official_http.yaml
@@ -20,6 +20,7 @@
       template:
         model: "[MODEL_ID]"
+        response_format: {type: "json_object"}
         temperature: 0.4
@@ -25,4 +26,4 @@
       json_paths:
-        text: "choices[0].message.content"
+        items: "choices[0].message.items"
@@ -34,5 +35,5 @@
   capabilities:
-    wire_format: xml_tags
+    wire_format: json_array
```
`HttpJsonProvider` and `WireCodec` automatically switch from XML delimiter wrapping to `json_array` serialization and validate each returned object's `id` against `batch_items.wire_id` (`CT-08`, `CT-11`).

### Case C: Vendor Introduces Strict Per-Sentence Status Labels
If the vendor begins returning inline sentence evaluations with vendor-specific labels (`"HUMAN_LIKE"`, `"AI_SUSPECT"`, `"NEEDS_REWRITE"`):
1. Flip `capabilities.supports.segment_status: true` on the provider row.
2. Drop a declarative mapping file into `config/evaluators/official_v2.yaml`:
```yaml
id: official_v2
status_map:
  HUMAN_LIKE: passed
  AI_SUSPECT: flagged
  NEEDS_REWRITE: flagged
  UNCHANGED: skipped
score_threshold_flagged: 0.65
```
`evaluate.Norm` maps the vendor labels to `SegmentStatus.PASSED` / `SegmentStatus.FLAGGED` without adding a single `if/elif` branch to `src/aesp/evaluate/` (`SPEC-00 §8`).

---

## 6. Failure Taxonomy per Adapter

Every adapter maps upstream HTTP responses, transport faults, and payload anomalies to stable `ErrorCode` values (`src/aesp/core/errors.py`, `src/aesp/providers/builtin/http_json.py:494`, `SPEC-00 §7`):

| Upstream Condition | Mapped `ErrorCode` | HTTP | Retryable | Retry & Backoff Policy | Circuit-Breaker Threshold | Orchestrator Next Action (`CT-06`) |
|---|---|---|---|---|---|---|
| HTTP 401 (bad or expired API key) | `E_AUTH` | 401 | `false` | None (0 retries; immediate fail). | 2 consecutive auth failures mark account unhealthy. | Release reservation; emit `job_events` (`escalate` to rotate credential or switch account). |
| HTTP 403 (key lacks scope / IP blocked) | `E_FORBIDDEN` | 403 | `false` | None (0 retries). | 2 consecutive 403s mark account unhealthy. | Release reservation; emit `job_events` (`escalate` or switch account). |
| Missing endpoint or unsupported capability/model | `E_UNSUPPORTED_CAPABILITY` | 400 | `false` | None (0 retries). | Does not trip transport breaker. | Release reservation; transition job to `replan` onto compatible provider/model. |
| HTTP 429 (vendor rate limit / `Retry-After`) | `E_RATE_LIMITED` | 429 | `true` | Honor `Retry-After` header (`details.retry_after`); otherwise `capabilities.retry` (`exponential_jitter`, up to `max_attempts`). | 5 consecutive 429s pause provider window for cooldown TTL (30 s). | Keep reservation `held` during retry; if exhausted, release and `replan` to `fallback_provider_id`. |
| Local quota/cap breach before dispatch | `E_QUOTA_EXCEEDED` | 429 | `true` | Deferred until budget window resets or another account is selected. | N/A (pre-dispatch gate). | Refuse dispatch; emit `job_events` (`replan` to alternate account or `escalate`). |
| HTTP 500..599, `httpx.TimeoutException`, or `httpx.HTTPError` | `E_PROVIDER_UNAVAILABLE` | 503 | `true` | `capabilities.retry` (`max_attempts: 4`, `base_ms: 500`, `exponential_jitter`). | 5 failures within 60 s open circuit breaker (`E_PROVIDER_UNAVAILABLE`). | Reconcile failed attempt in `requests`; retry or failover to `fallback_provider_id`. |
| Other non-success HTTP status (e.g., 400/404/413/422 from upstream) | `E_PROVIDER_UPSTREAM` | 502 | `false` (adapter override) | None for 4xx upstream rejections; retryable only if classifier marks transient. | 5 consecutive upstream errors trip breaker. | Record `details.upstream_error` via `response.error_paths`; transition job to `escalate` or `replan`. |
| HTTP 200 non-JSON body or missing `json_paths` | `E_PROVIDER_SCHEMA` | 502 | `false` | None (schema drift is deterministic). | 1 occurrence flags provider schema alert. | Reconcile `requests` (`error_code=E_PROVIDER_SCHEMA`); mark job for `escalate` / `replan`. |
| HTTP 200 but missing, duplicated, or unexpected `ItemId` delimiters | `E_DELIMITER_INTEGRITY` | 502 | `true` | Up to 2 automatic recovery retries (halving batch size or rotating wire salt). | 3 consecutive integrity errors on same provider trigger fallback. | Mark batch `needs_recovery` (`CT-09`); split unrecovered items into smaller batches and `retry`. |

---

## 7. Health, Cost, Fairness, and Mid-Job Re-Planning

### Health Cache TTL and Prioritisation
- **Health Cache TTL:** `ProviderRegistry.health(provider_id, force_refresh=False)` caches `ProviderHealth(ok, latency_ms, checked_at, detail)` in `self._health_cache` for `health_ttl_seconds` (default **30.0 seconds**, `src/aesp/providers/registry.py:117`). Background dispatches consult the cached status; `POST /v1/providers/{id}/health` passes `force_refresh=True` for an immediate live check.
- **Prioritisation and Fairness:** `ProviderRegistry.list(enabled_only=True)` orders candidates by `(-record.priority, record.id)` (`mock.local: 100`, `local.openai_compatible: 50`, `official.default: 10`). `resolve_for(job_requirements)` selects the highest-priority enabled provider whose `ProviderCapabilities` satisfy all requested constraints (`wire_format`, word/token/item caps, `max_per_unit_cost`, `model`, and `supports` flags), while concurrency semaphores (`rate_limit.concurrent`) prevent a single multi-batch job from starving concurrent jobs.

### Declarative Fallback Chains (`fallback_provider_id`)
Fallback chains are declared purely as data in rerun/escalation policies (`SPEC-00 §8`) or job options—for example:
`official.default` (`priority: 10`) $\rightarrow$ `fallback_provider_id: "local.openai_compatible"` (`priority: 50`).
Cycle detection runs during config validation: any cyclic `fallback_provider_id` chain is rejected with `E_VALIDATION` (422).

### Mid-Job Re-Planning Without Losing Completed Passages
If a provider becomes unavailable (`E_PROVIDER_UNAVAILABLE`), is removed at runtime (`CT-05`), exhausts its account quota (`E_QUOTA_EXCEEDED`), or fails delimiter recovery (`E_DELIMITER_INTEGRITY`) mid-job, the orchestrator re-plans onto `fallback_provider_id` without re-spending or discarding completed work:

1. **Completed batches are immutable:** Any batch already in `BatchState.COMPLETED` has already written its `passages.refined_text` and segment statuses to SQLite and committed its `usage_ledger` row. Those passages are excluded from re-planning.
2. **Release unspent holds:** Any `held` reservations for undispatched (`PLANNED`) or failed (`NEEDS_RECOVERY` / `FAILED`) batches on the primary provider are transitioned to `released`.
3. **Re-pack remaining passages under the new provider's capabilities (`CT-03`, `CT-07`):** `BatchPlanner.plan()` reads `fallback_provider.capabilities()` (which may have a smaller `max_words_per_request`, e.g., shrinking from `2,500` words on `official.default` to `1,200` words on `local.openai_compatible`, or a different `wire_format`).
4. **Persist new batches and increment job revision:** Only the remaining unrefined passages (or `flagged` segments during a selective rerun) are packed into new `batches` and `batch_items` rows referencing the new `provider_id` and `account_id`. `jobs.revision` increments, and a `job_events` row (`type="job.replanned"`, `payload={"from_provider": ..., "to_provider": ..., "completed_passages_preserved": k}`) records the transition.
