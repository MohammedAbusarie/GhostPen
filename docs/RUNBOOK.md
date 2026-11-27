# RUNBOOK — Production Operations Manual

Operational procedures for a single operator running Ghost Pen (`aesp.cli serve`) against SQLite WAL
persistence (`src/aesp/core/db.py`) and the binding invariants in `docs/SPEC-00-CONTRACT.md`.
Throughout this runbook, `$AESP_DB` defaults to `data/aesp.db` and `$AESP_URL` defaults to
`http://127.0.0.1:8080`.

---

## 1. Daily Checks (5 Commands + Healthy Baselines)

Run these five checks at the start of shift:

1. **Job failure rate (last 24 hours):**
   ```sql
   sqlite3 data/aesp.db "SELECT COUNT(*) AS total, SUM(state='failed') AS failed, ROUND(100.0*SUM(state='failed')/MAX(COUNT(*),1),2) AS fail_pct FROM jobs WHERE updated_at >= strftime('%Y-%m-%dT%H:%M:%SZ','now','-24 hours');"
   ```
2. **Delimiter integrity failure count (last 24 hours):**
   ```sql
   sqlite3 data/aesp.db "SELECT COUNT(*) AS integrity_failures FROM requests WHERE error_code='E_DELIMITER_INTEGRITY' AND started_at >= strftime('%Y-%m-%dT%H:%M:%SZ','now','-24 hours');"
   ```
3. **Quota burn vs budget (current UTC day and month):**
   ```sql
   sqlite3 data/aesp.db "SELECT b.scope, b.scope_id, b.period, b.unit, b.limit_value, COALESCE(SUM(CASE WHEN b.unit='words' THEN u.words_in+u.words_out WHEN b.unit='cost' THEN u.cost ELSE u.units_billed END),0) AS burned FROM budgets b LEFT JOIN usage_ledger u ON u.account_id=b.scope_id AND ((b.period='daily' AND u.day=strftime('%Y-%m-%d','now')) OR (b.period IN ('monthly','cost_monthly') AND u.month=strftime('%Y-%m','now'))) GROUP BY b.scope, b.scope_id, b.period;"
   ```
4. **Stale held reservations older than TTL (`expires_at < now`):**
   ```sql
   sqlite3 data/aesp.db "SELECT id, account_id, job_id, batch_id, words, cost, expires_at FROM reservations WHERE state='held' AND expires_at < strftime('%Y-%m-%dT%H:%M:%SZ','now');"
   ```
5. **Credential rotation age & hint audit (> 60 days since `rotated_at` or `created_at`):**
   ```sql
   sqlite3 data/aesp.db "SELECT id, provider_id, label, hint, key_fingerprint, COALESCE(rotated_at, created_at) AS last_touch, ROUND(julianday('now') - julianday(COALESCE(rotated_at, created_at)),1) AS age_days FROM credentials WHERE age_days > 60;"
   ```

| Check | Healthy Baseline | Warning / Action Threshold |
|---|---|---|
| 1. Job failure rate | `fail_pct == 0.0` (or `< 1.0%`) | `>= 2.0%` $\rightarrow$ inspect `jobs.error` and `job_events` |
| 2. Integrity failures | `integrity_failures == 0` | `>= 1` $\rightarrow$ follow §4 (Delimiter Integrity Incident) |
| 3. Quota burn vs budget | `burned < 80%` of `limit_value` | `>= 85%` $\rightarrow$ follow §2 (Budget Incident) |
| 4. Held reservations > TTL | `0 rows` returned | `>= 1 row` $\rightarrow$ sweeper stalled; release via §2 Step 2 |
| 5. Credential age / hint | `0 rows` with `age_days > 60` | `>= 1 row` (`age_days > 60` or `> 90`) $\rightarrow$ rotate via §5 |

---

## 2. Budget Incident (`E_QUOTA_EXCEEDED` / `E_BUDGET_LOCKED` Mid-Job)

When `POST /v1/batches/{id}/dispatch` returns HTTP 429 `E_QUOTA_EXCEEDED` (or `POST /v1/jobs`
returns HTTP 402 `E_BUDGET_LOCKED`), follow this exact sequence:

1. **Inspect active caps, committed spend in `usage_ledger`, and in-flight locks in `reservations`:**
   ```sql
   sqlite3 data/aesp.db "SELECT account_id, day, SUM(words_in+words_out) AS words_committed, SUM(cost) AS cost_committed FROM usage_ledger WHERE day=strftime('%Y-%m-%d','now') GROUP BY account_id, day;"
   sqlite3 data/aesp.db "SELECT id, account_id, job_id, batch_id, words, cost, state, created_at, expires_at FROM reservations WHERE state='held' ORDER BY id;"
   ```
2. **Release zombie `held` rows older than `reservation_ttl` (15 min) that block available quota:**
   ```sql
   sqlite3 data/aesp.db "BEGIN IMMEDIATE; UPDATE reservations SET state='released' WHERE state='held' AND expires_at < strftime('%Y-%m-%dT%H:%M:%SZ','now'); COMMIT;"
   ```
3. **Decide Replan vs Abort using the decision table:**

   | Condition | Decision | Command |
   |---|---|---|
   | Secondary account/provider has free quota | **Replan** remaining `planned` batches | `curl -s -X POST $AESP_URL/v1/jobs/$JOB_ID/replan -H "Content-Type: application/json" -H "Idempotency-Key: replan-$JOB_ID-01" -d '{"account_id":"acc_backup"}'` |
   | Same account needed; overage authorized | **Raise cap** (Step 4) + resume dispatch | Update `budgets`, reload config, dispatch remaining `planned` batches |
   | Overage unauthorized and no backup account | **Abort** cleanly (`cancelled` state) | `curl -s -X POST $AESP_URL/v1/jobs/$JOB_ID/cancel -H "If-Match: $REV"` |

4. **Raise a cap safely (persisted in both `config/budgets.yaml` and `budgets` table):**
   ```sql
   sqlite3 data/aesp.db "INSERT INTO budgets(scope, scope_id, period, limit_value, unit, hard_stop, updated_at) VALUES('account', 'acc_example', 'daily', 75000, 'words', 1, strftime('%Y-%m-%dT%H:%M:%SZ','now')) ON CONFLICT(scope, scope_id, period) DO UPDATE SET limit_value=excluded.limit_value, updated_at=excluded.updated_at;"
   curl -s -X POST http://127.0.0.1:8080/v1/config/reload
   ```
5. **Prove afterwards what was spent (audit reconciliation query across `usage_ledger` and `reservations`):**
   ```sql
   sqlite3 data/aesp.db "SELECT u.job_id, u.batch_id, u.request_id, u.provider_id, u.account_id, u.words_in, u.words_out, u.units_billed, ROUND(u.cost,6) AS cost_usd, u.currency, u.outcome, r.state AS reservation_state FROM usage_ledger u LEFT JOIN reservations r ON r.batch_id=u.batch_id WHERE u.job_id='$JOB_ID' ORDER BY u.id;"
   ```

---

## 3. Provider Outage (`E_PROVIDER_UNAVAILABLE` / `E_PROVIDER_UPSTREAM`)

### Circuit-Breaker & Fallback Mechanics
- After `retry.max_attempts` consecutive failures on codes in `retry.retry_on` (`[429, 500, 502, 503, 504, timeout]`), the adapter opens its circuit and `health()` returns `ProviderHealth(ok=false)`, surfacing HTTP 503 `E_PROVIDER_UNAVAILABLE`.
- **No Double-Billing Guarantee:** Each batch transitions `planned -> dispatched -> completed` inside a transaction that records `usage_ledger` and updates `passages.refined_text`. `POST /v1/jobs/{id}/replan` **only** selects batches where `state IN ('planned', 'failed')` (or segments where `status != 'passed'`). Completed batches (`state='completed'`) are immutable and are never re-packed or re-billed.

### Outage Recovery Procedure
1. **Verify provider health and circuit state:**
   ```sql
   sqlite3 data/aesp.db "SELECT provider_id, error_code, outcome, COUNT(*) AS n, MAX(started_at) AS last_seen FROM requests WHERE started_at >= strftime('%Y-%m-%dT%H:%M:%SZ','now','-15 minutes') GROUP BY provider_id, error_code, outcome;"
   ```
2. **Disable the degraded provider and verify the fallback provider (`fallback_provider_id`) is enabled:**
   ```sql
   sqlite3 data/aesp.db "UPDATE providers SET enabled=0, updated_at=strftime('%Y-%m-%dT%H:%M:%SZ','now') WHERE id='official.default'; UPDATE providers SET enabled=1, updated_at=strftime('%Y-%m-%dT%H:%M:%SZ','now') WHERE id='local.openai_compatible';"
   ```
3. **Replan the in-flight job onto the fallback provider (respecting the new provider's `ProviderCapabilities`):**
   ```bash
   curl -s -X POST http://127.0.0.1:8080/v1/jobs/$JOB_ID/replan \
     -H "Content-Type: application/json" \
     -H "Idempotency-Key: outage-replan-$JOB_ID" \
     -d '{"provider_id": "local.openai_compatible", "account_id": "acc_local_01", "preserve_completed": true}'
   ```
4. **Verify completed passages were not re-queued:**
   ```sql
   sqlite3 data/aesp.db "SELECT state, provider_id, COUNT(*) AS batches, SUM(words) AS total_words FROM batches WHERE job_id='$JOB_ID' GROUP BY state, provider_id;"
   ```

---

## 4. Delimiter Integrity Incident (`E_DELIMITER_INTEGRITY`)

When reassembly fails `expected == recovered` (CT-09), the batch enters `state='needs_recovery'` and
stores an `IntegrityReport` JSON in `requests.integrity`.

### Step-by-Step Recovery & Bisect Procedure
1. **Inspect `requests.integrity` and `batch_items` for the failed batch:**
   ```sql
   sqlite3 data/aesp.db "SELECT r.id AS request_id, r.batch_id, r.integrity, substr(r.raw_response,1,400) AS preview FROM requests r WHERE r.batch_id='$BATCH_ID' ORDER BY r.id DESC LIMIT 1;"
   sqlite3 data/aesp.db "SELECT id, passage_id, wire_id, words, escaped_delimiters, ord FROM batch_items WHERE batch_id='$BATCH_ID' ORDER BY ord;"
   ```
2. **Run `POST /v1/batches/{id}/recover` through the three non-spending recovery strategies in order:**

   | Order | Strategy (`reassembly.py` / API) | What It Repairs | Command |
   |---|---|---|---|
   | 2a | `structural` (`structural_resync`) | Case/whitespace drift in `<AESP_ITEM id="...">`, stripped wrappers/fences, or re-scan on `itm_<ULID>` anchors (`batch_items.wire_id`, CT-08) | `curl -s -X POST $AESP_URL/v1/batches/$BATCH_ID/recover -H "Content-Type: application/json" -d '{"strategy":"structural"}'` |
   | 2b | `count` (`count_based_split`) | Stripped tags when paragraph/line chunk count equals `expected` (`recovered == expected`) and positional similarity holds | `curl -s -X POST $AESP_URL/v1/batches/$BATCH_ID/recover -H "Content-Type: application/json" -d '{"strategy":"count"}'` |
   | 2c | `semantic` (`semantic_realignment`) | Swapped/reordered tag-stripped chunks aligned to `RefineItem.text` via bipartite `SequenceMatcher` + token-Jaccard similarity ($\ge 0.45$) | `curl -s -X POST $AESP_URL/v1/batches/$BATCH_ID/recover -H "Content-Type: application/json" -d '{"strategy":"semantic"}'` |

3. **Criteria for Escalating to Bisect / Per-Passage Re-Dispatch:**
   Escalate immediately if **any** of the following hold after Step 2:
   - `integrity.unexpected` is non-empty (CT-11: extra hallucinated item IDs reject the whole response).
   - `integrity.duplicated` is non-empty (model emitted the same `wire_id` twice).
   - `integrity.recovered < integrity.expected` because the output hit `max_tokens_per_request` or merged two items.

4. **Bisect Procedure (Isolating the Poison Passage Without Re-Billing Clean Siblings):**
   1. **Persist already-valid items** whose `wire_id` parsed cleanly with `checksum_ok=true`, and mark only `missing` or `duplicated` `batch_items` as pending recovery.
   2. **Split the failing item set $S$ ($|S| = k$) into two sub-batches** $B_L = S[0..\lfloor k/2 \rfloor - 1]$ and $B_R = S[\lfloor k/2 \rfloor..k-1]$:
      ```bash
      curl -s -X POST http://127.0.0.1:8080/v1/batches/$BATCH_ID/recover \
        -H "Content-Type: application/json" \
        -H "Idempotency-Key: bisect-$BATCH_ID-1" \
        -d '{"strategy": "bisect"}'
      ```
   3. **Dispatch $B_L$ and $B_R$.** Any half that succeeds commits its items immediately.
   4. **Recurse on the failing half** ($\lceil \log_2 k \rceil$ steps max) until $|S| = 1$ (single-item re-dispatch).
   5. **If a single item ($|S| = 1$) still fails `E_DELIMITER_INTEGRITY`**, switch its wire format to `json_array` or `opaque_uuid` for one retry; if it still fails, mark its segments `status='skipped'` and record recovery action `escalate` in `job_events` (CT-06).

---

## 5. Credential Hygiene & Vault Operations

### What the Vault Guarantees (SPEC-00 §10 & `src/aesp/secrets/vault.py`)
- `credentials.ciphertext` is encrypted with **AES-256-GCM** using a 12-byte (96-bit) `nonce`, AAD `"{provider_id}:{label}"`, and a 32-byte key derived via HKDF-SHA256 from `AESP_MASTER_KEY` (or `$DSH_HOME/aesp/master.key` / OS keychain). Plaintext keys never touch SQLite or disk.
- `credentials.key_fingerprint` stores the first 8 hex chars of `sha256(master_key)` so a mismatched master key raises a clean `E_AUTH` error instead of crashing.
- `credentials.hint` stores only the last 4 characters of the primary secret field (e.g., `"...9f2a"`).
- `SecretVault.audit_redaction()` and log filters redact known secret values (`"***"`) and any field matching `*key*`, `*token*`, `*secret*`, `*password*`, or `*authorization*`.

### Numbered Procedures
1. **Add a vendor credential and account:**
   ```bash
   # Store encrypted credential via API (or SecretVault.put) and bind account row
   curl -s -X POST $AESP_URL/v1/accounts/acc_prod_b/credentials -H "Content-Type: application/json" -d "{\"label\":\"prod-key-2026-11\",\"secret\":{\"api_key\":\"$VENDOR_API_KEY\"}}"
   sqlite3 data/aesp.db "INSERT INTO accounts(id, provider_id, label, credential_id, plan, enabled, limits, created_at) VALUES('acc_prod_b', 'official.default', 'Prod Account B', 'crd_01JNEWCREDID00000000000000', 'enterprise', 1, '{\"words_per_request\":2500}', strftime('%Y-%m-%dT%H:%M:%SZ','now'));"
   ```
2. **Rotate a key with zero downtime (two-account overlap):**
   1. Create `crd_new` and `acc_prod_b` (Step 1 above) while `acc_prod_a` (`crd_old`) is still serving in-flight batches.
   2. Point new jobs at `acc_prod_b` and call `POST /v1/config/reload`.
   3. Wait for all `batches` on `acc_prod_a` to drain (`state NOT IN ('planned','dispatched')`):
      ```sql
      sqlite3 data/aesp.db "SELECT COUNT(*) FROM batches WHERE account_id='acc_prod_a' AND state IN ('planned','dispatched');"
      ```
   4. Or swap `acc_prod_a` in place once drained and stamp `rotated_at`:
      ```sql
      sqlite3 data/aesp.db "BEGIN IMMEDIATE; UPDATE accounts SET credential_id='crd_01JNEWCREDID00000000000000' WHERE id='acc_prod_a'; UPDATE credentials SET rotated_at=strftime('%Y-%m-%dT%H:%M:%SZ','now') WHERE id='crd_01JNEWCREDID00000000000000'; COMMIT;"
      ```
3. **Revoke a credential immediately:**
   ```sql
   sqlite3 data/aesp.db "BEGIN IMMEDIATE; UPDATE accounts SET enabled=0, credential_id=NULL WHERE credential_id='crd_01JOLDCREDID00000000000000'; DELETE FROM credentials WHERE id='crd_01JOLDCREDID00000000000000'; COMMIT;"
   ```

---

## 6. Database Operations (SQLite WAL)

### File Layout
- `data/aesp.db` — primary database file (21 tables defined in `src/aesp/core/db.py`).
- `data/aesp.db-wal` — write-ahead log (active transactions).
- `data/aesp.db-shm` — shared-memory index for WAL readers/writers.
- **Never** copy or delete `aesp.db` alone while `-wal` exists; always use `VACUUM INTO`.

### Procedures
1. **Check WAL size and run a passive/truncated checkpoint:**
   ```sql
   sqlite3 data/aesp.db "PRAGMA wal_checkpoint(TRUNCATE);"
   ```
2. **Online atomic backup while Ghost Pen is running (`VACUUM INTO`):**
   ```sql
   sqlite3 data/aesp.db "VACUUM INTO 'backups/aesp_' || strftime('%Y%m%dT%H%M%SZ','now') || '.db';"
   sqlite3 backups/aesp_latest.db "PRAGMA integrity_check;"
   ```
3. **Retention pruning for `requests` raw payloads and expired `idempotency` keys:**
   - `job_events` and `usage_ledger` are permanent financial/compliance audit tables—**never** delete rows from them.
   - Redact bulky `raw_request`/`raw_response` columns on completed `requests` older than 30 days and purge expired `idempotency` rows:
   ```sql
   sqlite3 data/aesp.db "BEGIN IMMEDIATE; UPDATE requests SET raw_request=NULL, raw_response=NULL WHERE outcome='ok' AND finished_at < strftime('%Y-%m-%dT%H:%M:%SZ','now','-30 days'); DELETE FROM idempotency WHERE expires_at < strftime('%Y-%m-%dT%H:%M:%SZ','now'); COMMIT;"
   ```
4. **Verify the append-only audit trail (`job_events` triggers `job_events_no_update` and `job_events_no_delete`):**
   ```sql
   -- 1. Confirm both triggers exist in sqlite_master (must return 2 rows)
   sqlite3 data/aesp.db "SELECT name FROM sqlite_master WHERE type='trigger' AND tbl_name='job_events' ORDER BY name;"
   -- 2. Negative test: must abort with "Error: stepping, job_events is append-only (19)"
   sqlite3 data/aesp.db "DELETE FROM job_events WHERE seq=-1;"
   ```

---

## 7. Upgrade & Config Change (`POST /v1/config/reload`)

### Hot-Reload Semantics (SPEC-00 CT-04)
- `ConfigStore.reload()` (`src/aesp/core/config.py`) reads all `config/**/*.yaml` files in sorted path order, computes a deterministic SHA-256 `digest`, increments `revision` only when `digest` changes, swaps the in-memory view atomically, and appends a snapshot row `(revision, at, source, digest, payload)` to `config_revisions`.
- In-flight `dispatched` batches finish under the `WireSpec` stored at dispatch time; subsequent `planned` batches immediately use the new revision.

### Rollback to a Previous `config_revisions` Row
1. **List recent config revisions and digests:**
   ```sql
   sqlite3 data/aesp.db "SELECT revision, at, source, substr(digest,1,16) AS digest16 FROM config_revisions ORDER BY revision DESC LIMIT 5;"
   ```
2. **Export the target revision's `payload` JSON and restore the YAML tree (or re-apply via API):**
   ```sql
   sqlite3 data/aesp.db "SELECT payload FROM config_revisions WHERE revision=$TARGET_REV;" >backups/config_rev_$TARGET_REV.json
   ```
3. **Trigger reload and confirm `meta.revision` and `digest` match `$TARGET_REV`:**
   ```bash
   curl -s -X POST http://127.0.0.1:8080/v1/config/reload
   ```

### Provider Capability Change Checklist
- [ ] Run adapter validation (`validate_config`) and confirm zero `level="error"` `ConfigIssue` items.
- [ ] Verify `max_words_per_request <= budgets.default.request_max` (or update `budgets.yaml` to match).
- [ ] If `wire_format` or `delimiters` changed, ensure no batches for that `provider_id` are in `state='dispatched'`.
- [ ] Confirm `fixtures/<provider-id>/*.json` golden request/response pair passes contract tests (`pytest -q`).
- [ ] Call `POST /v1/config/reload` and check `config_revisions` for the new `digest`.

---

## 8. Incident Post-Mortem Template (+ Filled 2,400-Word Example)

### Blank Template
- **Incident ID / Date (UTC) / Operator:**
- **Triggering Error Code & Batch/Job IDs:**
- **Timeline (UTC timestamps from `job_events` and `requests`):**
- **Root Cause (`IntegrityReport` / `usage_ledger` evidence):**
- **Quota & Financial Impact (`words_in`, `words_out`, `units_billed`, `cost`):**
- **Recovery Actions Taken:**
- **Preventive Config / Guardrail Change (with `config_revisions.digest`):**

### Filled Example: Delimiter Integrity Failure Costing 2,400 Words
- **Incident ID / Date / Operator:** `INC-2026-11-18-01` / `2026-11-18T14:22:10Z` / `ops-oncall`
- **Triggering Error Code & IDs:** `E_DELIMITER_INTEGRITY` on `job_01JCY7M4N8R2P5Q9K1V3X6Z8B0`, batch `bat_01JCY7M5A0W9E4R7T2Y5U8I1O3`, request `req_01JCY7M5B2L6K9J3H5G8F1D4S7` (`provider_id="official.default"`).
- **Timeline (UTC):**
  - `14:21:04.112Z` — `QuotaLedger.reserve` holds **2,400 words** (`$0.0480`) in `reservations` (`res_01JCY7M59Z...`) for 20 items packed into `bat_01JCY7M5A0...`.
  - `14:21:19.840Z` — Provider returns HTTP 200 (`finish_reason="length"` at `max_tokens=2048`). Reassembler records `IntegrityReport(expected=20, recovered=14, missing=["itm_15".."itm_20"], duplicated=[], order_ok=True, checksum_ok=False)` and raises `E_DELIMITER_INTEGRITY`.
  - `14:21:19.845Z` — `reconcile(actual)` commits **2,400 words** (`$0.0480`) to `usage_ledger` with `outcome="error:E_DELIMITER_INTEGRITY"`; batch moves to `state="needs_recovery"`.
  - `14:24:10.000Z` — Operator inspects `requests.integrity`, recovers the 14 intact items via `structural` partial extraction, and re-dispatches the 6 truncated items (710 words) after raising `max_tokens`.
- **Root Cause:** `config/providers/official_http.yaml` had `request.template.max_tokens: 2048` while `capabilities.max_words_per_request` was `2500`. A 2,400-word input required ~3,200 output tokens + XML delimiter overhead, truncating the closing `</AESP_ITEM>` tags of the last 6 items.
- **Quota & Financial Impact:** **2,400 words** (`$0.0480`) billed on the truncated request + **710 words** (`$0.0142`) on the recovery batch for the 6 missing items. The 14 intact items (1,690 words) were recovered without re-billing.
- **Preventive Config Change:** Lowered `official.default` `capabilities.max_words_per_request` from `2500` to `1400` and raised `request.template.max_tokens` to `4096`; reloaded config (`config_revisions.revision = 14`).

---

## 9. Security Notes

1. **What Is Never Logged:**
   - Plaintext API keys, bearer tokens, OAuth client secrets, `AESP_MASTER_KEY`, or raw `Authorization` headers.
   - Any JSON/YAML key matching `*key*`, `*token*`, `*secret*`, `*password*`, or `*authorization*` is replaced with `"[REDACTED]"` before hitting stdout, `job_events`, or error details (SPEC-00 §10).
2. **How Keys Are Read at Runtime:**
   - The adapter resolves `accounts.credential_id` $\rightarrow$ `credentials(ciphertext, nonce)`, reads the 256-bit master key from `os.environ["AESP_MASTER_KEY"]` (or OS keychain), decrypts in memory strictly for the outgoing HTTP request header construction, and zeroes the buffer immediately after dispatch.
3. **Emergency Procedure If a Vendor Key Leaks:**
   1. Revoke the key in the vendor's console first.
   2. Run §5 Step 3 to disable the `accounts` row and delete the `credentials` row in `data/aesp.db`.
   3. Provision a fresh key under a new `credential_id` (§5 Step 1) and replan paused jobs (§3 Step 3).
   4. Audit `requests` and `usage_ledger` for unexpected spend on that `account_id`:
      ```sql
      sqlite3 data/aesp.db "SELECT day, COUNT(*) AS reqs, SUM(words_in+words_out) AS words, SUM(cost) AS cost FROM usage_ledger WHERE account_id='$COMPROMISED_ACC_ID' GROUP BY day ORDER BY day DESC;"
      ```
4. **Blast Radius of a Compromised Account or Database File:**
   - **Compromised Vendor Account (`acc_*`):** Bounded strictly by the vendor-side key and Ghost Pen's hierarchical `budgets` caps (`account_daily`, `account_monthly`, `cost_monthly`). Other accounts and providers are unaffected.
   - **Exfiltrated `data/aesp.db` Without `AESP_MASTER_KEY`:** Attacker sees manuscript passages and `usage_ledger` history, but **cannot** decrypt `credentials.ciphertext` (AES-256-GCM). If `AESP_MASTER_KEY` is also compromised, rotate **all** rows in `credentials`, generate a new `AESP_MASTER_KEY`, and re-encrypt.
