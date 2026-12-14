# Retriv application internals

`app/` is the long-running FastAPI service: the dashboard API, the MCP server, the
chat agent, and the optional Telegram front end. The heavy extraction work lives
in the separate `worker/` process. For the project overview and quickstart read
the [root README](../README.md); for the JSON ingestion format read
[`docs/json-data-protocol.md`](../docs/json-data-protocol.md).

## What `app/` owns

- authentication and workspace authorization;
- document upload, deduplication, linking, listing and deletion;
- the processing queue and its status routes;
- retrieval over PostgreSQL, with vectors in pgvector;
- the MCP server mounted at `/mcp`;
- the chat agent (web and Telegram) and its run/session storage;
- the admin API for users, workspaces and workspace members.

Keeping extraction out of this process is what keeps the API image small and a
hostile PDF off the request path. The worker claims runs from PostgreSQL,
extracts in a sandboxed subprocess, embeds chunks, and writes vectors back.

## Package map

| Path | Responsibility |
|---|---|
| `app/main.py` | FastAPI factory, router wiring, lifespan (MCP runtime, agent run manager, optional Telegram poller, tracing) |
| `app/sections.py` | Encoding of a chunk's `section_path` for indexable hierarchy lookups |
| `app/agents/` | Chat agent: harness, runner, toolkit, sessions, model settings, providers, context |
| `app/api/` | FastAPI dependencies and request/response schemas |
| `app/core/` | Settings and shared error types |
| `app/db/` | SQLAlchemy models and session factory |
| `app/documents/` | Upload validation, staging, ingest, dedup, delete acceptance, JSON protocol, search, versions |
| `app/embeddings/` | Embedding client and the pgvector text-form helper |
| `app/extraction/` | Markdown extraction (PDF, DOCX, OCR), chunking, tables, pictures, sandbox |
| `app/http/` | HTTP middleware such as upload body limits |
| `app/infrastructure/` | S3/R2 object storage and ClamAV scanning |
| `app/mcp/` | MCP tools, request authentication, tool-facing documents, runtime, endpoint middleware, server |
| `app/observability/` | OpenTelemetry tracing setup |
| `app/processing/` | Processing-run queue, worker loop and pipeline stages |
| `app/retrieval/` | Scoped vector search, context formatting, navigation, SQL rows, catalogue, optional reranking |
| `app/routes/` | `/v1` HTTP routes |
| `app/security/` | JWT auth, refresh tokens, API keys, workspace permissions, rate limiting, bootstrap admin |
| `app/telegram/` | Optional long-polling Telegram front end (bot, poller, service, citations, text, redaction) |
| `app/vision/` | Multimodal client for describing document pictures |
| `app/visuals/` | Visual spec validation and PNG/SVG rendering for charts, KPIs and tables |

## Request surfaces

Two external surfaces are served by the same FastAPI app:

- **`/v1`** is the dashboard API. It uses a short-lived JWT and covers auth,
  workspaces, uploads, downloads, processing status, document versions, the chat
  agent, API keys and admin operations.
- **`/mcp`** is the agent surface. It uses a long-lived `rk_...` API key and
  exposes read-only tools.

Neither surface trusts a caller-supplied workspace id to widen access. The
caller's live workspace memberships are the scope.

## Document lifecycle

1. **Upload.** The file is staged to a temp file, hashed, scanned by ClamAV,
   and validated (media type, page/slide cap, macros, encryption).
2. **Link or store.** If the `sha256` already exists, the target workspace gets
   a `document_workspaces` link. Otherwise the raw object is stored once and a
   `processing_runs` row is queued in the same transaction.
3. **Process.** The worker claims the run with a lease, extracts and chunks
   PDF/DOCX/PPTX, describes pictures, embeds, and stores CSV/XLSX/JSON as rows.
   The run is the only source of document status.
4. **Use.** Search, read in order, query rows, or mint a download address.
5. **Delete.** A workspace unlink only hides the document there; the last
   unlink queues cleanup of the object, chunks and vectors.

The worker polls every 2 seconds (`FOR UPDATE SKIP LOCKED`); there is no
`LISTEN`/`NOTIFY` and no event outbox. A 30-minute lease, heartbeated, makes a
crashed worker recoverable without a coordinator. `--scale worker=N` adds
capacity because each replica claims its own runs.

## Retrieval

Retrieval runs inside PostgreSQL over the pgvector index, always scoped to the
caller's workspaces.

- `search_context` embeds the question and runs one scoped vector search,
  optionally narrowed to a document, then completes the sections it names.
- `search_text` matches literal words (with a BM25 fallback) in the same scope.
- `read_document` reads chunks by `ordinal`, answering "what comes after this".
- `get_document_outline` lists sections with their starting ordinal and page.
- `query_rows` runs model-written SQL over CSV/XLSX/JSON rows under a
  read-only role and row-level security.
- Optional second-stage reranking (`app/retrieval/rerank.py`) is off unless an
  admin enables it; any reranker failure falls back to cosine order.

The vector statement's join only serves a chunk whose document is live, whose run
is the active one, whose embedding is indexed under the current profile, and
whose content hash matches, so a stale or superseded vector never reaches the
client.

## MCP tools

`list_workspaces`, `find_documents`, `search_context`, `search_text`,
`read_document`, `get_document_outline`, `describe_document`,
`list_queryable_files`, `query_rows`, `get_document_link`, `list_images`,
`get_image` and `create_visual`. `query_rows` is registered only when
`RETRIV_SQL_DATABASE_URL` is set: an absent tool is one a model stops trying,
whereas one that always answers "not enabled" is retried.

Nothing here writes documents. Upload, status and deletion live in the HTTP API
and dashboard because they are decisions a person takes. An API key is therefore
read-only: a leaked one exposes what the holder could already search and can
destroy nothing.

The chat agent uses the same toolkit through `app/agents/`, and the final answer
is checked against the sources the turn actually served before it is emitted.

## Authentication and security

- Dashboard users authenticate with an HS256 JWT (60 minutes), renewed by a
  rotating refresh token (`RETRIV_REFRESH_TOKEN_DAYS`, 30 by default). Only the
  SHA-256 hash of a refresh token is stored; reusing a revoked one revokes the
  whole chain.
- The JWT carries `auth_version`. A password change bumps it, revoking every
  outstanding token on the next request.
- MCP clients use an `rk_...` API key, stored as a SHA-256 hash with a display
  prefix. A key reaches only `/mcp` and the one document-download route.
- `admin` is a platform role and grants no workspace document access. Workspace
  access comes from `workspace_memberships` (`owner`, `editor`, `viewer`).
- Uploaded files are scanned before storage; encrypted and macro-enabled
  documents are rejected.

The first administrator is created in the browser when none exists
(`POST /v1/setup/admin`, gated by `system_state.admin_created_at`). Set
`RETRIV_ALLOW_WEB_SETUP=false` to disable the form and seed an admin directly.

## Data model

`documents` is one canonical row per content hash; `document_workspaces` is the
link table that decides who can see it, with a per-workspace filename and
`deleted_at`. `processing_runs` holds the lease and status, and produces either
`document_chunks` (PDF/DOCX/PPTX) or `document_rows` (CSV/XLSX/JSON), never both.
`chunk_embeddings` is the ledger that ties a chunk to its embedding profile.
`documents.status` does not exist; it is derived from the active run.

## Development

```bash
make check     # pytest, ruff, mypy
```

`tests/test_postgres_integration.py` covers what SQLite cannot show (concurrent
identical uploads racing a unique constraint, foreign-key ordering, RLS against a
real `retriv_reader`, the full row path). It skips unless `TEST_POSTGRES_URL` is
set; `make test-postgres` provisions a scratch database for it.
