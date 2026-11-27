# GhostPen (AESP — Automated Editorial & Style-Refinement Pipeline)

AESP ingests **highlighted passages** from report PDFs (e.g. AI-writing / similarity reports),
batches them within a provider's official quotas, refines wording through **any** pluggable
provider (hosted API, OpenAI-compatible gateway, or a local model), evaluates the result at
segment level, and drives a **human-in-the-loop** approval of surgical micro-edits before an
approved export is produced.

The pipeline is agent-ready: every capability is reachable through one stable, versioned API,
and every moving part is data — providers, limits, evaluators, guardrails, exporters — so
nothing has to be rebuilt when a vendor changes its pricing, payload shape, or is replaced.

| Document | Contents |
|---|---|
| [docs/SPEC-00-CONTRACT.md](docs/SPEC-00-CONTRACT.md) | Non-negotiable invariants every module obeys |
| [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) | Components, diagrams, end-to-end data flow |
| [docs/API.md](docs/API.md) | Agent-facing REST contract, payloads, error codes |
| [docs/PROVIDERS.md](docs/PROVIDERS.md) | Adapter interface, registry, capability descriptors, vault |
| [docs/BATCHING.md](docs/BATCHING.md) | Delimiter protocol, packing, reassembly, corruption recovery |
| [docs/EVALUATION.md](docs/EVALUATION.md) | Segment-level status parsing and targeted reruns |
| [docs/POST-EDIT.md](docs/POST-EDIT.md) | Constrained micro-edit agent + approval workflow |
| [docs/USE-CASES.md](docs/USE-CASES.md) | Editorial workflows and concrete optimisations |
| [docs/RUNBOOK.md](docs/RUNBOOK.md) | Operations: budgets, rotation, incident response |
| [docs/REVERSE-ENGINEERING.md](docs/REVERSE-ENGINEERING.md) | Evidence-backed record of the humanizer + disposable-mailbox contracts |
| [docs/STEALTH-WRITER-AUTOMATOR.md](docs/STEALTH-WRITER-AUTOMATOR.md) | Account bank, quota economics, batching, reruns for a session-based humanizer |

## Quick start

```bash
uv venv .venv && uv pip install --python .venv/Scripts/python.exe -e .[dev]
.venv/Scripts/python.exe -m aesp.cli serve --reload        # API on :8080
.venv/Scripts/python.exe -m aesp.cli ingest fixtures/paper_a_v5_humanized_opus.pdf --profile turnitin_ai
.venv/Scripts/python.exe -m pytest -q                      # gates
```

## Provider kinds shipped

| kind | What it talks to | Auth |
|---|---|---|
| `mock` | deterministic offline double | — |
| `http_json` | any documented HTTP/JSON API (config-driven paths) | bearer/header/query |
| `openai_compatible` | local or gateway LLM servers | env key |
| `stealth_web` | a humanizer web app (session + XOR envelope + per-sentence scores) | session cookies leased from the account bank, or a solver-minted Turnstile token (`config/captcha/local_solver.yaml`) |

Adding a fifth kind is one file in `src/aesp/providers/builtin/` plus a YAML row; the pipeline never learns its name.

## Golden rules

1. **No provider is named in code.** Providers are rows, not imports.
2. **Quotas are enforced before the call**, reconciled after it, and persisted.
3. **Every rewrite is traceable** to a document coordinate, a batch item, a provider request,
   and an approval decision.
4. **The post-editor cannot rewrite sentences.** It proposes micro-edits; the user disposes.

## Egress rotation (per-IP caps)

Vendors cap per account *and* per source address; the account bank alone cannot multiply quota.
`src/aesp/net/egress.py` leases a different proxy per attempt, parks the endpoint that reports an
`IP_LIMIT`, and records the trail in run metadata. The pool is filled by:

| Tool | What it does |
| :--- | :--- |
| `tools/capacity_plan.py` | today's budget: bank trials × pool exits × per-IP cap, and which wall binds |
| `tools/bootstrap_egress.py` | one command for a fresh machine: preflight → install → fetch → start → sync → budget |
| `tools/ipv6_pool.py` | one routed `/64` → N local proxies, each bound to a different source address (the biggest free lever) |
| `tools/node_pool.py` | free VLESS/Trojan/VMess subscription nodes → local SOCKS5 via `sing-box` (TCP/TLS, works where UDP is blocked) |
| `tools/warp_pool.py` | free Cloudflare WARP endpoints as local HTTP/SOCKS5 proxies (`wgcf` + `wireproxy`) |
| `tools/proxy_pool.py` | harvests public proxy lists, validates exit IP **and** vendor reachability, keeps one endpoint per exit IP |
| `tools/mcp_egress.py` | MCP server (stdio) exposing `egress_status/lease/report/probe/refresh/rotate_demo` to any agent |

Policy lives in `config/egress.yaml`; option comparison, wiring and limits are in
[docs/EGRESS.md](docs/EGRESS.md).

## Recon tooling (provider reverse-engineering)

The evidence-gathering scripts live in `tools/` and are catalogued in
[docs/REVERSE-ENGINEERING.md](docs/REVERSE-ENGINEERING.md#reverse-engineering-record--humanizer-service--disposable-mailbox):
page/chunk crawling, headless browser capture with HAR, route-existence probes, envelope replay,
Turnstile diagnostics, and `live_humanize_capture.mjs` (turn a real session cookie into a frozen
request/response fixture). The measured finding is in §6: the service's Turnstile key silently
refuses automated clients, so identity creation is the one human step.

## Privacy & local account bank

Local account banks, encrypted credentials, session cookies, and SQLite databases live under
`data/` and `.recon/` and are excluded via `.gitignore` (alongside `*.db*`, `*.sqlite*`, `.env`,
and `*.key`). Nothing in `data/` or `.recon/` is committed or pushed to GitHub.
