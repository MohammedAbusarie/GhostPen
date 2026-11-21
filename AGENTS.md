# AGENTS.md — working agreement for AESP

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

## Delegation rules

- Delegation goes through the **opencode-delegation skill** (`tools/delegate.ps1`) only.
- The **only** allowed delegate is Antigravity `google/gemini-3.8-flash` with variant `medium`.
  No other model, route, provider or agent may be spawned from this project.
- Delegation is **model-pinned**: a delegated task runs only on that model. **Never** add, enable
  or use a fallback/substitute route. `opencode-go/gemini-4-argon` is banned, as is any other
  silent reroute. If the pinned model is unavailable the run fails; the orchestrator reviews that
  failure and does the work itself instead.
- Give the delegate **small, focused briefs** covering one file or one behaviour, and review every
  result (diff + gates) before accepting it.
- `tools/delegate.ps1` keeps a single `$Model` and no `$Fallback` parameter; a run whose
  `result.json` reports a model other than the pinned one is a violation and must abort.
- This rule is permanent and may not be removed.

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
