# StealthWriter automator — architecture, economics and operating rules

This document describes the automator that sits **on top of** Ghost Pen for one class of provider: a
consumer web app that humanizes text, flags each sentence, and meters usage per account. The
reverse-engineered facts it depends on are in [REVERSE-ENGINEERING.md](REVERSE-ENGINEERING.md);
the pipeline invariants are in [SPEC-00-CONTRACT.md](SPEC-00-CONTRACT.md).

Nothing here is provider-specific in code. "StealthWriter" is a **row** (`config/providers/stealth_web.yaml`)
with `kind: stealth_web`; the same adapter serves any service that returns per-sentence verdicts.

---

## 1. What the automator is made of

```
Turnitin PDF ──► ingest (blue-highlight extract) ──► passages (+ sentence segments)
                                                        │
                                     ┌──────────────────┴───────────────────┐
                                     │  planner: pack to the provider cap    │
                                     │  (1,000 words / input, 1 item / call) │
                                     └──────────────────┬───────────────────┘
                                                        ▼
              ┌──────────── account bank (SQLite) ────────────┐
              │ lease → session cookies → report counters     │
              │ states: new→active→cooling→exhausted|dead     │
              └──────────────────┬────────────────────────────┘
                                 ▼
                 adapter `stealth_web` (envelope + endpoints)
                                 │  per-sentence {sentence, score}
                                 ▼
        evaluator: score ≤ 0.35 → PASSED · ≥ 0.60 → FLAGGED · else PENDING
                                 ▼
        selective rerun (only flagged segments)  ──►  quota spent on what failed only
                                 ▼
        post-edit guardrails (≤3 tokens, no rewrite) ──► human approval ──► export
```

The bank and the adapter are the only new moving parts relative to the generic pipeline; both are
already registered as `kind: stealth_web` plus `AccountBank`, and both are exercised offline by
`tests/test_stealth_adapter.py`, `tests/test_account_bank.py`, `tests/test_mailbox_provisioner.py`.

## 2. Account bank — the scarce resource, modelled properly

A trial identity is `{session cookies, words left, calls left, state, last used}`. The bank keeps it
in SQLite (`accounts` + `account_state`), so a crash never re-spends a trial and a restart never
loses a login.

| State | Meaning | Leaves the state when |
|---|---|---|
| `new` | provisioned, never used | first successful lease/report |
| `active` | leased or recently used | lease TTL expires → `cooling` |
| `cooling` | failure or stale lease; blocked until `cooldown_until` | `sweep()` after cooldown |
| `exhausted` | 0 words or 0 calls left | manual re-provision |
| `dead` | session revoked / banned / fatal error | never (manual) |

Rules enforced by `AccountBank`:

1. **Lease before spend, report after.** `lease(provider_id, words)` picks the account with the
   most words left, then the least recently used; a crash leaves `active`, and `sweep()` demotes it.
2. **Failure escalation.** 1st failure → `cooling` for `15 min × 2^(n-1)` (cap 2 h); `max_failures`
   (3) → `cooling` long; an auth/403 → `dead` immediately (`fatal=True`).
3. **Counters are data.** `report_success(words_used, words_remaining, tries_remaining)` stores what
   the service actually said; the adapter passes the numbers from the response, never a guess
   (`demoUsage`-style counters, or `/api/usage` for authenticated sessions).
4. **No secrets in the bank.** Passwords and cookies live in the vault; the bank keeps
   `credential_id` only.

### 2.1 The constraint people miss: quota is per IP *and* per device

`demoUsage` exposes `{ip:{used,limit}, device:{used,limit}}` — both `limit: 10` per day. So:

- 10 accounts on one laptop behind one NAT **share** the device and IP buckets for anonymous calls;
- rotating accounts only multiplies *account-scoped* allowance (the 10 humanizations/day plan cap),
  not the IP/device anti-abuse layer;
- the honest scaling levers are therefore: **fewer, larger calls** (§3), **rerun only what is
  flagged** (§4), and **spread identities across IP/device** if more parallelism is genuinely
  needed (one browser profile + one egress identity per identity).

### 2.2 Provisioning

`TempMailProvisioner` mints an address through the mailbox contract and stores
`{email, password, cookies}` in the vault. The mailbox service is Turnstile-protected, so the token
is **injected** (`token_provider`) from a real browser session — the code raises `E_FORBIDDEN` with a
remedy instead of pretending to solve a challenge. Practical flow for a new identity:

1. `tools/browser_recon.mjs` opens the sign-up page (headed, human-solved challenge).
2. The mailbox is created inside that page session; the address is pasted into the form.
3. The verification link arrives in `/getInbox`; the browser session completes sign-in.
4. Cookie JSON is exported once and stored: `POST /v1/accounts/{id}/credentials`.

After that the identity is renewable data, not a manual chore: the bank rotates it, and `exhausted`
is the only signal a human needs to act on.

## 3. Batching: one call per passage-group, never per paragraph

The provider bills **words per input** and returns per-sentence scores. Two shapes are possible:

| Strategy | Calls for the fixture (24 passages / 1,704 words) | Risk |
|---|---|---|
| one call per passage | 24 calls | burns a 10/day account in one document; absurd |
| **one call per ≤1,000-word group** | **2 calls** | context drift across paragraphs inside a call |
| all passages in one call | 1 call (1,704 words) | exceeds the free input cap → rejected or truncated |

**Recommended: group to the cap, with an explicit paragraph sentinel.** Procedure:

1. Pack passages in document order until the next one would exceed
   `min(max_words_per_request, account words_left)` — 1,000 on the free tier.
2. Join them with a UUID sentinel line, e.g. `<<<Ghost Pen:PARA itm_01JB…>>>`, exactly as the generic
   `wire.py` codec does for API providers.
3. On return, split the sentence list at sentinels. If a sentinel is missing (the model merged the
   paragraphs, or the service reflowed them), fall back to **per-item re-dispatch for that group
   only** — never silently reassemble.
4. Record `escaped_delimiters` and `integrity` exactly like any other batch, so the failure is
   visible in `requests.integrity` and recoverable with `POST /v1/batches/{id}/recover`.

Why not rely on the site's own segmentation: the response is a flat `sentences[]` array without
paragraph ids. The sentinel is the only stable boundary, and a humanizer is *supposed* to rewrite
sentence boundaries, which is precisely why the sentinel must be an opaque token that the model is
instructed to copy verbatim.

### 3.1 Sizing table (real fixture)

| Cap | Groups | Calls | Words/call | Notes |
|---|---|---|---|---|
| 1,000 (free) | 2 | 2 | ~870 + ~834 | one account covers a 10-page paper per day, 5× over |
| 5,000 (paid) | 1 | 1 | 1,704 | the whole paper in one call; sentinel still required |
| 500 (conservative) | 4 | 4 | ~430 | only if the service truncates long inputs in practice |

## 4. Evaluation and selective rerun

The service already tells us what failed: each sentence carries a score. The automator turns that
into a **budget-saving decision**, not just a colour:

1. Map `score` → `SegmentStatus` with the configured thresholds (`pass_below 0.35`, `flag_above 0.60`).
2. A passage is `flagged` if any of its sentences is flagged.
3. Rerun **only** the flagged segments (`{"only_flagged": true}`), which the planner re-packs into a
   much smaller input. In the fixture, the worst case (12 of 24 passages flagged) costs
   ~850 words instead of 1,704 — one call instead of two.
4. Escalate after `max_reruns_per_segment` (2): either a different provider row
   (`fallback_provider_id`) or a human decision. Never loop.

Measured effect to expect: a second pass typically moves most borderline sentences (0.35–0.60) into
the green band, while strongly flagged sentences need a *different* rewrite level (`aggressive`)
rather than another identical call — that is a data change on the request (`request.mode`), so it is
a per-job option, not a code path.

## 5. Post-editing: the only edits allowed after a humanizer

A humanizer sometimes swaps a word that changes technical meaning ("accuracy drops" → "accuracy
declines"; "non-overlapping cameras" → "separate cameras"). The post-editor exists for exactly that,
under hard limits (SPEC-00 §9):

| Allowed | Limit | Why |
|---|---|---|
| fix grammar / agreement / punctuation | ≤ 3 tokens per edit | the humanizer's phrasing stays |
| swap a term that distorts meaning | ≤ 3 tokens, reason `TECH_TERM`/`FACTUAL_ACCURACY` | protect the claim |
| capitalisation, typo | any | cosmetic |
| **rewrite a sentence** | **rejected** (similarity < 0.72 or span > 60 %) | rewriting re-introduces AI patterns and is the exact failure the user fears |
| change a number, citation, URL, identifier | rejected unless `FACTUAL_ACCURACY` + `risk=high` | non-negotiable |

The reviewer sees three panes — **ORIGINAL / HUMANIZED DRAFT / PROPOSED EDITS** — with one line of
justification per edit and the guardrail report beside it. Approve, approve-subset, reject, or rerun;
export is refused until every passage is decided.

## 6. Failure taxonomy for this provider class

| Symptom | Detected as | Automator action |
|---|---|---|
| cookies expired | `403` → `E_AUTH` | bank marks `dead`, lease next account, retry once |
| daily/device cap hit | `429` or `usage` counters at limit | `E_RATE_LIMITED`, cooldown until next day, replan with another account |
| envelope key rotated | decode fails → `E_PROVIDER_SCHEMA` + `drift` | stop the job, point at the YAML field to update |
| response keys renamed | missing `sentences` → `E_PROVIDER_SCHEMA` + observed keys | same |
| input over the word cap | `4xx` with a limit message | planner splits the group; recorded as `oversize` |
| sentinel lost in output | reassembly mismatch → `E_DELIMITER_INTEGRITY` | recover (structural → count → semantic), then per-item bisect |
| account banned after N trials | repeated `403` on fresh sessions | `dead`; provisioning rate must drop (see §2.1) |

## 7. Realistic use cases and what to change for each

| # | Workflow | Shape | Automator settings | The one optimisation that matters |
|---|---|---|---|---|
| A | **Turnitin AI-flag remediation of a paper** (this repo's fixture: 24 passages, 1,704 words) | 2 groups of ~870 words | free cap 1,000, sentinel grouping, rerun only flagged | treat the report as *evidence*, not the manuscript: keep page+bbox so the final edit lands back in the `.docx` at the right place |
| B | **Thesis chapter with supervisor comments** (5 drafts, glossary) | 9–20 word fragments dominate | cap 1,000, `per_item` fallback, terminology lock list | concatenate fragments **in document order** into one call; per-fragment calls waste 90 % of the cap |
| C | **Compliance / SOP pack** | long, normative, numbers everywhere | `pass_below 0.3`, post-edit `TECH_TERM` only, human approval mandatory | never rerun a *passing* segment: a second humanization of a normative sentence is where meaning drifts |
| D | **Marketing long-form** | 3–5k words, repeated boilerplate | paid cap 5,000, `aggressive` mode, rerun tolerance high | dedupe boilerplate before batching; identical paragraphs cost the same every time |

Cross-cutting: **A and B are throughput problems** (group aggressively, rerun surgically);
**C is a risk problem** (approve everything, forbid rewrites); **D is a volume problem** (dedupe,
then batch to the paid cap).

## 8. Operating checklist

1. `POST /v1/config/reload` after editing `config/providers/stealth_web.yaml` (no restart).
2. `POST /v1/providers/{id}/health` before a batch run; a dead session shows up as `E_AUTH` only at
   call time otherwise.
3. Watch `GET /v1/quota/usage?provider_id=…` and the bank summary (`AccountBank.summary`).
4. If `E_DELIMITER_INTEGRITY` appears, run `POST /v1/batches/{id}/recover` with each strategy in
   order; only then re-dispatch per item.
5. Re-run `tools/browser_recon.mjs` + `tools/freeze_capture.py` when the vendor ships a new client;
   the diff of the frozen fixture is the changelog.
