# language: Python 3.11+, file: app/db.py, target: PostgreSQL (Render) + SQLite (local) persistence
"""Lightweight database layer.

Uses PostgreSQL when DATABASE_URL is set (Render Postgres), and falls back to
a local SQLite file (outputs/app.db) when DATABASE_URL is unset so local runs
and tests work zero-config.
"""
from __future__ import annotations

import os
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


class Database:
    def __init__(self, database_url: str | None = None, sqlite_path: Path | None = None) -> None:
        self.database_url = (database_url if database_url is not None else os.getenv("DATABASE_URL", "")).strip()
        # Render sometimes provides postgres:// which psycopg3 accepts, but normalize to postgresql://
        if self.database_url.startswith("postgres://"):
            self.database_url = "postgresql://" + self.database_url[len("postgres://"):]
        self.sqlite_path = sqlite_path or Path(os.getenv("OUTPUT_DIR", "outputs")) / "app.db"
        self._is_postgres = bool(self.database_url)
        self._init_schema()

    @property
    def backend(self) -> str:
        return "postgres" if self._is_postgres else "sqlite"

    def _connect(self) -> Any:
        if self._is_postgres:
            import psycopg
            return psycopg.connect(self.database_url)
        self.sqlite_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(self.sqlite_path)
        conn.row_factory = sqlite3.Row
        return conn

    def _init_schema(self) -> None:
        with self._connect() as conn:
            cur = conn.cursor()
            if self._is_postgres:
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
                    """
                    CREATE TABLE IF NOT EXISTS generations (
                        id SERIAL PRIMARY KEY,
                        prompt TEXT NOT NULL,
                        provider TEXT NOT NULL,
                        model TEXT NOT NULL,
                        image_url TEXT NOT NULL,
                        created_at TEXT NOT NULL
                    )
                    """
                )
            else:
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
                    """
                    CREATE TABLE IF NOT EXISTS generations (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        prompt TEXT NOT NULL,
                        provider TEXT NOT NULL,
                        model TEXT NOT NULL,
                        image_url TEXT NOT NULL,
                        created_at TEXT NOT NULL
                    )
                    """
                )
            conn.commit()

    def get_setting(self, key: str) -> str | None:
        ph = "%s" if self._is_postgres else "?"
        with self._connect() as conn:
            cur = conn.cursor()
            cur.execute(f"SELECT value FROM app_settings WHERE key = {ph}", (key,))
            row = cur.fetchone()
            if row is None:
                return None
            return row[0] if isinstance(row, tuple) else row["value"]

    def set_setting(self, key: str, value: str) -> None:
        ph = "%s" if self._is_postgres else "?"
        now = _now_iso()
        with self._connect() as conn:
            cur = conn.cursor()
            cur.execute(
                f"""
                INSERT INTO app_settings (key, value, updated_at)
                VALUES ({ph}, {ph}, {ph})
                ON CONFLICT(key) DO UPDATE SET value = EXCLUDED.value, updated_at = EXCLUDED.updated_at
                """,
                (key, value, now),
            )
            conn.commit()

    def add_generation(self, prompt: str, provider: str, model: str, image_url: str) -> None:
        ph = "%s" if self._is_postgres else "?"
        now = _now_iso()
        with self._connect() as conn:
            cur = conn.cursor()
            cur.execute(
                f"""
                INSERT INTO generations (prompt, provider, model, image_url, created_at)
                VALUES ({ph}, {ph}, {ph}, {ph}, {ph})
                """,
                (prompt, provider, model, image_url, now),
            )
            conn.commit()

    def list_generations(self, limit: int = 24) -> list[dict[str, Any]]:
        ph = "%s" if self._is_postgres else "?"
        with self._connect() as conn:
            cur = conn.cursor()
            cur.execute(
                f"""
                SELECT id, prompt, provider, model, image_url, created_at
                FROM generations
                ORDER BY id DESC
                LIMIT {ph}
                """,
                (limit,),
            )
            rows = cur.fetchall()
            result: list[dict[str, Any]] = []
            for r in rows:
                if isinstance(r, tuple):
                    result.append(
                        {
                            "id": r[0],
                            "prompt": r[1],
                            "provider": r[2],
                            "model": r[3],
                            "image_url": r[4],
                            "created_at": r[5],
                        }
                    )
                else:
                    result.append(dict(r))
            return result
