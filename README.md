# Memory Bridge - Beta Edition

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
```

---

## Configuration

Copy `.env.example` to `.env` and configure:

```bash
SUPABASE_URL=https://your-project.supabase.co
SUPABASE_SERVICE_KEY=your-service-role-key
OLLAMA_URL=http://localhost:11434  # optional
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

# Run tests
python -m pytest

# Lint
ruff check .

# Type check
mypy .
```

---

## Database Setup

1. Run `schema.sql` in Supabase SQL Editor
2. Run `rls_production.sql` for production security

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

## Webhook Signature Verification

Notion webhook signatures are verified using **HMAC-SHA256** with constant-time comparison (`hmac.compare_digest`). The expected header format is `v0=<hex_digest>` where the digest is HMAC-SHA256 of the raw request body using the configured webhook secret.

## Database Migrations

New schema objects (agent_tasks table, claim_next_task RPC, ownership triggers, realtime publications) are provided in `supabase/migrations/`:

- `002_queue_realtime.sql` -- task queue, RPCs, realtime publications
- `003_ownership_enforcement.sql` -- DB triggers enforcing ownership consistency

Run migrations in order after the existing `001_hub_upgrade.sql`.
