"""Postgres access (Neon in production, any Postgres locally).

One connection per thread, opened lazily and reopened if it breaks. Works with Neon's
pooled (PgBouncer) URL because prepared statements are disabled.
"""

import os
import threading

import psycopg
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

DATABASE_URL = (os.environ.get("DATABASE_URL") or os.environ.get("POSTGRES_URL")
                or os.environ.get("NEON_DATABASE_URL") or "")
ENABLED = bool(DATABASE_URL)
_local = threading.local()
_schema_ready = False

SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    id              uuid PRIMARY KEY,
    email           text UNIQUE NOT NULL,
    name            text NOT NULL,
    pw_salt         bytea NOT NULL,
    pw_hash         bytea NOT NULL,
    plan            text NOT NULL DEFAULT 'free',
    credits         bigint NOT NULL DEFAULT 0,
    period_start    timestamptz NOT NULL DEFAULT now(),
    is_admin        boolean NOT NULL DEFAULT false,
    disabled        boolean NOT NULL DEFAULT false,
    session_version integer NOT NULL DEFAULT 1,
    created_at      timestamptz NOT NULL DEFAULT now(),
    last_login_at   timestamptz
);
ALTER TABLE users ADD COLUMN IF NOT EXISTS terms_accepted_at timestamptz;
ALTER TABLE users ADD COLUMN IF NOT EXISTS plan_expires_at timestamptz;
ALTER TABLE users ADD COLUMN IF NOT EXISTS google_sub text;
ALTER TABLE users ADD COLUMN IF NOT EXISTS has_password boolean NOT NULL DEFAULT true;
ALTER TABLE users ADD COLUMN IF NOT EXISTS ref_code text UNIQUE;
ALTER TABLE users ADD COLUMN IF NOT EXISTS referred_by uuid REFERENCES users(id) ON DELETE SET NULL;
ALTER TABLE users ADD COLUMN IF NOT EXISTS referral_rewarded boolean NOT NULL DEFAULT false;
CREATE INDEX IF NOT EXISTS users_referred_by_idx ON users (referred_by);
CREATE TABLE IF NOT EXISTS payments (
    id           uuid PRIMARY KEY,
    user_id      uuid REFERENCES users(id) ON DELETE SET NULL,   -- kept for accounting if the user leaves
    email        text NOT NULL,
    ref          text UNIQUE NOT NULL,      -- shown to the payer, e.g. BV7K2Q9M
    kind         text NOT NULL,             -- plan | pack | payg
    item         text NOT NULL,
    amount_inr   integer NOT NULL,
    credits      bigint NOT NULL,
    status       text NOT NULL DEFAULT 'pending',   -- pending | submitted | approved | rejected | cancelled
    utr          text,
    note         text,
    created_at   timestamptz NOT NULL DEFAULT now(),
    submitted_at timestamptz,
    decided_at   timestamptz,
    decided_by   text
);
CREATE UNIQUE INDEX IF NOT EXISTS payments_utr_idx ON payments (utr) WHERE utr IS NOT NULL AND status <> 'rejected';
CREATE INDEX IF NOT EXISTS payments_status_idx ON payments (status, created_at);
CREATE TABLE IF NOT EXISTS credit_ledger (
    id            bigserial PRIMARY KEY,
    user_id       uuid NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    delta         bigint NOT NULL,
    balance_after bigint NOT NULL,
    kind          text NOT NULL,          -- grant | usage | refund | adjust | admin
    feature       text,
    units         numeric,
    ref           text,
    note          text,
    created_at    timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS credit_ledger_user_idx ON credit_ledger (user_id, created_at DESC);
CREATE INDEX IF NOT EXISTS credit_ledger_time_idx ON credit_ledger (created_at);
CREATE TABLE IF NOT EXISTS jobs (
    id              text PRIMARY KEY,     -- Sarvam job id
    user_id         uuid NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    kind            text NOT NULL,        -- stt | dub
    name            text NOT NULL,
    detail          text,
    status          text NOT NULL DEFAULT 'running',   -- running | done | failed
    hidden          boolean NOT NULL DEFAULT false,
    credits_held    bigint NOT NULL DEFAULT 0,
    credits_charged bigint NOT NULL DEFAULT 0,
    params          jsonb,
    created_at      timestamptz NOT NULL DEFAULT now(),
    finished_at     timestamptz
);
CREATE INDEX IF NOT EXISTS jobs_user_idx ON jobs (user_id, created_at DESC);
CREATE TABLE IF NOT EXISTS voices (
    id         text PRIMARY KEY,          -- Sarvam voice id
    user_id    uuid NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    name       text NOT NULL,
    language   text,
    created_at timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS voices_user_idx ON voices (user_id);
CREATE TABLE IF NOT EXISTS auth_attempts (
    id         bigserial PRIMARY KEY,
    key        text NOT NULL,
    ok         boolean NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS auth_attempts_key_idx ON auth_attempts (key, created_at DESC);
CREATE TABLE IF NOT EXISTS signup_verifications (
    email           text PRIMARY KEY,
    name            text NOT NULL,
    pw_salt         bytea NOT NULL,
    pw_hash         bytea NOT NULL,
    code_hash       text NOT NULL,
    ref_code        text,
    expires_at      timestamptz NOT NULL,
    attempts        integer NOT NULL DEFAULT 0,
    created_at      timestamptz NOT NULL DEFAULT now()
);
CREATE TABLE IF NOT EXISTS sarvam_wallet (
    id         bigserial PRIMARY KEY,
    kind       text NOT NULL CHECK (kind IN ('balance', 'topup')),
    amount_inr numeric(12, 2) NOT NULL,
    note       text NOT NULL DEFAULT '',
    created_by text,
    created_at timestamptz NOT NULL DEFAULT now()
);
CREATE TABLE IF NOT EXISTS app_flags (
    key        text PRIMARY KEY,
    value      jsonb NOT NULL DEFAULT '{}',
    updated_at timestamptz NOT NULL DEFAULT now()
);
CREATE TABLE IF NOT EXISTS rate_limits (
    key          text PRIMARY KEY,
    window_start timestamptz NOT NULL,
    count        integer NOT NULL
);
"""


def conn():
    c = getattr(_local, "conn", None)
    if c is None or c.closed or c.broken:
        c = psycopg.connect(DATABASE_URL, autocommit=True, row_factory=dict_row,
                            connect_timeout=10, prepare_threshold=None)
        _local.conn = c
    return c


def ensure_schema():
    global _schema_ready
    if _schema_ready or not ENABLED:
        return
    c = conn()
    with c.transaction():
        c.execute("SELECT pg_advisory_xact_lock(724112)")  # one migrator at a time
        c.execute(SCHEMA)
    _schema_ready = True


def run(fn):
    """Run fn(conn) once; on a dropped connection (common after serverless idle) retry once."""
    ensure_schema()
    try:
        return fn(conn())
    except psycopg.OperationalError:
        _local.conn = None
        return fn(conn())


def one(sql, params=()):
    return run(lambda c: c.execute(sql, params).fetchone())


def all_rows(sql, params=()):
    return run(lambda c: c.execute(sql, params).fetchall())


def execute(sql, params=()):
    return run(lambda c: c.execute(sql, params).rowcount)


__all__ = ["ENABLED", "Jsonb", "conn", "run", "one", "all_rows", "execute", "ensure_schema"]
