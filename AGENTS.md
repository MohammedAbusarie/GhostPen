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
