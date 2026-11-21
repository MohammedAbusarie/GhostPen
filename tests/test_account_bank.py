"""Account-bank behaviour: leasing, rotation, exhaustion, cooldown, crash recovery."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from aesp.core.db import Database
from aesp.core.errors import QuotaExceededError
from aesp.core.ids import new_id
from aesp.providers.accounts import AccountBank, AccountStatus, cooldown_for, pick_account


class FakeClock:
    def __init__(self) -> None:
        self.now_value = datetime(2026, 11, 21, 12, 0, 0, tzinfo=UTC)

    def now(self) -> datetime:
        return self.now_value

    def advance(self, minutes: int) -> None:
        from datetime import timedelta

        self.now_value += timedelta(minutes=minutes)


def _insert(db: Database, provider: str, account: str, words: int | None, tries: int | None, status: str = "new") -> None:
    db.execute(
        "INSERT INTO accounts(id, provider_id, label, credential_id, plan, enabled, limits, created_at, notes)"
        " VALUES (?,?,?,?,?,?,?,?,?)",
        (account, provider, account, f"crd_{account}", "trial", 1, "{}", "2026-11-01T00:00:00.000Z", ""),
    )
    db.execute(
        "INSERT INTO account_state(account_id, provider_id, status, email, words_remaining, tries_remaining)"
        " VALUES (?,?,?,?,?,?)",
        (account, provider, status, f"{account}@example.test", words, tries),
    )


@pytest.fixture
def bank(tmp_path):
    db = Database.open(tmp_path / "bank.db")
    clock = FakeClock()
    _insert(db, "p.test", "acc_a", 1000, 10)
    _insert(db, "p.test", "acc_b", 400, 3)
    _insert(db, "p.test", "acc_c", 0, 0, status="exhausted")
    return AccountBank(db, clock), db, clock


def test_lease_prefers_the_account_with_most_words(bank) -> None:
    bank_obj, _, _ = bank
    leased = bank_obj.lease("p.test", 200)
    assert leased.account_id == "acc_a"
    assert leased.status is AccountStatus.ACTIVE
    assert leased.requests_made == 1


def test_lease_skips_exhausted_and_too_small(bank) -> None:
    bank_obj, _, _ = bank
    second = bank_obj.lease("p.test", 500)
    assert second.account_id == "acc_a"  # acc_b only has 400 left for this request
    with pytest.raises(QuotaExceededError) as exc:
        bank_obj.lease("p.test", 5000)
    assert exc.value.details["scope"] == "account_bank"


def test_report_success_decrements_and_exhausts(bank) -> None:
    bank_obj, _, _ = bank
    bank_obj.lease("p.test", 300)
    after = bank_obj.report_success("acc_b", words_used=350)
    assert after.words_remaining == 50
    final = bank_obj.report_success("acc_b", words_used=50)
    assert final.status is AccountStatus.EXHAUSTED


def test_failure_escalates_to_cooldown_then_dead(bank) -> None:
    bank_obj, _, clock = bank
    bank_obj.lease("p.test", 10)
    first = bank_obj.report_failure("acc_a", reason="http_500")
    assert first.status is AccountStatus.COOLING
    assert first.cooldown_until is not None
    # Still cooling: the bank must not hand it out.
    assert "acc_a" not in [a.account_id for a in bank_obj.available("p.test", 10)]
    clock.advance(30)
    assert bank_obj.sweep() >= 1
    assert "acc_a" in [a.account_id for a in bank_obj.available("p.test", 10)]
    dead = bank_obj.report_failure("acc_a", reason="session_revoked", fatal=True)
    assert dead.status is AccountStatus.DEAD
    assert "acc_a" not in [a.account_id for a in bank_obj.available("p.test", 10)]


def test_state_survives_a_new_bank_instance(bank) -> None:
    bank_obj, db, _ = bank
    bank_obj.report_success("acc_a", words_used=120, tries_remaining=9)
    fresh = AccountBank(db)
    reloaded = fresh.get("acc_a")
    assert reloaded.words_used == 120
    assert reloaded.tries_remaining == 9


def test_summary_counts_by_status(bank) -> None:
    bank_obj, _, _ = bank
    summary = bank_obj.summary("p.test")
    assert summary.get("new") == 2
    assert summary.get("exhausted") == 1


def test_pick_account_is_pure_and_deterministic(bank) -> None:
    bank_obj, _, _ = bank
    pool = bank_obj.list("p.test")
    chosen = pick_account(pool, 300)
    assert chosen is not None and chosen.account_id == "acc_a"
    assert pick_account(pool, 10_000) is None


def test_cooldown_backoff_is_capped() -> None:
    assert cooldown_for(1, 15) == 15
    assert cooldown_for(2, 15) == 30
    assert cooldown_for(9, 15) == 120


def test_ids_for_mailboxes_are_prefixed() -> None:
    assert new_id("mailbox").startswith("mbx_")
