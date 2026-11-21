"""AESP command-line interface: serve, ingest, run, status, export, selftest, doctor."""

from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from aesp.core.config import ConfigStore
from aesp.core.context import Context
from aesp.core.db import Database
from aesp.core.errors import AespError
from aesp.pipeline.deps import PipelineDeps
from aesp.pipeline.orchestrator import DEFAULT_INGEST_PROFILE, Orchestrator


def _get_context(db_path: str | Path | None = None) -> Context:
    db_file = db_path or os.environ.get("AESP_DB", "data/aesp.db")
    if db_file != ":memory:":
        Path(db_file).parent.mkdir(parents=True, exist_ok=True)
    db = Database.open(db_file)
    config = ConfigStore.load("config")
    return Context(db=db, config=config)


def cmd_serve(args: argparse.Namespace) -> int:
    """Start the agent-facing HTTP API server."""
    try:
        import uvicorn

        from aesp.api.app import create_app

        ctx = _get_context()
        deps = PipelineDeps.from_context(ctx)
        app = create_app(config=ctx.config, db=ctx.db, deps=deps)
        uvicorn.run(app, host=args.host, port=args.port)
        return 0
    except Exception as exc:
        sys.stderr.write(f"Error starting server: {exc}\n")
        return 1


def cmd_ingest(args: argparse.Namespace) -> int:
    """Ingest a PDF report into passages and segments."""
    try:
        ctx = _get_context()
        deps = PipelineDeps.from_context(ctx)
        orch = Orchestrator(deps)
        profile = args.profile or DEFAULT_INGEST_PROFILE
        doc, passages = orch.ingest(args.pdf, profile=profile, force=args.force)
        print(f"Document: {doc.id}")
        print(f"Pages: {doc.pages}")
        print(f"Passages: {len(passages)}")
        return 0
    except AespError as exc:
        sys.stderr.write(f"AESP Error [{exc.code}]: {exc.message}\n")
        return 1
    except Exception as exc:
        sys.stderr.write(f"Error: {exc}\n")
        return 1


def cmd_run(args: argparse.Namespace) -> int:
    """Create and execute a job end-to-end for a document."""
    try:
        ctx = _get_context()
        deps = PipelineDeps.from_context(ctx)
        orch = Orchestrator(deps)
        provider_id = args.provider or "mock"
        account_id = args.account or "acc_mock"
        job = orch.create_job(args.doc_id, provider_id=provider_id, account_id=account_id)
        orch.plan(job.id)
        disp_res = orch.dispatch(job.id)
        approvals = orch.propose_edits(job.id)
        print(f"Job: {job.id}")
        print(f"Status: {disp_res.status}")
        print(f"Words refined: {disp_res.words_refined}")
        print(f"Passages awaiting approval: {len(approvals)}")
        return 0
    except AespError as exc:
        sys.stderr.write(f"AESP Error [{exc.code}]: {exc.message}\n")
        return 1
    except Exception as exc:
        sys.stderr.write(f"Error: {exc}\n")
        return 1


def cmd_status(args: argparse.Namespace) -> int:
    """Query state, batches, counters and spend for a job."""
    try:
        ctx = _get_context()
        deps = PipelineDeps.from_context(ctx)
        orch = Orchestrator(deps)
        stat = orch.status(args.job_id)
        print(json.dumps(stat, indent=2, sort_keys=True))
        return 0
    except AespError as exc:
        sys.stderr.write(f"AESP Error [{exc.code}]: {exc.message}\n")
        return 1
    except Exception as exc:
        sys.stderr.write(f"Error: {exc}\n")
        return 1


def cmd_export(args: argparse.Namespace) -> int:
    """Export a decided job to json or markdown."""
    try:
        ctx = _get_context()
        deps = PipelineDeps.from_context(ctx)
        orch = Orchestrator(deps)
        fmt = args.format or "json"
        res = orch.export(args.job_id, fmt=fmt, out_path=args.out)
        print(f"Exported [{res.format}]: {res.path}")
        return 0
    except AespError as exc:
        sys.stderr.write(f"AESP Error [{exc.code}]: {exc.message}\n")
        return 1
    except Exception as exc:
        sys.stderr.write(f"Error: {exc}\n")
        return 1


def cmd_selftest(args: argparse.Namespace) -> int:
    """Run an end-to-end offline dry run against mock provider and fixture."""
    _ = args
    fixture_pdf = Path("fixtures/paper_a_v5_humanized_opus.pdf")
    if not fixture_pdf.is_file():
        sys.stderr.write(f"Fixture PDF not found at {fixture_pdf}\n")
        return 1

    with tempfile.TemporaryDirectory() as td:
        try:
            db_path = Path(td) / "selftest.db"
            db = Database.open(db_path)
            config = ConfigStore.load("config")
            ctx = Context(db=db, config=config)
            deps = PipelineDeps.from_context(ctx)
            orch = Orchestrator(deps)

            # 1. Ingest
            doc, passages = orch.ingest(fixture_pdf, force=True)
            if len(passages) != 24:
                sys.stderr.write(f"Expected 24 passages, got {len(passages)}\n")
                return 1

            # 2. Create job with mock provider
            job = orch.create_job(doc.id, provider_id="mock", account_id="acc_mock")

            # 3. Plan
            batches = orch.plan(job.id)
            if not batches:
                sys.stderr.write("Planning produced 0 batches\n")
                return 1

            # 4. Dispatch
            disp_res = orch.dispatch(job.id)
            if disp_res.status != "completed":
                sys.stderr.write(f"Dispatch status: {disp_res.status}\n")
                return 1

            # 5. Propose edits
            approvals = orch.propose_edits(job.id)
            if len(approvals) != len(passages):
                sys.stderr.write("Mismatch between passages and approval payloads\n")
                return 1

            # 6. Auto-approve every passage
            for p in passages:
                orch.decide(p.id, "approve")

            # 7. Export to temp dir
            exp_res = orch.export(job.id, fmt="json", out_path=td)
            if not Path(exp_res.path).is_file():
                sys.stderr.write(f"Export file not created at {exp_res.path}\n")
                return 1

            summary: dict[str, Any] = {
                "ok": True,
                "job_id": job.id,
                "doc_id": doc.id,
                "passages": len(passages),
                "batches": len(batches),
                "words_refined": disp_res.words_refined,
                "approvals": len(approvals),
                "export_path": exp_res.path,
            }
            print(json.dumps(summary, indent=2, sort_keys=True))
            db.close()
            return 0
        except AespError as exc:
            sys.stderr.write(f"AESP Selftest Error [{exc.code}]: {exc.message}\n")
            return 1
        except Exception as exc:
            sys.stderr.write(f"Selftest Failed: {exc}\n")
            return 1


def cmd_doctor(args: argparse.Namespace) -> int:
    """Verify local configuration, database, provider registry, and vault health."""
    _ = args
    healthy = True
    print("AESP Doctor:")

    # 1. Python version
    py_ver = sys.version_info
    if py_ver >= (3, 11):
        print(f"  [OK] Python version: {sys.version.split()[0]}")
    else:
        print(f"  [FAIL] Python >= 3.11 required (current: {sys.version})")
        healthy = False

    # 2. ConfigStore
    try:
        cfg = ConfigStore.load("config")
        provs = cfg.providers()
        print(f"  [OK] ConfigStore loaded ({len(provs)} providers, digest: {cfg.digest[:8]})")
    except Exception as exc:
        print(f"  [FAIL] ConfigStore error: {exc}")
        healthy = False

    # 3. Database
    try:
        ctx = _get_context()
        schema_v = ctx.db.scalar("SELECT value FROM meta WHERE key = 'schema_version'")
        print(f"  [OK] SQLite connected (schema_version: {schema_v})")
    except Exception as exc:
        print(f"  [FAIL] Database connection error: {exc}")
        healthy = False

    # 4. Pipeline collaborators & provider registry
    try:
        deps = PipelineDeps.from_context(ctx)
        p = deps.provider("mock")
        print(f"  [OK] Pipeline collaborators seeded (mock provider: {p.record.id})")
    except Exception as exc:
        print(f"  [FAIL] Collaborator / Provider error: {exc}")
        healthy = False

    # 5. Fixtures
    fixture = Path("fixtures/paper_a_v5_humanized_opus.pdf")
    if fixture.is_file():
        print(f"  [OK] Test fixture present ({fixture.name}, {fixture.stat().st_size} bytes)")
    else:
        print(f"  [WARN] Fixture {fixture} missing")

    if healthy:
        print("All systems operational.")
        return 0
    print("Some checks failed.")
    return 1


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="aesp",
        description="Automated Editorial & Style-Refinement Pipeline CLI",
    )
    subparsers = parser.add_subparsers(dest="command", help="Available subcommands")

    # serve
    p_serve = subparsers.add_parser("serve", help="Start agent-facing HTTP API server")
    p_serve.add_argument("--host", default="127.0.0.1", help="Host to bind (default: 127.0.0.1)")
    p_serve.add_argument("--port", type=int, default=8000, help="Port to bind (default: 8000)")
    p_serve.set_defaults(func=cmd_serve)

    # ingest
    p_ing = subparsers.add_parser("ingest", help="Ingest a PDF report")
    p_ing.add_argument("pdf", help="Path to PDF file to ingest")
    p_ing.add_argument("--profile", default=DEFAULT_INGEST_PROFILE, help="Ingest profile name")
    p_ing.add_argument("--force", action="store_true", help="Force re-ingest if already exists")
    p_ing.set_defaults(func=cmd_ingest)

    # run
    p_run = subparsers.add_parser("run", help="Create and run a refinement job for a document")
    p_run.add_argument("doc_id", help="Document ID to process")
    p_run.add_argument("--provider", default="mock", help="Provider ID to use (default: mock)")
    p_run.add_argument("--account", default="acc_mock", help="Account ID to charge")
    p_run.set_defaults(func=cmd_run)

    # status
    p_stat = subparsers.add_parser("status", help="Get status of a job")
    p_stat.add_argument("job_id", help="Job ID to query")
    p_stat.set_defaults(func=cmd_status)

    # export
    p_exp = subparsers.add_parser("export", help="Export a decided job")
    p_exp.add_argument("job_id", help="Job ID to export")
    p_exp.add_argument("--format", default="json", choices=["json", "markdown", "md"], help="Export format")
    p_exp.add_argument("--out", default=None, help="Output directory (default: exports)")
    p_exp.set_defaults(func=cmd_export)

    # selftest
    p_test = subparsers.add_parser("selftest", help="Run end-to-end dry run")
    p_test.set_defaults(func=cmd_selftest)

    # doctor
    p_doc = subparsers.add_parser("doctor", help="Inspect local health and configuration")
    p_doc.set_defaults(func=cmd_doctor)

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv if argv is not None else sys.argv[1:])
    if not hasattr(args, "func"):
        parser.print_help()
        return 1
    return int(args.func(args))


if __name__ == "__main__":
    sys.exit(main())
