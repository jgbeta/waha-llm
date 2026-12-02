# Deployment Runbook - WAHA LLM

## 1. Runtime Map

| Role | Default URL | Notes |
|---|---|---|
| WAHA | `http://localhost:3000` | WhatsApp session and dashboard |
| Bot | `http://localhost:8000` | FastAPI webhook and worker; host port bound to `127.0.0.1` by default |
| Bot -> WAHA | `http://waha:3000` | Internal Docker Compose network |
| WAHA -> Bot | `http://bot:8000/webhook` | Internal webhook URL |
| SQLite | `/data/bot.sqlite3` | Default durable jobs, dedupe, and optional chat history |
| PostgreSQL | external host | Optional advanced store when `BOT_STORE=postgres` |

For LAN or remote deployments, replace `localhost` in WAHA commands with the host IP or DNS name. Keep the internal Compose URLs as `http://waha:3000` and `http://bot:8000/webhook`.

The bot's host port is bound to `127.0.0.1` (`BOT_HOST_BIND`) because WAHA reaches it over the internal Compose network. Run bot `curl` checks on the Docker host, or use `ssh -L 8000:127.0.0.1:8000 <host>`. Only set `BOT_HOST_BIND=0.0.0.0` if you need LAN access, and keep HMAC enabled if you do.

## 2. Docker Names

This Compose file uses three different Docker naming concepts:

- Compose project name: `waha-llm`.
- Compose service names: `waha` and `bot`. Service names provide internal Docker DNS, so WAHA must keep using `http://bot:8000/webhook`.
- Docker container names: `waha-server` for WAHA and `waha-llm` for the FastAPI/LLM service.

Commands such as `docker compose logs bot` and `docker compose exec waha ...` use service names, not container names. If Docker reports a name conflict, remove stale fixed-name containers:

```bash
docker compose down --remove-orphans
docker rm -f waha-server waha-llm
docker compose up -d --build
```

## 3. First-Time Setup

```bash
cp .env.example .env
mkdir -p data waha-sessions
```

The `data` and `waha-sessions` directories are host directories used by the Compose bind mounts. They keep SQLite state and WhatsApp session/auth data outside the containers.

Edit `.env` and set at least:

```env
WAHA_API_KEY=<long random key>
WAHA_DASHBOARD_PASSWORD=<dashboard password>
WAHA_WEBHOOK_HMAC_KEY=<output of: openssl rand -hex 32>
OPENAI_API_KEY=<your OpenAI or compatible key>
BOT_ALLOWED_PHONES=12025550123
BOT_STORE=sqlite
BOT_SQLITE_PATH=/data/bot.sqlite3
BOT_HISTORY_STORE=sqlite
```

`WAHA_WEBHOOK_HMAC_KEY` is required. Compose passes it to WAHA as `WHATSAPP_HOOK_HMAC_KEY`, so WAHA signs every webhook call and the bot verifies the `X-Webhook-Hmac` header. The bot refuses to start when it is blank or a placeholder, unless `BOT_ALLOW_UNSIGNED_WEBHOOKS=true` (local tests only).

## 4. Optional PostgreSQL Setup

SQLite is the default. To use PostgreSQL, replace the active SQLite storage block in `.env` with:

```env
BOT_STORE=postgres
BOT_HISTORY_STORE=postgres
PG_HOST=PostgreSQL_IP
PG_PORT=5432
PG_USER=postgres_username
PG_PASSWORD=postgres_password
PG_DBNAME=database_name
PG_TABLE=table_name
PG_CONTACT_NAME=contact_name
```

Then rebuild the image so Docker installs `requirements-postgres.txt` (psycopg and its connection pool):

```bash
docker compose up -d --build
```

`PG_CONTACT_NAME` is a legacy label written to the Postgres table `usr` column for user messages. It is not the WhatsApp phone ID and does not replace `BOT_ALLOWED_PHONES` or `BOT_ALLOWED_CHAT_IDS`.

The Postgres history table must be compatible with:

```sql
CREATE TABLE IF NOT EXISTS table_name (
    dt TEXT NOT NULL,
    usr TEXT NOT NULL,
    msg TEXT NOT NULL,
    type TEXT NOT NULL,
    model_info TEXT NOT NULL,
    chat_id TEXT            -- nullable; added by the bot
);
```

History is kept per WhatsApp chat through the `chat_id` column, so several allowlisted chats never see each other's conversations, and `clear history` only clears the chat that sent it. On startup the bot migrates an existing five-column table in place (PostgreSQL 9.6+):

```sql
ALTER TABLE table_name ADD COLUMN IF NOT EXISTS chat_id TEXT;
CREATE INDEX IF NOT EXISTS idx_table_name_chat_id_dt ON table_name (chat_id, dt);
```

- The column is nullable with no default, so another app that writes to this table without `chat_id` keeps working. Code that reads `SELECT *` rows by position will see a sixth column.
- `ALTER TABLE` needs table ownership. If `PG_USER` is not the owner, the bot refuses to start and logs the exact statement to run as the owner. A missing index privilege only logs `pg_history_index_skipped`; history still works.
- Rows with a NULL `chat_id` (written before the migration, or by the other app) are kept but never loaded into any chat's history. If all legacy rows belong to one contact, you can assign them to that chat:

```sql
UPDATE table_name SET chat_id = '12025550123@c.us'
WHERE chat_id IS NULL AND type = 'conversation';
```

Use the chat ID WAHA delivers for that contact. Check `chat_id` in `waha_inbound_jobs`; it can be an `@lid` value rather than `@c.us`.

The bot also creates and uses `waha_inbound_jobs` for durable inbound job dedupe and retry state.

To test the PostgreSQL store against a real server, point `TEST_PG_DSN` at a disposable database and run `python -m pytest tests/test_postgres_integration.py`.

## 5. Persistent Storage

The default Compose file persists runtime state with bind mounts:

```yaml
services:
  waha:
    volumes:
      - ./waha-sessions:/app/.sessions
  bot:
    volumes:
      - ./data:/data
```

`BOT_SQLITE_PATH=/data/bot.sqlite3` is a path inside the bot container. It is durable only because `./data:/data` maps `/data` to a host directory. To move SQLite storage, change the left side of the volume, for example `/srv/waha-llm/data:/data`, and usually keep `BOT_SQLITE_PATH=/data/bot.sqlite3`.

WAHA stores WhatsApp session/auth data under `/app/.sessions`. Keep `./waha-sessions:/app/.sessions`, or change the left side to another host path such as `/srv/waha-llm/waha-sessions:/app/.sessions`, so QR login survives restarts and rebuilds.

PostgreSQL mode stores jobs/history in PostgreSQL instead of local SQLite, but WAHA still needs the `waha-sessions` mount for persistent WhatsApp authentication.

## 6. Startup

```bash
docker compose up -d --build
docker compose logs -f waha bot
```

Open the WAHA dashboard:

```text
http://localhost:3000/dashboard
```

Start the `default` session and scan the QR code. Confirm status:

```bash
curl -s -H "X-Api-Key: $(grep WAHA_API_KEY .env | cut -d= -f2)" \
  http://localhost:3000/api/sessions/default | python3 -m json.tool
```

Wait for `"status": "WORKING"`.

## 7. Health Checks

```bash
curl http://localhost:3000/ping
curl http://localhost:8000/health
curl http://localhost:8000/ready | python3 -m json.tool
docker compose ps
```

Run the bot with one Uvicorn worker process. Inside it, `BOT_WORKER_CONCURRENCY` (default `4`) worker tasks share an in-process queue, so different chats are answered in parallel. Per-chat locks keep each chat's messages in order. The queue, locks, and LID cache are in memory, which is why multiple Uvicorn processes are not supported.

Worker tuning:

| Setting | Default | Effect |
|---|---|---|
| `BOT_WORKER_CONCURRENCY` | `4` | Chats processed in parallel. Also sizes the PostgreSQL connection pool (`+1`). |
| `BOT_QUEUE_MAXSIZE` | `100` | In-memory queue size. With SQLite/PostgreSQL, overflow jobs stay in the store and run once the queue drains; with `BOT_STORE=memory` the webhook returns 503 so WAHA retries. |
| `BOT_MAX_JOB_ATTEMPTS` | `3` | Retry cap for a job whose outcome could not be saved (store outage). Prevents a stuck job from re-sending replies. |
| `BOT_JOB_RETENTION_SECONDS` | `604800` | Done/failed jobs older than this are pruned hourly. `0` disables pruning. Must be `0` or at least `BOT_DEDUPE_TTL_SECONDS`. |
| `OPENAI_RETRIES` | `2` | Total attempts per LLM call. Only connection errors, timeouts, 408/409/429, and 5xx are retried. |

`/health` returns 503 with `"worker": "stopped"` if the background message worker has exited; `/ready` includes the same check. Docker marks the container `unhealthy` but does not restart it on its own; run `docker compose restart bot`.

## 8. Webhook Test

Replay the sample webhook. The sample uses `12025550123@c.us`; keep that number allowlisted for this endpoint-only test, or edit `examples/webhook_message.json` to match one of your allowlisted chat IDs. To avoid sending a reply during replay testing, set `BOT_AUTOREPLY_ENABLED=false` and restart the bot first.

The replay script signs the body with `WAHA_WEBHOOK_HMAC_KEY` from the environment or `.env`:

```bash
python -m scripts.replay_webhook examples/webhook_message.json http://localhost:8000/webhook
```

Equivalent `curl`, signing manually:

```bash
KEY=$(grep '^WAHA_WEBHOOK_HMAC_KEY=' .env | cut -d= -f2-)
SIG=$(openssl dgst -sha512 -hmac "$KEY" -hex < examples/webhook_message.json | awk '{print $NF}')
curl -X POST http://localhost:8000/webhook \
  -H "Content-Type: application/json" \
  -H "X-Webhook-Hmac: $SIG" \
  --data-binary @examples/webhook_message.json
```

An unsigned or mis-signed request returns HTTP 401.

Expected response:

```json
{"ok": true, "queued": true}
```

Inspect SQLite job state:

```bash
sqlite3 data/bot.sqlite3 \
  "SELECT message_id, chat_id, status, error FROM inbound_jobs ORDER BY received_at DESC LIMIT 5;"
```

For PostgreSQL job state:

```bash
psql -h "$PG_HOST" -U "$PG_USER" -d "$PG_DBNAME" \
  -c "SELECT message_id, chat_id, status, error FROM waha_inbound_jobs ORDER BY received_at DESC LIMIT 5;"
```

## 9. Allowlist And LID Mapping

WAHA may deliver a personal chat as a Linked ID such as `62590675898548@lid` instead of `12025550123@c.us`. The bot resolves inbound `@lid` values through WAHA before applying `BOT_ALLOWED_PHONES`.

Manual mapping check:

```bash
curl -s -H "X-Api-Key: $(grep WAHA_API_KEY .env | cut -d= -f2)" \
  "http://localhost:3000/api/default/lids/62590675898548%40lid" | python3 -m json.tool
```

Expected shape:

```json
{"lid":"62590675898548@lid","pn":"12025550123@c.us"}
```

If the mapping is missing or points to another phone, the bot logs `ignored_disallowed_chat` and does not reply.

## 10. Storage Modes

Recommended SQLite default:

```env
BOT_STORE=sqlite
BOT_HISTORY_STORE=sqlite
```

PostgreSQL mode:

```env
BOT_STORE=postgres
BOT_HISTORY_STORE=postgres
```

Privacy mode with SQLite jobs but no conversation history:

```env
BOT_STORE=sqlite
BOT_HISTORY_STORE=none
BOT_RETAIN_PROCESSED_MESSAGE_BODY=false
```

Testing-only mode:

```env
BOT_STORE=memory
BOT_HISTORY_STORE=memory
BOT_REQUIRE_ALLOWLIST=false
BOT_ALLOW_UNSIGNED_WEBHOOKS=true
```

Never combine `BOT_REQUIRE_ALLOWLIST=false` and `BOT_ALLOW_UNSIGNED_WEBHOOKS=true` on a reachable host: anyone who can reach `/webhook` could make the bot message any WhatsApp number.

## 11. Debug Modes

```env
BOT_AUTOREPLY_ENABLED=false  # accept and store webhooks, but do not generate/send replies
BOT_DRY_RUN=true             # generate replies, log them, but do not send through WAHA
```

Local prompt test:

```bash
python -m scripts.chat_once "hello"
```

Replay an example webhook:

```bash
python -m scripts.replay_webhook examples/webhook_message.json http://localhost:8000/webhook
```

Inspect SQLite:

```bash
python -m scripts.inspect_db data/bot.sqlite3
```

## 12. Recovery

```bash
docker compose ps
docker compose logs --tail=100 bot
docker compose logs --tail=100 waha
curl http://localhost:8000/health
curl http://localhost:8000/ready | python3 -m json.tool
```

If WAHA logs `getaddrinfo ENOTFOUND bot` or `connect ECONNREFUSED ...:8000`, WAHA cannot reach the Compose service named `bot`. This is Docker DNS, startup order, stale-container, or bot-startup failure. It is not caused by WhatsApp authentication, OpenAI, or a Postgres query inside message handling.

First reset stale containers and orphans, remove fixed-name containers, then rebuild:

```bash
docker compose down --remove-orphans
docker rm -f waha-server waha-llm
docker compose up -d --build
docker compose ps
docker compose logs --tail=100 bot
```

After WAHA is running, verify Docker DNS from inside the WAHA container:

```bash
docker compose exec waha node -e "require('dns').lookup('bot',(e,a)=>{console.log(e||a);process.exit(e?1:0)})"
```

If the DNS lookup fails, confirm you started both services from the same directory and Compose project. If `bot` is missing or unhealthy, fix the bot logs first.

For PostgreSQL mode, common bot-startup causes are:

- `BOT_STORE=postgres` but `BOT_HISTORY_STORE` left unset, which defaults to SQLite and is invalid.
- `.env` changed to `BOT_STORE=postgres` but the image was not rebuilt with `docker compose up -d --build`.
- Postgres connection settings are blank or wrong.
- `PG_TABLE` exists but is missing one of `dt`, `usr`, `msg`, `type`, or `model_info`.

If WAHA is `WORKING` but no reply is sent, check bot logs for:

- `401` responses on `POST /webhook` (`Missing X-Webhook-Hmac` or `Invalid webhook HMAC`): WAHA is not signing with the bot's key. Confirm both containers see the same `WAHA_WEBHOOK_HMAC_KEY`, and check that a session created from the dashboard did not override the webhook config without an HMAC key.
- `/health` reporting `"worker": "stopped"`, or `backlog_worker_error` / `mark_failed_error` / `job_attempts_exhausted` / `history_save_failed` in the logs: store or worker failure. Fix the store, then `docker compose restart bot` if the worker stopped.
- `ignored_disallowed_chat`: allowlist or LID mapping issue.
- `openai_failed`: model, API key, or provider issue.
- `waha_post_failed`: WAHA send API issue.
- queued rows in the selected store: worker did not process or reply failed.
