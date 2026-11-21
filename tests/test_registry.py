"""Registry discovery sources, precedence and source reporting (CT-02)."""

from __future__ import annotations

from pathlib import Path

from aesp.core.config import ConfigStore
from aesp.core.db import Database
from aesp.core.ids import ulid
from aesp.providers import ProviderRegistry

REPO = Path(__file__).resolve().parents[1]


def _write_row(dir_: Path, name: str, row: dict) -> None:
    import yaml

    (dir_ / name).write_text(yaml.safe_dump([row]), encoding="utf-8")


def test_entry_point_group_registers_builtin_kinds() -> None:
    registry = ProviderRegistry(db=Database.open(":memory:"), config=ConfigStore.load(REPO / "config"))
    kinds = registry.registered_kinds()
    assert {"mock", "http_json", "openai_compatible"} <= set(kinds)


def test_custom_kind_registered_at_runtime(tmp_path: Path) -> None:
    from aesp.providers import MockProvider

    dir_ = tmp_path / "providers"
    dir_.mkdir(parents=True)
    _write_row(
        dir_,
        "custom.yaml",
        {"id": "custom.runtime", "kind": "my_kind", "config": {"strategy": "identity"}},
    )
    registry = ProviderRegistry(db=Database.open(":memory:"), config=ConfigStore.load(tmp_path))
    factory_calls: list[str] = []

    def factory(record, ctx):  # noqa: ANN001, ANN202 - adapter factory shape
        factory_calls.append(record.id)
        return MockProvider(record=record, context=ctx)

    registry.register_kind("my_kind", factory)
    registry.discover()
    provider = registry.get("custom.runtime")
    assert provider.record.id == "custom.runtime"
    assert factory_calls == ["custom.runtime"], "factory must run exactly once per request"


def test_source_is_reported_per_row(tmp_path: Path) -> None:
    dir_ = tmp_path / "providers"
    dir_.mkdir(parents=True)
    ts = "2026-01-01T00:00:00.000Z"
    _write_row(dir_, "y.yaml", {"id": "src.yaml_only", "kind": "mock", "updated_at": ts})
    db = Database.open(":memory:")
    db.execute(
        "INSERT INTO providers(id, kind, version, enabled, priority, config, capabilities,"
        " created_at, updated_at, notes) VALUES (?,?,?,?,?,?,?,?,?,?)",
        ("src.db_only", "mock", "0.1.0", 1, 0, "{}", "{}", ts, ts, ""),
    )
    registry = ProviderRegistry(db=db, config=ConfigStore.load(tmp_path))
    registry.discover()
    assert registry.source_of("src.yaml_only") == "yaml"
    assert registry.source_of("src.db_only") == "db"


def test_duplicate_ids_do_not_duplicate_records(tmp_path: Path) -> None:
    dir_ = tmp_path / "providers"
    dir_.mkdir(parents=True)
    _write_row(dir_, "a.yaml", {"id": "dup.one", "kind": "mock"})
    _write_row(dir_, "b.yaml", {"id": "dup.one", "kind": "mock"})
    registry = ProviderRegistry(db=Database.open(":memory:"), config=ConfigStore.load(tmp_path))
    records = registry.discover()
    assert [r.id for r in records].count("dup.one") == 1


def test_ids_are_ulids_so_ordering_is_temporal(tmp_path: Path) -> None:
    first = ulid(1_700_000_000_000)
    second = ulid(1_700_000_001_000)
    assert len(first) == 26
    assert first < second, "same-millisecond ids are unordered by design; timestamps are not"
