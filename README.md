# Retriv

Retriv is a workspace-scoped document backend. It accepts PDF, DOCX, PPTX, XLSX,
CSV and JSON files, extracts and indexes their contents, and exposes the result
to people through a dashboard API and to agents through an MCP server.

```
PDF / DOCX  ->  chunks + embeddings  ->  semantic search and in-order reading
CSV / XLSX  ->  SQL rows             ->  aggregation and filtered queries
JSON        ->  declared tables      ->  SQL over typed records
any file    ->  object storage       ->  signed download addresses
```

Every answer is scoped to the workspaces the caller belongs to. A document is
deduplicated by content, not by workspace: the same bytes uploaded to two
workspaces stay one object with one pipeline, one chunk set, and one vector set.

For the detailed internals — data model, pipeline stages, retrieval rules, MCP
tools, RLS and storage layout — read [`app/README.md`](app/README.md).

## Demo

https://github.com/user-attachments/assets/c53184dc-f194-43c2-8a77-1cc1083f8834

47 seconds, 1920×1080, no audio.

An administrator creates a workspace and hands it to an owner, the owner drops
in a financial report, the pipeline forks — PDF, DOCX and PPTX become embedded
chunks, CSV, XLSX and JSON become SQL rows — and an agent connected over MCP asks
a question and answers it with a citation.

Rendered with Remotion. The video is a motion recreation of the dashboard, not a
screen recording. The same clip is committed at
[`docs/media/retriv-promo.mp4`](docs/media/retriv-promo.mp4) with
[`retriv-promo-poster.jpg`](docs/media/retriv-promo-poster.jpg) beside it.

The chat surface answers across workspaces, renders interactive KPI/chart/table
visuals, shows the tool calls behind an answer, and keeps citations attached to
the evidence:

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/images/retriv-chat-dark.png" />
  <source media="(prefers-color-scheme: light)" srcset="docs/images/retriv-chat-answer.png" />
  <img alt="Retriv chat answering a Microsoft 10-K question with KPI metrics and cited TL;DR" src="docs/images/retriv-chat-answer.png" />
</picture>

*The in-browser agent answers a Microsoft FY2026 10-K question with cited
headline metrics, and flags a filename trap in the same repository: the file
named `10-K-2025-As-Filed.pdf` is Apple's filing, not Microsoft's.*

Each workspace manages its indexed PDF, Office, CSV, and JSON catalogue with
instant filtering, version tracking, and inline document preview:

![Retriv workspace documents catalogue](docs/images/retriv-documents.png)

## Architecture

There is one API process, one worker process, one database, and the external
services the deployment provides: object storage, embeddings, and vision.

![Retriv system architecture](docs/images/retriv-architecture.png)

*Two processes, one queue, one scoped index. Source:
[`docs/images/retriv-architecture.svg`](docs/images/retriv-architecture.svg);
object storage and model endpoints are external services.*

The API answers requests. The worker does the expensive, untrusted part: native
markdown extraction (PyMuPDF, python-docx and a RapidOCR ONNX engine) in a
sandboxed subprocess, chunking, and embedding writes. Replicas claim
work through a lease on the run row, so `--scale worker=N` is how you add
capacity; there is no direct HTTP call between the two processes.

| Component | Short role |
|---|---|
| Dashboard | Workspace catalogue, uploads, members, inline PDF and Word preview. |
| MCP client | Claude Code, Codex or a custom agent using read-only tools. |
| `app/` | Auth, document intake, scoped retrieval, and the MCP server on `/mcp`. |
| PostgreSQL | Canonical documents, workspace links, runs, chunks, CSV/XLSX/JSON rows, embedding vectors, refresh tokens. |
| S3 / R2 | Two buckets: `raw-documents` (content-addressed uploads) and `context-documents` (per-run artifacts and image previews). |
| `worker/` | Sandboxed native extraction, chunking and embedding writes. |
| ClamAV | Scans the staged bytes before anything is stored. |
| Model endpoints | LM Studio for embeddings (local); an OpenAI-compatible VLM for picture descriptions. |

## Core concepts

### Workspace

A workspace is the unit of access. Users join through `workspace_memberships`
with one of three roles:

| Role | Can read | Upload | Download | Delete | Manage members |
|---|---:|---:|---:|---:|---:|
| `owner` | yes | yes | yes | yes | yes |
| `editor` | yes | yes | yes | yes | no |
| `viewer` | yes | no | no | no | no |

`admin` is a platform role for user and workspace administration. It does not
grant access to workspace documents.

### Canonical document and workspace links

`documents` is one row per content hash. `document_workspaces` is the link table
that decides who can see it.

```
                 +----------------------+
                 | documents            |
                 | id (canonical)       |
                 | sha256 (unique)      |
                 | origin_workspace_id  |
                 +----------+-----------+
                            |
              +-------------+-------------+
              |                           |
    +---------v----------+     +----------v---------+
    | document_workspaces|     | processing_runs    |
    | workspace_id       |     | chunks / vectors   |
    | filename           |     | rows / artifacts   |
    | deleted_at         |     +--------------------+
    +--------------------+
```

What that means in practice:

- **One upload, one pipeline.** Uploading the same bytes to a second workspace
  creates a link; it does not upload the object again or re-run extraction.
- **One chunk set, one vector set.** Chunks and embeddings belong to the
  canonical document. They are not duplicated per workspace.
- **A filename per workspace.** The same content can be `report.pdf` in Finance
  and `q4-results.pdf` in Legal.
- **Delete is a link operation.** Removing one workspace's link leaves the
  document available to the others. The canonical row, object, chunks and
  vectors are removed only when the last link goes away.
- **One status.** The processing run is shared; a failed or ready document is
  failed or ready in every workspace that links to it.

### Processing

An upload creates a processing run. The worker claims queued runs from
PostgreSQL with a lease, fetches the raw object, extracts it, chunks and embeds
it, and marks the run ready. Failures are retried with backoff; a lease that
expires is reclaimed by the next worker. The run is the only source of document
status.

PDF and DOCX become chunks and vectors. CSV, XLSX and `retriv-json` files become
rows in PostgreSQL and are queried with SQL; they are never embedded. JSON is
accepted only as the versioned protocol described in
[`docs/json-data-protocol.md`](docs/json-data-protocol.md), so its tables and
columns are explicit rather than inferred. Pictures inside documents are
described by an optional multimodal model and the description is folded into the
chunk that held the picture.

### Retrieval

- `search_context` embeds the question and runs one scoped SQL search over the
  pgvector index inside the caller's workspace scope, optionally narrowed to a
  single document.
- `search_text` matches literal words inside the same scope, for identifiers,
  article numbers and names that an embedding resolves only approximately.
- `read_document` reads chunks by `ordinal`, which answers “what comes after
  this” where a vector search cannot.
- `get_document_outline` lists a document's sections with the ordinal and page
  each starts at, so a long document is entered at the right place.
- `list_workspaces` names the workspaces the credential can read, with roles
  and document counts.
- `describe_document` reports what extraction produced (pages, chunks, images,
  rows) and the pipeline's last error, separating “the document does not say”
  from “the document was never extracted”.
- `query_rows` runs model-written SQL over CSV, XLSX and JSON rows under a
  read-only role and PostgreSQL row-level security. JSON data keeps its declared
  native types and can be queried with JSONB operators.
- `get_document_link` returns a short-lived signed object-store link and a
  permission-checked API URL; the bytes never pass through the model context.

The search reads workspace scope from the `document_workspaces` table at query
time, so a link change needs no vector work; the small job the change queues
just acknowledges it.

## Document lifecycle at a glance

1. **Upload.** The file is staged, scanned, validated and hashed.
2. **Link or store.** If the hash already exists, the target workspace gets a
   link. Otherwise the raw object is stored once and a processing run is queued.
3. **Process.** The worker extracts, chunks and embeds PDF/DOCX, or stores CSV,
   XLSX and JSON rows for SQL. One run per canonical document.
4. **Use.** Search, read in order, query rows, or mint a download address.
   Every result is checked against the caller's live workspace access.
5. **Delete.** Removing a workspace link hides it only there. The last unlink
   queues cleanup of the object, chunks and vectors.

## Quickstart

### Prerequisites

- Docker Engine and Docker Compose v2.
- `uv` for local test/lint, or Python 3.12+.
- An OpenAI-compatible embedding server reachable from the worker container.
- An OpenAI-compatible multimodal endpoint for picture descriptions. Set
  `RETRIV_IMAGE_PROCESSING_ENABLED=false` to skip this stage.
- An S3-compatible object-store account. Cloudflare R2 is the reference
  provider; AWS S3 and other S3-compatible services are supported.
- About 4 GiB of RAM for ClamAV.

### Object storage

Create two buckets before starting the stack:

- `raw-documents` — original uploads;
- `context-documents` — extracted artifacts and manifests.

Create two R2 API tokens:

| Token | Permission | Buckets |
|---|---|---|
| API | `Object Read & Write` | raw only |
| Worker | `Object Read & Write` | raw + artifact |

The API token uploads and signs downloads. The worker token reads raw objects
and writes artifacts. R2 scopes permissions per bucket and cannot express
prefix-level policies; that is why the worker token is scoped to both buckets.

### Configuration and run

```bash
cp .env.example .env
# Fill in object storage, database, JWT, embedding and vision settings.
```

The example file lists every variable and the R2/AWS choices. At minimum, set
the object-store endpoint, region, both token pairs, both bucket names, and the
first admin credentials.

```bash
make worker      # build and start the extraction worker
make migrate     # start infrastructure and apply migrations
make api         # run the API on http://127.0.0.1:9000
```

The dashboard is a separate npm project:

```bash
cd web && npm ci && npm run dev
```

It runs at `http://127.0.0.1:9500`.

`make api` reuses the worker image already built. After changing worker code,
run `make worker` or `make run-build` first. Object storage is external: no
MinIO service runs locally.

## Security

- Dashboard users authenticate with a short-lived HS256 JWT; MCP clients use a
  long-lived `rk_...` API key. Dashboard tokens live in `localStorage` so a
  session survives a tab close, which makes XSS token theft a deployment risk;
  keep a strict CSP and avoid raw HTML.
- The built dashboard ships a Content-Security-Policy (`script-src 'self'`,
  no eval, WebAssembly allowed for the PDF decoders) and the API sends
  `X-Content-Type-Options`, `X-Frame-Options`, `Referrer-Policy` and
  `Permissions-Policy` on every response.
- The chat archive in the browser is bound to the signed-in user. A different
  account signing in on the same browser starts with a clean transcript.
- The JWT carries `auth_version`. Password rotation bumps it, revoking
  outstanding tokens on the next request.
- When no administrator exists, the login screen offers a one-time first-admin
  form. Set `RETRIV_ALLOW_WEB_SETUP=false` to disable it and seed an
  administrator directly instead.
- Workspace access is checked from live memberships on every request, never
  from a caller-supplied workspace id.
- API keys are read-only and reach only `/mcp` and the document download route.
- Uploaded files are scanned by ClamAV before storage. Encrypted PDFs and
  macro-enabled Office files are rejected.
- Vector search results are validated rows of PostgreSQL itself; the vector
  index is an ordering over the same rows the ledger vouches for.
- PDF/DOCX extraction runs in a sandboxed subprocess with memory, process,
  file-size and time limits.
- JSON is parsed strictly: duplicate keys, `NaN`/`Infinity`, excessive depth,
  row/column/table caps and oversized values are rejected before storage.
  JSON uploads must follow the versioned
  [`retriv-json` protocol](docs/json-data-protocol.md).

## Telegram bot

The optional Telegram front end talks to the same agent loop, model settings
and `agent_sessions`/`agent_runs`/`agent_run_events` storage as the web UI. It
is off until `RETRIV_TELEGRAM_BOT_TOKEN` is set.

```bash
RETRIV_TELEGRAM_BOT_TOKEN=123456789:...
# Optional: restrict the bot to particular chats/groups.
RETRIV_TELEGRAM_ALLOWED_CHAT_IDS='[-1001234567890]'
```

Each Telegram user connects by sending `/login <api-key>` in a **private
chat** with the bot; no user id lives in the environment. The key must be an
active retriv API key; the bot deletes the message that carried it, verifies
it, and binds that Telegram account to the key's retriv user. The plaintext
key is never stored: the chat mapping keeps only the `api_keys.id` and the
`users.id`. On every later message the key is loaded again, and a revoked or
inactive key clears the binding and asks the user to log in again. `/logout`
also clears it. Because the key's owner supplies the workspace scope, each
person sees exactly that account's workspaces. Session rows are keyed by
`(chat id, forum topic/thread id, Telegram user id)`, so two people in one
group can never share a conversation. Create the bot with @BotFather and send
it a message once. The login refusal and `/help` both print the numeric
Telegram user id and chat id.

Commands:

- `/login <api-key>` — connect this Telegram account in a private chat.
- `/logout` — forget the connection and force `/login` again.
- `/new` — start a fresh conversation for this chat and Telegram user.
- `/start`, `/help` — show these instructions and the current ids.

Decisions for v1:

- **Authorization:** per-user API-key login (`/login <api-key>` in a private
  chat). The key must be active and its retriv user active; that user's
  workspace access scopes the answers. `/login` is refused in groups, and the
  key message is deleted on success. Login attempts are rate limited; invalid,
  revoked and inactive accounts get one generic refusal that never echoes the
  key. The optional chat ids add a second gate but do not identify anyone.
- **Transport:** long polling through the Telegram Bot API using the existing
  `httpx` dependency (`getUpdates`), started as an optional lifespan task.
  Webhooks are not built. Run the poller on one API process only: Telegram's
  confirmed offset is global to the bot, so two pollers on one token can
  starve each other. Updates are dispatched concurrently behind a per-chat
  lock and a bounded global semaphore, so one long run does not stop other
  chats from polling or running. Shutdown cancels in-flight handlers.
- **Sessions:** one agent session per Telegram chat, forum topic/thread and
  Telegram user, so different topics and different people stay separate.
  `/new` starts a fresh session and leaves the old one visible in the existing
  session storage. A `/login` replaces the Telegram user's existing mapping,
  so switching accounts does not leave the previous account's chats reachable.
- **Replies:** final answers only; no edit-in-place streaming. A typing action
  is sent while the run executes. The agent's Markdown is rendered with
  Telegram's HTML mode (plain text is resent if an entity is rejected), long
  answers are split on paragraph, newline or space boundaries with code fences
  closed and reopened, agent visuals are rendered to PNG and sent as photos,
  and the sources the answer cited are appended as a compact list.
- **Inline citations:** a cited answer carries buttons for each source. Tapping
  one previews the cited PDF page as a highlighted image (or the cited excerpt
  for non-PDF files), and a separate button downloads the full file only when
  the tapping user's current workspace role allows it.
- **Non-text input:** photos, voice notes and documents get a short "only text
  is supported" reply.
- **Failures:** a run failure is surfaced in the chat and stays recorded in
  `agent_runs`/`agent_run_events`. Unauthorized senders and rate-limited
  senders never create a run.
- **Idempotency:** an update id is recorded in `telegram_processed_updates`
  only after its handler completes, and an in-memory guard skips duplicate
  deliveries while it is in flight. A failed handler is reported to the user,
  left unrecorded, and can be retried if Telegram redelivers it. The poller
  still advances its offset when it dispatches, so a process crash after
  dispatch can lose an update that never completed; that is the documented
  at-most-once edge across restarts. The per-chat rate limit and login limiter
  are in memory, so they reset on restart and are enforced per API process;
  they bound accidental floods, not abuse.

## Repository map

| Path | What it is |
|---|---|
| `app/` | FastAPI API, MCP server, retrieval, storage and processing orchestration |
| `worker/` | the extraction worker process |
| `alembic/` | schema migrations |
| `web/` | the dashboard |
| `tests/` | unit and PostgreSQL integration tests |
| `docker/` | one-shot Postgres init scripts |
| `compose.yaml` | local PostgreSQL (pgvector), ClamAV and worker |

Detailed app documentation: [`app/README.md`](app/README.md).

## Operations

- Apply schema changes with `alembic upgrade head` (or `make migrate`).
- The worker image contains a copy of `app/`; rebuild it after changing any
  shared code with `make worker`.
- Vectors live in PostgreSQL (pgvector); the whole schema arrives as a single
  baseline migration.
- Health: `GET /health/live` is liveness; `GET /health/ready` checks PostgreSQL
  (the pgvector extension included), object storage and ClamAV.
- Tracing: with `RETRIV_TRACING_ENABLED=true` both processes export OTLP spans
  to the Jaeger container (`docker compose up -d jaeger`); the UI is at
  `http://localhost:16686`. One trace per request on the API, one per claimed
  run on the worker (`process.run` → `extract` → `describe` → `embed`, plus
  SQL, HTTP and S3 child spans). The extraction sandbox is never traced — it
  has no network; its cost shows in the worker's `extract` span. Set
  `RETRIV_TRACING_ENABLED=false` to turn it off.

## Development

```bash
make test     # pytest
make check    # pytest + ruff + mypy
```

Tests that need a real PostgreSQL server are skipped unless
`TEST_POSTGRES_URL` is set.
