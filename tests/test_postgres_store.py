"""PostgreSQL store logic against a fake connection. No server or psycopg install needed.

The real-database counterpart is tests/test_postgres_integration.py (opt-in via TEST_PG_DSN).
"""

import asyncio
import sys
from contextlib import asynccontextmanager
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.config import Settings
from app.stores.postgres import PostgreSQLStore

LEGACY_COLUMNS = {"dt", "usr", "msg", "type", "model_info"}


class FakePrivilegeError(Exception):
    pass


class FakeCursor:
    def __init__(self, rows=(), rowcount=0):
        self.rows = list(rows)
        self.rowcount = rowcount

    async def fetchall(self):
        return list(self.rows)

    async def fetchone(self):
        return self.rows[0] if self.rows else None


class FakeConn:
    def __init__(self, columns=LEGACY_COLUMNS, index_exists=False, alter_error=None, index_error=None, history_rows=()):
        self.columns = set(columns)
        self.index_exists = index_exists
        self.alter_error = alter_error
        self.index_error = index_error
        self.history_rows = history_rows
        self.executed = []

    async def execute(self, sql, params=None):
        statement = " ".join(sql.split())
        self.executed.append((statement, params))
        if "information_schema.columns" in statement:
            return FakeCursor([(name,) for name in self.columns])
        if "pg_indexes" in statement:
            return FakeCursor([(1,)] if self.index_exists else [])
        if statement.startswith("ALTER TABLE"):
            if self.alter_error:
                raise self.alter_error
            self.columns.add("chat_id")
        if statement.startswith("CREATE INDEX"):
            if self.index_error:
                raise self.index_error
            self.index_exists = True
        if statement.startswith("SELECT usr, msg"):
            return FakeCursor(self.history_rows)
        return FakeCursor()

    def statements(self, prefix):
        return [(sql, params) for sql, params in self.executed if sql.startswith(prefix)]


class FakePool:
    def __init__(self, conn):
        self.conn = conn

    @asynccontextmanager
    async def connection(self):
        yield self.conn


def make_store(conn, pg_table="lang_chat"):
    cfg = Settings(
        _env_file=None,
        bot_store="postgres",
        bot_history_store="postgres",
        pg_table=pg_table,
        pg_user="bot_user",
        bot_history_max_messages=10,
    )
    store = PostgreSQLStore(cfg)
    store._pool = FakePool(conn)
    store._insufficient_privilege = FakePrivilegeError
    return store


def test_legacy_table_gets_nullable_chat_id_and_index():
    conn = FakeConn()
    asyncio.run(make_store(conn)._ensure_chat_table(conn))

    assert conn.statements("ALTER TABLE") == [('ALTER TABLE "lang_chat" ADD COLUMN IF NOT EXISTS chat_id TEXT', None)]
    assert conn.statements("CREATE INDEX") == [
        ('CREATE INDEX IF NOT EXISTS "idx_lang_chat_chat_id_dt" ON "lang_chat" (chat_id, dt)', None)
    ]


def test_new_table_is_created_with_chat_id():
    conn = FakeConn()
    asyncio.run(make_store(conn)._ensure_chat_table(conn))
    create = conn.statements("CREATE TABLE")[0][0]
    assert "chat_id TEXT )" in create
    assert "chat_id TEXT NOT NULL" not in create


def test_migrated_table_runs_no_ddl():
    conn = FakeConn(columns=LEGACY_COLUMNS | {"chat_id"}, index_exists=True)
    asyncio.run(make_store(conn)._ensure_chat_table(conn))
    assert conn.statements("ALTER TABLE") == []
    assert conn.statements("CREATE INDEX") == []


def test_schema_qualified_table_names():
    conn = FakeConn()
    asyncio.run(make_store(conn, pg_table="public.lang_chat")._ensure_chat_table(conn))
    assert conn.statements("ALTER TABLE")[0][0].startswith('ALTER TABLE "public"."lang_chat"')
    assert conn.statements("CREATE INDEX")[0][0].endswith('"idx_lang_chat_chat_id_dt" ON "public"."lang_chat" (chat_id, dt)')
    assert conn.statements("SELECT 1 FROM pg_indexes")[0][1] == ("public", "lang_chat", "idx_lang_chat_chat_id_dt")


def test_missing_alter_privilege_fails_with_the_fix():
    conn = FakeConn(alter_error=FakePrivilegeError("must be owner of table lang_chat"))
    with pytest.raises(RuntimeError) as excinfo:
        asyncio.run(make_store(conn)._ensure_chat_table(conn))
    message = str(excinfo.value)
    assert "'bot_user' is not allowed" in message
    assert 'ALTER TABLE "lang_chat" ADD COLUMN IF NOT EXISTS chat_id TEXT;' in message


def test_missing_index_privilege_is_not_fatal():
    conn = FakeConn(columns=LEGACY_COLUMNS | {"chat_id"}, index_error=FakePrivilegeError("must be owner"))
    asyncio.run(make_store(conn)._ensure_chat_table(conn))


def test_missing_legacy_column_is_rejected_before_any_ddl():
    conn = FakeConn(columns=LEGACY_COLUMNS - {"usr"})
    with pytest.raises(RuntimeError, match="missing columns: usr"):
        asyncio.run(make_store(conn)._ensure_chat_table(conn))
    assert conn.statements("ALTER TABLE") == []


def test_ready_check_requires_chat_id():
    store = make_store(FakeConn())  # legacy columns only, not migrated yet
    result = asyncio.run(store.check_ready())
    assert result["ok"] is False
    assert "chat_id" in result["error"]


def test_history_reads_and_writes_are_scoped_to_one_chat():
    async def run():
        conn = FakeConn(history_rows=[("llm", "second reply"), ("Juan", "second"), ("llm", "first reply")])
        store = make_store(conn)

        history = await store.load_history("a@c.us")
        await store.log_message("a@c.us", "2026-11-30 10:00:00", "Juan", "hello", "")
        await store.clear_history("a@c.us")
        return conn, history

    conn, history = asyncio.run(run())

    select_sql, select_params = conn.statements("SELECT usr, msg")[0]
    assert "chat_id = %s" in select_sql
    assert "ORDER BY dt DESC, (usr = 'llm') DESC" in select_sql
    assert select_params == ("a@c.us", 20)
    assert history == [
        {"role": "assistant", "content": "first reply"},
        {"role": "user", "content": "second"},
        {"role": "assistant", "content": "second reply"},
    ]

    insert_sql, insert_params = conn.statements("INSERT INTO")[0]
    assert "(dt, usr, msg, type, model_info, chat_id)" in insert_sql
    assert insert_params == ("2026-11-30 10:00:00", "Juan", "hello", "", "a@c.us")

    delete_sql, delete_params = conn.statements("DELETE FROM")[0]
    assert "AND chat_id = %s" in delete_sql
    assert delete_params == ("a@c.us",)
