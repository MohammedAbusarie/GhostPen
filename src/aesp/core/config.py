"""Configuration as data: one directory tree, hot-reloadable, digest-tracked.

Layout (all optional — a missing file simply means "no rows of that kind")::

    config/budgets.yaml            default caps per provider/account
    config/providers/*.yaml        provider rows (kind, config, capabilities)
    config/accounts/*.yaml         account rows + credential references
    config/ingest/*.yaml           report profiles for the PDF extractor
    config/evaluators/*.yaml       provider status-label → SegmentStatus maps
    config/postedit/*.yaml         guardrail limits and prompt templates
    config/api.yaml                server + pagination + idempotency settings

Nothing in this module knows about a specific vendor: provider files are opaque payloads that the
owning adapter validates through ``validate_config``.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml


def _read_yaml(path: Path) -> Any:
    with open(path, encoding="utf-8") as fh:
        return yaml.safe_load(fh)


@dataclass(slots=True)
class ConfigStore:
    """Loaded configuration plus its digest; ``reload`` swaps the whole view atomically."""

    root: Path
    data: dict[str, Any] = field(default_factory=dict)
    documents: dict[str, Any] = field(default_factory=dict)
    digest: str = ""
    revision: int = 0

    @classmethod
    def load(cls, root: str | Path) -> ConfigStore:
        store = cls(root=Path(root))
        store.reload()
        return store

    def reload(self) -> int:
        root = self.root
        documents: dict[str, Any] = {}
        if root.exists():
            for path in sorted(root.rglob("*.yaml")):
                rel = path.relative_to(root).as_posix()
                documents[rel] = _read_yaml(path)
        digest = hashlib.sha256(
            json.dumps(documents, sort_keys=True, default=str, ensure_ascii=False).encode("utf-8")
        ).hexdigest()
        if digest != self.digest:
            self.revision += 1
        self.documents = documents
        self.data = self._compose(documents)
        self.digest = digest
        return self.revision

    # -- composition -------------------------------------------------------------
    @staticmethod
    def _compose(documents: dict[str, Any]) -> dict[str, Any]:
        composed: dict[str, Any] = {
            "budgets": {},
            "providers": [],
            "accounts": [],
            "ingest": {},
            "evaluators": {},
            "postedit": {},
            "api": {},
            "egress": {},
        }
        for rel, payload in documents.items():
            if payload is None:
                continue
            if rel.startswith("providers/"):
                for row in payload if isinstance(payload, list) else [payload]:
                    composed["providers"].append(row)
            elif rel.startswith("accounts/"):
                for row in payload if isinstance(payload, list) else [payload]:
                    composed["accounts"].append(row)
            elif rel.startswith("ingest/"):
                composed["ingest"][Path(rel).stem] = payload
            elif rel.startswith("evaluators/"):
                composed["evaluators"][Path(rel).stem] = payload
            elif rel.startswith("postedit/"):
                composed["postedit"][Path(rel).stem] = payload
            elif rel == "budgets.yaml":
                composed["budgets"] = payload if isinstance(payload, dict) else {}
            elif rel == "api.yaml":
                composed["api"] = payload if isinstance(payload, dict) else {}
            elif rel == "egress.yaml":
                composed["egress"] = payload if isinstance(payload, dict) else {}
            else:
                composed["api"].setdefault("extra", {})[rel] = payload
        return composed

    # -- access ------------------------------------------------------------------
    def get(self, dotted: str, default: Any = None) -> Any:
        node: Any = self.data
        for part in dotted.split("."):
            if not isinstance(node, dict) or part not in node:
                return default
            node = node[part]
        return node

    def providers(self) -> list[dict[str, Any]]:
        return list(self.data.get("providers") or [])

    def accounts(self) -> list[dict[str, Any]]:
        return list(self.data.get("accounts") or [])

    def ingest_profile(self, name: str) -> dict[str, Any] | None:
        return self.data.get("ingest", {}).get(name)

    def evaluator(self, name: str) -> dict[str, Any] | None:
        return self.data.get("evaluators", {}).get(name)

    def postedit(self, name: str = "default") -> dict[str, Any]:
        return self.data.get("postedit", {}).get(name, {})

    def egress(self) -> dict[str, Any]:
        """Egress-rotation policy (``config/egress.yaml``); empty when the file is absent."""
        return dict(self.data.get("egress") or {})

    def budget(self, scope: str, scope_id: str, period: str, default: Any = None) -> Any:
        budgets = self.data.get("budgets") or {}
        return (
            budgets.get(scope, {}).get(scope_id, {}).get(period)
            if isinstance(budgets.get(scope, {}).get(scope_id), dict)
            else default
        )

    def __iter__(self) -> Iterator[str]:
        return iter(self.documents)


def load_provider_configs(root: str | Path = "config") -> list[dict[str, Any]]:
    """Convenience helper: return the provider rows of a config tree."""
    return ConfigStore.load(root).providers()
