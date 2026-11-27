"""SQLite persistence: schema, migrations and small helpers.

One database file, WAL mode, no ORM. Every hot path uses parameterised SQL. The audit trail
(``job_events``) is append-only, enforced by triggers.
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from pathlib import Path
from typing import Any

SCHEMA_VERSION = 1

SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (
  key TEXT PRIMARY KEY,
  value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS documents (
  id TEXT PRIMARY KEY,
  source TEXT NOT NULL,
  kind TEXT NOT NULL,
  profile TEXT NOT NULL,
  pages INTEGER NOT NULL DEFAULT 0,
  created_at TEXT NOT NULL,
  extraction_report TEXT NOT NULL DEFAULT '{}'
);

CREATE TABLE IF NOT EXISTS passages (
  id TEXT PRIMARY KEY,
  doc_id TEXT NOT NULL REFERENCES documents(id) ON DELETE CASCADE,
  ord INTEGER NOT NULL,
  page INTEGER NOT NULL,
  bbox TEXT NOT NULL,
  text TEXT NOT NULL,
  refined_text TEXT,
  context_before TEXT NOT NULL DEFAULT '',
  context_after TEXT NOT NULL DEFAULT '',
  highlight TEXT NOT NULL DEFAULT '{}',
  approval_state TEXT NOT NULL DEFAULT 'draft',
  revision INTEGER NOT NULL DEFAULT 1
);
CREATE INDEX IF NOT EXISTS idx_passages_doc ON passages(doc_id, ord);

CREATE TABLE IF NOT EXISTS segments (
  id TEXT PRIMARY KEY,
  passage_id TEXT NOT NULL REFERENCES passages(id) ON DELETE CASCADE,
  ord INTEGER NOT NULL,
  span_start INTEGER NOT NULL,
  span_end INTEGER NOT NULL,
  text TEXT NOT NULL,
  status TEXT NOT NULL DEFAULT 'pending',
  score REAL,
  reasons TEXT NOT NULL DEFAULT '[]',
  rerun_count INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_segments_passage ON segments(passage_id, ord);
CREATE INDEX IF NOT EXISTS idx_segments_status ON segments(status);

CREATE TABLE IF NOT EXISTS jobs (
  id TEXT PRIMARY KEY,
  doc_id TEXT NOT NULL REFERENCES documents(id) ON DELETE CASCADE,
  provider_id TEXT NOT NULL,
  account_id TEXT NOT NULL,
  state TEXT NOT NULL,
  revision INTEGER NOT NULL DEFAULT 1,
  options TEXT NOT NULL DEFAULT '{}',
  error TEXT,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS batches (
  id TEXT PRIMARY KEY,
  job_id TEXT NOT NULL REFERENCES jobs(id) ON DELETE CASCADE,
  provider_id TEXT NOT NULL,
  account_id TEXT NOT NULL,
  state TEXT NOT NULL,
  words INTEGER NOT NULL DEFAULT 0,
  attempts INTEGER NOT NULL DEFAULT 0,
  request_id TEXT,
  created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS batch_items (
  id TEXT PRIMARY KEY,
  batch_id TEXT NOT NULL REFERENCES batches(id) ON DELETE CASCADE,
  passage_id TEXT,
  segment_ids TEXT NOT NULL DEFAULT '[]',
  words INTEGER NOT NULL DEFAULT 0,
  escaped_delimiters INTEGER NOT NULL DEFAULT 0,
  ord INTEGER NOT NULL DEFAULT 0,
  wire_id TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_batch_items_batch ON batch_items(batch_id, ord);

CREATE TABLE IF NOT EXISTS requests (
  id TEXT PRIMARY KEY,
  batch_id TEXT,
  job_id TEXT,
  provider_id TEXT NOT NULL,
  account_id TEXT NOT NULL,
  task TEXT NOT NULL,
  wire_format TEXT NOT NULL,
  payload_hash TEXT NOT NULL,
  raw_request TEXT,
  raw_response TEXT,
  integrity TEXT,
  outcome TEXT NOT NULL,
  error_code TEXT,
  started_at TEXT NOT NULL,
  finished_at TEXT
);

CREATE TABLE IF NOT EXISTS providers (
  id TEXT PRIMARY KEY,
  kind TEXT NOT NULL,
  version TEXT NOT NULL,
  enabled INTEGER NOT NULL DEFAULT 1,
  priority INTEGER NOT NULL DEFAULT 0,
  config TEXT NOT NULL DEFAULT '{}',
  capabilities TEXT NOT NULL DEFAULT '{}',
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL,
  notes TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS accounts (
  id TEXT PRIMARY KEY,
  provider_id TEXT NOT NULL,
  label TEXT NOT NULL,
  credential_id TEXT,
  plan TEXT NOT NULL DEFAULT 'default',
  enabled INTEGER NOT NULL DEFAULT 1,
  limits TEXT NOT NULL DEFAULT '{}',
  created_at TEXT NOT NULL,
  notes TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS credentials (
  id TEXT PRIMARY KEY,
  provider_id TEXT NOT NULL,
  label TEXT NOT NULL,
  ciphertext BLOB NOT NULL,
  nonce BLOB NOT NULL,
  key_fingerprint TEXT NOT NULL,
  hint TEXT NOT NULL DEFAULT '',
  created_at TEXT NOT NULL,
  rotated_at TEXT
);

CREATE TABLE IF NOT EXISTS budgets (
  scope TEXT NOT NULL,
  scope_id TEXT NOT NULL,
  period TEXT NOT NULL,
  limit_value REAL NOT NULL,
  unit TEXT NOT NULL,
  hard_stop INTEGER NOT NULL DEFAULT 1,
  updated_at TEXT NOT NULL,
  PRIMARY KEY (scope, scope_id, period)
);

CREATE TABLE IF NOT EXISTS usage_ledger (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  request_id TEXT NOT NULL,
  job_id TEXT,
  batch_id TEXT,
  provider_id TEXT NOT NULL,
  account_id TEXT NOT NULL,
  at TEXT NOT NULL,
  words_in INTEGER NOT NULL DEFAULT 0,
  words_out INTEGER NOT NULL DEFAULT 0,
  tokens_in INTEGER NOT NULL DEFAULT 0,
  tokens_out INTEGER NOT NULL DEFAULT 0,
  units_billed REAL NOT NULL DEFAULT 0,
  cost REAL NOT NULL DEFAULT 0,
  currency TEXT NOT NULL DEFAULT 'USD',
  latency_ms REAL NOT NULL DEFAULT 0,
  outcome TEXT NOT NULL,
  day TEXT NOT NULL,
  month TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_usage_account_day ON usage_ledger(account_id, day);
CREATE INDEX IF NOT EXISTS idx_usage_provider_month ON usage_ledger(provider_id, month);

CREATE TABLE IF NOT EXISTS reservations (
  id TEXT PRIMARY KEY,
  provider_id TEXT NOT NULL,
  account_id TEXT NOT NULL,
  job_id TEXT,
  batch_id TEXT,
  words INTEGER NOT NULL DEFAULT 0,
  cost REAL NOT NULL DEFAULT 0,
  currency TEXT NOT NULL DEFAULT 'USD',
  state TEXT NOT NULL,
  created_at TEXT NOT NULL,
  expires_at TEXT NOT NULL,
  committed_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_reservations_state ON reservations(state, expires_at);

CREATE TABLE IF NOT EXISTS edits (
  id TEXT PRIMARY KEY,
  passage_id TEXT NOT NULL,
  segment_id TEXT NOT NULL,
  op TEXT NOT NULL,
  span_start INTEGER NOT NULL,
  span_end INTEGER NOT NULL,
  before TEXT NOT NULL,
  after TEXT NOT NULL,
  reason_code TEXT NOT NULL,
  justification TEXT NOT NULL,
  risk TEXT NOT NULL,
  state TEXT NOT NULL DEFAULT 'proposed',
  created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS rejected_edits (
  id TEXT PRIMARY KEY,
  passage_id TEXT NOT NULL,
  segment_id TEXT NOT NULL,
  rule TEXT NOT NULL,
  payload TEXT NOT NULL,
  created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS approvals (
  id TEXT PRIMARY KEY,
  passage_id TEXT NOT NULL,
  state TEXT NOT NULL,
  revision INTEGER NOT NULL DEFAULT 1,
  payload TEXT NOT NULL,
  decided_by TEXT,
  decided_at TEXT,
  created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_approvals_passage ON approvals(passage_id);

CREATE TABLE IF NOT EXISTS exports (
  id TEXT PRIMARY KEY,
  job_id TEXT NOT NULL,
  format TEXT NOT NULL,
  path TEXT NOT NULL,
  revision INTEGER NOT NULL DEFAULT 1,
  created_at TEXT NOT NULL,
  manifest TEXT NOT NULL DEFAULT '{}'
);

CREATE TABLE IF NOT EXISTS job_events (
  seq INTEGER PRIMARY KEY AUTOINCREMENT,
  job_id TEXT NOT NULL,
  at TEXT NOT NULL,
  type TEXT NOT NULL,
  payload TEXT NOT NULL DEFAULT '{}'
);
CREATE INDEX IF NOT EXISTS idx_job_events_job ON job_events(job_id, seq);

CREATE TRIGGER IF NOT EXISTS job_events_no_update
BEFORE UPDATE ON job_events
BEGIN
  SELECT RAISE(ABORT, 'job_events is append-only');
END;

CREATE TRIGGER IF NOT EXISTS job_events_no_delete
BEFORE DELETE ON job_events
BEGIN
  SELECT RAISE(ABORT, 'job_events is append-only');
END;

CREATE TABLE IF NOT EXISTS idempotency (
  key TEXT PRIMARY KEY,
  scope TEXT NOT NULL,
  request_hash TEXT NOT NULL,
  response TEXT NOT NULL,
  status INTEGER NOT NULL,
  created_at TEXT NOT NULL,
  expires_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS config_revisions (
  revision INTEGER PRIMARY KEY AUTOINCREMENT,
  at TEXT NOT NULL,
  source TEXT NOT NULL,
  digest TEXT NOT NULL,
  payload TEXT NOT NULL
);

-- Runtime state of one provider account (the account bank). Kept separate from ``accounts`` so
-- that volatile counters never rewrite the configuration row.
CREATE TABLE IF NOT EXISTS account_state (
  account_id TEXT PRIMARY KEY,
  provider_id TEXT NOT NULL,
  status TEXT NOT NULL DEFAULT 'new',
  email TEXT,
  words_used INTEGER NOT NULL DEFAULT 0,
  words_remaining INTEGER,
  tries_remaining INTEGER,
  requests_made INTEGER NOT NULL DEFAULT 0,
  failure_count INTEGER NOT NULL DEFAULT 0,
  last_used_at TEXT,
  cooldown_until TEXT,
  provisioned_at TEXT,
  notes TEXT NOT NULL DEFAULT '',
  FOREIGN KEY(account_id) REFERENCES accounts(id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS idx_account_state_provider ON account_state(provider_id, status, last_used_at);

CREATE TABLE IF NOT EXISTS mailbox_reservations (
  id TEXT PRIMARY KEY,
  provider_id TEXT NOT NULL,
  address TEXT NOT NULL,
  mailbox_provider TEXT NOT NULL,
  handle TEXT NOT NULL DEFAULT '{}',
  state TEXT NOT NULL DEFAULT 'reserved',
  created_at TEXT NOT NULL,
  expires_at TEXT,
  messages_seen INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS provider_artifacts (
  passage_id TEXT PRIMARY KEY REFERENCES passages(id) ON DELETE CASCADE,
  job_id TEXT,
  provider_id TEXT NOT NULL,
  metadata TEXT NOT NULL DEFAULT '{}',
  created_at TEXT NOT NULL
);
"""


def connect(path: str | Path = ":memory:") -> sqlite3.Connection:
    """Open a connection, applying the standard pragmas and the schema."""
    target = str(path)
    if target != ":memory:":
        Path(target).parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(target, isolation_level=None, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA busy_timeout=5000")
    conn.executescript(SCHEMA)
    conn.execute(
        "INSERT INTO meta(key, value) VALUES('schema_version', ?) "
        "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        (str(SCHEMA_VERSION),),
    )
    return conn


class Database:
    """Thin synchronous wrapper; callers own transaction boundaries."""

    def __init__(self, conn: sqlite3.Connection) -> None:
        self.conn = conn

    @classmethod
    def open(cls, path: str | Path = ":memory:") -> Database:
        return cls(connect(path))

    def close(self) -> None:
        self.conn.close()

    # -- queries -----------------------------------------------------------------
    def execute(self, sql: str, params: Sequence[Any] | Mapping[str, Any] = ()) -> sqlite3.Cursor:
        return self.conn.execute(sql, params)

    def executemany(self, sql: str, rows: Iterable[Sequence[Any]]) -> sqlite3.Cursor:
        return self.conn.executemany(sql, rows)

    def query(self, sql: str, params: Sequence[Any] | Mapping[str, Any] = ()) -> list[sqlite3.Row]:
        return list(self.conn.execute(sql, params))

    def one(self, sql: str, params: Sequence[Any] | Mapping[str, Any] = ()) -> sqlite3.Row | None:
        return self.conn.execute(sql, params).fetchone()

    def scalar(self, sql: str, params: Sequence[Any] | Mapping[str, Any] = ()) -> Any:
        row = self.one(sql, params)
        return None if row is None else row[0]

    @contextmanager
    def transaction(self) -> Iterator[Database]:
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            yield self
        except BaseException:
            self.conn.execute("ROLLBACK")
            raise
        else:
            self.conn.execute("COMMIT")

    # -- audit -------------------------------------------------------------------
    def append_event(self, job_id: str, at: str, type_: str, payload: Mapping[str, Any] | None = None) -> int:
        cur = self.execute(
            "INSERT INTO job_events(job_id, at, type, payload) VALUES(?,?,?,?)",
            (job_id, at, type_, json.dumps(payload or {}, ensure_ascii=False)),
        )
        return int(cur.lastrowid or 0)

    def events(self, job_id: str, since: int = 0) -> list[dict[str, Any]]:
        rows = self.query(
            "SELECT seq, at, type, payload FROM job_events WHERE job_id=? AND seq>? ORDER BY seq",
            (job_id, since),
        )
        return [
            {"seq": r["seq"], "at": r["at"], "type": r["type"], "payload": json.loads(r["payload"])}
            for r in rows
        ]
