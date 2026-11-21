# AESP — Automated Editorial & Style-Refinement Pipeline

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

## Quick start

```bash
uv venv .venv && uv pip install --python .venv/Scripts/python.exe -e .[dev]
.venv/Scripts/python.exe -m aesp.cli serve --reload        # API on :8080
.venv/Scripts/python.exe -m aesp.cli ingest fixtures/paper_a_v5_humanized_opus.pdf --profile turnitin_ai
.venv/Scripts/python.exe -m pytest -q                      # gates
```

## Golden rules

1. **No provider is named in code.** Providers are rows, not imports.
2. **Quotas are enforced before the call**, reconciled after it, and persisted.
3. **Every rewrite is traceable** to a document coordinate, a batch item, a provider request,
   and an approval decision.
4. **The post-editor cannot rewrite sentences.** It proposes micro-edits; the user disposes.
