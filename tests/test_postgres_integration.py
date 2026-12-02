"""Opt-in tests against a real PostgreSQL server. Skipped unless TEST_PG_DSN is set.

Use a disposable database:

    TEST_PG_DSN="host=127.0.0.1 port=5432 user=postgres password=secret dbname=waha_test" \\
        python -m pytest tests/test_postgres_integration.py

Each test uses its own uniquely named history table and drops it afterwards. Rows written to
waha_inbound_jobs use a unique message-id prefix and are deleted afterwards.
"""

import asyncio
import os
import sys
import time
import uuid
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

DSN = os.environ.get("TEST_PG_DSN")
pytestmark = pytest.mark.skipif(not DSN, reason="TEST_PG_DSN not set")

if DSN:
    psycopg = pytest.importorskip("psycopg")
    pytest.importorskip("psycopg_pool")
    from psycopg.conninfo import conninfo_to_dict

from app.config import Settings
from app.models import IncomingMessage
from app.stores.postgres import PostgreSQLStore


def store_settings(table):
    params = conninfo_to_dict(DSN)
    return Settings(
        _env_file=None,
        bot_store="postgres",
        bot_history_store="postgres",
        pg_host=params.get("host", "127.0.0.1"),
        pg_port=int(params.get("port", 5432)),
        pg_user=params.get("user", "postgres"),
        pg_password=params.get("password", ""),
        pg_dbname=params.get("dbname", "postgres"),
        pg_table=table,
        bot_history_max_messages=10,
        bot_worker_concurrency=2,
    )


async def sql(statement, params=None):
    async with await psycopg.AsyncConnection.connect(DSN, autocommit=True) as conn:
        cur = await conn.execute(statement, params)
        return await cur.fetchall() if cur.description else None


def with_table(test):
    def wrapper():
        table = f"waha_it_{uuid.uuid4().hex[:12]}"

        async def run():
            try:
                await test(table)
            finally:
                await sql(f'DROP TABLE IF EXISTS "{table}"')
                await sql("DELETE FROM waha_inbound_jobs WHERE message_id LIKE %s", (f"{table}%",))

        asyncio.run(run())

    wrapper.__name__ = test.__name__
    return wrapper


@with_table
async def test_legacy_table_is_migrated_without_breaking_legacy_inserts(table):
    await sql(f'CREATE TABLE "{table}" (dt TEXT NOT NULL, usr TEXT NOT NULL, msg TEXT NOT NULL, type TEXT NOT NULL, model_info TEXT NOT NULL)')
    await sql(f"INSERT INTO \"{table}\" VALUES ('2026-01-01 00:00:00', 'user', 'legacy row', 'conversation', '')")

    store = PostgreSQLStore(store_settings(table))
    await store.init()
    try:
        columns = await sql(
            "SELECT column_name, is_nullable FROM information_schema.columns WHERE table_name = %s AND column_name = 'chat_id'",
            (table,),
        )
        assert columns == [("chat_id", "YES")]
        indexes = await sql("SELECT indexname FROM pg_indexes WHERE tablename = %s", (table,))
        assert (f"idx_{table}_chat_id_dt",) in indexes

        # The older app's positional and column-listed inserts still work.
        await sql(f"INSERT INTO \"{table}\" VALUES ('2026-01-02 00:00:00', 'user', 'old app positional', 'conversation', '')")
        await sql(f"INSERT INTO \"{table}\" (dt, usr, msg, type, model_info) VALUES ('2026-01-03 00:00:00', 'llm', 'old app named', 'conversation', 'm')")
        assert (await store.check_ready())["ok"] is True

        # Legacy rows have no chat_id and never leak into a chat's history.
        assert await store.load_history("a@c.us") == []
    finally:
        await store.close()

    # A second start finds everything in place and does not fail.
    store = PostgreSQLStore(store_settings(table))
    await store.init()
    await store.close()


@with_table
async def test_history_is_isolated_per_chat(table):
    store = PostgreSQLStore(store_settings(table))
    await store.init()
    try:
        await store.log_message("a@c.us", "2026-11-30 10:00:00", "user", "hi from a", "")
        await store.log_message("a@c.us", "2026-11-30 10:00:00", "llm", "reply to a", "m")
        await store.log_message("b@c.us", "2026-11-30 10:00:01", "user", "hi from b", "")

        assert await store.load_history("a@c.us") == [
            {"role": "user", "content": "hi from a"},
            {"role": "assistant", "content": "reply to a"},
        ]
        assert await store.load_history("b@c.us") == [{"role": "user", "content": "hi from b"}]

        await store.clear_history("a@c.us")
        assert await store.load_history("a@c.us") == []
        assert await store.load_history("b@c.us") == [{"role": "user", "content": "hi from b"}]
    finally:
        await store.close()


@with_table
async def test_job_lifecycle_and_pruning(table):
    store = PostgreSQLStore(store_settings(table))
    await store.init()
    try:
        msg = IncomingMessage(f"{table}-evt", f"{table}-1", "a@c.us", "hello", None, {"k": "v"})
        assert await store.record_incoming(msg) is True
        assert await store.record_incoming(msg) is False
        assert [job.message_id for job in await store.load_pending_jobs(limit=1000) if job.message_id == msg.message_id] == [msg.message_id]

        await store.mark_done(msg.message_id)
        assert await store.job_status(msg.message_id) == "done"
        assert await store.prune_jobs(time.time() - 3600) == 0
        assert await store.prune_jobs(time.time() + 1) >= 1
        assert await store.job_status(msg.message_id) is None
    finally:
        await store.close()
