"""Lifecycle and discovery precedence tests for ProviderRegistry and MockProvider (CT-02..CT-05)."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
import yaml

from aesp.core.config import ConfigStore
from aesp.core.db import Database
from aesp.core.errors import ErrorCode, NotFoundError, UnsupportedCapabilityError
from aesp.core.models import (
    ProviderCapabilities,
    ProviderRecord,
    RefineItem,
    RefineRequest,
    SegmentStatus,
    Supports,
    WireFormat,
)
from aesp.providers import AdapterContext, MockProvider, ProviderRegistry

REPO = Path(__file__).resolve().parents[1]


@dataclass
class ManualClock:
    current: datetime = datetime(2026, 6, 1, 12, 0, 0, tzinfo=UTC)

    def now(self) -> datetime:
        return self.current

    def advance(self, seconds: float) -> None:
        self.current = self.current + timedelta(seconds=seconds)


def test_discovery_precedence_yaml_vs_db_timestamp(tmp_path: Path) -> None:
    """DB row wins over YAML at equal id ONLY when DB updated_at is newer."""
    providers_dir = tmp_path / "providers"
    providers_dir.mkdir(parents=True)

    yaml_ts = "2026-05-10T10:00:00.000Z"
    yaml_payload = [
        {
            "id": "custom.provider",
            "kind": "mock",
            "version": "0.1.0",
            "enabled": True,
            "priority": 10,
            "created_at": yaml_ts,
            "updated_at": yaml_ts,
            "notes": "from yaml",
            "config": {"strategy": "identity"},
            "capabilities": {"max_words_per_request": 1500},
        }
    ]
    (providers_dir / "custom.yaml").write_text(yaml.safe_dump(yaml_payload), encoding="utf-8")
    store = ConfigStore.load(tmp_path)
    db = Database.open(":memory:")

    # Case 1: DB row has an older updated_at than YAML -> YAML must win
    older_ts = "2026-05-01T00:00:00.000Z"
    db.execute(
        """
        INSERT INTO providers(id, kind, version, enabled, priority, config, capabilities, created_at, updated_at, notes)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            "custom.provider",
            "mock",
            "0.2.0",
            1,
            99,
            '{"strategy": "titlecase_first_word"}',
            '{"max_words_per_request": 900}',
            older_ts,
            older_ts,
            "from older db",
        ),
    )

    clock = ManualClock()
    reg = ProviderRegistry(db=db, config=store, clock=clock)
    rec = reg.get_record("custom.provider")
    assert reg.source_of("custom.provider") == "yaml"
    assert rec.config["_source"] == "yaml"
    assert "[source=yaml]" in rec.notes
    assert rec.priority == 10
    assert rec.capabilities.max_words_per_request == 1500

    # Case 2: DB row is updated with a newer timestamp -> DB must win
    newer_ts = "2026-05-20T12:00:00.000Z"
    db.execute(
        "UPDATE providers SET updated_at = ?, priority = 77 WHERE id = ?",
        (newer_ts, "custom.provider"),
    )
    reg.discover()
    rec_after = reg.get_record("custom.provider")
    assert reg.source_of("custom.provider") == "db"
    assert rec_after.config["_source"] == "db"
    assert "[source=db]" in rec_after.notes
    assert rec_after.priority == 77
    assert rec_after.capabilities.max_words_per_request == 900


def test_unknown_kind_does_not_fail_discovery_only_on_use(tmp_path: Path) -> None:
    """Unknown kind is allowed at discovery time and fails with E_UNSUPPORTED_CAPABILITY on use."""
    providers_dir = tmp_path / "providers"
    providers_dir.mkdir(parents=True)
    yaml_payload = [
        {
            "id": "mystery.adapter",
            "kind": "quantum_telepathy",
            "version": "0.1.0",
            "enabled": False,
            "priority": 5,
        },
        {
            "id": "mystery.enabled",
            "kind": "quantum_telepathy",
            "version": "0.1.0",
            "enabled": True,
            "priority": 5,
        },
    ]
    (providers_dir / "mystery.yaml").write_text(yaml.safe_dump(yaml_payload), encoding="utf-8")
    store = ConfigStore.load(tmp_path)
    db = Database.open(":memory:")

    # Discovery must succeed without raising
    reg = ProviderRegistry(db=db, config=store)
    ids = [r.id for r in reg.list()]
    assert "mystery.adapter" in ids
    assert "mystery.enabled" in ids

    with pytest.raises(UnsupportedCapabilityError) as exc_info:
        reg.get("mystery.enabled")
    assert exc_info.value.code is ErrorCode.E_UNSUPPORTED_CAPABILITY
    assert exc_info.value.details["kind"] == "quantum_telepathy"

    with pytest.raises(UnsupportedCapabilityError) as cap_exc:
        reg.capabilities("mystery.adapter")
    assert cap_exc.value.details["kind"] == "quantum_telepathy"


@pytest.mark.asyncio
async def test_registry_crud_enable_disable_and_dependent_jobs() -> None:
    """CT-05: upsert, enable/disable, health TTL cache, and remove disabling dependent jobs."""
    db = Database.open(":memory:")
    store = ConfigStore.load(REPO / "config")
    clock = ManualClock()
    reg = ProviderRegistry(db=db, config=store, clock=clock, health_ttl_seconds=30.0)

    # Checked-in YAML rows are discovered
    discovered_ids = {r.id for r in reg.list()}
    assert {"mock.local", "official.default", "local.openai_compatible"} <= discovered_ids

    # Upsert a new runtime provider and verify it survives re-discovery
    new_rec = ProviderRecord(
        id="runtime.mock",
        kind="mock",
        version="0.1.0",
        enabled=True,
        priority=250,
        config={"strategy": "titlecase_first_word"},
        capabilities=ProviderCapabilities(
            wire_format=WireFormat.XML_TAGS,
            max_words_per_request=4000,
            supports=Supports(json_mode=True, segment_status=True, temperature=True),
        ),
        created_at=clock.now(),
        updated_at=clock.now(),
    )
    reg.upsert(new_rec)

    reg2 = ProviderRegistry(db=db, config=store, clock=clock)
    assert reg2.get_record("runtime.mock").priority == 250

    # Health TTL cache test
    h1 = await reg.health("runtime.mock")
    assert h1.ok is True
    first_checked_at = h1.checked_at

    clock.advance(10.0)
    h2 = await reg.health("runtime.mock")
    assert h2.checked_at == first_checked_at  # served from TTL cache

    clock.advance(25.0)
    h3 = await reg.health("runtime.mock")
    assert h3.checked_at > first_checked_at  # refreshed after TTL expiry

    # Disable provider -> cannot be instantiated via get()
    reg.enable("runtime.mock", False)
    with pytest.raises(UnsupportedCapabilityError) as dis_exc:
        reg.get("runtime.mock")
    assert dis_exc.value.code is ErrorCode.E_UNSUPPORTED_CAPABILITY

    reg.enable("runtime.mock", True)
    assert reg.get("runtime.mock").id == "runtime.mock"

    # Insert a dependent active job and remove the provider -> job becomes failed with E_UNSUPPORTED_CAPABILITY
    db.execute(
        "INSERT INTO documents(id, source, kind, profile, pages, created_at) VALUES (?, ?, ?, ?, ?, ?)",
        ("doc_1", "test.pdf", "ai_writing", "default", 1, "2026-06-01T00:00:00.000Z"),
    )
    db.execute(
        "INSERT INTO jobs(id, doc_id, provider_id, account_id, state, revision, created_at, updated_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        ("job_dep1", "doc_1", "runtime.mock", "acc_1", "dispatching", 1, "2026-06-01T00:00:00.000Z", "2026-06-01T00:00:00.000Z"),
    )
    reg.remove("runtime.mock")

    with pytest.raises(NotFoundError):
        reg.get("runtime.mock")

    job_row = db.one("SELECT state, error FROM jobs WHERE id = 'job_dep1'")
    assert job_row is not None
    assert job_row["state"] == "failed"
    assert "E_UNSUPPORTED_CAPABILITY" in job_row["error"]
    events = db.events("job_dep1")
    assert any(e["type"] == "job.provider_removed" for e in events)


def test_resolve_for_capability_matching_and_priority() -> None:
    """CT-03: resolve_for picks by capability match then priority, never by hardcoded name."""
    db = Database.open(":memory:")
    clock = ManualClock()
    reg = ProviderRegistry(db=db, config=None, clock=clock)

    low_prio = ProviderRecord(
        id="alpha.fast",
        kind="mock",
        enabled=True,
        priority=20,
        capabilities=ProviderCapabilities(
            wire_format=WireFormat.XML_TAGS,
            max_words_per_request=2000,
            supports=Supports(json_mode=True, segment_status=False, streaming=True),
        ),
        created_at=clock.now(),
        updated_at=clock.now(),
    )
    high_prio = ProviderRecord(
        id="beta.rich",
        kind="mock",
        enabled=True,
        priority=80,
        capabilities=ProviderCapabilities(
            wire_format=WireFormat.XML_TAGS,
            max_words_per_request=5000,
            supports=Supports(json_mode=True, segment_status=True, streaming=False),
        ),
        created_at=clock.now(),
        updated_at=clock.now(),
    )
    reg.upsert(low_prio)
    reg.upsert(high_prio)

    # Default resolution picks highest priority enabled provider
    chosen = reg.resolve_for({"min_words_per_request": 1000})
    assert chosen.id == "beta.rich"

    # Requiring streaming=True selects alpha.fast even though beta.rich has higher priority
    streaming_provider = reg.resolve_for({"supports": {"streaming": True}})
    assert streaming_provider.id == "alpha.fast"

    # Impossible requirement raises E_UNSUPPORTED_CAPABILITY
    with pytest.raises(UnsupportedCapabilityError):
        reg.resolve_for({"min_words_per_request": 99999})


@pytest.mark.asyncio
async def test_mock_provider_deterministic_strategies_and_segment_statuses() -> None:
    """MockProvider supports titlecase_first_word, shuffle_adjectives, identity and records last_request."""
    ctx = AdapterContext(clock=ManualClock())

    req = RefineRequest(
        batch_id="bat_01TEST",
        provider_id="mock.local",
        account_id="acc_01TEST",
        task="refine",
        instructions="Refine style cleanly.",
        items=[
            RefineItem(
                id="itm_1",
                text="the creative, analytical approach works well.",
                segments=["seg_1", "seg_2"],
            )
        ],
        metadata={"segment_statuses": {"seg_1": "refined", "seg_2": "flagged"}},
    )

    p_title = MockProvider(context=ctx, strategy="titlecase_first_word")
    resp_title = await p_title.refine(req)
    assert p_title.last_request == req
    assert resp_title.items[0].refined_text == "The creative, analytical approach works well."
    assert resp_title.integrity.ok
    assert [s.status for s in resp_title.items[0].segments] == [
        SegmentStatus.REFINED,
        SegmentStatus.FLAGGED,
    ]

    p_shuffle = MockProvider(context=ctx, strategy="shuffle_adjectives")
    resp_shuffle = await p_shuffle.refine(req)
    assert resp_shuffle.items[0].refined_text == "the analytical, creative approach works well."

    p_id = MockProvider(context=ctx, strategy="identity")
    resp_id = await p_id.refine(req)
    assert resp_id.items[0].refined_text == "the creative, analytical approach works well."
