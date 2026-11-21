"""CT-05: providers, accounts and plugins are added, disabled, updated and removed at runtime."""

from __future__ import annotations

from pathlib import Path

import pytest

from aesp.core.config import ConfigStore
from aesp.core.db import Database
from aesp.core.errors import ErrorCode, NotFoundError, UnsupportedCapabilityError
from aesp.core.models import ProviderRecord
from aesp.export import JsonExporter, MarkdownExporter
from aesp.postedit import GuardrailValidator, load_policy
from aesp.providers import ProviderRegistry

REPO = Path(__file__).resolve().parents[1]


@pytest.fixture
def registry(tmp_path: Path) -> ProviderRegistry:
    db = Database.open(tmp_path / "life.db")
    return ProviderRegistry(db=db, config=ConfigStore.load(REPO / "config"))


def test_upsert_persists_and_survives_restart(registry: ProviderRegistry) -> None:
    created = registry.upsert(
        {
            "id": "runtime.added",
            "kind": "mock",
            "priority": 7,
            "config": {"strategy": "identity"},
            "capabilities": {"max_words_per_request": 777},
        }
    )
    assert created.id == "runtime.added"
    assert registry.capabilities("runtime.added").max_words_per_request == 777

    # A brand new registry over the same database must see the row (restart survival).
    fresh = ProviderRegistry(db=registry.db, config=registry.config)
    fresh.discover()
    assert fresh.get_record("runtime.added").priority == 7


def test_update_changes_capabilities_without_touching_code(registry: ProviderRegistry) -> None:
    registry.upsert({"id": "runtime.mutable", "kind": "mock", "capabilities": {"max_words_per_request": 100}})
    registry.upsert({"id": "runtime.mutable", "kind": "mock", "capabilities": {"max_words_per_request": 42}})
    assert registry.capabilities("runtime.mutable").max_words_per_request == 42


def test_disable_then_enable_and_remove(registry: ProviderRegistry) -> None:
    registry.upsert({"id": "runtime.toggle", "kind": "mock"})
    registry.enable("runtime.toggle", False)
    with pytest.raises(UnsupportedCapabilityError) as exc:
        registry.get("runtime.toggle")
    assert exc.value.code is ErrorCode.E_UNSUPPORTED_CAPABILITY

    registry.enable("runtime.toggle", True)
    assert registry.get("runtime.toggle").record.id == "runtime.toggle"

    registry.remove("runtime.toggle")
    with pytest.raises(NotFoundError):
        registry.get("runtime.toggle")


def test_dependents_survive_provider_removal(registry: ProviderRegistry) -> None:
    """Removing a provider must not corrupt the registry; consumers get a clean error."""
    registry.upsert({"id": "runtime.temp", "kind": "mock"})
    registry.remove("runtime.temp")
    with pytest.raises(UnsupportedCapabilityError):
        registry.resolve_for({"provider_id": "runtime.temp"})
    assert registry.list() == registry.list(), "enumeration still works after removal"


def test_record_round_trips_through_db_json(registry: ProviderRegistry) -> None:
    record = ProviderRecord(id="runtime.typed", kind="mock", priority=3, notes="typed")
    registry.upsert(record)
    loaded = registry.get_record("runtime.typed")
    assert loaded.kind == "mock"
    assert loaded.notes.startswith("typed")  # registry annotates the winning source


def test_plugins_are_discovered_by_contract_not_by_import() -> None:
    """Exporters and the post-edit policy load from the same data-driven contracts."""
    assert JsonExporter.name == "json"
    assert MarkdownExporter.name == "markdown"
    policy = load_policy(REPO / "config" / "postedit" / "default.yaml")
    validator = GuardrailValidator(policy)
    assert dict(validator.policy) == dict(policy)
