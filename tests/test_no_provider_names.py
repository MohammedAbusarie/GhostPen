"""CT-01: the core is provider-agnostic. Nothing outside src/aesp/providers may name a vendor."""

from __future__ import annotations

import re
from pathlib import Path

import yaml

REPO = Path(__file__).resolve().parents[1]
SRC = REPO / "src" / "aesp"
FORBIDDEN = yaml.safe_load((REPO / "config" / "forbidden_terms.yaml").read_text(encoding="utf-8"))


def _allowed(path: Path) -> bool:
    return any(
        str(path).startswith(str(REPO / rel)) for rel in FORBIDDEN.get("allow_in_paths", [])
    )


def test_no_vendor_term_anywhere_in_core() -> None:
    terms = [t.lower() for t in FORBIDDEN["terms"]]
    offenders: list[str] = []
    for path in SRC.rglob("*.py"):
        if _allowed(path):
            continue
        text = path.read_text(encoding="utf-8").lower()
        offenders += [f"{path.relative_to(REPO)} :: {t}" for t in terms if t in text]
    assert not offenders, offenders


def test_provider_kinds_are_identifiers_not_brands() -> None:
    """Every registered kind must look like a mechanism name, never a product name."""
    kinds: set[str] = set()
    for cfg in (REPO / "config" / "providers").glob("*.yaml"):
        for row in yaml.safe_load(cfg.read_text(encoding="utf-8")) or []:
            kinds.add(row["kind"])
    assert kinds, "at least the mock provider must ship"
    for kind in kinds:
        assert re.fullmatch(r"[a-z][a-z0-9_]*", kind), kind
        assert not any(t in kind for t in (t.lower() for t in FORBIDDEN["terms"])), kind


def test_core_layers_do_not_import_provider_package() -> None:
    """Layering guard: ingest/batch/evaluate/postedit/core must not depend on the adapter layer."""
    for layer in ("core", "ingest", "batch", "evaluate", "postedit"):
        for path in (SRC / layer).rglob("*.py"):
            text = path.read_text(encoding="utf-8")
            assert "aesp.providers" not in text, f"{path} imports the provider layer"
