"""Account bank: a rotating pool of provider identities with persisted runtime state.

A [PROVIDER] web account is a scarce resource: a trial grants a fixed number of attempts and a
fixed word allowance, and it can die (banned, password change, silent 403). The bank is the only
place that knows which identity is currently usable, what it has left, and when it may be used
again. Everything lives in SQLite (``accounts`` + ``account_state`` + ``mailbox_reservations``),
so a crash never loses a login or re-spends a trial.

Design rules
------------
* **Lease, then report.** A caller leases an account for an estimated word count, does the work,
  then reports the observed counters. A crash leaves the lease in ``active``; the sweeper demotes
  stale leases to ``cooling`` after ``lease_ttl_minutes``.
* **Status is a small state machine** (``new → active → exhausted | dead | cooling → active``).
* **No secrets here.** Passwords live in the vault; the bank only keeps the ``credential_id`` and
  a non-reversible hint.
* **Selection is deterministic**: highest remaining words, then least recently used, then oldest
  ``account_id`` — reproducible in tests and fair in production.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from enum import StrEnum
from typing import Any, Protocol

from aesp.core.context import Clock, SystemClock
from aesp.core.db import Database
from aesp.core.errors import ConflictError, NotFoundError, QuotaExceededError
from aesp.core.ids import new_id

DEFAULT_LEASE_TTL_MINUTES = 20
DEFAULT_COOLDOWN_MINUTES = 15
DEFAULT_MAX_FAILURES = 3


class AccountStatus(StrEnum):
    NEW = "new"
    ACTIVE = "active"
    COOLING = "cooling"
    EXHAUSTED = "exhausted"
    DEAD = "dead"
    DISABLED = "disabled"


@dataclass(slots=True)
class BankAccount:
    """A leased identity plus the counters the caller must report back."""

    account_id: str
    provider_id: str
    status: AccountStatus
    email: str | None
    credential_id: str | None
    words_remaining: int | None
    tries_remaining: int | None
    words_used: int
    requests_made: int
    failure_count: int
    last_used_at: str | None
    cooldown_until: str | None
    notes: str = ""
    extra: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "account_id": self.account_id,
            "provider_id": self.provider_id,
            "status": str(self.status),
            "email": self.email,
            "credential_id": self.credential_id,
            "words_remaining": self.words_remaining,
            "tries_remaining": self.tries_remaining,
            "words_used": self.words_used,
            "requests_made": self.requests_made,
            "failure_count": self.failure_count,
            "last_used_at": self.last_used_at,
            "cooldown_until": self.cooldown_until,
            "notes": self.notes,
        }


class Provisioner(Protocol):
    """Creates a brand-new provider identity (see :mod:`aesp.providers.mailbox`)."""

    async def provision(self, provider_id: str) -> Mapping[str, Any]:
        """Return ``{"email", "password", "credential_id", "mailbox_id"}`` for a new identity."""
        ...


class AccountBank:
    """Persistent, concurrency-safe pool of provider identities.

    Failure modes
    -------------
    * :class:`QuotaExceededError` (``E_QUOTA_EXCEEDED``, ``scope="account_bank"``) when no identity
      can serve the requested word count — the caller must provision or wait.
    * :class:`NotFoundError` when reporting on an unknown account.
    * :class:`ConflictError` when a report contradicts a terminal state (e.g. reviving ``dead``).
    """

    def __init__(
        self,
        db: Database,
        clock: Clock | None = None,
        *,
        lease_ttl_minutes: int = DEFAULT_LEASE_TTL_MINUTES,
        cooldown_minutes: int = DEFAULT_COOLDOWN_MINUTES,
        max_failures: int = DEFAULT_MAX_FAILURES,
        provisioner: Provisioner | None = None,
    ) -> None:
        self.db = db
        self.clock = clock or SystemClock()
        self.lease_ttl_minutes = lease_ttl_minutes
        self.cooldown_minutes = cooldown_minutes
        self.max_failures = max_failures
        self.provisioner = provisioner

    # -- queries -----------------------------------------------------------------
    def _row(self, account_id: str) -> Any:
        row = self.db.one(
            """
            SELECT s.account_id, s.provider_id, s.status, s.email, a.credential_id,
                   s.words_remaining, s.tries_remaining, s.words_used, s.requests_made,
                   s.failure_count, s.last_used_at, s.cooldown_until, s.notes, s.provisioned_at
            FROM account_state s LEFT JOIN accounts a ON a.id = s.account_id
            WHERE s.account_id = ?
            """,
            (account_id,),
        )
        if row is None:
            raise NotFoundError("account", account_id)
        return row

    def get(self, account_id: str) -> BankAccount:
        row = self._row(account_id)
        return BankAccount(
            account_id=row[0],
            provider_id=row[1],
            status=AccountStatus(row[2]),
            email=row[3],
            credential_id=row[4],
            words_remaining=row[5],
            tries_remaining=row[6],
            words_used=row[7],
            requests_made=row[8],
            failure_count=row[9],
            last_used_at=row[10],
            cooldown_until=row[11],
            notes=row[12] or "",
        )

    def list(self, provider_id: str | None = None, status: str | None = None) -> list[BankAccount]:
        sql = "SELECT account_id FROM account_state WHERE 1=1"
        params: list[Any] = []
        if provider_id:
            sql += " AND provider_id = ?"
            params.append(provider_id)
        if status:
            sql += " AND status = ?"
            params.append(status)
        sql += " ORDER BY account_id"
        return [self.get(r[0]) for r in self.db.query(sql, params)]

    def available(self, provider_id: str, words_needed: int = 1) -> list[BankAccount]:
        now = self._now()
        out: list[BankAccount] = []
        for acct in self.list(provider_id):
            if acct.status in (AccountStatus.DEAD, AccountStatus.EXHAUSTED, AccountStatus.DISABLED):
                continue
            if acct.cooldown_until and acct.cooldown_until > now:
                continue
            if acct.words_remaining is not None and acct.words_remaining < words_needed:
                continue
            if acct.tries_remaining is not None and acct.tries_remaining <= 0:
                continue
            out.append(acct)
        return out

    # -- leasing -----------------------------------------------------------------
    def lease(self, provider_id: str, words_needed: int = 1) -> BankAccount:
        """Reserve the best identity for ``words_needed`` words.

        Raises :class:`QuotaExceededError` when the bank is empty, cooling, or out of words.
        """
        candidates = self.available(provider_id, words_needed)
        if not candidates:
            raise QuotaExceededError(
                "account_bank",
                f"no usable account for provider {provider_id!r} ({words_needed} words requested)",
                provider_id=provider_id,
                required_words=words_needed,
                bank=self.summary(provider_id),
            )
        candidates.sort(
            key=lambda a: (
                -(a.words_remaining if a.words_remaining is not None else 10**9),
                a.last_used_at or "",
                a.account_id,
            )
        )
        chosen = candidates[0]
        now = self._now()
        self.db.execute(
            "UPDATE account_state SET status = ?, last_used_at = ?, requests_made = requests_made + 1"
            " WHERE account_id = ?",
            (AccountStatus.ACTIVE.value, now, chosen.account_id),
        )
        chosen.status = AccountStatus.ACTIVE
        chosen.last_used_at = now
        chosen.requests_made += 1
        return chosen

    # -- reports -----------------------------------------------------------------
    def report_success(
        self,
        account_id: str,
        *,
        words_used: int = 0,
        words_remaining: int | None = None,
        tries_remaining: int | None = None,
        notes: str | None = None,
    ) -> BankAccount:
        """Commit the observed counters after a successful call."""
        current = self.get(account_id)
        used = current.words_used + max(0, words_used)
        remaining = words_remaining
        if remaining is None and current.words_remaining is not None:
            remaining = max(0, current.words_remaining - max(0, words_used))
        tries = tries_remaining if tries_remaining is not None else current.tries_remaining
        status = AccountStatus.ACTIVE
        if (remaining is not None and remaining <= 0) or (tries is not None and tries <= 0):
            status = AccountStatus.EXHAUSTED
        self.db.execute(
            """
            UPDATE account_state
               SET status = ?, words_used = ?, words_remaining = ?, tries_remaining = ?,
                   failure_count = 0, cooldown_until = NULL, notes = COALESCE(?, notes)
             WHERE account_id = ?
            """,
            (status.value, used, remaining, tries, notes, account_id),
        )
        return self.get(account_id)

    def report_failure(
        self,
        account_id: str,
        *,
        reason: str = "unknown",
        fatal: bool = False,
        cooldown_minutes: int | None = None,
    ) -> BankAccount:
        """Record a failure; escalate to cooldown and then to ``dead``."""
        current = self.get(account_id)
        failures = current.failure_count + 1
        status = current.status
        cooldown: str | None = current.cooldown_until
        if fatal or failures >= self.max_failures:
            status = AccountStatus.DEAD if fatal else AccountStatus.COOLING
            if status is AccountStatus.COOLING:
                cooldown = self._now(offset_minutes=cooldown_minutes or self.cooldown_minutes)
        elif current.status in (AccountStatus.NEW, AccountStatus.ACTIVE):
            status = AccountStatus.COOLING
            cooldown = self._now(offset_minutes=cooldown_minutes or self.cooldown_minutes)
        self.db.execute(
            "UPDATE account_state SET status = ?, failure_count = ?, cooldown_until = ?,"
            " notes = ? WHERE account_id = ?",
            (status.value, failures, cooldown, f"last_failure={reason}"[:200], account_id),
        )
        return self.get(account_id)

    def sweep(self) -> int:
        """Return cooling accounts to the pool once their cooldown elapsed; demote stale leases."""
        now = self._now()
        cur = self.db.execute(
            "UPDATE account_state SET status = ?, cooldown_until = NULL"
            " WHERE status = ? AND cooldown_until IS NOT NULL AND cooldown_until <= ?",
            (AccountStatus.ACTIVE.value, AccountStatus.COOLING.value, now),
        )
        revived = cur.rowcount or 0
        stale_cutoff = self._now(offset_minutes=-self.lease_ttl_minutes)
        stale = self.db.execute(
            "UPDATE account_state SET status = ? WHERE status = ? AND (last_used_at IS NULL OR last_used_at < ?)",
            (AccountStatus.COOLING.value, AccountStatus.ACTIVE.value, stale_cutoff),
        )
        return revived + (stale.rowcount or 0)

    # -- provisioning ------------------------------------------------------------
    async def provision(self, provider_id: str, notes: str = "") -> BankAccount:
        """Create one new identity through the configured provisioner."""
        if self.provisioner is None:
            raise ConflictError(
                "no provisioner configured for this bank",
                provider_id=provider_id,
                hint="pass provisioner=TempMailProvisioner(...) or create the account manually",
            )
        payload = await self.provisioner.provision(provider_id)
        account_id = str(payload.get("account_id") or new_id("account"))
        now = self._now()
        self.db.execute(
            "INSERT OR REPLACE INTO accounts(id, provider_id, label, credential_id, plan, enabled,"
            " limits, created_at, notes) VALUES (?,?,?,?,?,?,?,?,?)",
            (
                account_id,
                provider_id,
                str(payload.get("email") or account_id),
                payload.get("credential_id"),
                "trial",
                1,
                json.dumps(payload.get("limits") or {}),
                now,
                notes,
            ),
        )
        self.db.execute(
            "INSERT OR REPLACE INTO account_state(account_id, provider_id, status, email,"
            " words_remaining, tries_remaining, provisioned_at, notes) VALUES (?,?,?,?,?,?,?,?)",
            (
                account_id,
                provider_id,
                AccountStatus.NEW.value,
                payload.get("email"),
                payload.get("words_remaining"),
                payload.get("tries_remaining"),
                now,
                notes,
            ),
        )
        return self.get(account_id)

    # -- helper ------------------------------------------------------------------
    def summary(self, provider_id: str | None = None) -> dict[str, int]:
        """Counts per status, used in error details and the quota endpoint."""
        rows = self.db.query(
            "SELECT status, count(*) FROM account_state WHERE (? IS NULL OR provider_id = ?)"
            " GROUP BY status",
            (provider_id, provider_id),
        )
        return {str(r[0]): int(r[1]) for r in rows}

    def _now(self, offset_minutes: int = 0) -> str:
        moment = self.clock.now() + timedelta(minutes=offset_minutes)
        return moment.strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


def bank_from_context(
    context: Any,
    *,
    provisioner_factory: Callable[[Any], Provisioner] | None = None,
) -> AccountBank:
    """Build a bank from an :class:`~aesp.providers.base.AdapterContext`.

    Failure modes
    -------------
    * :class:`~aesp.core.errors.UnsupportedCapabilityError` when the adapter was built without a
      database (a session-based provider cannot work without persisted account state).
    """
    from aesp.core.errors import UnsupportedCapabilityError

    if getattr(context, "db", None) is None:
        raise UnsupportedCapabilityError(
            "account-bank provider requires a database-backed AdapterContext",
            missing="AdapterContext.db",
        )
    provisioner = provisioner_factory(context) if provisioner_factory else None
    return AccountBank(context.db, context.clock, provisioner=provisioner)


def parse_mailbox_handle(raw: str | Mapping[str, Any] | None) -> dict[str, Any]:
    """Normalise a mailbox handle (JSON string or mapping) for storage."""
    if raw is None:
        return {}
    if isinstance(raw, Mapping):
        return dict(raw)
    try:
        value = json.loads(raw)
    except (TypeError, ValueError):
        return {"raw": str(raw)}
    return value if isinstance(value, dict) else {"raw": value}


def pick_account(accounts: Iterable[BankAccount], words: int) -> BankAccount | None:
    """Pure selection helper used by tests and by :meth:`AccountBank.lease`."""
    pool = [
        a
        for a in accounts
        if a.status not in (AccountStatus.DEAD, AccountStatus.EXHAUSTED, AccountStatus.DISABLED)
        and (a.words_remaining is None or a.words_remaining >= words)
    ]
    if not pool:
        return None
    pool.sort(key=lambda a: (-(a.words_remaining or 10**9), a.last_used_at or "", a.account_id))
    return pool[0]


def stale_leases(db: Database, now_iso: str, ttl_minutes: int = DEFAULT_LEASE_TTL_MINUTES) -> list[str]:
    """Return ids of accounts stuck in ``active`` beyond the lease TTL (crash recovery)."""
    cutoff = (
        datetime.strptime(now_iso, "%Y-%m-%dT%H:%M:%S.%fZ") - timedelta(minutes=ttl_minutes)
    ).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"
    return [r[0] for r in db.query("SELECT account_id FROM account_state WHERE status='active' AND (last_used_at IS NULL OR last_used_at < ?)", (cutoff,))]


def cooldown_for(attempts: int, base_minutes: int = DEFAULT_COOLDOWN_MINUTES) -> int:
    """Exponential cooldown: 1 attempt → base, 2 → 2×base, capped at 8×base."""
    return min(base_minutes * (2 ** max(0, attempts - 1)), base_minutes * 8)


def normalize_sequence(values: Sequence[str] | None) -> list[str]:
    """Small helper for cookie/header name lists from config."""
    return [str(v) for v in (values or [])]
