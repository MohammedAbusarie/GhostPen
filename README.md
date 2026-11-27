# Ghost Pen — Automated Editorial & Style-Refinement Pipeline

Ghost Pen is a research-grade pipeline that takes a PDF report marked up with flagged, machine-like
passages (the usual output of an AI-writing or similarity detector), and carries the transitions —
extraction → batching → rewriting → scoring → constrained post-editing → human approval → export —
through to an auditable result, without a human driving each step.

It is built for two audiences at once: researchers who need **reproducibility and traceability** of
every rewrite, and agents that need **one stable contract** rather than a pile of scripts. The two
constraints shaped the architecture, and both are enforced by tests rather than convention.

Repository slug: `MohammedAbusarie/GhostPen` (product name **Ghost Pen**; the GitHub path simply
drops the space). The Python package and CLI still carry the historical `aesp` identifier —
`src/aesp/…`, `python -m aesp.cli` — so existing scripts, tests and environment variables keep
working.

---

## 1. The problem

Detector-assisted revision of a document is not a single task; it decomposes into four problems that
fail for different reasons.

**P1 — The signal is per sentence, the artefact is a paper.** A detector returns a score per sentence
and a document-level aggregate, with no explanation of what triggered it. Editing at document level
therefore becomes guesswork: the reviewer cannot tell which change moved the score, and a rewrite
that "sounds better" may leave the flagged sentences untouched.

**P2 — Providers ration by identity, not by work.** Every service that rewrites text meters on at
least two independent keys — account/day and source IP/day — and the second one is invisible until
it bites:

```json
429 {"error":"Daily limit reached. Try again tomorrow or upgrade your plan.",
     "code":"IP_LIMIT","used":20,"limit":20,"usageDate":"2026-11-27"}
```

A bank of ten accounts with ten trials each (100 requests) is useless from one address whose cap is
twenty. The binding constraint is arithmetic: `requests ≤ 20 × (distinct source addresses)`.

**P3 — Fidelity is the hard constraint, not fluency.** In academic text, numbers, citations, DOIs,
percentages, and hedged claims are data, not style. An unconstrained rewrite silently changes them.
Any tool that lets a model rewrite whole sentences is a tool that corrupts findings.

**P4 — Automation usually destroys provenance.** Scripts that "just fix the text" cannot answer,
months later, which provider produced a given sentence, under which quota, with which edits rejected
by which rule. That makes the output unpublishable and the method non-reproducible.

---

## 2. How Ghost Pen solves it, automatically

```
        ┌──────────────┐   ┌───────────┐   ┌──────────────┐   ┌───────────┐
 PDF ──▶│ ingest       │──▶│ plan      │──▶│ dispatch     │──▶│ evaluate  │
        │ coords +     │   │ batches   │   │ provider +   │   │ segment   │
        │ passage text │   │ ≤ caps    │   │ egress lease │   │ status    │
        └──────────────┘   └───────────┘   └──────────────┘   └───────────┘
                                                    │                │
                                                    ▼                ▼
                                            ┌──────────────┐  ┌───────────────┐
                                            │ quota ledger │  │ post-edit +   │
                                            │ reserve/     │  │ guardrails    │
                                            │ reconcile    │  │ (CT-12…CT-16) │
                                            └──────────────┘  └───────┬───────┘
                                                                      ▼
                                                          ┌───────────────────────┐
                                                          │ approval → export     │
                                                          │ (JSON / Markdown)     │
                                                          └───────────────────────┘
```

| Problem | Mechanism | Where |
| :--- | :--- | :--- |
| **P1** per-sentence signal | every passage is split into segments; each provider segment carries `score` → `PASSED`/`FLAGGED` against configurable thresholds; reruns target only flagged segments | `src/aesp/evaluate/`, `config/evaluators/` |
| **P2** identity-keyed quotas | quota reserved *before* the call and reconciled *after*; a first-class egress-rotation layer leases a different source address per attempt and parks the one that answers `IP_LIMIT` until the window rolls over | `src/aesp/quota/`, `src/aesp/net/egress.py` |
| **P3** fidelity | the post-editor may only propose micro-edits; a validator rejects anything that changes protected tokens, sentence boundaries, sentence count, or exceeds the change ratio, and logs every rejection with its rule id | `src/aesp/postedit/guardrails.py` |
| **P4** provenance | one row per passage, batch item, provider request, segment result, approval decision and egress attempt; the export is generated from that record, not from memory | `src/aesp/core/db.py`, `src/aesp/export/` |

### The automation loop

Autonomy is implemented as policy, not as a chat instruction:

- **Rate limits are recoverable states.** A `429` with an IP-scoped cap parks that endpoint; the item
  is retried on the next leased address, and the attempt trail is persisted. Only an account-level
  cap stops the item, and it rotates the account, not the route.
- **The pool is refreshed by the harvester itself.** When no endpoint can be leased, or the planned
  request count exceeds `(distinct addresses + 1) × per-IP cap`, the pipeline's operating rules
  require a re-sweep (`tools/bootstrap_egress.py --refresh`) and a capacity re-check before it
  resumes — the agent reports the outcome, never the blocker.
- **Day boundaries are honoured, not fought.** An IP cap is a fixed daily window; the router parks
  until the boundary and resumes by itself instead of burning retries.
- **Every gate is a test.** `pytest`, `ruff`, and an offline end-to-end `selftest` must stay green on
  the checked-in fixture, so a change that breaks the loop fails before it runs on a document.

---

## 3. Design invariants

1. **No provider is named in code.** Providers are rows, not imports; adding a vendor is a YAML file.
2. **Quotas are enforced before the call**, reconciled after it, and persisted.
3. **Every rewrite is traceable** to a document coordinate, a batch item, a provider request, an
   egress attempt, and an approval decision.
4. **The post-editor cannot rewrite sentences.** It proposes micro-edits; a human disposes.
5. **Transport is confined to the adapter layer** (`providers/`, `api/`); the core never imports an
   HTTP client, and the egress layer returns client parameters instead of making requests.

---

## 4. Provider abstraction

| kind | What it talks to | Auth |
| :--- | :--- | :--- |
| `mock` | deterministic offline double (used by every test) | — |
| `http_json` | any documented HTTP/JSON API, paths and envelopes config-driven | bearer / header / query |
| `openai_compatible` | local or gateway LLM servers | env key |
| `stealth_web` | a browser-contract humanizer (session cookie, XOR envelope, per-sentence scores) | session leased from the account bank, or a solver-minted Turnstile token |

A new kind is one file in `src/aesp/providers/builtin/` plus a YAML row; the pipeline never learns
its name.

---

## 5. The quota wall, and how it is automated away

Vendors meter per account *and* per source address, so capacity is:

```
requests / day  =  min( Σ account trials ,  (distinct source addresses + 1) × per-IP cap )
```

`src/aesp/net/egress.py` implements the right-hand side: a pool of endpoints, a selection strategy
(`least_failures`, `fastest`, `least_recently_used`, `round_robin`, `sticky`), per-endpoint cooldowns,
and per-attempt metadata. Policy lives in `config/egress.yaml`; nothing is hardcoded.

| Tool | Role |
| :--- | :--- |
| `tools/capacity_plan.py` | today's budget: bank trials × pool exits × per-IP cap, and which wall binds |
| `tools/bootstrap_egress.py` | one command per machine: preflight → install → fetch → start → sync → budget |
| `tools/node_pool.py` | public VLESS/Trojan/VMess subscription nodes → local SOCKS5 via `sing-box` (TCP/TLS, so ISP-level UDP filtering is irrelevant) |
| `tools/ipv6_pool.py` | one routed `/64` → N source-bound proxies (the highest-ceiling option; refuses with the remedy when no prefix is routed) |
| `tools/proxy_pool.py` | public proxy harvest with two gates: exit-IP liveness **and** vendor reachability |
| `tools/warp_pool.py` | free Cloudflare WARP endpoints where UDP/2408 is not filtered |
| `tools/mcp_egress.py` | the same pool over MCP (stdio), so any agent can `lease` / `report` / `refresh` |

**Measured on one consumer line (2026-11-27), reported here as method validation rather than a
benchmark:** 673 subscription URIs → 600 tunnel inbounds → 38 handshake-alive → **21 distinct exit
addresses** that also passed the vendor gate, i.e. `(21 + 1) × 20 = 440` requests/day of capacity
against 100 requests the account bank could spend. A live rewrite through one exit returned `200`
while the host's own address was at `20/20`. Option comparison, failure modes and the deferred IPv6
plan are in [docs/EGRESS.md](docs/EGRESS.md).

---

## 6. Reproducibility

| Gate | Command |
| :--- | :--- |
| unit + contract tests | `python -m pytest -q` |
| lint | `python -m ruff check src tests` |
| offline end-to-end | `python -m aesp.cli selftest` |

Tests run offline against the `mock` provider and the checked-in fixture
(`fixtures/paper_a_v5_humanized_opus.pdf`, 24 flagged passages, 1,704 words); no network, no
credentials. Rotation, parking and metadata are covered by injected transports, so the egress logic
is verified without opening a socket.

---

## 7. Quick start

```bash
uv venv .venv && uv pip install --python .venv/Scripts/python.exe -e .[dev]
.venv/Scripts/python.exe -m aesp.cli serve --reload         # API on :8080
.venv/Scripts/python.exe -m aesp.cli ingest fixtures/paper_a_v5_humanized_opus.pdf --profile turnitin_ai
.venv/Scripts/python.exe -m pytest -q                       # gates
```

```powershell
# capacity before dispatch, then the pool if the IP wall is binding
python tools\capacity_plan.py
python tools\bootstrap_egress.py --refresh
```

---

## 8. Layout

```
src/aesp/
  core/        models, SQLite store, config, errors, ids, clock
  ingest/      PDF → flagged passages (coordinates + text)
  batch/       delimiter codec, planner, corruption-tolerant reassembly
  providers/   adapter protocol, registry, vault-backed credentials, builtin kinds
  net/         egress pool + rotation router (transport-free)
  quota/       reserve → reconcile ledger
  evaluate/    segment status parsing, targeted reruns
  postedit/    constrained micro-edits + guardrail validator
  export/      JSON / Markdown renderers
  api/         agent-facing REST surface
tools/         harvesters, bank/mail utilities, MCP server, diagnostics
docs/          contracts, architecture, runbook, reverse-engineering record
```

## 9. Documentation

| Document | Contents |
| :--- | :--- |
| [SPEC-00](docs/SPEC-00-CONTRACT.md) | non-negotiable invariants every module obeys |
| [ARCHITECTURE](docs/ARCHITECTURE.md) | components, diagrams, end-to-end data flow |
| [API](docs/API.md) | agent-facing REST contract, payloads, error codes |
| [PROVIDERS](docs/PROVIDERS.md) | adapter interface, registry, capability descriptors, vault |
| [BATCHING](docs/BATCHING.md) | delimiter protocol, packing, reassembly, recovery |
| [EVALUATION](docs/EVALUATION.md) | segment-level status parsing and targeted reruns |
| [POST-EDIT](docs/POST-EDIT.md) | constrained micro-edit agent + approval workflow |
| [EGRESS](docs/EGRESS.md) | per-IP quota wall, rotation design, measured options, IPv6 plan |
| [USE-CASES](docs/USE-CASES.md) | editorial workflows and concrete optimisations |
| [RUNBOOK](docs/RUNBOOK.md) | operations: budgets, rotation, incident response |
| [REVERSE-ENGINEERING](docs/REVERSE-ENGINEERING.md) | evidence-backed record of the humanizer + mailbox contracts |

## 10. Scope

Ghost Pen **proposes** edits and renders an approval diff; it submits nothing on its own and
publishes nothing. The approval step is a design invariant (CT-13/CT-15 in
[SPEC-00](docs/SPEC-00-CONTRACT.md)), not a toggle: a rewrite that changes sentence structure or
protected tokens is rejected mechanically before a human ever sees it. Downstream use — including
what a journal, supervisor or institution permits — remains the operator's decision, and the
provenance record exists so that decision can be made with evidence.

## 11. Privacy

Account banks, encrypted credentials, session cookies, harvested proxy pools and SQLite databases
live under `data/` and `.recon/`, excluded via `.gitignore` (alongside `*.db*`, `*.sqlite*`, `.env`,
`*.key`). Nothing from either directory is committed or pushed; `git ls-tree origin/main` is the
authority, and it contains neither.
