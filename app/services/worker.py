from __future__ import annotations

import asyncio
import datetime
import logging
import time
from collections import defaultdict
from dataclasses import dataclass

from cachetools import TTLCache
from fastapi import FastAPI

from app.config import Settings
from app.models import IncomingMessage
from app.services.chatbot import ChatbotService, trim_history
from app.services.handlers import handle_command
from app.services.waha import WAHAClient
from app.stores.base import StateStore

logger = logging.getLogger("waha_ai_bot")


def now_iso() -> str:
    return str(datetime.datetime.now().isoformat(sep=" ", timespec="seconds"))


@dataclass
class BotContext:
    settings: Settings
    store: StateStore
    waha: WAHAClient
    chatbot: ChatbotService


IDLE_POLL_SECONDS = 2.0
PRUNE_INTERVAL_SECONDS = 60 * 60
BACKLOG_BATCH_SIZE = 10


async def worker_loop(app: FastAPI, poll_backlog: bool = True) -> None:
    # Nothing may escape this loop: if the task dies, webhooks keep queueing jobs that never run.
    # Several loops share the queue; only one (poll_backlog=True) polls the store and prunes old jobs.
    queue: asyncio.Queue[IncomingMessage] = app.state.queue
    store: StateStore = app.state.store
    settings: Settings = app.state.bot_context.settings
    next_prune = 0.0
    while True:
        try:
            msg = await asyncio.wait_for(queue.get(), timeout=IDLE_POLL_SECONDS)
        except asyncio.TimeoutError:
            if poll_backlog and store.is_persistent:
                try:
                    await enqueue_persistent_backlog(app)
                except Exception:
                    logger.exception("backlog_worker_error")
                if settings.bot_job_retention_seconds and time.monotonic() >= next_prune:
                    next_prune = time.monotonic() + PRUNE_INTERVAL_SECONDS
                    await prune_old_jobs(store, settings)
            continue

        try:
            await process_safely(app, msg)
        finally:
            queue.task_done()


async def enqueue_persistent_backlog(app: FastAPI) -> None:
    """Re-queue durable jobs that are not in memory: left over from a restart, or deferred when the queue was full."""
    store: StateStore = app.state.store
    queue: asyncio.Queue[IncomingMessage] = app.state.queue
    inflight: set[str] = app.state.inflight
    for msg in await store.load_pending_jobs(limit=BACKLOG_BATCH_SIZE):
        if msg.message_id in inflight:
            continue
        try:
            queue.put_nowait(msg)
        except asyncio.QueueFull:
            break


async def prune_old_jobs(store: StateStore, settings: Settings) -> None:
    try:
        deleted = await store.prune_jobs(time.time() - settings.bot_job_retention_seconds)
    except Exception:
        logger.exception("prune_jobs_error")
        return
    if deleted:
        logger.info("pruned_jobs count=%s", deleted)


async def process_safely(app: FastAPI, msg: IncomingMessage) -> None:
    store: StateStore = app.state.store
    try:
        await process_one(app, msg)
    except Exception:
        logger.exception("unhandled_worker_error message_id=%s", msg.message_id)
        try:
            await store.mark_failed(msg.message_id, "unhandled worker error")
        except Exception:
            # Job stays queued in a persistent store; the backlog poll retries it up to BOT_MAX_JOB_ATTEMPTS.
            logger.exception("mark_failed_error message_id=%s", msg.message_id)


async def process_one(app: FastAPI, msg: IncomingMessage) -> None:
    store: StateStore = app.state.store
    inflight: set[str] = app.state.inflight
    attempts: TTLCache[str, int] = app.state.job_attempts
    max_attempts = app.state.bot_context.settings.bot_max_job_attempts

    # Claim the job before the first await, so two workers can never take the same message.
    if msg.message_id in inflight:
        return
    inflight.add(msg.message_id)
    try:
        # Take the chat lock before any other await. asyncio.Lock wakes waiters in FIFO order,
        # so messages from one chat are answered in the order they were dequeued.
        async with app.state.chat_locks[msg.chat_id]:
            status = await store.job_status(msg.message_id)
            if status in {"done", "failed"}:
                return

            attempt = attempts.get(msg.message_id, 0) + 1
            if attempt > max_attempts:
                # Only reachable when earlier attempts could not record their outcome (store failure).
                logger.error("job_attempts_exhausted message_id=%s attempts=%s", msg.message_id, max_attempts)
                await store.mark_failed(msg.message_id, f"gave up after {max_attempts} attempts")
                return
            attempts[msg.message_id] = attempt

            await handle_message(app, msg)
    finally:
        inflight.discard(msg.message_id)


async def handle_message(app: FastAPI, msg: IncomingMessage) -> None:
    ctx: BotContext = app.state.bot_context
    settings = ctx.settings

    # The read receipt is independent of everything else; overlap it with the command check.
    presence = [ctx.waha.send_seen(msg.chat_id, msg.message_id)] if settings.bot_send_seen else []
    command_reply, *_ = await asyncio.gather(handle_command(ctx, msg), *presence)

    if command_reply is not None:
        sent = await ctx.waha.send_text(msg.chat_id, command_reply)
        if sent:
            await ctx.store.mark_done(msg.message_id)
        else:
            await ctx.store.mark_failed(msg.message_id, "failed to send command reply")
        return

    if not settings.bot_autoreply_enabled:
        logger.info("autoreply_disabled message_id=%s chat_id=%s", msg.message_id, msg.chat_id)
        await ctx.store.mark_done(msg.message_id)
        return

    typing = settings.bot_send_typing
    try:
        if typing:
            history, _ = await asyncio.gather(ctx.store.load_history(msg.chat_id), ctx.waha.start_typing(msg.chat_id))
        else:
            history = await ctx.store.load_history(msg.chat_id)
        # Must run after load_history: the Postgres history store reads back logged rows.
        await ctx.store.log_message(msg.chat_id, now_iso(), settings.pg_contact_name, msg.text, "")

        try:
            reply = await ctx.chatbot.generate_reply(msg.chat_id, history, msg.text)
        except Exception:
            logger.exception("openai_failed chat_id=%s message_id=%s", msg.chat_id, msg.message_id)
            reply = settings.bot_error_reply
    finally:
        if typing:
            await ctx.waha.stop_typing(msg.chat_id)

    if settings.bot_dry_run:
        logger.info("dry_run_reply chat_id=%s message_id=%s reply=%s", msg.chat_id, msg.message_id, reply[:500])
        await ctx.store.mark_done(msg.message_id)
        return

    sent = await ctx.waha.send_text(msg.chat_id, reply)
    if not sent:
        await ctx.store.mark_failed(msg.message_id, "failed to send WAHA reply")
        return

    # The reply is delivered. A failure from here on must not fail the job, or a retry would send it twice.
    try:
        await ctx.store.log_message(msg.chat_id, now_iso(), "llm", reply, settings.openai_model)
        # The chat lock is held, so the history loaded above is still current.
        updated = [*history, {"role": "user", "content": msg.text}, {"role": "assistant", "content": reply}]
        await ctx.store.save_history(msg.chat_id, trim_history(updated, settings.bot_history_max_messages))
    except Exception:
        logger.exception("history_save_failed chat_id=%s message_id=%s", msg.chat_id, msg.message_id)
    await ctx.store.mark_done(msg.message_id)


def new_chat_locks() -> defaultdict[str, asyncio.Lock]:
    return defaultdict(asyncio.Lock)


def new_attempt_counter(settings: Settings) -> TTLCache[str, int]:
    return TTLCache(maxsize=10_000, ttl=settings.bot_dedupe_ttl_seconds)
