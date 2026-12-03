# language: Python 3.11+, file: app/db.py, target: PostgreSQL (Render) + SQLite (local) persistence
"""Persistence layer for multi-account Gemini credentials, API keys, admin sessions, and history.

Uses PostgreSQL when DATABASE_URL is set (Render Postgres), and falls back to
a local SQLite file (outputs/app.db) when DATABASE_URL is unset.
"""
from __future__ import annotations

import hashlib
import os
import secrets
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterator


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _now_iso() -> str:
    return _now().isoformat()


def _hash_secret(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


class Database:
    def __init__(self, database_url: str | None = None, sqlite_path: Path | None = None) -> None:
        raw_url = database_url if database_url is not None else os.getenv("DATABASE_URL", "")
        self.database_url = raw_url.strip()
        if self.database_url.startswith("postgres://"):
            self.database_url = "postgresql://" + self.database_url[len("postgres://"):]
        self.sqlite_path = sqlite_path or Path(os.getenv("OUTPUT_DIR", "outputs")) / "app.db"
        self._is_postgres = bool(self.database_url)
        self._init_schema()

    @property
    def backend(self) -> str:
        return "postgres" if self._is_postgres else "sqlite"

    @property
    def _ph(self) -> str:
        return "%s" if self._is_postgres else "?"

    @contextmanager
    def _connect(self) -> Iterator[Any]:
        if self._is_postgres:
            try:
                import psycopg
                from psycopg.rows import dict_row
                conn = psycopg.connect(self.database_url, row_factory=dict_row)
            except ImportError:
                import psycopg2
                from psycopg2.extras import RealDictCursor
                conn = psycopg2.connect(self.database_url, cursor_factory=RealDictCursor)
        else:
            self.sqlite_path.parent.mkdir(parents=True, exist_ok=True)
            conn = sqlite3.connect(self.sqlite_path)
            conn.row_factory = sqlite3.Row
        try:
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def _init_schema(self) -> None:
        id_col = "SERIAL PRIMARY KEY" if self._is_postgres else "INTEGER PRIMARY KEY AUTOINCREMENT"
        with self._connect() as conn:
            cur = conn.cursor()
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS app_settings (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                )
                """
            )
            cur.execute(
                f"""
                CREATE TABLE IF NOT EXISTS gemini_accounts (
                    id {id_col},
                    name TEXT NOT NULL,
                    cookie TEXT NOT NULL,
                    rpc_profile_json TEXT NOT NULL DEFAULT '',
                    rpc_id TEXT NOT NULL DEFAULT '',
                    enabled INTEGER NOT NULL DEFAULT 1,
                    status TEXT NOT NULL DEFAULT 'ready',
                    last_error TEXT NOT NULL DEFAULT '',
                    cooldown_until TEXT NOT NULL DEFAULT '',
                    success_count INTEGER NOT NULL DEFAULT 0,
                    fail_count INTEGER NOT NULL DEFAULT 0,
                    last_used_at TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL
                )
                """
            )
            cur.execute(
                f"""
                CREATE TABLE IF NOT EXISTS api_keys (
                    id {id_col},
                    name TEXT NOT NULL,
                    key_hash TEXT NOT NULL UNIQUE,
                    key_prefix TEXT NOT NULL,
                    enabled INTEGER NOT NULL DEFAULT 1,
                    created_at TEXT NOT NULL,
                    last_used_at TEXT NOT NULL DEFAULT ''
                )
                """
            )
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS admin_sessions (
                    token_hash TEXT PRIMARY KEY,
                    created_at TEXT NOT NULL,
                    expires_at TEXT NOT NULL
                )
                """
            )
            cur.execute(
                f"""
                CREATE TABLE IF NOT EXISTS generations (
                    id {id_col},
                    prompt TEXT NOT NULL,
                    provider TEXT NOT NULL,
                    model TEXT NOT NULL,
                    account_name TEXT NOT NULL DEFAULT '',
                    image_url TEXT NOT NULL,
                    created_at TEXT NOT NULL
                )
                """
            )
            # Migrate older local/Render generations table if account_name was absent.
            try:
                if self._is_postgres:
                    cur.execute("ALTER TABLE generations ADD COLUMN IF NOT EXISTS account_name TEXT NOT NULL DEFAULT ''")
                else:
                    cur.execute("PRAGMA table_info(generations)")
                    cols = {r["name"] for r in cur.fetchall()}
                    if "account_name" not in cols:
                        cur.execute("ALTER TABLE generations ADD COLUMN account_name TEXT NOT NULL DEFAULT ''")
            except Exception:
                pass
            conn.commit()

    # ---- key-value settings --------------------------------------------

    def get_setting(self, key: str) -> str | None:
        with self._connect() as conn:
            cur = conn.cursor()
            cur.execute(f"SELECT value FROM app_settings WHERE key = {self._ph}", (key,))
            row = cur.fetchone()
            return dict(row)["value"] if row is not None else None

    def set_setting(self, key: str, value: str) -> None:
        now = _now_iso()
        with self._connect() as conn:
            cur = conn.cursor()
            cur.execute(
                f"""
                INSERT INTO app_settings (key, value, updated_at)
                VALUES ({self._ph}, {self._ph}, {self._ph})
                ON CONFLICT(key) DO UPDATE SET value = EXCLUDED.value, updated_at = EXCLUDED.updated_at
                """,
                (key, value, now),
            )
            conn.commit()

    # ---- multi-account Gemini pool -------------------------------------

    def create_account(
        self,
        name: str,
        cookie: str,
        rpc_profile_json: str = "",
        rpc_id: str = "",
        enabled: bool = True,
    ) -> dict[str, Any]:
        now = _now_iso()
        with self._connect() as conn:
            cur = conn.cursor()
            if self._is_postgres:
                cur.execute(
                    f"""
                    INSERT INTO gemini_accounts (name, cookie, rpc_profile_json, rpc_id, enabled, created_at)
                    VALUES ({self._ph}, {self._ph}, {self._ph}, {self._ph}, {self._ph}, {self._ph})
                    RETURNING *
                    """,
                    (name, cookie, rpc_profile_json, rpc_id, 1 if enabled else 0, now),
                )
                row = dict(cur.fetchone())
            else:
                cur.execute(
                    f"""
                    INSERT INTO gemini_accounts (name, cookie, rpc_profile_json, rpc_id, enabled, created_at)
                    VALUES ({self._ph}, {self._ph}, {self._ph}, {self._ph}, {self._ph}, {self._ph})
                    """,
                    (name, cookie, rpc_profile_json, rpc_id, 1 if enabled else 0, now),
                )
                row_id = cur.lastrowid
                cur.execute(f"SELECT * FROM gemini_accounts WHERE id = {self._ph}", (row_id,))
                row = dict(cur.fetchone())
            conn.commit()
            return row

    def update_account(
        self,
        account_id: int,
        *,
        name: str | None = None,
        cookie: str | None = None,
        rpc_profile_json: str | None = None,
        rpc_id: str | None = None,
        enabled: bool | None = None,
    ) -> dict[str, Any] | None:
        fields: list[str] = []
        values: list[Any] = []
        if name is not None:
            fields.append(f"name = {self._ph}")
            values.append(name)
        if cookie is not None and cookie.strip():
            fields.append(f"cookie = {self._ph}")
            values.append(cookie.strip())
            fields.append("status = 'ready'")
            fields.append("last_error = ''")
            fields.append("cooldown_until = ''")
        if rpc_profile_json is not None:
            fields.append(f"rpc_profile_json = {self._ph}")
            values.append(rpc_profile_json)
        if rpc_id is not None:
            fields.append(f"rpc_id = {self._ph}")
            values.append(rpc_id)
        if enabled is not None:
            fields.append(f"enabled = {self._ph}")
            values.append(1 if enabled else 0)
        if not fields:
            return self.get_account(account_id)
        values.append(account_id)
        with self._connect() as conn:
            cur = conn.cursor()
            cur.execute(f"UPDATE gemini_accounts SET {', '.join(fields)} WHERE id = {self._ph}", tuple(values))
            conn.commit()
        return self.get_account(account_id)

    def get_account(self, account_id: int) -> dict[str, Any] | None:
        with self._connect() as conn:
            cur = conn.cursor()
            cur.execute(f"SELECT * FROM gemini_accounts WHERE id = {self._ph}", (account_id,))
            row = cur.fetchone()
            return dict(row) if row is not None else None

    def list_accounts(self) -> list[dict[str, Any]]:
        with self._connect() as conn:
            cur = conn.cursor()
            cur.execute("SELECT * FROM gemini_accounts ORDER BY id ASC")
            return [dict(r) for r in cur.fetchall()]

    def delete_account(self, account_id: int) -> bool:
        with self._connect() as conn:
            cur = conn.cursor()
            cur.execute(f"DELETE FROM gemini_accounts WHERE id = {self._ph}", (account_id,))
            deleted = cur.rowcount > 0
            conn.commit()
            return deleted

    def list_failover_candidates(self) -> list[dict[str, Any]]:
        """Return enabled accounts ordered for round-robin failover: ready/non-cooldown first."""
        now_iso = _now_iso()
        with self._connect() as conn:
            cur = conn.cursor()
            cur.execute(
                "SELECT * FROM gemini_accounts WHERE enabled = 1 ORDER BY last_used_at ASC, id ASC"
            )
            rows = [dict(r) for r in cur.fetchall()]
        ready: list[dict[str, Any]] = []
        cooling: list[dict[str, Any]] = []
        for row in rows:
            cd = row.get("cooldown_until") or ""
            if cd and cd > now_iso:
                cooling.append(row)
            else:
                ready.append(row)
        return ready + cooling

    def mark_account_success(self, account_id: int) -> None:
        now = _now_iso()
        with self._connect() as conn:
            cur = conn.cursor()
            cur.execute(
                f"""
                UPDATE gemini_accounts
                SET status = 'ready',
                    last_error = '',
                    cooldown_until = '',
                    success_count = success_count + 1,
                    last_used_at = {self._ph}
                WHERE id = {self._ph}
                """,
                (now, account_id),
            )
            conn.commit()

    def mark_account_failure(
        self,
        account_id: int,
        error: str,
        *,
        rate_limited: bool = False,
        cooldown_seconds: int = 900,
    ) -> None:
        now = _now()
        status = "rate_limited" if rate_limited else "error"
        cooldown = (now + timedelta(seconds=cooldown_seconds)).isoformat() if rate_limited else (now + timedelta(seconds=60)).isoformat()
        with self._connect() as conn:
            cur = conn.cursor()
            cur.execute(
                f"""
                UPDATE gemini_accounts
                SET status = {self._ph},
                    last_error = {self._ph},
                    cooldown_until = {self._ph},
                    fail_count = fail_count + 1,
                    last_used_at = {self._ph}
                WHERE id = {self._ph}
                """,
                (status, error[:500], cooldown, now.isoformat(), account_id),
            )
            conn.commit()

    def reset_account_health(self, account_id: int) -> None:
        with self._connect() as conn:
            cur = conn.cursor()
            cur.execute(
                f"""
                UPDATE gemini_accounts
                SET status = 'ready', last_error = '', cooldown_until = ''
                WHERE id = {self._ph}
                """,
                (account_id,),
            )
            conn.commit()

    # ---- API keys ------------------------------------------------------

    def create_api_key(self, name: str) -> tuple[dict[str, Any], str]:
        raw_key = f"gk_{secrets.token_urlsafe(28)}"
        key_hash = _hash_secret(raw_key)
        prefix = raw_key[:11] + "..."
        now = _now_iso()
        with self._connect() as conn:
            cur = conn.cursor()
            if self._is_postgres:
                cur.execute(
                    f"""
                    INSERT INTO api_keys (name, key_hash, key_prefix, enabled, created_at)
                    VALUES ({self._ph}, {self._ph}, {self._ph}, 1, {self._ph})
                    RETURNING id, name, key_prefix, enabled, created_at, last_used_at
                    """,
                    (name, key_hash, prefix, now),
                )
                row = dict(cur.fetchone())
            else:
                cur.execute(
                    f"""
                    INSERT INTO api_keys (name, key_hash, key_prefix, enabled, created_at)
                    VALUES ({self._ph}, {self._ph}, {self._ph}, 1, {self._ph})
                    """,
                    (name, key_hash, prefix, now),
                )
                row_id = cur.lastrowid
                cur.execute(
                    f"SELECT id, name, key_prefix, enabled, created_at, last_used_at FROM api_keys WHERE id = {self._ph}",
                    (row_id,),
                )
                row = dict(cur.fetchone())
            conn.commit()
            return row, raw_key

    def list_api_keys(self) -> list[dict[str, Any]]:
        with self._connect() as conn:
            cur = conn.cursor()
            cur.execute(
                "SELECT id, name, key_prefix, enabled, created_at, last_used_at FROM api_keys ORDER BY id DESC"
            )
            return [dict(r) for r in cur.fetchall()]

    def has_active_api_keys(self) -> bool:
        with self._connect() as conn:
            cur = conn.cursor()
            cur.execute("SELECT 1 FROM api_keys WHERE enabled = 1 LIMIT 1")
            return cur.fetchone() is not None

    def verify_api_key(self, raw_key: str) -> bool:
        if not raw_key:
            return False
        key_hash = _hash_secret(raw_key)
        now = _now_iso()
        with self._connect() as conn:
            cur = conn.cursor()
            cur.execute(
                f"SELECT id FROM api_keys WHERE key_hash = {self._ph} AND enabled = 1",
                (key_hash,),
            )
            row = cur.fetchone()
            if row is None:
                return False
            key_id = dict(row)["id"]
            cur.execute(
                f"UPDATE api_keys SET last_used_at = {self._ph} WHERE id = {self._ph}",
                (now, key_id),
            )
            conn.commit()
            return True

    def delete_api_key(self, key_id: int) -> bool:
        with self._connect() as conn:
            cur = conn.cursor()
            cur.execute(f"DELETE FROM api_keys WHERE id = {self._ph}", (key_id,))
            deleted = cur.rowcount > 0
            conn.commit()
            return deleted

    # ---- Admin sessions ------------------------------------------------

    def create_admin_session(self, ttl_hours: int = 24) -> str:
        raw_token = secrets.token_urlsafe(32)
        token_hash = _hash_secret(raw_token)
        now = _now()
        expires = (now + timedelta(hours=ttl_hours)).isoformat()
        with self._connect() as conn:
            cur = conn.cursor()
            cur.execute(
                f"DELETE FROM admin_sessions WHERE expires_at <= {self._ph}",
                (now.isoformat(),),
            )
            cur.execute(
                f"""
                INSERT INTO admin_sessions (token_hash, created_at, expires_at)
                VALUES ({self._ph}, {self._ph}, {self._ph})
                """,
                (token_hash, now.isoformat(), expires),
            )
            conn.commit()
        return raw_token

    def verify_admin_session(self, raw_token: str) -> bool:
        if not raw_token:
            return False
        token_hash = _hash_secret(raw_token)
        now = _now_iso()
        with self._connect() as conn:
            cur = conn.cursor()
            cur.execute(
                f"SELECT expires_at FROM admin_sessions WHERE token_hash = {self._ph}",
                (token_hash,),
            )
            row = cur.fetchone()
            if row is None:
                return False
            return dict(row)["expires_at"] > now

    def delete_admin_session(self, raw_token: str) -> None:
        if not raw_token:
            return
        with self._connect() as conn:
            cur = conn.cursor()
            cur.execute(f"DELETE FROM admin_sessions WHERE token_hash = {self._ph}", (_hash_secret(raw_token),))
            conn.commit()

    # ---- Generation history --------------------------------------------

    def add_generation(
        self,
        prompt: str,
        provider: str,
        model: str,
        image_url: str,
        account_name: str = "",
    ) -> None:
        now = _now_iso()
        with self._connect() as conn:
            cur = conn.cursor()
            cur.execute(
                f"""
                INSERT INTO generations (prompt, provider, model, account_name, image_url, created_at)
                VALUES ({self._ph}, {self._ph}, {self._ph}, {self._ph}, {self._ph}, {self._ph})
                """,
                (prompt, provider, model, account_name, image_url, now),
            )
            conn.commit()

    def list_generations(self, limit: int = 24) -> list[dict[str, Any]]:
        with self._connect() as conn:
            cur = conn.cursor()
            cur.execute(
                f"""
                SELECT id, prompt, provider, model, account_name, image_url, created_at
                FROM generations
                ORDER BY id DESC
                LIMIT {self._ph}
                """,
                (limit,),
            )
            return [dict(r) for r in cur.fetchall()]
