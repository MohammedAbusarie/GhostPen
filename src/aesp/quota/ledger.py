"""Quota reservation ledger and hierarchical budget enforcement (SPEC-00 §4)."""

from __future__ import annotations

import contextlib
import json
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from typing import Any

from aesp.core.config import ConfigStore
from aesp.core.context import Clock, SystemClock
from aesp.core.db import Database
from aesp.core.errors import (
    BudgetLockedError,
    ConflictError,
    NotFoundError,
    QuotaExceededError,
    ValidationError,
)
from aesp.core.ids import new_id, ulid
from aesp.core.models import Usage, UsageEstimate

USAGE_VIEWS_SQL = """
CREATE VIEW IF NOT EXISTS v_usage_account_day AS
SELECT
  account_id,
  provider_id,
  day AS period_key,
  COUNT(*) AS requests,
  COALESCE(SUM(words_in), 0) AS words_in,
  COALESCE(SUM(words_out), 0) AS words_out,
  COALESCE(SUM(tokens_in), 0) AS tokens_in,
  COALESCE(SUM(tokens_out), 0) AS tokens_out,
  COALESCE(SUM(units_billed), 0.0) AS units_billed,
  COALESCE(SUM(cost), 0.0) AS cost
FROM usage_ledger
GROUP BY account_id, provider_id, day;

CREATE VIEW IF NOT EXISTS v_usage_account_month AS
SELECT
  account_id,
  provider_id,
  month AS period_key,
  COUNT(*) AS requests,
  COALESCE(SUM(words_in), 0) AS words_in,
  COALESCE(SUM(words_out), 0) AS words_out,
  COALESCE(SUM(tokens_in), 0) AS tokens_in,
  COALESCE(SUM(tokens_out), 0) AS tokens_out,
  COALESCE(SUM(units_billed), 0.0) AS units_billed,
  COALESCE(SUM(cost), 0.0) AS cost
FROM usage_ledger
GROUP BY account_id, provider_id, month;

CREATE VIEW IF NOT EXISTS v_usage_provider_day AS
SELECT
  provider_id,
  day AS period_key,
  COUNT(*) AS requests,
  COALESCE(SUM(words_in), 0) AS words_in,
  COALESCE(SUM(words_out), 0) AS words_out,
  COALESCE(SUM(tokens_in), 0) AS tokens_in,
  COALESCE(SUM(tokens_out), 0) AS tokens_out,
  COALESCE(SUM(units_billed), 0.0) AS units_billed,
  COALESCE(SUM(cost), 0.0) AS cost
FROM usage_ledger
GROUP BY provider_id, day;

CREATE VIEW IF NOT EXISTS v_usage_provider_month AS
SELECT
  provider_id,
  month AS period_key,
  COUNT(*) AS requests,
  COALESCE(SUM(words_in), 0) AS words_in,
  COALESCE(SUM(words_out), 0) AS words_out,
  COALESCE(SUM(tokens_in), 0) AS tokens_in,
  COALESCE(SUM(tokens_out), 0) AS tokens_out,
  COALESCE(SUM(units_billed), 0.0) AS units_billed,
  COALESCE(SUM(cost), 0.0) AS cost
FROM usage_ledger
GROUP BY provider_id, month;

CREATE VIEW IF NOT EXISTS v_usage_global_day AS
SELECT
  day AS period_key,
  COUNT(*) AS requests,
  COALESCE(SUM(words_in), 0) AS words_in,
  COALESCE(SUM(words_out), 0) AS words_out,
  COALESCE(SUM(tokens_in), 0) AS tokens_in,
  COALESCE(SUM(tokens_out), 0) AS tokens_out,
  COALESCE(SUM(units_billed), 0.0) AS units_billed,
  COALESCE(SUM(cost), 0.0) AS cost
FROM usage_ledger
GROUP BY day;

CREATE VIEW IF NOT EXISTS v_usage_global_month AS
SELECT
  month AS period_key,
  COUNT(*) AS requests,
  COALESCE(SUM(words_in), 0) AS words_in,
  COALESCE(SUM(words_out), 0) AS words_out,
  COALESCE(SUM(tokens_in), 0) AS tokens_in,
  COALESCE(SUM(tokens_out), 0) AS tokens_out,
  COALESCE(SUM(units_billed), 0.0) AS units_billed,
  COALESCE(SUM(cost), 0.0) AS cost
FROM usage_ledger
GROUP BY month;

CREATE VIEW IF NOT EXISTS v_usage_job AS
SELECT
  job_id,
  COUNT(*) AS requests,
  COALESCE(SUM(words_in), 0) AS words_in,
  COALESCE(SUM(words_out), 0) AS words_out,
  COALESCE(SUM(tokens_in), 0) AS tokens_in,
  COALESCE(SUM(tokens_out), 0) AS tokens_out,
  COALESCE(SUM(units_billed), 0.0) AS units_billed,
  COALESCE(SUM(cost), 0.0) AS cost
FROM usage_ledger
WHERE job_id IS NOT NULL
GROUP BY job_id;
"""


def ensure_views(db: Database) -> None:
    """Create the SQL usage aggregation views if they do not already exist.

    Failure modes:
        Raises :class:`sqlite3.DatabaseError` if the database schema is missing ``usage_ledger``.
    """
    db.conn.executescript(USAGE_VIEWS_SQL)


def _format_iso(dt: datetime) -> str:
    utc_dt = dt.astimezone(UTC) if dt.tzinfo is not None else dt.replace(tzinfo=UTC)
    return utc_dt.strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


def _day_str(dt: datetime) -> str:
    utc_dt = dt.astimezone(UTC) if dt.tzinfo is not None else dt.replace(tzinfo=UTC)
    return utc_dt.strftime("%Y-%m-%d")


def _month_str(dt: datetime) -> str:
    utc_dt = dt.astimezone(UTC) if dt.tzinfo is not None else dt.replace(tzinfo=UTC)
    return utc_dt.strftime("%Y-%m")


class _CapRule:
    __slots__ = ("scope", "limit", "unit", "hard_stop")

    def __init__(self, scope: str, limit: float, unit: str, hard_stop: bool = True) -> None:
        self.scope = scope
        self.limit = float(limit)
        self.unit = str(unit)
        self.hard_stop = bool(hard_stop)


class QuotaLedger:
    """Reservation ledger and hierarchical cap enforcer (SPEC-00 §4).

    Evaluates caps in hierarchical order (most restrictive wins):
        1. ``guardrail_hard`` / ``request_max`` (per-request cap)
        2. ``job_max`` (per-job total cap)
        3. ``account_daily`` and ``account_monthly`` (including ``cost_monthly``)
        4. ``provider_window`` (RPM and concurrent held reservations)
        5. ``global_monthly``

    Failure modes:
        - :class:`QuotaExceededError` (``E_QUOTA_EXCEEDED``) when a request reservation would
          breach any active hard-stop cap.
        - :class:`BudgetLockedError` (``E_BUDGET_LOCKED``) when a job estimate breaches a cap
          (or ``lock_on_breach=True``) without ``allow_overage=True``.
        - :class:`NotFoundError` (``E_NOT_FOUND``) when reconciling or releasing an unknown
          reservation id.
        - :class:`ConflictError` (``E_CONFLICT``) when reconciling an already committed or
          released reservation.
    """

    def __init__(
        self,
        db: Database,
        config: ConfigStore | None = None,
        clock: Clock | None = None,
        *,
        ttl_minutes: int = 15,
    ) -> None:
        self.db = db
        self.config = config
        self.clock: Clock = clock or SystemClock()
        self.ttl_minutes = ttl_minutes
        ensure_views(self.db)

    def _now(self) -> datetime:
        dt = self.clock.now()
        return dt if dt.tzinfo is not None else dt.replace(tzinfo=UTC)

    def _budgets_cfg(self) -> dict[str, Any]:
        if self.config is None:
            return {}
        raw = self.config.data.get("budgets")
        return raw if isinstance(raw, dict) else {}

    def _account_limits(self, account_id: str) -> dict[str, Any]:
        limits: dict[str, Any] = {}
        if self.config is not None:
            for acc in self.config.accounts():
                if isinstance(acc, Mapping) and str(acc.get("id")) == account_id:
                    raw_lim = acc.get("limits")
                    if isinstance(raw_lim, Mapping):
                        limits.update(raw_lim)
        row = self.db.one("SELECT limits FROM accounts WHERE id = ?", (account_id,))
        if row is not None and row["limits"]:
            try:
                db_lim = json.loads(row["limits"])
                if isinstance(db_lim, Mapping):
                    limits.update(db_lim)
            except Exception:
                pass
        return limits

    def _provider_rate_limit(self, provider_id: str) -> tuple[int, int]:
        """Return ``(requests_per_minute, concurrent)`` for ``provider_id`` (0 means unlimited)."""
        rpm = 0
        concurrent = 0
        if self.config is not None:
            for p in self.config.providers():
                if isinstance(p, Mapping) and str(p.get("id")) == provider_id:
                    caps = p.get("capabilities")
                    if isinstance(caps, Mapping):
                        rl = caps.get("rate_limit")
                        if isinstance(rl, Mapping):
                            rpm = int(rl.get("requests_per_minute", 0) or 0)
                            concurrent = int(rl.get("concurrent", 0) or 0)
        row = self.db.one("SELECT capabilities FROM providers WHERE id = ?", (provider_id,))
        if row is not None and row["capabilities"]:
            try:
                caps_db = json.loads(row["capabilities"])
                if isinstance(caps_db, Mapping):
                    rl_db = caps_db.get("rate_limit")
                    if isinstance(rl_db, Mapping):
                        rpm = int(rl_db.get("requests_per_minute", rpm) or 0)
                        concurrent = int(rl_db.get("concurrent", concurrent) or 0)
            except Exception:
                pass
        return rpm, concurrent

    @staticmethod
    def _parse_rule(scope: str, node: Any, default_unit: str = "words") -> _CapRule | None:
        if node is None:
            return None
        if isinstance(node, (int, float)):
            return _CapRule(scope, float(node), default_unit, True)
        if isinstance(node, Mapping) and "value" in node:
            return _CapRule(
                scope,
                float(node["value"]),
                str(node.get("unit", default_unit)),
                bool(node.get("hard_stop", True)),
            )
        return None

    def _collect_rules(self, provider_id: str, account_id: str, job_id: str | None) -> list[_CapRule]:
        rules: list[_CapRule] = []
        bcfg = self._budgets_cfg()
        defaults = bcfg.get("default") if isinstance(bcfg.get("default"), Mapping) else {}
        acc_limits = self._account_limits(account_id)

        # 1. guardrail_hard / request_max
        req_candidates: list[_CapRule] = []
        r = self._parse_rule("request_max", defaults.get("request_max"), "words")
        if r is not None:
            req_candidates.append(r)
        r = self._parse_rule("guardrail_hard", defaults.get("guardrail_hard"), "words")
        if r is not None:
            req_candidates.append(r)
        if "words_per_request" in acc_limits:
            r = self._parse_rule("request_max", acc_limits["words_per_request"], "words")
            if r is not None:
                req_candidates.append(r)
        if "request_max" in acc_limits:
            r = self._parse_rule("request_max", acc_limits["request_max"], "words")
            if r is not None:
                req_candidates.append(r)
        for row in self.db.query(
            "SELECT scope, period, limit_value, unit, hard_stop FROM budgets "
            "WHERE (scope IN ('request_max', 'guardrail_hard')) "
            "   OR (scope = 'default' AND period IN ('request_max', 'guardrail_hard'))"
        ):
            req_candidates.append(
                _CapRule(
                    "request_max" if row["period"] == "request_max" or row["scope"] == "request_max" else "guardrail_hard",
                    float(row["limit_value"]),
                    str(row["unit"]),
                    bool(row["hard_stop"]),
                )
            )
        rules.extend(req_candidates)

        # 2. job_max
        r = self._parse_rule("job_max", defaults.get("job_max"), "words")
        if r is not None:
            rules.append(r)
        if "job_max" in acc_limits:
            r = self._parse_rule("job_max", acc_limits["job_max"], "words")
            if r is not None:
                rules.append(r)
        job_scope_ids = ["*", "default"] + ([job_id] if job_id else [])
        for row in self.db.query(
            f"SELECT limit_value, unit, hard_stop FROM budgets "
            f"WHERE (scope = 'job' OR scope = 'job_max' OR (scope = 'default' AND period = 'job_max')) "
            f"AND scope_id IN ({','.join('?' for _ in job_scope_ids)})",
            job_scope_ids,
        ):
            rules.append(_CapRule("job_max", float(row["limit_value"]), str(row["unit"]), bool(row["hard_stop"])))

        # 3. account_daily & account_monthly
        budgets_map = bcfg.get("budgets") if isinstance(bcfg.get("budgets"), Mapping) else {}
        acc_cfg = budgets_map.get(account_id) if isinstance(budgets_map.get(account_id), Mapping) else {}
        nested_acc = bcfg.get("account", {}).get(account_id) if isinstance(bcfg.get("account"), Mapping) else {}
        for src in (acc_cfg, nested_acc, acc_limits):
            if not isinstance(src, Mapping):
                continue
            for key, scope_name, def_unit in (
                ("daily", "account_daily", "words"),
                ("account_daily", "account_daily", "words"),
                ("cost_daily", "account_daily", "cost"),
                ("monthly", "account_monthly", "words"),
                ("account_monthly", "account_monthly", "words"),
                ("cost_monthly", "account_monthly", "cost"),
            ):
                if key in src:
                    r = self._parse_rule(scope_name, src[key], def_unit)
                    if r is not None:
                        rules.append(r)

        for row in self.db.query(
            "SELECT period, limit_value, unit, hard_stop FROM budgets "
            "WHERE scope IN ('account', 'account_daily', 'account_monthly') AND scope_id IN (?, '*')",
            (account_id,),
        ):
            period = str(row["period"])
            scope_name = (
                "account_daily"
                if "day" in period or "daily" in period
                else "account_monthly"
            )
            rules.append(
                _CapRule(scope_name, float(row["limit_value"]), str(row["unit"]), bool(row["hard_stop"]))
            )

        # 4. global_monthly
        global_cfg = bcfg.get("global") if isinstance(bcfg.get("global"), Mapping) else {}
        for key, def_unit in (("monthly", "words"), ("global_monthly", "words"), ("cost_monthly", "cost")):
            if key in global_cfg:
                r = self._parse_rule("global_monthly", global_cfg[key], def_unit)
                if r is not None:
                    rules.append(r)
            if key in defaults and key == "global_monthly":
                r = self._parse_rule("global_monthly", defaults[key], def_unit)
                if r is not None:
                    rules.append(r)
        for row in self.db.query(
            "SELECT limit_value, unit, hard_stop FROM budgets "
            "WHERE scope IN ('global', 'global_monthly')"
        ):
            rules.append(
                _CapRule("global_monthly", float(row["limit_value"]), str(row["unit"]), bool(row["hard_stop"]))
            )

        return rules

    @staticmethod
    def _estimate_amount(estimate: UsageEstimate, unit: str) -> float:
        if unit == "words":
            return float(estimate.words)
        if unit == "tokens":
            return float(estimate.tokens or max(estimate.words, int(round(estimate.words * 1.3))))
        if unit == "cost":
            return float(estimate.cost)
        if unit == "requests":
            return 1.0
        return float(estimate.units or estimate.words)

    def _used_for_scope(
        self,
        scope: str,
        unit: str,
        *,
        provider_id: str,
        account_id: str,
        job_id: str | None,
        now: datetime,
    ) -> float:
        now_iso = _format_iso(now)
        day = _day_str(now)
        month = _month_str(now)

        if scope in ("request_max", "guardrail_hard"):
            return 0.0

        ledger_col = {
            "words": "words_in",
            "tokens": "(tokens_in + tokens_out)",
            "cost": "cost",
            "requests": "1",
        }.get(unit, "words_in")
        res_col = {
            "words": "words",
            "tokens": "words",
            "cost": "cost",
            "requests": "1",
        }.get(unit, "words")

        if scope == "job_max":
            if not job_id:
                return 0.0
            committed = float(
                self.db.scalar(
                    f"SELECT COALESCE(SUM({ledger_col}), 0) FROM usage_ledger WHERE job_id = ?",
                    (job_id,),
                )
                or 0.0
            )
            held = float(
                self.db.scalar(
                    f"SELECT COALESCE(SUM({res_col}), 0) FROM reservations "
                    f"WHERE job_id = ? AND state = 'held' AND expires_at > ?",
                    (job_id, now_iso),
                )
                or 0.0
            )
            return committed + held

        if scope == "account_daily":
            committed = float(
                self.db.scalar(
                    f"SELECT COALESCE(SUM({ledger_col}), 0) FROM usage_ledger "
                    f"WHERE account_id = ? AND day = ?",
                    (account_id, day),
                )
                or 0.0
            )
            held = float(
                self.db.scalar(
                    f"SELECT COALESCE(SUM({res_col}), 0) FROM reservations "
                    f"WHERE account_id = ? AND state = 'held' AND expires_at > ? AND substr(created_at, 1, 10) = ?",
                    (account_id, now_iso, day),
                )
                or 0.0
            )
            return committed + held

        if scope == "account_monthly":
            committed = float(
                self.db.scalar(
                    f"SELECT COALESCE(SUM({ledger_col}), 0) FROM usage_ledger "
                    f"WHERE account_id = ? AND month = ?",
                    (account_id, month),
                )
                or 0.0
            )
            held = float(
                self.db.scalar(
                    f"SELECT COALESCE(SUM({res_col}), 0) FROM reservations "
                    f"WHERE account_id = ? AND state = 'held' AND expires_at > ? AND substr(created_at, 1, 7) = ?",
                    (account_id, now_iso, month),
                )
                or 0.0
            )
            return committed + held

        if scope == "global_monthly":
            committed = float(
                self.db.scalar(
                    f"SELECT COALESCE(SUM({ledger_col}), 0) FROM usage_ledger WHERE month = ?",
                    (month,),
                )
                or 0.0
            )
            held = float(
                self.db.scalar(
                    f"SELECT COALESCE(SUM({res_col}), 0) FROM reservations "
                    f"WHERE state = 'held' AND expires_at > ? AND substr(created_at, 1, 7) = ?",
                    (now_iso, month),
                )
                or 0.0
            )
            return committed + held

        return 0.0

    def _evaluate_violations(
        self,
        provider_id: str,
        account_id: str,
        job_id: str | None,
        estimate: UsageEstimate,
        now: datetime,
        *,
        include_provider_window: bool = True,
    ) -> list[dict[str, Any]]:
        violations: list[dict[str, Any]] = []
        rules = self._collect_rules(provider_id, account_id, job_id)

        for rule in rules:
            if not rule.hard_stop:
                continue
            requested = self._estimate_amount(estimate, rule.unit)
            used = self._used_for_scope(
                rule.scope,
                rule.unit,
                provider_id=provider_id,
                account_id=account_id,
                job_id=job_id,
                now=now,
            )
            projected = used + requested
            if projected > rule.limit:
                remain = max(0.0, rule.limit - used)
                ratio = remain / rule.limit if rule.limit > 0 else -1.0
                violations.append(
                    {
                        "scope": rule.scope,
                        "unit": rule.unit,
                        "limit": rule.limit,
                        "used": used,
                        "requested": requested,
                        "projected": projected,
                        "remaining": remain,
                        "ratio": ratio,
                    }
                )

        if include_provider_window:
            rpm, concurrent = self._provider_rate_limit(provider_id)
            now_iso = _format_iso(now)
            if concurrent > 0:
                held_count = int(
                    self.db.scalar(
                        "SELECT COUNT(*) FROM reservations WHERE provider_id = ? AND state = 'held' AND expires_at > ?",
                        (provider_id, now_iso),
                    )
                    or 0
                )
                if held_count + 1 > concurrent:
                    violations.append(
                        {
                            "scope": "provider_window",
                            "subscope": "concurrent",
                            "unit": "requests",
                            "limit": float(concurrent),
                            "used": float(held_count),
                            "requested": 1.0,
                            "projected": float(held_count + 1),
                            "remaining": float(max(0, concurrent - held_count)),
                            "ratio": 0.0,
                        }
                    )
            if rpm > 0:
                window_start_iso = _format_iso(now - timedelta(seconds=60))
                recent_committed = int(
                    self.db.scalar(
                        "SELECT COUNT(*) FROM usage_ledger WHERE provider_id = ? AND at >= ? AND at <= ?",
                        (provider_id, window_start_iso, now_iso),
                    )
                    or 0
                )
                recent_held = int(
                    self.db.scalar(
                        "SELECT COUNT(*) FROM reservations "
                        "WHERE provider_id = ? AND state = 'held' AND created_at >= ? AND expires_at > ?",
                        (provider_id, window_start_iso, now_iso),
                    )
                    or 0
                )
                used_rpm = recent_committed + recent_held
                if used_rpm + 1 > rpm:
                    violations.append(
                        {
                            "scope": "provider_window",
                            "subscope": "rpm",
                            "unit": "requests_per_minute",
                            "limit": float(rpm),
                            "used": float(used_rpm),
                            "requested": 1.0,
                            "projected": float(used_rpm + 1),
                            "remaining": float(max(0, rpm - used_rpm)),
                            "ratio": 0.0,
                        }
                    )

        return violations

    def check_job_budget(
        self,
        provider_id: str,
        account_id: str,
        job_id: str | None,
        estimate: UsageEstimate,
        *,
        allow_overage: bool = False,
    ) -> None:
        """Check whether an upfront job estimate fits within configured budgets (SPEC-00 §4.3).

        If ``allow_overage=True``, records an audit event on ``job_id`` (if provided) and succeeds.

        Failure modes:
            Raises :class:`BudgetLockedError` (``E_BUDGET_LOCKED``) with ``details.scope``,
            ``details.limit``, and ``details.used`` when the job estimate breaches any cap.
        """
        now = self._now()
        violations = self._evaluate_violations(
            provider_id,
            account_id,
            job_id,
            estimate,
            now,
            include_provider_window=False,
        )
        # Filter out single-request cap when evaluating a multi-batch job estimate unless it's job_max/account/global
        job_violations = [
            v for v in violations if v["scope"] not in ("request_max", "guardrail_hard")
        ]
        if not job_violations:
            return

        # Most restrictive wins (smallest remaining or highest overage ratio)
        job_violations.sort(key=lambda v: (v["remaining"], -(v["projected"] - v["limit"])))
        worst = job_violations[0]
        if allow_overage:
            if job_id:
                self.db.append_event(
                    job_id,
                    _format_iso(now),
                    "budget.overage_allowed",
                    {
                        "scope": worst["scope"],
                        "limit": worst["limit"],
                        "used": worst["used"],
                        "requested": worst["requested"],
                        "unit": worst["unit"],
                    },
                )
            return

        raise BudgetLockedError(
            worst["scope"],
            f"Job estimate breaches {worst['scope']} budget ({worst['projected']} > {worst['limit']} {worst['unit']})",
            limit=worst["limit"],
            used=worst["used"],
            requested=worst["requested"],
            unit=worst["unit"],
        )

    def reserve(
        self,
        provider_id: str,
        account_id: str,
        job_id: str | None,
        batch_id: str | None,
        estimate: UsageEstimate,
        *,
        allow_overage: bool = False,
        lock_on_breach: bool = False,
    ) -> str:
        """Reserve quota before dispatching a batch request (SPEC-00 §4.1, §4.2).

        When ``batch_id`` is ``None`` and ``job_id`` is provided (or ``lock_on_breach=True``)
        and ``estimate`` exceeds ``job_max`` alone, raises :class:`BudgetLockedError` unless
        ``allow_overage=True``. Otherwise raises :class:`QuotaExceededError`.

        Failure modes:
            - Raises :class:`QuotaExceededError` (``E_QUOTA_EXCEEDED``) with ``details.scope``,
              ``details.limit``, and ``details.used`` when any cap would be breached.
            - Raises :class:`BudgetLockedError` (``E_BUDGET_LOCKED``) when ``lock_on_breach=True``
              or when reserving a job-level estimate without a ``batch_id`` that breaches a cap.
        """
        now = self._now()
        violations = self._evaluate_violations(
            provider_id,
            account_id,
            job_id,
            estimate,
            now,
            include_provider_window=True,
        )
        if violations and not allow_overage:
            # Sort so the most restrictive cap wins (smallest remaining, then largest relative excess)
            _scope_priority = {
                "guardrail_hard": 0,
                "request_max": 0,
                "provider_window": 1,
                "job_max": 2,
                "account_daily": 3,
                "account_monthly": 4,
                "global_monthly": 5,
            }
            violations.sort(
                key=lambda v: (
                    v["remaining"],
                    _scope_priority.get(v["scope"], 99),
                )
            )
            worst = violations[0]
            if lock_on_breach or (batch_id is None and job_id is not None and worst["scope"] == "job_max"):
                raise BudgetLockedError(
                    worst["scope"],
                    f"Budget locked on {worst['scope']}: {worst['projected']} exceeds limit {worst['limit']} ({worst['unit']})",
                    limit=worst["limit"],
                    used=worst["used"],
                    requested=worst["requested"],
                    unit=worst["unit"],
                )
            raise QuotaExceededError(
                worst["scope"],
                f"Quota exceeded on {worst['scope']}: {worst['projected']} exceeds limit {worst['limit']} ({worst['unit']})",
                limit=worst["limit"],
                used=worst["used"],
                requested=worst["requested"],
                unit=worst["unit"],
            )

        if violations and allow_overage and job_id:
            worst = violations[0]
            self.db.append_event(
                job_id,
                _format_iso(now),
                "budget.overage_allowed",
                {
                    "scope": worst["scope"],
                    "limit": worst["limit"],
                    "used": worst["used"],
                    "requested": worst["requested"],
                    "unit": worst["unit"],
                },
            )

        res_id = f"rsv_{ulid(int(now.timestamp() * 1000))}"
        created_iso = _format_iso(now)
        expires_iso = _format_iso(now + timedelta(minutes=self.ttl_minutes))

        self.db.execute(
            """
            INSERT INTO reservations(
                id, provider_id, account_id, job_id, batch_id,
                words, cost, currency, state, created_at, expires_at, committed_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'held', ?, ?, NULL)
            """,
            (
                res_id,
                provider_id,
                account_id,
                job_id,
                batch_id,
                int(estimate.words),
                float(estimate.cost),
                str(estimate.currency),
                created_iso,
                expires_iso,
            ),
        )
        return res_id

    def reconcile(
        self,
        reservation_id: str,
        usage: Usage,
        outcome: str = "succeeded",
        *,
        request_id: str | None = None,
    ) -> int:
        """Commit actual usage to ``usage_ledger`` and transition reservation to ``committed``.

        Failure modes:
            - Raises :class:`NotFoundError` (``E_NOT_FOUND``) if ``reservation_id`` does not exist.
            - Raises :class:`ConflictError` (``E_CONFLICT``) if the reservation is not in ``held`` state.
        """
        row = self.db.one("SELECT * FROM reservations WHERE id = ?", (reservation_id,))
        if row is None:
            raise NotFoundError("reservation", reservation_id)
        state = str(row["state"])
        if state != "held":
            raise ConflictError(
                f"Cannot reconcile reservation {reservation_id} in state {state!r}",
                **{"from": state, "to": "committed", "reservation_id": reservation_id},
            )

        now = self._now()
        now_iso = _format_iso(now)
        day = _day_str(now)
        month = _month_str(now)
        req_id = request_id or new_id("request")

        with self.db.transaction():
            self.db.execute(
                "UPDATE reservations SET state = 'committed', committed_at = ? WHERE id = ?",
                (now_iso, reservation_id),
            )
            cur = self.db.execute(
                """
                INSERT INTO usage_ledger(
                    request_id, job_id, batch_id, provider_id, account_id,
                    at, words_in, words_out, tokens_in, tokens_out,
                    units_billed, cost, currency, latency_ms, outcome, day, month
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    req_id,
                    row["job_id"],
                    row["batch_id"],
                    row["provider_id"],
                    row["account_id"],
                    now_iso,
                    int(usage.words_in),
                    int(usage.words_out),
                    int(usage.tokens_in),
                    int(usage.tokens_out),
                    float(usage.units_billed),
                    float(usage.cost),
                    str(usage.currency),
                    float(usage.latency_ms),
                    str(outcome),
                    day,
                    month,
                ),
            )
        return int(cur.lastrowid or 0)

    def release(self, reservation_id: str, reason: str = "cancelled") -> None:
        """Release a held reservation without recording spend in ``usage_ledger``.

        Failure modes:
            - Raises :class:`NotFoundError` (``E_NOT_FOUND``) if ``reservation_id`` does not exist.
            - Raises :class:`ConflictError` (``E_CONFLICT``) if the reservation is already ``committed``.
        """
        row = self.db.one("SELECT * FROM reservations WHERE id = ?", (reservation_id,))
        if row is None:
            raise NotFoundError("reservation", reservation_id)
        state = str(row["state"])
        if state == "committed":
            raise ConflictError(
                f"Cannot release committed reservation {reservation_id}",
                **{"from": state, "to": "released", "reservation_id": reservation_id},
            )
        if state == "released":
            return

        now_iso = _format_iso(self._now())
        self.db.execute(
            "UPDATE reservations SET state = 'released', committed_at = ? WHERE id = ?",
            (now_iso, reservation_id),
        )
        if row["job_id"]:
            with contextlib.suppress(Exception):
                self.db.append_event(
                    str(row["job_id"]),
                    now_iso,
                    "quota.reservation_released",
                    {"reservation_id": reservation_id, "reason": reason},
                )

    def sweep_expired(self, ttl_minutes: int | None = None) -> int:
        """Release held reservations that have exceeded their expiration time (SPEC-00 §4.1).

        If ``ttl_minutes`` is explicitly provided, any held reservation whose ``expires_at <= now``
        OR ``created_at <= now - ttl_minutes`` is marked ``released``.

        Failure modes:
            Does not raise; returns the number of reservations released.
        """
        now = self._now()
        now_iso = _format_iso(now)
        if ttl_minutes is not None:
            cutoff_iso = _format_iso(now - timedelta(minutes=ttl_minutes))
            cur = self.db.execute(
                """
                UPDATE reservations
                SET state = 'released', committed_at = ?
                WHERE state = 'held' AND (expires_at <= ? OR created_at <= ?)
                """,
                (now_iso, now_iso, cutoff_iso),
            )
        else:
            cur = self.db.execute(
                """
                UPDATE reservations
                SET state = 'released', committed_at = ?
                WHERE state = 'held' AND expires_at <= ?
                """,
                (now_iso, now_iso),
            )
        return int(cur.rowcount or 0)

    def usage(
        self,
        account_id: str | None = None,
        provider_id: str | None = None,
        period: str = "day",
        *,
        period_key: str | None = None,
    ) -> dict[str, Any]:
        """Aggregate usage from SQL views (SPEC-00 §4.4: never recomputed in Python).

        Failure modes:
            Raises :class:`ValidationError` (``E_VALIDATION``) if ``period`` is not ``"day"`` or ``"month"``.
        """
        if period not in ("day", "month"):
            raise ValidationError(
                f"Invalid usage period {period!r}; expected 'day' or 'month'",
                issues=[{"field": "period", "message": "must be 'day' or 'month'"}],
            )
        ensure_views(self.db)
        now = self._now()
        target_key = period_key or (_day_str(now) if period == "day" else _month_str(now))

        if account_id is not None and provider_id is not None:
            view = "v_usage_account_day" if period == "day" else "v_usage_account_month"
            sql = (
                f"SELECT COALESCE(SUM(requests), 0) AS requests, "
                f"COALESCE(SUM(words_in), 0) AS words_in, "
                f"COALESCE(SUM(words_out), 0) AS words_out, "
                f"COALESCE(SUM(tokens_in), 0) AS tokens_in, "
                f"COALESCE(SUM(tokens_out), 0) AS tokens_out, "
                f"COALESCE(SUM(units_billed), 0.0) AS units_billed, "
                f"COALESCE(SUM(cost), 0.0) AS cost "
                f"FROM {view} WHERE account_id = ? AND provider_id = ? AND period_key = ?"
            )
            params: tuple[Any, ...] = (account_id, provider_id, target_key)
        elif account_id is not None:
            view = "v_usage_account_day" if period == "day" else "v_usage_account_month"
            sql = (
                f"SELECT COALESCE(SUM(requests), 0) AS requests, "
                f"COALESCE(SUM(words_in), 0) AS words_in, "
                f"COALESCE(SUM(words_out), 0) AS words_out, "
                f"COALESCE(SUM(tokens_in), 0) AS tokens_in, "
                f"COALESCE(SUM(tokens_out), 0) AS tokens_out, "
                f"COALESCE(SUM(units_billed), 0.0) AS units_billed, "
                f"COALESCE(SUM(cost), 0.0) AS cost "
                f"FROM {view} WHERE account_id = ? AND period_key = ?"
            )
            params = (account_id, target_key)
        elif provider_id is not None:
            view = "v_usage_provider_day" if period == "day" else "v_usage_provider_month"
            sql = (
                f"SELECT COALESCE(SUM(requests), 0) AS requests, "
                f"COALESCE(SUM(words_in), 0) AS words_in, "
                f"COALESCE(SUM(words_out), 0) AS words_out, "
                f"COALESCE(SUM(tokens_in), 0) AS tokens_in, "
                f"COALESCE(SUM(tokens_out), 0) AS tokens_out, "
                f"COALESCE(SUM(units_billed), 0.0) AS units_billed, "
                f"COALESCE(SUM(cost), 0.0) AS cost "
                f"FROM {view} WHERE provider_id = ? AND period_key = ?"
            )
            params = (provider_id, target_key)
        else:
            view = "v_usage_global_day" if period == "day" else "v_usage_global_month"
            sql = (
                f"SELECT COALESCE(SUM(requests), 0) AS requests, "
                f"COALESCE(SUM(words_in), 0) AS words_in, "
                f"COALESCE(SUM(words_out), 0) AS words_out, "
                f"COALESCE(SUM(tokens_in), 0) AS tokens_in, "
                f"COALESCE(SUM(tokens_out), 0) AS tokens_out, "
                f"COALESCE(SUM(units_billed), 0.0) AS units_billed, "
                f"COALESCE(SUM(cost), 0.0) AS cost "
                f"FROM {view} WHERE period_key = ?"
            )
            params = (target_key,)

        row = self.db.one(sql, params)
        return {
            "period": period,
            "period_key": target_key,
            "account_id": account_id,
            "provider_id": provider_id,
            "requests": int(row["requests"]) if row else 0,
            "words_in": int(row["words_in"]) if row else 0,
            "words_out": int(row["words_out"]) if row else 0,
            "tokens_in": int(row["tokens_in"]) if row else 0,
            "tokens_out": int(row["tokens_out"]) if row else 0,
            "units_billed": float(row["units_billed"]) if row else 0.0,
            "cost": float(row["cost"]) if row else 0.0,
        }

    def remaining(
        self,
        provider_id: str,
        account_id: str,
        *,
        job_id: str | None = None,
    ) -> dict[str, Any]:
        """Return remaining budget and rate-limit capacity for the planner and API (SPEC-00 §4).

        Failure modes:
            Does not raise; returns structured caps and the effective ``max_words_next_request``.
        """
        now = self._now()
        now_iso = _format_iso(now)
        rules = self._collect_rules(provider_id, account_id, job_id)
        scopes: dict[str, list[dict[str, Any]]] = {}
        word_ceilings: list[int] = []
        cost_ceilings: list[float] = []

        for rule in rules:
            used = self._used_for_scope(
                rule.scope,
                rule.unit,
                provider_id=provider_id,
                account_id=account_id,
                job_id=job_id,
                now=now,
            )
            rem = max(0.0, rule.limit - used)
            entry = {
                "scope": rule.scope,
                "unit": rule.unit,
                "limit": rule.limit,
                "used": used,
                "remaining": rem,
                "hard_stop": rule.hard_stop,
            }
            scopes.setdefault(rule.scope, []).append(entry)
            if rule.hard_stop:
                if rule.unit == "words":
                    word_ceilings.append(int(rem))
                elif rule.unit == "cost":
                    cost_ceilings.append(float(rem))

        rpm, concurrent = self._provider_rate_limit(provider_id)
        held_concurrent = int(
            self.db.scalar(
                "SELECT COUNT(*) FROM reservations WHERE provider_id = ? AND state = 'held' AND expires_at > ?",
                (provider_id, now_iso),
            )
            or 0
        )
        window_start_iso = _format_iso(now - timedelta(seconds=60))
        recent_committed = int(
            self.db.scalar(
                "SELECT COUNT(*) FROM usage_ledger WHERE provider_id = ? AND at >= ? AND at <= ?",
                (provider_id, window_start_iso, now_iso),
            )
            or 0
        )
        recent_held = int(
            self.db.scalar(
                "SELECT COUNT(*) FROM reservations "
                "WHERE provider_id = ? AND state = 'held' AND created_at >= ? AND expires_at > ?",
                (provider_id, window_start_iso, now_iso),
            )
            or 0
        )
        used_rpm = recent_committed + recent_held

        return {
            "provider_id": provider_id,
            "account_id": account_id,
            "at": now_iso,
            "scopes": scopes,
            "provider_window": {
                "rpm_limit": rpm,
                "rpm_used": used_rpm,
                "rpm_remaining": max(0, rpm - used_rpm) if rpm > 0 else None,
                "concurrent_limit": concurrent,
                "concurrent_held": held_concurrent,
                "concurrent_remaining": max(0, concurrent - held_concurrent) if concurrent > 0 else None,
            },
            "max_words_next_request": min(word_ceilings) if word_ceilings else None,
            "remaining_cost": min(cost_ceilings) if cost_ceilings else None,
        }
