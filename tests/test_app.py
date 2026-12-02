import asyncio
import json
import os
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import HTTPException, Response

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.config import Settings, validate_runtime_settings
from app.models import IncomingMessage
from app.routers.health import health
from app.routers.webhook import sign_webhook_body, webhook
from app.services import worker as worker_module
from app.services.allowlist import AllowlistService, allowed_chat_ids_from_settings
from app.services.chatbot import ChatbotService, create_openai_client
from app.services.worker import BotContext, handle_message, new_attempt_counter, new_chat_locks, worker_loop
from app.stores.memory import MemoryStore
from app.stores.sqlite import SQLiteStore

HMAC_KEY = "test-hmac-key"


def settings(**overrides):
    values = {
        "_env_file": None,
        "waha_api_key": "test-waha-key",
        "waha_webhook_hmac_key": HMAC_KEY,
        "openai_api_key": "test-openai-key",
        "bot_store": "memory",
        "bot_history_store": "memory",
        "bot_allowed_phone": "12025550123",
        "bot_send_seen": False,
        "bot_send_typing": False,
    }
    values.update(overrides)
    return Settings(**values)


def request_for(app, payload: dict):
    body = json.dumps(payload).encode("utf-8")

    async def receive():
        return {"type": "http.request", "body": body, "more_body": False}

    return SimpleRequest(app, body, receive)


class SimpleRequest:
    def __init__(self, app, body, receive):
        self.app = app
        self._body = body
        self._receive = receive

    async def body(self):
        return self._body


async def post_webhook(app, payload: dict, signature: str | None = "sign"):
    request = request_for(app, payload)
    if signature == "sign":
        signature = sign_webhook_body(HMAC_KEY, request._body)
    return await webhook(request, x_webhook_hmac=signature, x_webhook_request_id=None)


def message_payload(message_id="msg-1", chat_id="12025550123@c.us", body="hello"):
    return {
        "id": f"evt-{message_id}",
        "event": "message",
        "session": "default",
        "payload": {
            "id": message_id,
            "from": chat_id,
            "fromMe": False,
            "body": body,
            "timestamp": 1710000000,
        },
    }


def test_runtime_validation_rejects_placeholder_openai_key():
    cfg = settings(openai_api_key="REPLACE_WITH_YOUR_OPENAI_API_KEY")
    with pytest.raises(ValueError, match="OPENAI_API_KEY"):
        validate_runtime_settings(cfg)


def test_runtime_validation_requires_allowlist_when_enabled():
    cfg = settings(bot_allowed_phone=None, bot_allowed_phones="", bot_allowed_chat_id=None, bot_allowed_chat_ids="")
    with pytest.raises(ValueError, match="BOT_REQUIRE_ALLOWLIST"):
        validate_runtime_settings(cfg)


@pytest.mark.parametrize("key", [None, "", "CHANGE_ME"])
def test_runtime_validation_requires_webhook_hmac_key(key):
    cfg = settings(waha_webhook_hmac_key=key)
    with pytest.raises(ValueError, match="WAHA_WEBHOOK_HMAC_KEY"):
        validate_runtime_settings(cfg)


def test_runtime_validation_allows_explicit_unsigned_webhooks():
    validate_runtime_settings(settings(waha_webhook_hmac_key=None, bot_allow_unsigned_webhooks=True))


def test_allowed_chat_ids_combines_legacy_and_csv_values():
    cfg = settings(
        bot_allowed_phone="+57 300 000 0000",
        bot_allowed_phones="12025550100,+1 415 555 0100",
        bot_allowed_chat_id="12025550999@c.us",
        bot_allowed_chat_ids="120363000000000000@g.us",
    )
    assert allowed_chat_ids_from_settings(cfg) == {
        "573000000000@c.us",
        "12025550100@c.us",
        "14155550100@c.us",
        "12025550999@c.us",
        "120363000000000000@g.us",
    }


class FakeWAHA:
    def __init__(self, *phones):
        self.phones = list(phones)
        self.calls = []

    async def resolve_lid(self, lid):
        self.calls.append(lid)
        if self.phones:
            return self.phones.pop(0)
        return None


def test_lid_sender_is_allowed_when_waha_maps_to_allowed_phone():
    async def run():
        cfg = settings(bot_lid_cache_ttl_seconds=60)
        allowlist = AllowlistService(cfg, FakeWAHA("12025550123@c.us"))

        first = await allowlist.is_allowed_chat("62590675898548@lid")
        second = await allowlist.is_allowed_chat("62590675898548@lid")

        assert first is True
        assert second is True
        assert allowlist.waha.calls == ["62590675898548@lid"]

    asyncio.run(run())


def test_lid_sender_is_denied_when_mapping_does_not_match():
    async def run():
        allowlist = AllowlistService(settings(), FakeWAHA("9999999999@c.us"))
        assert await allowlist.is_allowed_chat("62590675898548@lid") is False

    asyncio.run(run())


def test_group_sender_is_denied_by_default():
    async def run():
        allowlist = AllowlistService(settings(bot_allowed_chat_ids="120363000000000000@g.us"), FakeWAHA())
        assert await allowlist.is_allowed_chat("120363000000000000@g.us") is False

    asyncio.run(run())


def webhook_app(cfg):
    return SimpleNamespace(
        state=SimpleNamespace(
            settings=cfg,
            store=MemoryStore(cfg),
            queue=asyncio.Queue(),
            allowlist=AllowlistService(cfg, FakeWAHA()),
        )
    )


def test_webhook_accepts_allowlisted_message_and_dedupes():
    async def run():
        app = webhook_app(settings())

        payload = message_payload()
        first = await post_webhook(app, payload)
        second = await post_webhook(app, payload)

        assert first == {"ok": True, "queued": True}
        assert second == {"ok": True, "duplicate": True}
        assert app.state.queue.qsize() == 1

    asyncio.run(run())


@pytest.mark.parametrize(
    ("signature", "detail"),
    [(None, "Missing X-Webhook-Hmac"), ("0" * 128, "Invalid webhook HMAC")],
)
def test_webhook_rejects_missing_or_invalid_hmac(signature, detail):
    async def run():
        app = webhook_app(settings())

        with pytest.raises(HTTPException) as excinfo:
            await post_webhook(app, message_payload(), signature=signature)

        assert excinfo.value.status_code == 401
        assert excinfo.value.detail == detail
        assert app.state.queue.qsize() == 0

    asyncio.run(run())


class FakeStore:
    def __init__(self):
        self.history = [{"role": "user", "content": "previous"}]
        self.logs = []
        self.saved_history = None
        self.done = []
        self.failed = []

    async def load_history(self, chat_id):
        return list(self.history)

    async def log_message(self, chat_id, dt, usr, msg, model_info=""):
        self.logs.append((chat_id, usr, msg, model_info))

    async def save_history(self, chat_id, messages):
        self.saved_history = list(messages)

    async def mark_done(self, message_id):
        self.done.append(message_id)

    async def mark_failed(self, message_id, error):
        self.failed.append((message_id, error))

    async def clear_history(self, chat_id):
        self.history = []


class FakeWahaForWorker:
    def __init__(self):
        self.sent = []

    async def send_seen(self, chat_id, message_id):
        return None

    async def start_typing(self, chat_id):
        return None

    async def stop_typing(self, chat_id):
        return None

    async def send_text(self, chat_id, text):
        self.sent.append((chat_id, text))
        return True


class FakeChatbot:
    def __init__(self):
        self.calls = []

    async def generate_reply(self, chat_id, history, user_text):
        self.calls.append((chat_id, list(history), user_text))
        return "reply"


def test_handle_message_uses_prior_history_once():
    async def run():
        cfg = settings(bot_history_max_messages=10, pg_contact_name="Juan")
        store = FakeStore()
        waha = FakeWahaForWorker()
        chatbot = FakeChatbot()
        app = SimpleNamespace(state=SimpleNamespace(bot_context=BotContext(cfg, store, waha, chatbot)))
        msg = IncomingMessage("evt-1", "msg-1", "12025550123@c.us", "hello", 1710000000, {})

        await handle_message(app, msg)

        assert chatbot.calls == [("12025550123@c.us", [{"role": "user", "content": "previous"}], "hello")]
        assert waha.sent == [("12025550123@c.us", "reply")]
        assert store.logs == [
            ("12025550123@c.us", "Juan", "hello", ""),
            ("12025550123@c.us", "llm", "reply", cfg.openai_model),
        ]
        assert store.saved_history == [
            {"role": "user", "content": "previous"},
            {"role": "user", "content": "hello"},
            {"role": "assistant", "content": "reply"},
        ]
        assert store.done == ["msg-1"]
        assert store.failed == []

    asyncio.run(run())


class BacklogErrorStore(MemoryStore):
    """Persistent store whose first backlog poll fails, like a dropped DB connection."""

    is_persistent = True

    def __init__(self, cfg):
        super().__init__(cfg)
        self.backlog_calls = 0

    async def load_pending_jobs(self, limit=20):
        self.backlog_calls += 1
        if self.backlog_calls == 1:
            raise RuntimeError("db connection reset")
        return []


class BrokenChatStore(MemoryStore):
    """Store that fails while handling one chat and also fails to mark that job failed."""

    async def load_history(self, chat_id):
        if chat_id == "broken@c.us":
            raise RuntimeError("history read failed")
        return await super().load_history(chat_id)

    async def mark_failed(self, message_id, error):
        raise RuntimeError("mark_failed write failed")


def worker_app(cfg, store, chatbot=None):
    waha = FakeWahaForWorker()
    app = SimpleNamespace(
        state=SimpleNamespace(
            queue=asyncio.Queue(),
            store=store,
            inflight=set(),
            chat_locks=new_chat_locks(),
            job_attempts=new_attempt_counter(cfg),
            bot_context=BotContext(cfg, store, waha, chatbot or FakeChatbot()),
        )
    )
    return app, waha


async def wait_until(condition, timeout=2.0):
    deadline = asyncio.get_running_loop().time() + timeout
    while not condition():
        if asyncio.get_running_loop().time() > deadline:
            raise AssertionError("condition not met before timeout")
        await asyncio.sleep(0.01)


def test_worker_survives_backlog_store_error(monkeypatch):
    monkeypatch.setattr(worker_module, "IDLE_POLL_SECONDS", 0.01)

    async def run():
        cfg = settings()
        store = BacklogErrorStore(cfg)
        app, waha = worker_app(cfg, store)
        task = asyncio.create_task(worker_loop(app))
        try:
            await wait_until(lambda: store.backlog_calls >= 2)
            assert not task.done()

            app.state.queue.put_nowait(IncomingMessage("evt-1", "msg-1", "12025550123@c.us", "hello", None, {}))
            await wait_until(lambda: waha.sent)
            assert waha.sent == [("12025550123@c.us", "reply")]
        finally:
            task.cancel()

    asyncio.run(run())


def test_worker_survives_mark_failed_error():
    async def run():
        cfg = settings()
        app, waha = worker_app(cfg, BrokenChatStore(cfg))
        task = asyncio.create_task(worker_loop(app))
        try:
            app.state.queue.put_nowait(IncomingMessage("evt-1", "msg-1", "broken@c.us", "hello", None, {}))
            app.state.queue.put_nowait(IncomingMessage("evt-2", "msg-2", "12025550123@c.us", "hello", None, {}))
            await wait_until(lambda: waha.sent)
            assert not task.done()
            assert waha.sent == [("12025550123@c.us", "reply")]
        finally:
            task.cancel()

    asyncio.run(run())


def test_health_reports_stopped_worker():
    async def run():
        async def finished():
            return None

        stopped = asyncio.create_task(finished())
        await stopped
        request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(settings=settings(), workers=[stopped])))
        response = Response()

        body = await health(request, response)

        assert response.status_code == 503
        assert body["ok"] is False
        assert body["worker"] == "stopped"

    asyncio.run(run())


# --- Configuration -------------------------------------------------------------------------------


def test_retention_shorter_than_dedupe_window_is_rejected():
    with pytest.raises(ValueError, match="BOT_JOB_RETENTION_SECONDS"):
        settings(bot_dedupe_ttl_seconds=3600, bot_job_retention_seconds=60)
    settings(bot_dedupe_ttl_seconds=3600, bot_job_retention_seconds=0)


# --- Chatbot -------------------------------------------------------------------------------------


class FakeCompletions:
    def __init__(self, content):
        self.content = content
        self.calls = 0

    async def create(self, **kwargs):
        self.calls += 1
        message = SimpleNamespace(content=self.content)
        return SimpleNamespace(choices=[SimpleNamespace(message=message)])


def fake_openai(content):
    completions = FakeCompletions(content)
    return SimpleNamespace(chat=SimpleNamespace(completions=completions)), completions


def test_openai_retries_counts_total_attempts():
    assert create_openai_client(settings(openai_retries=3)).max_retries == 2
    assert create_openai_client(settings(openai_retries=0)).max_retries == 0


def test_chatbot_strips_reply_and_calls_once():
    async def run():
        client, completions = fake_openai("  hi there \n")
        bot = ChatbotService(client, settings(), "system")
        assert await bot.generate_reply("c", [], "hello") == "hi there"
        assert completions.calls == 1

    asyncio.run(run())


@pytest.mark.parametrize("content", [None, "", "   "])
def test_chatbot_rejects_empty_reply_without_retrying(content):
    async def run():
        client, completions = fake_openai(content)
        bot = ChatbotService(client, settings(), "system")
        with pytest.raises(RuntimeError, match="empty reply"):
            await bot.generate_reply("c", [], "hello")
        assert completions.calls == 1

    asyncio.run(run())


# --- Webhook -------------------------------------------------------------------------------------


def test_webhook_rejects_non_object_json():
    async def run():
        app = webhook_app(settings())
        request = SimpleRequest(app, b"[]", None)
        with pytest.raises(HTTPException) as excinfo:
            await webhook(request, x_webhook_hmac=sign_webhook_body(HMAC_KEY, b"[]"), x_webhook_request_id=None)
        assert excinfo.value.status_code == 400

    asyncio.run(run())


def sqlite_settings(tmp_path, **overrides):
    return settings(bot_store="sqlite", bot_history_store="sqlite", bot_sqlite_path=str(tmp_path / "bot.sqlite3"), **overrides)


def test_webhook_defers_persistent_job_when_queue_full(tmp_path):
    async def run():
        cfg = sqlite_settings(tmp_path)
        store = SQLiteStore(cfg)
        await store.init()
        try:
            app = webhook_app(cfg)
            app.state.store = store
            app.state.queue = asyncio.Queue(maxsize=1)
            app.state.queue.put_nowait("occupied")

            result = await post_webhook(app, message_payload())

            assert result == {"ok": True, "queued": True, "deferred": True}
            assert [job.message_id for job in await store.load_pending_jobs()] == ["msg-1"]
        finally:
            await store.close()

    asyncio.run(run())


def test_webhook_memory_store_rejects_when_queue_full():
    async def run():
        app = webhook_app(settings())
        app.state.queue = asyncio.Queue(maxsize=1)
        app.state.queue.put_nowait("occupied")

        with pytest.raises(HTTPException) as excinfo:
            await post_webhook(app, message_payload())
        assert excinfo.value.status_code == 503
        # Forgotten, so WAHA's retry is accepted instead of treated as a duplicate.
        assert await app.state.store.record_incoming(IncomingMessage("evt-msg-1", "msg-1", "c", "t", None, {}))

    asyncio.run(run())


# --- SQLite store --------------------------------------------------------------------------------


def test_sqlite_prune_removes_only_old_finished_jobs(tmp_path):
    async def run():
        store = SQLiteStore(sqlite_settings(tmp_path))
        await store.init()
        try:
            for message_id in ("old-done", "old-failed", "old-queued", "new-done"):
                await store.record_incoming(IncomingMessage(f"evt-{message_id}", message_id, "c@c.us", "t", None, {}))
            await store.mark_done("old-done")
            await store.mark_failed("old-failed", "boom")
            await store.mark_done("new-done")
            cutoff = time.time() + 1
            await store.db.execute("UPDATE inbound_jobs SET updated_at = ? WHERE message_id != 'new-done'", (cutoff - 100,))
            await store.db.execute("UPDATE inbound_jobs SET updated_at = ? WHERE message_id = 'new-done'", (cutoff + 100,))
            await store.db.commit()

            assert await store.prune_jobs(cutoff) == 2
            assert await store.job_status("old-done") is None
            assert await store.job_status("old-failed") is None
            assert await store.job_status("old-queued") == "queued"
            assert await store.job_status("new-done") == "done"
        finally:
            await store.close()

    asyncio.run(run())


# --- Worker --------------------------------------------------------------------------------------


def test_worker_recovers_persistent_backlog(tmp_path, monkeypatch):
    monkeypatch.setattr(worker_module, "IDLE_POLL_SECONDS", 0.01)

    async def run():
        cfg = sqlite_settings(tmp_path)
        store = SQLiteStore(cfg)
        await store.init()
        # Saved by an earlier process (or deferred by a full queue), but not in the in-memory queue.
        await store.record_incoming(IncomingMessage("evt-1", "msg-1", "12025550123@c.us", "hello", None, {}))
        app, waha = worker_app(cfg, store)
        task = asyncio.create_task(worker_loop(app))
        try:
            await wait_until(lambda: waha.sent)
            await wait_until(lambda: app.state.queue.qsize() == 0 and not app.state.inflight)
            assert waha.sent == [("12025550123@c.us", "reply")]
            assert await store.job_status("msg-1") == "done"
            assert await store.load_history("12025550123@c.us") == [
                {"role": "user", "content": "hello"},
                {"role": "assistant", "content": "reply"},
            ]
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            await store.close()

    asyncio.run(run())


class SlowChatbot:
    def __init__(self, delays):
        self.delays = delays

    async def generate_reply(self, chat_id, history, user_text):
        await asyncio.sleep(self.delays.get(chat_id, 0))
        return f"re:{user_text}"


class YieldingStatusStore(MemoryStore):
    """job_status yields to the event loop, like a real database round trip."""

    async def job_status(self, message_id):
        await asyncio.sleep(0)
        return None


async def run_workers(app, count):
    return [asyncio.create_task(worker_loop(app, poll_backlog=index == 0)) for index in range(count)]


def test_concurrent_workers_parallelize_chats_and_keep_chat_order():
    async def run():
        cfg = settings()
        app, waha = worker_app(cfg, YieldingStatusStore(cfg), SlowChatbot({"a@c.us": 0.05}))
        for msg in (
            IncomingMessage("e1", "a1", "a@c.us", "a1", None, {}),
            IncomingMessage("e2", "a2", "a@c.us", "a2", None, {}),
            IncomingMessage("e3", "b1", "b@c.us", "b1", None, {}),
        ):
            app.state.queue.put_nowait(msg)
        tasks = await run_workers(app, 3)
        try:
            await wait_until(lambda: len(waha.sent) == 3)
            # Chat b is not stuck behind chat a's slow replies, and chat a stays in order.
            assert waha.sent == [("b@c.us", "re:b1"), ("a@c.us", "re:a1"), ("a@c.us", "re:a2")]
        finally:
            for task in tasks:
                task.cancel()

    asyncio.run(run())


def test_concurrent_workers_never_process_same_job_twice():
    async def run():
        cfg = settings()
        app, waha = worker_app(cfg, YieldingStatusStore(cfg), SlowChatbot({"a@c.us": 0.02}))
        msg = IncomingMessage("e1", "a1", "a@c.us", "a1", None, {})
        # A durable job can be queued twice: once on startup and once more by the backlog poll.
        app.state.queue.put_nowait(msg)
        app.state.queue.put_nowait(msg)
        tasks = await run_workers(app, 2)
        try:
            await wait_until(lambda: waha.sent)
            await asyncio.sleep(0.05)
            assert waha.sent == [("a@c.us", "re:a1")]
        finally:
            for task in tasks:
                task.cancel()

    asyncio.run(run())


class FlakyStore(MemoryStore):
    """Every write after delivery fails, and so does recording the failure."""

    def __init__(self, cfg):
        super().__init__(cfg)
        self.failed = []

    async def load_history(self, chat_id):
        raise RuntimeError("store down")

    async def mark_failed(self, message_id, error):
        self.failed.append(error)
        if len(self.failed) <= 3:
            raise RuntimeError("store down")


def test_job_retries_stop_after_max_attempts():
    async def run():
        cfg = settings(bot_max_job_attempts=3)
        store = FlakyStore(cfg)
        app, _ = worker_app(cfg, store)
        msg = IncomingMessage("e1", "m1", "a@c.us", "hello", None, {})

        for _ in range(5):  # The backlog poll re-delivers the job while it stays queued.
            await worker_module.process_safely(app, msg)

        assert store.failed[:3] == ["unhandled worker error"] * 3
        assert store.failed[3] == "gave up after 3 attempts"
        assert len(store.failed) == 5

    asyncio.run(run())


class HistoryWriteFailsStore(FakeStore):
    async def save_history(self, chat_id, messages):
        raise RuntimeError("disk full")


def test_history_failure_after_delivery_still_marks_done():
    async def run():
        cfg = settings()
        store = HistoryWriteFailsStore()
        waha = FakeWahaForWorker()
        app = SimpleNamespace(state=SimpleNamespace(bot_context=BotContext(cfg, store, waha, FakeChatbot())))

        await handle_message(app, IncomingMessage("e1", "m1", "a@c.us", "hello", None, {}))

        assert waha.sent == [("a@c.us", "reply")]
        assert store.done == ["m1"]
        assert store.failed == []

    asyncio.run(run())


def test_allowlist_is_parsed_once():
    allowlist = AllowlistService(settings(bot_allowed_phones="+1 202 555 0123"), FakeWAHA())
    assert allowlist.allowed == {"12025550123@c.us"}
