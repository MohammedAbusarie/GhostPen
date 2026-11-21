"""CT-02/CT-03: registry discovery and capability negotiation."""

from __future__ import annotations

from pathlib import Path

import pytest

from aesp.core.config import ConfigStore
from aesp.core.db import Database
from aesp.core.errors import ErrorCode, NotFoundError, UnsupportedCapabilityError
from aesp.core.models import ProviderCapabilities, ProviderRecord
from aesp.providers import ProviderRegistry

REPO = Path(__file__).resolve().parents[1]


def _registry(tmp_path: Path) -> ProviderRegistry:
    config_dir = tmp_path / "config"
    config_dir.mkdir(parents=True, exist_ok=True)
    (config_dir / "providers").mkdir(parents=True, exist_ok=True)
    (config_dir / "providers" / "a.yaml").write_text(
        """
- id: test.alpha
  kind: mock
  priority: 50
  config: {strategy: identity}
  capabilities:
    max_words_per_request: 900
    max_items_per_request: 5
    rate_limit: {requests_per_minute: 30, concurrent: 2, burst: 4}
""",
        encoding="utf-8",
    )
    (config_dir / "providers" / "b.yaml").write_text(
        """
- id: test.beta
  kind: mock
  priority: 10
  config: {strategy: identity}
  capabilities:
    max_words_per_request: 200
    max_items_per_request: 50
""",
        encoding="utf-8",
    )
    store = ConfigStore.load(config_dir)
    return ProviderRegistry(db=Database.open(":memory:"), config=store)


def test_discovery_registers_every_row(tmp_path: Path) -> None:
    registry = _registry(tmp_path)
    ids = {rec.id for rec in registry.discover()}
    assert ids == {"test.alpha", "test.beta"}
    assert registry.capabilities("test.alpha").max_words_per_request == 900


def test_unknown_id_raises_not_found(tmp_path: Path) -> None:
    registry = _registry(tmp_path)
    registry.discover()
    with pytest.raises(NotFoundError) as exc:
        registry.get("does.not.exist")
    assert exc.value.code is ErrorCode.E_NOT_FOUND


def test_resolve_for_prefers_priority_then_capability(tmp_path: Path) -> None:
    registry = _registry(tmp_path)
    registry.discover()
    # Both satisfy 100 words; priority 50 (alpha) wins.
    assert registry.resolve_for({"min_words_per_request": 100}).id == "test.alpha"
    # Only beta can satisfy a 50-item requirement.
    assert registry.resolve_for({"min_items_per_request": 20}).id == "test.beta"
    # No provider can satisfy 10k words.
    with pytest.raises(UnsupportedCapabilityError):
        registry.resolve_for({"min_words_per_request": 10_000})


def test_unknown_kind_fails_only_on_use(tmp_path: Path) -> None:
    config_dir = tmp_path / "config"
    (config_dir / "providers").mkdir(parents=True)
    (config_dir / "providers" / "z.yaml").write_text(
        """
- id: test.mystery
  kind: not_implemented_anywhere
  capabilities: {max_words_per_request: 100}
""",
        encoding="utf-8",
    )
    registry = ProviderRegistry(
        db=Database.open(":memory:"), config=ConfigStore.load(config_dir)
    )
    records = registry.discover()  # discovery must tolerate it
    assert any(r.id == "test.mystery" for r in records)
    with pytest.raises(UnsupportedCapabilityError) as exc:
        registry.get("test.mystery")
    assert exc.value.details["kind"] == "not_implemented_anywhere"


def test_capabilities_defaults_are_explicit_data() -> None:
    caps = ProviderCapabilities()
    assert caps.max_words_per_request >= 1
    assert caps.rate_limit.requests_per_minute >= 0
    assert caps.pricing.unit in {"words", "tokens", "characters", "requests"}
    record = ProviderRecord(id="x.y", kind="mock")
    assert record.capabilities.max_items_per_request >= 1
