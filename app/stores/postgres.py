from __future__ import annotations

import json
import logging
import re
import time
from typing import Any

from app.config import Settings
from app.logging import format_error
from app.models import IncomingMessage
from app.stores.base import StateStore

logger = logging.getLogger("waha_ai_bot")

PG_IDENTIFIER_PATTERN = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*(\.[A-Za-z_][A-Za-z0-9_]*)?$")
POOL_MIN_SIZE = 1
POOL_TIMEOUT_SECONDS = 10.0
PG_MAX_IDENTIFIER_LENGTH = 63


def quote_pg_identifier(value: str) -> str:
    if not PG_IDENTIFIER_PATTERN.fullmatch(value):
        raise ValueError(
            "PostgreSQL table names must be simple identifiers, optionally schema-qualified "
            "(for example lang_chat or public.lang_chat)."
        )
    return ".".join(f'"{part}"' for part in value.split("."))


def split_pg_table_name(value: str) -> tuple[str | None, str]:
    parts = value.split(".")
    if len(parts) == 1:
        return None, parts[0]
    return parts[0], parts[1]


class _NeverRaised(Exception):
    """Placeholder for psycopg's UniqueViolation until the driver is imported in init()."""


def require_psycopg():
    try:
        import psycopg
        import psycopg_pool
    except ModuleNotFoundError as exc:
        raise RuntimeError("PostgreSQL support requires psycopg and psycopg-pool. In Docker, set BOT_STORE=postgres and rebuild with docker compose up -d --build. For local Python, install requirements-postgres.txt.") from exc
    return psycopg, psycopg_pool


class PostgreSQLStore(StateStore):
    is_persistent = True
    # Columns the legacy history table already has (it is shared with an older app).
    _legacy_chat_columns = {"dt", "usr", "msg", "type", "model_info"}
    # chat_id is added by the bot as a nullable column, so the older app's inserts keep working.
    _chat_columns = _legacy_chat_columns | {"chat_id"}

    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self._table_identifier = quote_pg_identifier(settings.pg_table)
        self._table_schema, self._table_name = split_pg_table_name(settings.pg_table)
        self._conn_kwargs: dict[str, Any] = {
            "host": settings.pg_host,
            "port": settings.pg_port,
            "user": settings.pg_user,
            "password": settings.pg_password,
            "dbname": settings.pg_dbname,
            "autocommit": True,
        }
        self._pool: Any = None
        self._unique_violation: type[Exception] = _NeverRaised
        self._insufficient_privilege: type[Exception] = _NeverRaised
        index_name = f"idx_{self._table_name}_chat_id_dt"[:PG_MAX_IDENTIFIER_LENGTH]
        self._chat_index_name = index_name
        self._chat_index_identifier = quote_pg_identifier(index_name)

    @property
    def _history_enabled(self) -> bool:
        return self.settings.bot_history_store == "postgres"

    def _conn(self):
        if self._pool is None:
            raise RuntimeError("PostgreSQL store is not initialized")
        return self._pool.connection()

    async def init(self) -> None:
        psycopg, psycopg_pool = require_psycopg()
        self._unique_violation = psycopg.errors.UniqueViolation
        self._insufficient_privilege = psycopg.errors.InsufficientPrivilege
        # One connection per concurrent worker, plus one for webhook intake.
        self._pool = psycopg_pool.AsyncConnectionPool(
            kwargs=self._conn_kwargs,
            min_size=POOL_MIN_SIZE,
            max_size=max(POOL_MIN_SIZE, self.settings.bot_worker_concurrency + 1),
            timeout=POOL_TIMEOUT_SECONDS,
            check=psycopg_pool.AsyncConnectionPool.check_connection,
            name="waha-bot",
            open=False,
        )
        await self._pool.open(wait=True, timeout=POOL_TIMEOUT_SECONDS)
        async with self._conn() as conn:
            await conn.execute("""
                CREATE TABLE IF NOT EXISTS waha_inbound_jobs (
                    message_id TEXT PRIMARY KEY,
                    event_id TEXT,
                    chat_id TEXT NOT NULL,
                    body TEXT NOT NULL,
                    timestamp BIGINT,
                    raw_json TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'queued',
                    error TEXT,
                    received_at DOUBLE PRECISION NOT NULL,
                    updated_at DOUBLE PRECISION NOT NULL
                )
            """)
            await conn.execute("""
                CREATE UNIQUE INDEX IF NOT EXISTS idx_waha_inbound_event_id
                ON waha_inbound_jobs (event_id)
                WHERE event_id IS NOT NULL AND event_id != ''
            """)
            # The worker polls queued jobs every few seconds when idle.
            await conn.execute("""
                CREATE INDEX IF NOT EXISTS idx_waha_inbound_status_received
                ON waha_inbound_jobs (status, received_at)
            """)
            if self._history_enabled:
                await self._ensure_chat_table(conn)

    async def _ensure_chat_table(self, conn: Any) -> None:
        await conn.execute(
            f"""
            CREATE TABLE IF NOT EXISTS {self._table_identifier} (
                dt TEXT NOT NULL,
                usr TEXT NOT NULL,
                msg TEXT NOT NULL,
                type TEXT NOT NULL,
                model_info TEXT NOT NULL,
                chat_id TEXT
            )
            """
        )
        columns = await self._chat_table_columns(conn)
        self._raise_if_missing(self._legacy_chat_columns - columns)
        if "chat_id" not in columns:
            await self._add_chat_id_column(conn)
        await self._ensure_chat_index(conn)

    async def _chat_table_columns(self, conn: Any) -> set[str]:
        cur = await conn.execute(
            """
            SELECT column_name
            FROM information_schema.columns
            WHERE table_schema = COALESCE(%s, current_schema())
              AND table_name = %s
            """,
            (self._table_schema, self._table_name),
        )
        return {row[0] for row in await cur.fetchall()}

    def _raise_if_missing(self, missing: set[str]) -> None:
        if missing:
            missing_list = ", ".join(sorted(missing))
            raise RuntimeError(f"PostgreSQL table {self.settings.pg_table!r} is missing columns: {missing_list}")

    async def _check_chat_columns(self, conn: Any) -> None:
        self._raise_if_missing(self._chat_columns - await self._chat_table_columns(conn))

    async def _add_chat_id_column(self, conn: Any) -> None:
        # Nullable with no default: existing rows and the older app's inserts are unaffected.
        ddl = f"ALTER TABLE {self._table_identifier} ADD COLUMN IF NOT EXISTS chat_id TEXT"
        try:
            await conn.execute(ddl)
        except self._insufficient_privilege as exc:
            raise RuntimeError(
                f"PostgreSQL table {self.settings.pg_table!r} needs a nullable chat_id column for per-chat "
                f"history, and user {self.settings.pg_user!r} is not allowed to add it. "
                f"Run this as the table owner, then restart the bot: {ddl};"
            ) from exc
        logger.info("pg_history_chat_id_added table=%s", self.settings.pg_table)

    async def _ensure_chat_index(self, conn: Any) -> None:
        # Checked first because CREATE INDEX needs table ownership even when the index already exists.
        cur = await conn.execute(
            """
            SELECT 1 FROM pg_indexes
            WHERE schemaname = COALESCE(%s, current_schema()) AND tablename = %s AND indexname = %s
            """,
            (self._table_schema, self._table_name, self._chat_index_name),
        )
        if await cur.fetchone():
            return
        ddl = f"CREATE INDEX IF NOT EXISTS {self._chat_index_identifier} ON {self._table_identifier} (chat_id, dt)"
        try:
            await conn.execute(ddl)
        except self._insufficient_privilege:
            # History still works without it, only slower on large tables.
            logger.warning("pg_history_index_skipped table=%s run_as_owner=%r", self.settings.pg_table, ddl)

    async def close(self) -> None:
        if self._pool is not None:
            await self._pool.close()
            self._pool = None

    async def record_incoming(self, msg: IncomingMessage) -> bool:
        try:
            async with self._conn() as conn:
                now = time.time()
                await conn.execute(
                    """
                    INSERT INTO waha_inbound_jobs
                        (message_id, event_id, chat_id, body, timestamp, raw_json, status, received_at, updated_at)
                    VALUES (%s, %s, %s, %s, %s, %s, 'queued', %s, %s)
                    """,
                    (
                        msg.message_id,
                        msg.event_id or None,
                        msg.chat_id,
                        msg.text,
                        msg.timestamp,
                        json.dumps(msg.raw, separators=(",", ":")),
                        now,
                        now,
                    ),
                )
            return True
        except self._unique_violation:
            return False

    async def forget_incoming(self, msg: IncomingMessage) -> None:
        async with self._conn() as conn:
            await conn.execute("DELETE FROM waha_inbound_jobs WHERE message_id = %s", (msg.message_id,))

    async def load_pending_jobs(self, limit: int = 20) -> list[IncomingMessage]:
        async with self._conn() as conn:
            cur = await conn.execute(
                """
                SELECT message_id, event_id, chat_id, body, timestamp, raw_json
                FROM waha_inbound_jobs
                WHERE status = 'queued'
                ORDER BY received_at ASC
                LIMIT %s
                """,
                (limit,),
            )
            rows = await cur.fetchall()
        return [
            IncomingMessage(row[1] or "", row[0], row[2], row[3], row[4], json.loads(row[5]))
            for row in rows
        ]

    async def job_status(self, message_id: str) -> str | None:
        async with self._conn() as conn:
            cur = await conn.execute("SELECT status FROM waha_inbound_jobs WHERE message_id = %s", (message_id,))
            row = await cur.fetchone()
        return row[0] if row else None

    async def mark_done(self, message_id: str) -> None:
        async with self._conn() as conn:
            if self.settings.bot_retain_processed_message_body:
                await conn.execute(
                    "UPDATE waha_inbound_jobs SET status = 'done', error = NULL, updated_at = %s WHERE message_id = %s",
                    (time.time(), message_id),
                )
            else:
                await conn.execute(
                    "UPDATE waha_inbound_jobs SET status = 'done', error = NULL, body = '', raw_json = '{}', updated_at = %s WHERE message_id = %s",
                    (time.time(), message_id),
                )

    async def mark_failed(self, message_id: str, error: str) -> None:
        async with self._conn() as conn:
            await conn.execute(
                "UPDATE waha_inbound_jobs SET status = 'failed', error = %s, updated_at = %s WHERE message_id = %s",
                (error[:1000], time.time(), message_id),
            )

    async def prune_jobs(self, older_than: float) -> int:
        async with self._conn() as conn:
            cur = await conn.execute(
                "DELETE FROM waha_inbound_jobs WHERE status IN ('done', 'failed') AND updated_at < %s",
                (older_than,),
            )
            return cur.rowcount

    async def load_history(self, chat_id: str) -> list[dict[str, str]]:
        if not self._history_enabled:
            return []
        limit = self.settings.bot_history_max_messages * 2
        async with self._conn() as conn:
            # Rows with a NULL chat_id predate per-chat history (or come from the older app) and are never
            # shown to any chat. dt has one-second resolution, so on a tie the user row sorts before the reply.
            cur = await conn.execute(
                f"""
                SELECT usr, msg FROM {self._table_identifier}
                WHERE type = 'conversation' AND chat_id = %s
                ORDER BY dt DESC, (usr = 'llm') DESC
                LIMIT %s
                """,
                (chat_id, limit),
            )
            rows = await cur.fetchall()
        return [
            {"role": "assistant" if usr == "llm" else "user", "content": msg}
            for usr, msg in reversed(rows)
        ]

    async def save_history(self, chat_id: str, messages: list[dict[str, str]]) -> None:
        pass

    async def clear_history(self, chat_id: str) -> None:
        if not self._history_enabled:
            return
        async with self._conn() as conn:
            await conn.execute(
                f"DELETE FROM {self._table_identifier} WHERE type = 'conversation' AND chat_id = %s",
                (chat_id,),
            )

    async def log_message(self, chat_id: str, dt: str, usr: str, msg: str, model_info: str = "") -> None:
        if not self._history_enabled:
            return
        async with self._conn() as conn:
            await conn.execute(
                f"""
                INSERT INTO {self._table_identifier} (dt, usr, msg, type, model_info, chat_id)
                VALUES (%s, %s, %s, 'conversation', %s, %s)
                """,
                (dt, usr, msg, model_info, chat_id),
            )

    async def check_ready(self) -> dict[str, Any]:
        try:
            async with self._conn() as conn:
                await conn.execute("SELECT 1")
                if self._history_enabled:
                    # Read-only check: /ready must not run DDL on every probe.
                    await self._check_chat_columns(conn)
        except Exception as exc:
            return {"ok": False, "error": format_error(exc)}
        return {"ok": True, "table": self.settings.pg_table if self._history_enabled else None}
