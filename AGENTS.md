# AGENTS.md — working agreement for Ghost Pen

## Gate commands (run these, do not invent others)

```powershell
# from F:\AOS-Humanizer
.\.venv\Scripts\python.exe -m pytest -q                 # unit + contract tests
.\.venv\Scripts\python.exe -m ruff check src tests      # lint
.\.venv\Scripts\python.exe -m aesp.cli selftest         # end-to-end dry run (mock provider)
```

Rules:

- Tests must pass **offline**, against the `mock` provider and the checked-in fixture
  `fixtures/paper_a_v5_humanized_opus.pdf` / `fixtures/paper_a_highlights.json`.
- No network access in tests. No real credentials, ever.
- `python -m aesp.cli selftest` must stay green: it ingests the fixture, plans batches, runs the
  mock provider, evaluates segments, proposes micro-edits and renders an approval diff.

## IP wall (per-source-address quota) — read this before calling anything "rate limited"

The provider caps **per account *and* per source IP**. Real exhaustion looks like this:

```json
429 {"error":"Daily limit reached. Try again tomorrow or upgrade your plan.",
     "code":"IP_LIMIT","used":20,"limit":20,"usageDate":"2026-11-27"}
```

- `E_RATE_LIMITED` with `details.ip_limit: true` means **the address** is out, not the account.
  Never burn accounts, never retry the same route, and never tell the user "quota exhausted".
- Rotation is already wired: `src/aesp/net/egress.py` leases an endpoint per attempt, parks the
  endpoint that reported the cap until the usage window rolls over, and records the attempt trail
  in run metadata. Policy is `config/egress.yaml`; endpoints come from `.recon/proxies.json`.
- When the pool is empty or thin, **run the repo tool instead of asking the human**:

```powershell
python tools\bootstrap_egress.py --refresh            # start + sync existing nodes (daily)
python tools\bootstrap_egress.py --nodes 200          # widen the sweep when yield is thin
python tools\proxy_pool.py stats                      # what do I actually have right now
python tools\node_pool.py status --workers 24         # per-inbound exit IPs
```

- Prove an endpoint before trusting it: `python .recon\ip_probe.py socks5://127.0.0.1:PORT` should
  return `humanize status: 200` plus a usage object; anything else means park it.
- Capacity planning is arithmetic: `(distinct exits + 1) × 20` requests/day, 1,000 words each.
  A full bank sweep (10 accounts × 10 trials = 100 requests) therefore needs **≥ 5 distinct exits**
  before dispatch, or the job will hit the wall mid-run. Check `tools\capacity_plan.py` first,
  and pack passages up to `max_words_per_request` so requests/day, not words, is the binding cap.

### Pool refresh: you are expected to do it yourself, and here is why

The pool is consumable. Free exits are shared hosts that get blocked, throttled, or switched off
within hours; the vendor's own gate starts rejecting them; and `.recon/proxies.json` is a snapshot,
not a subscription. `egress.py` can only **park and rotate** — it cannot invent a new exit IP. So:

| Signal | Meaning | Action |
| :--- | :--- | :--- |
| `egress_exhausted: true` in an error's details | every leased endpoint is parked (`next_reset` says until when) | refresh now, then continue the job |
| `capacity_plan.py` says `binding wall: ip` or shows a deficit | not enough distinct exits for the planned requests | `bootstrap_egress.py --nodes 200` |
| `pool.available == 0` / endpoints older than ~12 h | nodes died or were never gated | refresh |
| repeated `E_PROVIDER_UNAVAILABLE` through the pool | nodes unreachable | refresh |
| `E_AUTH` / `IP_LIMIT` with `ip_limit: false` | account problem, **not** an IP problem | rotate accounts, do not touch the pool |

```powershell
python tools\bootstrap_egress.py --refresh        # fastest: restart + re-gate what is on disk
python tools\bootstrap_egress.py --nodes 200      # when yield is thin (more inbounds)
python tools\capacity_plan.py                     # confirm the wall moved before resuming
```

Refresh is cheap (≈50 s), safe to repeat, and never touches `data/` or the account bank. Do it as a
matter of course before a large dispatch, and again if a run stops on IP limits — then report the
outcome, not the blocker. Deferred ceiling path (IPv6 `/64`, thousands of buckets) is written up in
`docs/EGRESS.md` §7; do not implement it unasked.

## Autonomous execution & rate-limit handling

- Never stop a multi-batch pipeline job mid-run on recoverable rate limits (`429`, `requests_per_minute`,
  or temporary cooldowns) and wait for the user to say "continue".
- When a rate limit or cooldown is hit, inspect the exact error/reset window, pace requests within
  provider limits, and use `schedule` timers to wait out the cooldown and automatically resume
  dispatching until 100% of planned passages are humanized, post-edited, and exported.
- Pack short passages up to the provider's configured `max_words_per_request` when supported so
  fewer requests are spent against per-account and per-IP caps.
- Egress is part of the harness, not a human errand: `src/aesp/net/egress.py` leases a different
  endpoint per attempt and parks the one that reports `IP_LIMIT` (policy in `config/egress.yaml`).
  When the pool runs dry, run `tools/proxy_pool.py fetch && check` and, for a stable baseline,
  `tools/warp_pool.py` — do not stop the job to report "IP exhausted".
- Only stop to ask the user when an external hard block requires human intervention (e.g., a
  CAPTCHA nobody can solve, a paid plan the project does not own, or supplying credentials).

## Code conventions

- Python 3.11+, `from __future__ import annotations`, full type hints, Pydantic v2 models for
  every external payload.
- Public modules live under `src/aesp/<layer>/`; each layer exposes `__init__.py` with its public
  names only.
- Errors are `AespError(code, message, retryable, details)` subclasses; never raise bare strings.
- Time: UTC ISO-8601 with `Z`. IDs: `prefix_` + 26-char Crockford base32 (ULID-style, sortable).
- Nothing may hardcode a provider name, a rate limit, or a word budget. Read from config.

## Definition of done for a delegated task

1. Files written exactly where the brief says.
2. `.\.venv\Scripts\python.exe -m pytest -q` passes (or the brief's narrower gate).
3. `.\.venv\Scripts\python.exe -m ruff check src tests` clean.
4. A `REPORT:` section printed in the final message: files touched, decisions, risks, gaps.
5. No commits. The orchestrator commits.
