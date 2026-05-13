# Memory Bridge - Alpha Edition

**Multi-user memory system with bi-directional sync, agent task queue, and Supabase storage.**

---

## Features

### Core
- [x] Collections (folders)
- [x] Memories with metadata
- [x] Tags
- [x] Full-text search (PostgreSQL FTS)
- [x] Semantic search (vector embeddings)
- [x] User authentication (JWT)

### Sync (Bi-directional)
- [x] Obsidian <-> Supabase
- [x] Notion <-> Supabase
- [x] Conflict detection
- [x] Content hash tracking

### Error Handling
- [x] Automatic retry with backoff
- [x] Rate limit handling
- [x] Authentication errors
- [x] Comprehensive logging

### Security
- [x] Row-level security (RLS)
- [x] User isolation
- [x] JWT Bearer token authentication

---

## Installation

```bash
# Clone the repository
git clone https://github.com/richgar1002/memory-bridge-supabase.git
cd memory-bridge-supabase

# Install dependencies
pip install -e .

# Or for development
pip install -e ".[dev]"

# Add Notion sync support when needed
pip install -e ".[notion]"
```

---

## Configuration

Copy `.env.example` to `.env` and configure:

```bash
SUPABASE_URL=https://your-project.supabase.co
SUPABASE_SERVICE_KEY=your-service-role-key
OLLAMA_URL=http://localhost:11434  # optional
NOTION_WEBHOOK_SECRET=  # optional; leave unset to skip webhook signature verification
MEMORY_BRIDGE_SYNC_ROOT=/absolute/path/allowed-for-obsidian-sync  # optional but recommended for API deployments
```

---

## Quick Start

### Python Client

```python
from client import create_memory_client, ClientConfig

config = ClientConfig(max_retries=3, retry_delay=2.0)
client = create_memory_client(
    supabase_url="https://your-project.supabase.co",
    supabase_key="your-anon-key",
    user_id="user-id",
    config=config
)

# Create memory
memory = client.create_memory(
    title="EURUSD Trade",
    content="Bearish divergence on 4H"
)

# Search
results = client.search("EURUSD")
```

### API Server

```bash
# Set environment variables first
export SUPABASE_URL=https://your-project.supabase.co
export SUPABASE_SERVICE_KEY=your-key

# Run server with uvicorn
uvicorn api:app --reload --port 8003
```

### API Authentication

```bash
# Login to get JWT token
curl -X POST http://localhost:8003/auth/login \
  -H "Content-Type: application/json" \
  -d '{"email":"user@example.com","password":"password"}'

# Use token in requests
curl http://localhost:8003/memories \
  -H "Authorization: Bearer YOUR_JWT_TOKEN"
```

---

## Sync

### Obsidian Sync

```python
from obsidian_sync import create_obsidian_sync, SyncDirection

sync = create_obsidian_sync(
    vault_path="/path/to/vault",
    memory_client=client,
    direction=SyncDirection.BIDIRECTIONAL
)

result = sync.sync_bidirectional()
print(f"Status: {result.status}")
print(f"Synced: {result.synced}")
```

When you call `POST /sync/obsidian`, the API queues the sync job and responds with:

```json
{
  "status": "queued",
  "vault_path": "/absolute/path/to/vault"
}
```

If `MEMORY_BRIDGE_SYNC_ROOT` is set, `vault_path` must resolve inside that directory or the API returns `400`.

### Notion Sync

```python
from notion_sync import create_notion_sync, SyncDirection

sync = create_notion_sync(
    notion_client=notion,
    memory_client=client,
    direction=SyncDirection.BIDIRECTIONAL
)

result = sync.sync_bidirectional()
print(f"Status: {result.status}")
```

---

## API Endpoints

| Method | Endpoint | Description |
|--------|----------|-------------|
| POST | `/auth/login` | Login |
| POST | `/auth/signup` | Register |
| GET | `/collections` | List collections |
| POST | `/collections` | Create collection |
| DELETE | `/collections/{id}` | Delete collection |
| GET | `/memories` | List memories |
| POST | `/memories` | Create memory |
| GET | `/memories/{id}` | Get memory |
| PUT | `/memories/{id}` | Update memory |
| DELETE | `/memories/{id}` | Delete memory |
| POST | `/search` | Full-text search |
| POST | `/sync/obsidian` | Sync Obsidian |
| POST | `/sync/notion` | Sync Notion |
| GET | `/stats` | Get statistics |
| GET | `/health` | Health check |

---

## Project Structure

```
memory-bridge-supabase/
|--- api.py              # FastAPI REST API
|--- client.py           # Memory client SDK
|--- obsidian_sync.py    # Obsidian sync adapter
|--- notion_sync.py      # Notion sync adapter
|--- embeddings.py       # Vector embeddings
|--- schema.sql          # Database schema
|--- rls_production.sql # Row-level security
|--- pyproject.toml      # Dependencies
|--- tests/              # Test suite
+--- .github/workflows/  # CI/CD
```

---

## Development

```bash
# Install dev dependencies
pip install -e ".[dev]"

# Install the optional Notion adapter
pip install -e ".[notion]"

# Run tests
python -m pytest

# Lint
ruff check .

# Type check
mypy .
```

---

## Database Setup

Choose one path based on your starting state. The migration path is the recommended default.

Path A -- Fresh Supabase project (recommended)

Apply the numbered migrations in order via Supabase SQL Editor:

```
1. supabase/migrations/001_hub_upgrade.sql
2. supabase/migrations/002_queue_realtime.sql
3. supabase/migrations/003_ownership_enforcement.sql
```

These are idempotent -- safe to re-run. This path establishes the full schema incrementally and is the path referenced in the production checklist.

Path B -- Standalone schema (legacy/alternative)

If you are starting from a completely empty database with no prior migration history, you can apply the top-level files directly:

```
1. schema.sql          # full schema: tables, indexes, FTS, RPCs, ownership triggers
2. rls_production.sql  # enable RLS policies on all tables
```

Do not apply both paths. Applying Path A after Path B is redundant (objects use `CREATE OR REPLACE` so it will not error, but it is unnecessary). These files coexist because the top-level schema predates the migration directory.

---

## Status

| Feature | Status | Notes |
|---------|--------|-------|
| CRUD Operations | [x] | |
| Bi-directional Sync | [x] | Obsidian -> Supabase; Notion <-> Supabase |
| Error Handling | [x] | |
| Retry Logic | [x] | Task queue retry semantics clarified |
| JWT Auth | [x] | Bearer token, differentiated error messages |
| PostgreSQL FTS | [x] | |
| Test Suite | [x] | Run with `python -m pytest` |
| Agent Task Queue | [x] | agent_tasks table + claim_next_task RPC |
| Ownership Enforcement | [x] | DB triggers on sync_links/events/conflicts |
| Webhook HMAC Verification | [x] | HMAC-SHA256 with constant-time compare |

---

## Auth Model

The API uses JWT Bearer token authentication via Supabase Auth. Endpoints that require auth receive the token via the `Authorization: Bearer <token>` header.

`get_current_user()` (the auth dependency) error handling differentiates:
- **Missing header** -> 401 "Missing authorization header"
- **Malformed header** -> 401 "Invalid authorization header format"
- **Invalid/expired token** -> 401 "Invalid token"
- **Auth service failure** -> 401 "Authentication failed"

**Service-role usage:** `get_supabase_admin()` bypasses RLS and is used only for login/signup and token validation. All user-scoped data operations use `create_user_client()` which authenticates with the user's JWT so that RLS enforces isolation.

## Task Queue Semantics

`retry_count` reflects how many times a task has been **claimed** (transitioned from `pending` -> `running`), not a traditional retry attempt count. Each call to `claim_next_task` increments `retry_count` before returning.

To re-queue a failed task, create a new pending task. Agents should set a `max_retries` ceiling and abandon tasks that exceed it.

## Sync Deletion Behavior

**Obsidian deletions** are detected by comparing stored `sync_links` (provider=`obsidian`) against the current vault contents. Notes no longer present in the vault are soft-deleted (memory archived, sync_link marked `orphaned`).

**Notion deletions** are handled via webhook events and result in soft-deletion of the linked memory.

## Notion Webhooks

**Endpoint:** `POST /webhooks/notion`

Receives and processes Notion webhook events in the background. Signature verification is enabled by setting the `NOTION_WEBHOOK_SECRET` environment variable. When the secret is unset, incoming events are accepted without verification (suitable for local development).

| Env var | Effect |
|---------|--------|
| `NOTION_WEBHOOK_SECRET` unset | Events accepted without signature check |
| `NOTION_WEBHOOK_SECRET=test-secret` | HMAC-SHA256 signature required (`X-Notion-Signature: v0=<hex>`) |

Signature format: `v0=<HMAC-SHA256 hexdigest>` of the raw request body, using the secret as the key.

To verify the endpoint is reachable: `curl -X POST http://localhost:8765/webhooks/notion -H "Content-Type: application/json" -d '{"type":"page.created"}'`

## Database Migrations

New schema objects (agent_tasks table, claim_next_task RPC, ownership triggers, realtime publications) are provided in `supabase/migrations/`:

- `002_queue_realtime.sql` -- task queue, RPCs, realtime publications
- `003_ownership_enforcement.sql` -- DB triggers enforcing ownership consistency

Run migrations in order after the existing `001_hub_upgrade.sql`.

## Production Deployment

### Host/target

The API is a stateless Python HTTP server. Run it behind a reverse proxy (nginx, Caddy, cloud LB) that terminates TLS and forwards to the app process.

Recommended process model: a supervisor (systemd, supervisord, or container orchestration) manages one or more uvicorn workers. For a single machine, keep it simple --- one `uvicorn` process is fine.

### Required environment variables

| Variable | Required | Purpose |
|----------|----------|---------|
| `SUPABASE_URL` | Yes | Supabase project URL |
| `SUPABASE_SERVICE_KEY` | Yes | Service-role key --- **never expose to users or client-side** |
| `NOTION_WEBHOOK_SECRET` | No | Set to enable HMAC-SHA256 signature verification on incoming webhooks |
| `OLLAMA_URL` | No | Ollama endpoint for semantic search; omit to disable vector features |

### Startup command

```bash
uvicorn api:app --host 127.0.0.1 --port 8000 --workers 4
```

Bind to `127.0.0.1` behind a proxy --- never directly to `0.0.0.0` in production. Increase `--workers` based on CPU cores.

For local/review deployments:
```bash
uvicorn api:app --reload --port 8003
```

### Migration order

1. Run `supabase/migrations/001_hub_upgrade.sql`
2. Run `supabase/migrations/002_queue_realtime.sql`
3. Run `supabase/migrations/003_ownership_enforcement.sql`

Apply via Supabase SQL Editor or `psql` with a service-role connection. Migrations are idempotent --- safe to re-run.

### Webhook configuration (Notion)

1. In Notion settings, point your webhook at `https://your-api-domain.com/webhooks/notion`
2. Set `NOTION_WEBHOOK_SECRET` to the signing secret from Notion
3. Notion will sign requests with `v0=<HMAC-SHA256 hex>` --- the API verifies using the configured secret

Without `NOTION_WEBHOOK_SECRET` set, the endpoint accepts all events (dev-only, not recommended in production).

### Staging verification checklist

Run against the staging environment with a real Supabase instance:

**Health**
```bash
curl https://STAGING_HOST/health
# Expect: 200 {"status":"healthy","version":"2.0.0"}

curl https://STAGING_HOST/health/detailed
# Expect: 200 {"status":"healthy","database":"connected"}
# When DB is down: 503 {"detail":{"status":"unhealthy","database":"disconnected"}}
```

**Auth**
```bash
# Login with valid credentials
curl -X POST https://STAGING_HOST/auth/login \
  -H "Content-Type: application/json" \
  -d '{"email":"test@example.com","password":"correct-password"}'
# Expect: 200 with access_token

# Login with bad credentials
curl -X POST https://STAGING_HOST/auth/login \
  -d '{"email":"test@example.com","password":"wrong"}'
# Expect: 401

# Signup with malformed input
curl -X POST https://STAGING_HOST/auth/signup \
  -d '{"email":"not-an-email"}'
# Expect: 400
```

**CRUD (authenticated)**
```bash
TOKEN="your-jwt-token"
HOST="https://STAGING_HOST"

# Create memory
curl -X POST $HOST/memories -H "Authorization: Bearer $TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"title":"Test","content":"Test content"}'
# Expect: 200 with memory object including id

# List memories
curl $HOST/memories -H "Authorization: Bearer $TOKEN"
# Expect: 200 with array

# Without token
curl $HOST/memories
# Expect: 401

# Update memory (use real id from create step)
MEMORY_ID="replace-with-real-id"
curl -X PUT $HOST/memories/$MEMORY_ID -H "Authorization: Bearer $TOKEN" \
  -d '{"title":"Updated"}'
# Expect: 200

# Delete
curl -X DELETE $HOST/memories/$MEMORY_ID -H "Authorization: Bearer $TOKEN"
# Expect: 200
```

**Task queue**
```bash
TOKEN="your-jwt-token"
HOST="https://STAGING_HOST"

# Create task
curl -X POST $HOST/tasks -H "Authorization: Bearer $TOKEN" \
  -d '{"agent_name":"test-agent","task_type":"analysis"}'
# Expect: 200 with task_id

# Claim task
curl -X POST $HOST/tasks/claim -H "Authorization: Bearer $TOKEN" \
  -d '{"agent_name":"test-agent"}'
# Expect: 200 with task_id, or 404 if queue empty

# Complete task
TASK_ID="replace-with-real-id"
curl -X POST $HOST/tasks/$TASK_ID/complete -H "Authorization: Bearer $TOKEN" \
  -d '{"output":{"result":"done"}}'
# Expect: 200

# Stats
curl $HOST/tasks/stats -H "Authorization: Bearer $TOKEN"
# Expect: 200
```

**Conflicts**
```bash
TOKEN="your-jwt-token"
HOST="https://STAGING_HOST"
curl $HOST/conflicts -H "Authorization: Bearer $TOKEN"
# Expect: 200 (empty or array)
```

**Search**
```bash
TOKEN="your-jwt-token"
HOST="https://STAGING_HOST"
curl -X POST $HOST/search -H "Authorization: Bearer $TOKEN" \
  -d '{"query":"test","limit":5}'
# Expect: 200
```

**Webhook endpoint (signature verification)**
```bash
HOST="https://STAGING_HOST"
PAYLOAD='{"type":"page.created","entity":{"type":"page","id":"abc123"}}'

# Without secret configured --- should return 200
curl -X POST $HOST/webhooks/notion \
  -H "Content-Type: application/json" \
  -d "$PAYLOAD"
# Expect: 200 {"status":"received"}

# With secret --- send valid HMAC
# Compute: v0=$(echo -n "$PAYLOAD" | openssl dgst -sha256 -hmac "YOUR_SECRET" | cut -d' ' -f2)
# Then:
curl -X POST $HOST/webhooks/notion \
  -H "Content-Type: application/json" \
  -H "X-Notion-Signature: v0=COMPUTED_HEX" \
  -d "$PAYLOAD"
# Expect: 200 {"status":"received"}

# With secret --- bad signature
curl -X POST $HOST/webhooks/notion \
  -H "Content-Type: application/json" \
  -H "X-Notion-Signature: v0=bad" \
  -d "$PAYLOAD"
# Expect: 401
```

### Logging

All requests are logged with a `X-Request-ID` correlation ID (passed in or auto-generated). Format:

```
2026-05-11T14:30:01 INFO api [req-uuid] Login successful user_id=abc123
2026-05-11T14:30:02 WARNING httpx [req-uuid] HTTP connection error ...
```

The `[request_id]` token lets you filter logs by a specific request. Failed background jobs (sync, embedding) are also logged with context.

### Operational limits

- **Sync failures**: logged but not surfaced via API --- inspect Supabase `sync_conflicts` table directly
- **Webhook failures**: logged via `logger.exception()` in `_dispatch_notion_event`
- **Queue backlog**: visible via `GET /tasks/stats`
- **No built-in alerting** --- integrate `/health/detailed` with your monitoring system to catch `503` responses
