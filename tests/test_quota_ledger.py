"""Offline contract tests for QuotaLedger reservations, hierarchical caps, views, and sweeping (SPEC-00 §4)."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
import yaml

from aesp.core.config import ConfigStore
from aesp.core.db import Database
from aesp.core.errors import BudgetLockedError, ConflictError, ErrorCode, QuotaExceededError
from aesp.core.models import Usage, UsageEstimate
from aesp.quota import QuotaLedger, ensure_views


@dataclass
class ManualClock:
    current: datetime = datetime(2026, 7, 15, 10, 0, 0, tzinfo=UTC)

    def now(self) -> datetime:
        return self.current

    def advance(self, *, minutes: float = 0.0, seconds: float = 0.0) -> None:
        self.current = self.current + timedelta(minutes=minutes, seconds=seconds)


def _make_config(tmp_path: Path) -> ConfigStore:
    budgets = {
        "default": {
            "job_max": {"value": 3000, "unit": "words", "hard_stop": True},
            "request_max": {"value": 1000, "unit": "words", "hard_stop": True},
        },
        "scope": "account",
        "budgets": {
            "acc_1": {
                "daily": {"value": 2500, "unit": "words", "hard_stop": True},
                "monthly": {"value": 4000, "unit": "words", "hard_stop": True},
                "cost_monthly": {"value": 5.0, "unit": "cost", "hard_stop": True},
            }
        },
        "global": {
            "monthly": {"value": 6000, "unit": "words", "hard_stop": True},
        },
    }
    providers_dir = tmp_path / "providers"
    providers_dir.mkdir(parents=True)
    provider_rows = [
        {
            "id": "mock.local",
            "kind": "mock",
            "version": "0.1.0",
            "enabled": True,
            "priority": 100,
            "capabilities": {
                "max_words_per_request": 3000,
                "rate_limit": {"requests_per_minute": 3, "concurrent": 2, "burst": 4},
            },
        }
    ]
    (tmp_path / "budgets.yaml").write_text(yaml.safe_dump(budgets), encoding="utf-8")
    (providers_dir / "mock.yaml").write_text(yaml.safe_dump(provider_rows), encoding="utf-8")
    return ConfigStore.load(tmp_path)


def test_reserve_reconcile_and_sql_views_usage(tmp_path: Path) -> None:
    """Reserve -> reconcile moves reservation to committed and aggregates usage via SQL views."""
    db = Database.open(tmp_path / "quota.db")
    store = _make_config(tmp_path)
    clock = ManualClock()
    ledger = QuotaLedger(db=db, config=store, clock=clock)

    ensure_views(db)
    views = {
        r["name"]
        for r in db.query("SELECT name FROM sqlite_master WHERE type='view'")
    }
    assert "v_usage_account_day" in views
    assert "v_usage_account_month" in views
    assert "v_usage_provider_month" in views

    est = UsageEstimate(words=500, tokens=650, units=500, cost=0.25, currency="USD")
    res_id = ledger.reserve("mock.local", "acc_1", "job_1", "bat_1", est)
    assert res_id.startswith("rsv_")

    # While held, remaining reflects the held reservation
    rem_held = ledger.remaining("mock.local", "acc_1", job_id="job_1")
    assert rem_held["max_words_next_request"] == 1000  # request_max=1000, daily remaining=2000

    # Reconcile with actual usage
    actual = Usage(
        words_in=480,
        words_out=490,
        tokens_in=620,
        tokens_out=630,
        units_billed=480.0,
        cost=0.24,
        currency="USD",
        latency_ms=12.5,
    )
    ledger_row_id = ledger.reconcile(res_id, actual, "succeeded")
    assert ledger_row_id > 0

    # Reconciling again raises ConflictError
    with pytest.raises(ConflictError):
        ledger.reconcile(res_id, actual, "succeeded")

    day_usage = ledger.usage(account_id="acc_1", provider_id="mock.local", period="day")
    assert day_usage["period_key"] == "2026-07-15"
    assert day_usage["requests"] == 1
    assert day_usage["words_in"] == 480
    assert day_usage["words_out"] == 490
    assert day_usage["cost"] == pytest.approx(0.24)

    month_usage = ledger.usage(account_id="acc_1", period="month")
    assert month_usage["period_key"] == "2026-07"
    assert month_usage["words_in"] == 480


def test_hierarchical_caps_enforcement(tmp_path: Path) -> None:
    """Hierarchical caps check request_max, job_max, account daily/monthly, provider window, global monthly."""
    db = Database.open(":memory:")
    store = _make_config(tmp_path)
    clock = ManualClock()
    ledger = QuotaLedger(db=db, config=store, clock=clock)

    # 1. Breaching request_max (1000 words)
    with pytest.raises(QuotaExceededError) as req_exc:
        ledger.reserve(
            "mock.local",
            "acc_1",
            "job_1",
            "bat_1",
            UsageEstimate(words=1200, cost=0.1),
        )
    assert req_exc.value.code is ErrorCode.E_QUOTA_EXCEEDED
    assert req_exc.value.details["scope"] == "request_max"
    assert req_exc.value.details["limit"] == 1000.0

    # 2. Provider concurrency window (concurrent=2)
    r1 = ledger.reserve("mock.local", "acc_1", "job_1", "bat_1", UsageEstimate(words=600, cost=0.1))
    r2 = ledger.reserve("mock.local", "acc_1", "job_1", "bat_2", UsageEstimate(words=600, cost=0.1))
    with pytest.raises(QuotaExceededError) as conc_exc:
        ledger.reserve("mock.local", "acc_1", "job_1", "bat_3", UsageEstimate(words=600, cost=0.1))
    assert conc_exc.value.details["scope"] == "provider_window"

    # Reconcile r1 and r2 (total 1200 words used today, 2 requests in current minute)
    ledger.reconcile(r1, Usage(words_in=600, cost=0.1))
    ledger.reconcile(r2, Usage(words_in=600, cost=0.1))

    # 3. Provider RPM window (requests_per_minute=3)
    r3 = ledger.reserve("mock.local", "acc_1", "job_1", "bat_3", UsageEstimate(words=600, cost=0.1))
    ledger.reconcile(r3, Usage(words_in=600, cost=0.1))
    with pytest.raises(QuotaExceededError) as rpm_exc:
        ledger.reserve("mock.local", "acc_1", "job_1", "bat_4", UsageEstimate(words=200, cost=0.1))
    assert rpm_exc.value.details["scope"] == "provider_window"

    # Advance clock past 1 minute so RPM window clears; daily used is now 1800 / 2500
    clock.advance(minutes=2)

    # 4. Account daily cap (2500 words: 1800 used + 800 requested = 2600 > 2500)
    with pytest.raises(QuotaExceededError) as daily_exc:
        ledger.reserve("mock.local", "acc_1", "job_1", "bat_4", UsageEstimate(words=800, cost=0.1))
    assert daily_exc.value.details["scope"] == "account_daily"
    assert daily_exc.value.details["limit"] == 2500.0
    assert daily_exc.value.details["used"] == 1800.0

    # 5. Account monthly cost cap (5.0 USD: 0.3 used + 4.9 requested = 5.2 > 5.0)
    with pytest.raises(QuotaExceededError) as cost_exc:
        ledger.reserve("mock.local", "acc_1", "job_1", "bat_4", UsageEstimate(words=200, cost=4.9))
    assert cost_exc.value.details["scope"] == "account_monthly"
    assert cost_exc.value.details["limit"] == 5.0


def test_job_budget_lock_and_allow_overage(tmp_path: Path) -> None:
    """Upfront job estimate breaching job_max raises BudgetLockedError unless allow_overage=True."""
    db = Database.open(":memory:")
    store = _make_config(tmp_path)
    clock = ManualClock()
    ledger = QuotaLedger(db=db, config=store, clock=clock)

    # Job estimate of 3500 words for acc_2 (no 2500 daily limit) exceeds job_max (3000)
    with pytest.raises(BudgetLockedError) as lock_exc:
        ledger.check_job_budget(
            "mock.local",
            "acc_2",
            "job_big",
            UsageEstimate(words=3500, cost=0.5),
        )
    assert lock_exc.value.code is ErrorCode.E_BUDGET_LOCKED
    assert lock_exc.value.details["scope"] == "job_max"
    assert lock_exc.value.details["limit"] == 3000.0

    # For acc_1 (daily limit 2500 < job_max 3000), most restrictive cap (account_daily) wins
    with pytest.raises(BudgetLockedError) as daily_lock_exc:
        ledger.check_job_budget(
            "mock.local",
            "acc_1",
            "job_big",
            UsageEstimate(words=3500, cost=0.5),
        )
    assert daily_lock_exc.value.details["scope"] == "account_daily"
    assert daily_lock_exc.value.details["limit"] == 2500.0

    # With allow_overage=True, succeeds and audits event in job_events
    ledger.check_job_budget(
        "mock.local",
        "acc_2",
        "job_big",
        UsageEstimate(words=3500, cost=0.5),
        allow_overage=True,
    )
    events = db.events("job_big")
    assert len(events) == 1
    assert events[0]["type"] == "budget.overage_allowed"


def test_release_and_sweep_expired_reservations(tmp_path: Path) -> None:
    """Held reservations can be explicitly released or swept after TTL expiry."""
    db = Database.open(":memory:")
    store = _make_config(tmp_path)
    clock = ManualClock()
    ledger = QuotaLedger(db=db, config=store, clock=clock, ttl_minutes=15)

    r1 = ledger.reserve("mock.local", "acc_1", "job_1", "bat_1", UsageEstimate(words=500, cost=0.1))
    r2 = ledger.reserve("mock.local", "acc_1", "job_1", "bat_2", UsageEstimate(words=500, cost=0.1))

    # Release r1 explicitly
    ledger.release(r1, reason="aborted")
    row1 = db.one("SELECT state FROM reservations WHERE id = ?", (r1,))
    assert row1 is not None and row1["state"] == "released"

    # Before TTL expiry, sweep_expired releases 0 rows
    clock.advance(minutes=10)
    assert ledger.sweep_expired(ttl_minutes=15) == 0

    # After 16 minutes total, sweep_expired releases r2
    clock.advance(minutes=6)
    swept = ledger.sweep_expired(ttl_minutes=15)
    assert swept == 1
    row2 = db.one("SELECT state FROM reservations WHERE id = ?", (r2,))
    assert row2 is not None and row2["state"] == "released"
