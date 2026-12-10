# Retriv application internals

This document explains what is inside `app/`: the HTTP API, the document model,
the processing pipeline it drives, retrieval, the MCP surface, authentication,
and object storage. For the high-level overview, quickstart, and the shape of
the whole repository, read the [root README](../README.md).

## What `app/` owns

`app/` is the only long-running API process. It owns:

- authentication and workspace authorization;
- document upload, deduplication, linking, listing and deletion;
- the processing queue and its status routes;
- retrieval over PostgreSQL, with the vectors in pgvector;
- the MCP server mounted at `/mcp`;
- the optional Telegram front end for the chat agent;
- the admin API for users, workspaces and workspace members.

The heavy extraction work is deliberately not here. A separate `worker/`
process claims runs from PostgreSQL, extracts documents in a sandboxed
subprocess, embeds chunks, and writes vectors into PostgreSQL. Keeping that out of
this process is what keeps the API image small and a hostile PDF away from
the request path.

## Package map

| Package | Responsibility |
|---|---|
| `app/api/` | FastAPI dependencies and request/response schemas |
| `app/core/` | settings, errors, logging and shared primitives |
| `app/db/` | SQLAlchemy models, session factory, database contracts |
| `app/documents/` | upload validation, staging, ingest, dedup, delete acceptance |
| `app/embeddings/` | embedding client and the pgvector text-form helper |
| `app/extraction/` | markdown extraction (PDF, DOCX, OCR), chunking, table and picture handling |
| `app/http/` | HTTP middleware such as upload body limits |
| `app/infrastructure/` | S3/R2 object storage and ClamAV scanning |
| `app/mcp/` | MCP tools, request authentication and tool-facing documents |
| `app/processing/` | processing-run queue, worker loop and pipeline stages |
| `app/retrieval/` | scoped vector search, section completion, navigation, SQL rows |
| `app/routes/` | `/v1` HTTP routes |
| `app/security/` | JWT auth, refresh tokens, API keys, workspace permissions, bootstrap admin |
| `app/telegram/` | optional long-polling Telegram front end for the chat agent |
| `app/vision/` | multimodal client for describing document pictures |

## Request surfaces

There are two external request surfaces, both served by the same FastAPI app:

- **`/v1`** is the dashboard API. It uses a short-lived JWT and covers auth,
  workspaces, uploads, downloads, processing status and admin operations.
- **`/mcp`** is the agent surface. It uses a long-lived `rk_...` API key and
  exposes read-only tools: document lookup, context search, in-order reading,
  row queries and download address minting.

Neither surface trusts a workspace id supplied by the caller to widen access.
The caller's live workspace memberships are the scope.

## Contents

- [Process and packages](#package-map)
- [HTTP and MCP surfaces](#request-surfaces)
- [Document lifecycle](#how-a-document-becomes-searchable)
- [Retrieval](#asking-a-question-over-mcp)
- [Deletion](#deleting-a-document)
- [Authentication and security](#authentication-and-revocation)
- [The first admin](#the-first-admin)
- [Data model](#the-shape-of-the-data)
- [Development](#development)

## Why one application

It used to be three services with their own databases, talking over HTTP. That bought a
lot of machinery for no benefit: a shared token, an HMAC-signed webhook, a transactional
outbox, an event inbox, an RS256 scope keypair, and a read-only database role — all to let
one process call another on the same host. Roughly sixteen environment variables whose
only job was to prove the caller was who it said it was.

The answer path is still scoped. A question is answered only from workspaces the caller
has `search_context` on, and the retriever serves only rows the active run and the
every PostgreSQL row. What changed is that the scope is now a function argument derived
from the caller's own memberships, rather than a token that had to be signed and
verified.

The worker stays a separate process for a concrete reason: the extraction stack needs
about 0.7-1.0 GB resident per document, a 4 GiB address-space cap on the parser
(`RETRIV_PARSER_MEMORY_LIMIT_BYTES`), and a sandboxed subprocess per document. Keeping
that in its own container is what keeps the API image around 250 MB and keeps a hostile
PDF away from the request path.

That subprocess is CPU-hungry rather than memory-hungry: one parse of a 410-page filing
already saturates four cores (CPU-seconds run about 3.9x wall-clock, from BLAS and ONNX
threading). Measured with `scripts/benchmark_extraction.py`, throughput is 1.6-2.0
pages/s per parser and stays flat at two and three parallel parsers on a 4-cpu
container -- so concurrent parsers trade memory for latency, not for throughput.

Throughput comes from scaling the worker service instead, because each container
brings its own CPU share: three worker containers with one PDF each finished 956
pages in 225 seconds (4.25 pages/s, 2.57x the serial rate) at roughly 1.1 GB per
container. Two containers claiming from the same queue was verified live and held
two distinct leases at once -- `FOR UPDATE SKIP LOCKED` keeps them apart, so
`docker compose up -d --scale worker=N` is a valid way to add capacity.

## Scope

- JWT access tokens valid for 60 minutes, renewed by a rotating refresh token valid for
  `RETRIV_REFRESH_TOKEN_DAYS` (30 by default). Every use mints a replacement and revokes the
  presented token; presenting a revoked token revokes the whole chain, because a token that was
  already spent can only reappear if a copy of it leaked. Only the SHA-256 hash is stored.
- The first admin is created in the browser when no admin exists; later users by a
  platform admin.
- `admin` is a platform role for the dashboard and grants no workspace data access.
- Workspace access lives in a membership table with role `owner`, `editor`, or `viewer`.
- Every authenticated user can see the workspace catalogue; document data requires a
  matching membership.
- Identical bytes are one canonical document no matter which workspace uploads them. A
  second workspace gets a link, not a second object, chunk set, or vector set.
- Uploads default to 100 MiB, 1,000 pages (or 1,000 slides for a deck); encrypted and
  macro-enabled documents are rejected, and ClamAV scans before anything is stored.
- `PDF`, `DOCX` and `PPTX` are chunked and embedded. `CSV`, `XLSX` and
  `retriv-json` files are stored as rows and queried with SQL; none is embedded.
- A document's status is derived from its active processing run. There is no status
  column, so the document and the pipeline cannot disagree.

## Prerequisites

- Docker Engine and Docker Compose v2.
- `uv` for local test/lint, or Python 3.12+.
- An OpenAI-compatible embedding server on `127.0.0.1:1234` that is reachable from the
  worker container.
- An OpenAI-compatible endpoint for a multimodal model, to describe the pictures in a
  document. Without one, set `RETRIV_IMAGE_PROCESSING_ENABLED=false` and the pictures
  are simply not described.
- An S3-compatible object storage account with two buckets already created: one for raw
  documents and one for extracted artifacts. This deployment targets Cloudflare R2, but
  any S3-compatible provider works.
- About 4 GiB of RAM for ClamAV on first startup.

## Running locally

```bash
cp .env.example .env
```

Fill in every `CHANGE ME`; the generated ones are `openssl rand -hex 32`. The object
store comes first: create both buckets and the two scoped tokens described below, then
fill in the endpoint and keys. Uploads, indexing, and retrieval work once those and the
stack are up. The other exception is the vision endpoint, which is where the pictures in
a document are described — point it at a gateway that speaks the OpenAI chat API, or
switch the stage off with `RETRIV_IMAGE_PROCESSING_ENABLED=false`.

```bash
make worker    # build and start the worker image
make migrate   # start infrastructure and apply the schema
make api       # run the API on :9000
```

The first worker build takes a while: the OCR models are downloaded into it at
build time. `make api` reuses that image; after changing worker or shared
`app/` code, run `make worker` or `make run-build` first.

The dashboard is a separate npm project:

```bash
cd web && npm ci && npm run dev
```

It is at `http://127.0.0.1:9500`.

ClamAV's first start downloads its signature database and can take a few minutes.
PostgreSQL, and ClamAV publish on loopback only.

## Object storage

The API writes raw uploads, the worker reads them and writes extracted artifacts. Both
buckets must exist before the stack starts; the application never creates them.

| Provider | Endpoint | Region | Addressing | Credentials |
|---|---|---|---|---|
| Cloudflare R2 | `https://<account_id>.r2.cloudflarestorage.com` | `auto` | `path` | two bucket-scoped `Object Read & Write` tokens |
| AWS S3 | leave empty | the bucket's region | `auto` or `virtual` | an IAM user access key/secret |
| Other S3-compatible | provider endpoint | provider region | provider-dependent | access key/secret |

For R2, create the buckets in the dashboard or with Wrangler, then create one Account API
token with `Object Read & Write` on **both** buckets:

- The same key pair serves the API (which writes raw documents) and the worker (which
  reads them and writes extracted artifacts). R2 tokens are bucket-scoped and cannot
  express prefix-level policies, so one read-write token over both buckets is the
  practical arrangement.
- The buckets are still separate — `raw-documents` holds the uploads untouched,
  `context-documents` holds per-run artifacts — so a deleted or rebuilt artifact never
  touches the source file.

`RETRIV_S3_ACCESS_KEY` and `RETRIV_S3_SECRET_KEY` are the one identity both processes
use. Both buckets share the same endpoint, so there is no separate container-only
endpoint setting.

## Data

The local stack's state is in Docker named volumes under the `retriv-api` project:

- `retriv-api_postgres_data`
- `retriv-api_clamav_data`

Nothing is bind-mounted. `docker compose down` keeps the data; `docker compose down -v`
deletes all of it.

## Asking a question over MCP

Retrieval is served as MCP tools at `/mcp` (streamable HTTP, mounted in the same
FastAPI app). A client -- Claude Code, Codex, or anything that speaks the protocol --
keeps `Authorization: Bearer rk_...` on every request. The key identifies a user; the
workspaces it can see are derived live from that user's memberships, so demoting or
removing the user narrows the next call rather than the next login.

![MCP and Chat Agent call routes](../docs/images/mcp-vs-chat-routes.png)

Both entry points converge on the same `AgentToolKit` and `McpRuntime`. The left lane
is an external MCP client: the ASGI gate authenticates the API key before a session is
allocated, and every tool re-authenticates from its own request, so a revoked key stops
working on the next call. The right lane is the in-browser agent: the JWT resolves the
user once per request, then `run_agent` drives the model loop and executes tool calls
through the same toolkit. Dashed arrows are response paths. An editable copy lives in
[Excalidraw](https://excalidraw.com/#json=B1bizafSKgFjM3RAjQJsf,kwYcBF1nFTCYJLfNpE38jA).

The tools are `list_workspaces`, `find_documents`, `search_context`,
`search_text`, `read_document`, `get_document_outline`, `describe_document`,
`list_queryable_files`, `query_rows`, `get_document_link`, `list_images` and
`get_image`. `query_rows` is registered only when `RETRIV_SQL_DATABASE_URL` is
set: an absent tool is something a model stops trying, whereas a tool that
always answers "not enabled" is one it keeps retrying.

Nothing here writes. Upload, status and deletion live in the HTTP API and the dashboard,
because they are decisions a person takes rather than ones a model should reach for
unprompted. An API key is therefore read-only: a leaked one exposes documents the holder
could already search, and can destroy nothing.

Tool selection is measured separately from retrieval. `scripts/eval_tool_selection.py`
sends `evals/tool_selection.jsonl` through the same model, system prompt and tool
specs the Chat Agent uses, and reports two numbers per run: the first-call accuracy
and the coverage -- whether the expected tool appears by the end of the turn. Prompts
marked `two_turn` feed a canned tool result and take a second turn, because a document
tool cannot be chosen before an id exists; without that, a cautious two-step plan
scores as a miss. It executes no real tool, so a result is about the catalogue rather
than the corpus. Run it before adding tools and after rewriting descriptions; a merged
or renamed variant belongs in `build_toolset` so an A/B run differs in one dimension.

The final answer is checked against the evidence the turn actually served. Tools
return a `ToolOutcome` carrying the text the model sees and the sources that text
cites; the harness numbers those sources across the whole turn and, before emitting
`final`, verifies that every `[n]` in the answer names one of them. An answer that
cites a source the turn never served, or that makes a content claim after no tool
ran, is replaced with a refusal -- the event carries `replaced` and the reason, and
the browser swaps the already-streamed text for it. Meta messages (greetings,
thanks, "what can you do") are the only answers allowed without a tool.

A turn has two possible doors into the documents. `search_context` retrieves prose by
meaning; `query_rows` runs SQL over tabular rows. The client's model picks, which is
why `list_queryable_files` exists and why a rejected row query hands the catalogue back.
Reading a document in order rather than by relevance is a third move,
`read_document`, and it is described below.

`find_documents` is the door in rather than the way out: it maps a name to a
document_id. Without it a model can only learn an id from a search result or the row
catalogue, so naming a file in a question is not something it can act on. It reports
each match's status, because `ready` is the difference between a document that answers
a question and one that returns nothing yet, and each match's size and workspace,
because **filenames are not unique** and one document can be linked to several
workspaces with a different name in each. Content is deduplicated globally; the
workspace and filename on a result come from the link that made it visible.

`get_document_link` is the way out to the file itself, and it is worth understanding what
it deliberately does not do: it returns addresses and metadata, never the bytes. A tool
result is what lands in the model's context, so a 566 KB PDF delivered as a result is
roughly 189k tokens of base64 in the prompt. Instead it returns two ways to fetch the
file:

| Field | Points at | Needs a header | Permission re-checked |
|---|---|---|---|
| `link` | the object store, signed | no | once, when minted |
| `url` | this API's `/download` route | yes, the same API key | on every request |

`link` is a SigV4 presigned GET, valid for `mcp_download_link_ttl_seconds` (default 300,
capped at an hour). It needs no credential at all, which is what makes it usable as a
plain click, and it points straight at the configured S3-compatible endpoint -- the
request never touches this process again. The cost is that it is a bearer credential
which **cannot be revoked before it expires**, so the `download` permission is checked
once when it is minted and the window is kept short on purpose. `url` is the conservative
alternative: slower (bytes stream through the API) but revocable, and it works anywhere
the API is reachable.

Because `link` names the object store directly, whoever receives it must be able to
reach that endpoint. For R2 that is
`https://<account_id>.r2.cloudflarestorage.com`, which is public TLS already. The cost is
that the bucket is now reachable from wherever the agent runs, so the link's TTL is the
only bound on a leaked address.

The secret key never appears in a signed URL -- only the access key ID does, which is an
identifier rather than a credential, and the token's bucket scope is what actually
bounds it.

```mermaid
sequenceDiagram
    autonumber
    actor U as Operator
    participant C as MCP client
    participant A as app (/mcp)
    participant E as LM Studio
    participant DB as PostgreSQL
    participant M as S3-compatible storage

    U->>C: what does the procurement manual say?
    C->>A: POST /mcp, Authorization: Bearer rk_...
    A->>A: key hash -> user, refuse if revoked
    A->>DB: memberships holding search_context -> workspace_ids
    C->>A: tools/call find_documents(pattern)
    A->>DB: filename match, status, size, workspace
    A-->>C: matching documents and their document_ids
    C->>A: tools/call search_context(query)
    A->>E: embed the query
    E-->>A: vector
    A->>DB: one scoped pgvector search, validated by its join
    A->>DB: complete each named section, same re-validation
    A-->>C: labelled sources, one citation each
    Note over A,C: or read_document, to read in order from an ordinal
    Note over C,A: or list_queryable_files, then query_rows(sql)
    A->>DB: allowlist, read-only, retriv_reader, RLS
    DB-->>A: rows, or values for an aggregate
    A-->>C: the evidence, or "no relevant sources"
    Note over C,A: or get_document_link, which returns two addresses
    A->>DB: membership holding download, checked once
    A-->>C: link (signed, short-lived) and url (this API)
    C->>M: GET the signed link, no header
    M-->>C: the original bytes
```

Four things keep this honest:

1. **The scope is derived from the caller's own membership table**, not from a
   client-supplied list. Naming a `workspace_id` can only narrow the set the key
   already had; it cannot widen it, and the refusal is the same for "not yours" and
   "does not exist".
2. **`search_context` cannot widen the scope.** Its `workspace_id` and
   `document_id` arguments only narrow the set the key already had, and
   `limit`/`min_score` tune the page and the relevance floor, not who the
   caller is.
3. **The vector search is validated by construction**: its join only returns a
   chunk whose document is live, whose run is the document's active one, whose
   embedding is indexed under the current profile, and whose content hash matches.
   A vector whose chunk is gone, stale, or from a superseded run never reaches the
   client.
4. **`RowQuery` re-checks the result on the way out.** Every row it returns must carry
   the one `document_id` the statement was written against; a result spanning two files
   is refused rather than rendered.

The key is checked twice on purpose. The endpoint middleware answers "is this a live
credential?" before a byte of the JSON-RPC body is read, and every tool re-derives the
caller from its own request headers, because tool handlers run in the session manager's
task group rather than in the HTTP request that carried them. Revoking a key therefore
takes effect on the next call, not at the end of a session.

### How a heading gets its content back

The extractor chunks a document by its own structure, not by a fixed window: a section
that fits becomes one chunk, a longer one splits, and every chunk carries the full
ancestor heading path (`section_path`) both as a column and prepended to its text.
Retrieval is where that structure is spent.

A heading is short and topically concentrated, so against a vague query it outscores the
prose it introduces. On a 57-page regulation, "Article 16: General framework" matched at
0.81 while Regulation 16.01-16.06 did not appear at all, and the agent reported the
article's content as absent from a document that contained it.

The repair is not to return the next few chunks in reading order -- the content is
rarely adjacent. When the extractor meets a heading followed by numbered sub-provisions, it
files the prose under paths that *end* in the sub-number, so the heading's own key is
held by a single short chunk and the substance sits at deeper keys. So a search completes
each section it names: the anchor's own chunks, then its sub-sections, capped at
`section_expand_chunks` per section and `max_context_sources` in total.

Two details are load-bearing:

- **`max_context_sources` must exceed `max_context_chunks`.** `limit` bounds similarity
  matches; the budget bounds the total. Without a budget the cap collapses onto `limit`,
  and a search that filled its quota has nowhere to put a completion -- which is exactly
  the case completion exists to serve. Every baseline recorded before this was corrected
  reports `expansion_only_hits: 0`, because the feature was unreachable.
- **Subtree matching is on the key, not on the heading text.** `section_key` is the JSON
  text of `section_path`, so a closing bracket followed by a comma marks a descendant
  exactly: the subtree of `Pasal 16` cannot swallow `Pasal 160`. PostgreSQL cannot slice
  `jsonb` (`jsonb subscript does not support slices`) and the jsonpath spelling
  `$[0] == "..."` matches far more than the prefix it names, which is why the key is a
  column in its own right, indexed with `text_pattern_ops`.

Completed rows are not backed by a vector match, so every guarantee in
`VALIDATE_CHUNKS` is repeated for them: workspace scope, non-deleted document, active
processing run, indexed embedding, and a recomputed `content_hash`.

### Reading a document in order

Completion repairs a search that lands on a heading. It does not answer the next question,
which is what the text *around* a passage says. That is the other axis, and it is the one
a vector search structurally cannot serve: nothing in an embedding knows what follows
anything. `ordinal` is a chunk's position in reading order within one processing run, so a
window over it is a contiguous slice -- the text after a hit, the rest of a section, or a
document read through from the top.

| | Axis | Answers |
|---|---|---|
| `search_context` | embedding, semantic | "what is this about?" |
| `search_text` | literal + BM25 fallback | "where does it say INV-2024-001?" / "where are the net revenue terms?" |
| `get_document_outline` | `section_key`, hierarchical | "where does Bab 3 start?" |
| `read_document` | `ordinal`, positional | "what comes after this chunk?" |

They compose, and the bridge between them is a number: every source label carries the
`ordinal` it sits at, so a search hit hands the reader exactly the argument
`read_document` needs. A hit that is only a title is also marked `kind=heading`, and the
search reply says so explicitly -- otherwise the reader takes a bare heading as evidence
that the document is silent on the subject, which is the exact misreading completion
exists to prevent.

The hint is conditional on a heading actually being in the results. Shown on every search
it would be background noise within two calls, and a reader taught to ignore it cannot be
taught anything by the version that matters.

The window is bounded by `navigation_token_budget`, not by a chunk count. Chunk sizes in
this corpus run from 5 tokens for a bare heading to the 700-token ceiling, so any fixed
count is either wasteful on a short-headed document or explosive on a dense one; 8,000
tokens is about 80 chunks of the regulations and about a dozen of a dense annual report.
The reply always states how many chunks the document has and where to resume, so a
truncated window cannot be mistaken for the whole document. A single chunk over budget is
still returned, because trimming it would return nothing and every retry from the same
`start_ordinal` would trim it again -- a window that can never advance.

Row-stored files (CSV, workbooks and JSON data) are refused here rather than handled:
their content is stored as rows, not chunks, so the failure names
`list_queryable_files` and `query_rows` instead of reading as a fault.

### Asking a spreadsheet question

`query_rows` is a different door into the data, and it is worth being precise about what
protects it. The statement is written by the model, so it is not the argument validation
that keeps it in bounds — four layers below it do:

```mermaid
flowchart TD
    Q["model writes a statement"] --> A["table allowlist<br/>document_rows, documents"]
    A --> B["read-only transaction,<br/>statement_timeout"]
    B --> C["retriv_reader role:<br/>SELECT only, no BYPASSRLS"]
    C --> D["RLS policy derives the<br/>workspace from the role, not the SQL"]
    D --> R["rows returned"]

    style A stroke-dasharray:4
    style D stroke-width:2px
```

The dashed layer is the weakest one and is not what isolates anything. Deleting the
allowlist would not let the model read a table it lacks a grant on; the model cannot
issue `SET`, cannot open a transaction, and cannot write. What the allowlist does remove
is a table that is *granted* but should not be *mentioned* — `processing_runs` carries
`lease_token` and `last_error`, so the wrapper reads it to learn a file's columns while
the model cannot name it at all.

`verify_reader()` refuses to run if the configured role turns out to be `SUPERUSER` or to
hold `BYPASSRLS`, which would make every layer above irrelevant.

### Where the reader role comes from

`FORCE ROW LEVEL SECURITY` is on all three tables and `verify_reader()` refuses a role that
could ignore it. The role itself is created by `postgres-init`, a one-shot compose service that runs on
`docker compose up`:

```mermaid
flowchart LR
    U["docker compose up"] --> PI["postgres-init<br/>retriv_reader + grants"]
    PI --> R["role created,<br/>NOSUPERUSER NOBYPASSRLS"]
    R --> G["GRANT SELECT on<br/>document_rows, documents,<br/>processing_runs"]
```

This was a documented manual `CREATE ROLE` once, and that turned out to be the worst
possible place for it. The baseline migration grants to the role **only if it already
exists** — a password must never land in a migration, so a GRANT against a role that was
never created aborts the whole upgrade. Skipping the manual step therefore produced a
deployment that migrated cleanly, was configured cleanly, and then refused to start, with
nothing in the output naming the step that was missed.

The script is idempotent and applies the grants itself rather than relying on migration
order, so both directions work: a fresh volume gets its tables from `alembic` and its
grants from the script, an existing volume gets both repaired. It also re-asserts
`NOSUPERUSER NOBYPASSRLS` and resets the password on every run, so rotating the secret in
`.env` takes effect on the next `compose up`, and a role promoted by hand is demoted rather
than quietly keeping privileges the policies do not constrain.

`make sql-role` runs just this step. It is the recovery path for a dropped role, and it is
also wired into `make api`, which otherwise does not go through `infra` and would leave a
developer on a fresh clone with a failure whose cause is a service they never named.

Point `RETRIV_SQL_DATABASE_URL` at that role, not at the application DSN: the tool works
against a full-privilege connection, but then nothing above is doing any work. Leaving it
unset is the safe default — the tool is never registered and the model cannot reach a
table, while the catalogue still lists the files through the app's own session, including
paging and filename search, so it can tell the user the data exists but is not queryable.

The password exists twice by necessity — the script creates the role with
`RETRIV_SQL_READER_PASSWORD`, and asyncpg authenticates with the copy inside the DSN — and
nothing interpolates between them. The settings layer compares the two at startup, because
the alternative is a deployment that fails in `verify_reader()` with a message blaming the
DSN rather than the value that actually disagrees with it.

```bash
make sql-role   # create or repair the role and its grants
```

Two rules keep a query from silently answering a question about the wrong file. A query
must mention a `document_id` literal, and rows returning more than one `document_id` are
rejected. Aggregates return no rows, so they are exempt from the second check and the
literal check is the only guard — a query using `ANY(array[...])` over two ids would
slip past it. That gap is real and still open; a fix would parse the id out of the
statement rather than searching its text.

JSON payloads use the same store and the same `query_rows` guard. A declared
table becomes a `sheet`, and values keep their native JSON types; use
`data->'field'` for JSONB and cast `data->>'field'` before numeric comparison.
The envelope is documented in
[`docs/json-data-protocol.md`](../docs/json-data-protocol.md).

### How a row answer is cited

An aggregate has no row to point at, so it cannot be cited the way a quoted line is.
`query_rows` reports it as values and says so outright -- "these values are computed from
the rows, so there is no single row to cite" -- so a count is never dressed up as a
quotation. Row results are the opposite: each row becomes one source, and two files
still yield two sources, because they are different evidence.

A source is located by page if it has one and by nothing if it does not. Every row
source carries `page_number=unknown`, for the plain reason that a row has no page and
inventing one would make a citation point at the wrong place.

## How a document becomes searchable

```mermaid
sequenceDiagram
    autonumber
    actor U as User
    participant W as Dashboard
    participant A as app (FastAPI)
    participant C as ClamAV
    participant M as S3-compatible storage
    participant DB as PostgreSQL
    participant K as worker
    participant L as LM Studio
    participant V as vision model

    U->>W: choose a PDF, DOCX, CSV or JSON
    W->>A: POST /v1/workspaces/{id}/documents
    A->>A: stage to a temp file, hash it
    A->>C: scan the temp file
    alt malware found
        C-->>A: infected
        A-->>W: 422 malware_detected
    end
    A->>A: validate media type, pages, macros
    A->>DB: SELECT the canonical document by sha256
    alt canonical exists and this workspace has no link
        DB-->>A: document
        A->>DB: INSERT document_workspaces
        A-->>W: 200 with duplicate=true
        Note over A,DB: no object, chunk or vector is created again
    else canonical does not exist
        A->>M: PUT raw-documents/workspaces/{ws}/objects/{sha}/{id}
        A->>DB: BEGIN
        A->>DB: INSERT documents and document_workspaces
        A->>DB: INSERT processing_runs (status=queued)
        A->>DB: COMMIT
        A-->>W: 202 Accepted
        W-->>U: "processing"
    end

    loop every 2s
        K->>DB: SELECT ... WHERE status IN (queued, retry_wait) FOR UPDATE SKIP LOCKED
    end
    K->>K: claim the run, set lease_until and lease_token
    K->>M: GET the raw object
    alt PDF or DOCX
        K->>K: native markdown extraction in a sandboxed subprocess
        opt the document has pictures
            loop a few at a time
                K->>V: POST /chat/completions with the picture
                V-->>K: a description of the picture
            end
            K->>K: fold each description into the chunk that held its picture
        end
        K->>M: PUT the artifact and its manifest
        K->>DB: INSERT document_chunks
        loop in batches
            K->>L: POST /embeddings
            L-->>K: vectors
            K->>Q: upsert points, each payload carrying workspace_ids and its run
        end
    else CSV, XLSX or JSON
        K->>K: parse the CSV, each JSON table, or each workbook sheet
        loop in batches of 1000
            K->>DB: INSERT document_rows (data as JSONB)
        end
        Note over K,DB: no chunks, no embeddings
    end
    K->>DB: BEGIN, delete rows from superseded runs, then set<br/>status=ready and document.active_processing_run_id = run
    K->>DB: COMMIT
```

CSV, workbook and JSON data take the rows path, not the chunk path. They are
tabular data the model will aggregate rather than prose it will quote, so they are
stored as JSONB and queried with SQL. Nothing is embedded, which is why the run
reports `row_count = 320` rather than a chunk count. JSON must follow the
[`retriv-json` v1 protocol](../docs/json-data-protocol.md); its tables and columns
are declared, not inferred.

The search reads the caller's scope from `document_workspaces` at query time: the
vector statement's join only serves chunks whose document has a live link to one of
the caller's workspaces. Adding or removing a link is just that row changing; nothing
is re-chunked, re-embedded, or rewritten, because there is no derived payload to fall
behind.

Vectors live in PostgreSQL (`chunk_embeddings.embedding`, a pgvector
`vector(2000)` column with an HNSW cosine index, part of the baseline schema).

A document cannot exist without a way to be processed: the row and the run commit
together or not at all. There is no outbox and no retry-on-replay, because there is no
network hop where an event could be lost.

The run is not a signal — the worker **polls** every 2 seconds. `LISTEN`/`NOTIFY` was
rejected on purpose: the payload limit is 8 KB, the notification is delivered at commit
and is lost forever with no reader, so you would end up running both mechanisms anyway.

### The run state machine

```mermaid
stateDiagram-v2
    [*] --> queued: upload commits
    queued --> fetching: worker claims it
    queued --> unsupported_format: media type has no text to read
    fetching --> extracting
    extracting --> row_storing: media type is CSV, XLSX or JSON
    extracting --> describing: the document has pictures
    extracting --> storing_artifact: PDF or DOCX
    describing --> storing_artifact: every picture described
    row_storing --> ready: rows committed
    storing_artifact --> chunking
    chunking --> embedding
    embedding --> ready: all vectors upserted
    queued --> cancelled: document deleted first
    fetching --> retry_wait: transient failure
    extracting --> retry_wait: transient failure
    describing --> retry_wait: the model did not answer
    row_storing --> retry_wait: transient failure
    storing_artifact --> retry_wait: transient failure
    chunking --> retry_wait: transient failure
    embedding --> retry_wait: embedding service unavailable
    retry_wait --> fetching: available_at reached
    retry_wait --> failed: attempts exhausted
    fetching --> failed: permanent failure
    extracting --> failed: permanent failure
    describing --> failed: the model refused the request
    queued --> ready: DELETE run
    ready --> [*]
    failed --> [*]
    cancelled --> [*]
    unsupported_format --> [*]
```

A lease is held for 30 minutes and heartbeated every third of that. A run whose lease
expired is reclaimed by the next worker, which is what makes a worker crash recoverable
without a coordinator. Transient failures back off exponentially, capped at 300s.

### The pictures in a document

A PDF can carry information that no text layer holds. A chart's values, a diagram's
arrows, a photograph's subject: they are pixels, and the parser sees them as pixels.
A question about what a chart says has nothing in the document to match against, and
the answer is that the document does not say it — which is not true.

So the pictures are described, and the description is put where the picture was.

The extractor lifts every raster figure the PDF embeds, crops it from the page, and
skips what cannot be a figure: a region covering the whole page is a scan, not a
picture, and becomes an OCR page instead. Each picture is written into its chunk as a
marker naming it.

A scanned page is the opposite problem: everything on it is pixels, so there is no
bbox to lift. A layout model (PP-DocLayout, ONNX, baked into the worker image) reads
the render and says what each region is — figure, chart, table, header, caption — so
the figures are cropped at the resolution OCR read the page at and described like any
other picture, and a page of text alone costs no vision call at all. On 32 pages of
three annual reports it found 12 of 13 figures and fired on no text page; the one it
missed was a two-inch diagram inside a text column. The marker is what lets the description land on the line the picture
was on, in the section the picture was in, between the sentences that talk about it:

```
3.2 Financial Performance
The chart shows net revenue by segment for fiscal 2015.
[Image description: A bar chart with three vertical bars. 2013: 1,234. 2014: 1,456. 2015: 1,789.]
Figure 1: Net revenue by segment (in millions).
Revenue grew across all three reported segments during the year.
```

That chunk is then embedded by the same text embedding model as everything else, so a
question about the chart's numbers finds the paragraph that talks about the chart.

The model is a multimodal one behind an OpenAI-compatible API (`RETRIV_VLM_BASE_URL`,
`RETRIV_VLM_API_KEY`, `RETRIV_VLM_MODEL`). The picture is sent as a `data:` URL, so
it goes nowhere except to the model that is going to describe it. The response's
model id is checked against the one that was asked for: a gateway that answers with
a different model has not done what was asked, and the answer is refused rather than
indexed.

**The stage fails the run rather than skipping the pictures.** A document indexed
without its figures is a document that looks complete and is not, and nothing
downstream can tell the difference. A timeout or a rate limit is retried, within the
budget `RETRIV_MODEL_WAIT_*` sets; a key the endpoint refuses fails the run outright,
because retrying that only delays the report that the deployment is misconfigured.

**The model is allowed to think.** `RETRIV_VLM_MAX_TOKENS` is a ceiling on the
model's whole answer, reasoning included — not a limit on how long it may think. A
reasoning model stops on its own well below a generous ceiling (the busiest chart in
the 10-K spent about 2,200 tokens thinking before it wrote a word). The ceiling only
matters when it is set *below* what the model wanted, because then the endpoint cuts
it off mid-thought and hands back nothing. In that case the budget goes up and the
same picture is asked again, up to `RETRIV_VLM_MAX_TOKENS_CEILING` — the model was
not finished describing the picture, it was cut off, and the picture is not failed
over a question of budget. The gateway's `reasoning_effort` is left alone: thinking
less would make the descriptions worse, which is the opposite of the point.

Three settings decide what is worth describing:

| setting | what it does |
|---|---|
| `RETRIV_IMAGE_PROCESSING_ENABLED` | off means the parser is not even asked to render pictures, and the document is indexed exactly as it was before this stage existed |
| `RETRIV_IMAGE_MIN_PIXELS` | pictures whose rendered area is below this are dropped: at that size they are logos, rules and ornaments |
| `RETRIV_VLM_MAX_IMAGES_PER_DOCUMENT` | how many pictures of one document may cost an API call; 0 means no cap |

The pictures are described in the worker, never in the extraction sandbox. The sandbox
is a resource-limited jail for a hostile parser: it gets an allowlisted environment and
no reason to hold an API key. It is not a network namespace, so any network access the
parser libraries make still reaches the host; the tiktoken cache is the known one.

## Deleting a document

The ordering is the whole point.

```mermaid
sequenceDiagram
    autonumber
    actor U as User
    participant A as app
    participant M as S3-compatible storage
    participant DB as PostgreSQL
    participant K as worker

    U->>A: DELETE /v1/workspaces/{id}/documents/{id}
    A->>DB: SELECT link and document FOR UPDATE
    A->>DB: UPDATE document_workspaces SET deleted_at
    alt other links remain
        A-->>U: 204 No Content
        Note over A,DB: the document, object and vectors stay alive
    else this was the last link
        A->>DB: UPDATE documents SET deleted_at
        A->>DB: CANCEL any in-flight extract run
        A->>DB: INSERT processing_runs (job_kind=delete, status=queued)
        A->>DB: COMMIT
        A->>M: DELETE the raw object
        A-->>U: 204 No Content
        K->>Q: delete every point for the document
        K->>M: delete the artifact prefix
        K->>DB: DELETE the document row
        Note right of DB: cascades to links, chunks and the embedding ledger
    end
```

The vectors live in `chunk_embeddings`, which cascades away with the document.
Deleting the row first would orphan every vector the document ever produced, with no
record of where to find them. So the row outlives the request and dies last.

While the last-link cleanup is in flight the global `sha256` unique constraint still
holds the row, which is why an identical re-upload is refused rather than silently
creating a duplicate. An upload to a workspace whose link is deleted but whose canonical
document is still linked elsewhere simply reactivates that link.

## Authentication and revocation

```mermaid
sequenceDiagram
    autonumber
    actor U as User
    participant W as Dashboard
    participant A as app
    participant DB as PostgreSQL

    U->>W: username and password
    W->>A: POST /v1/auth/token
    A->>DB: SELECT the user row
    A->>A: verify the Argon2 hash
    A-->>W: HS256 JWT carrying sub, role, auth_version, exp

    W->>A: any request with the bearer token
    A->>A: verify the signature, issuer, audience, expiry
    A->>DB: SELECT the user row again
    A->>A: is_active, and auth_version still matches the claim
    alt the row is gone, disabled, or the version moved
        A-->>W: 401
    end
    A-->>W: the request proceeds
```

`auth_version` is the reason a password reset takes effect immediately rather than at token
expiry: the claim is compared against the row on every request, so bumping the counter
invalidates every outstanding token at once. The
`admin` platform role is orthogonal to workspace roles and grants no data access.

API keys are a second, longer-lived credential for the same user. One is created from the
dashboard, shown in plaintext exactly once, and stored as a SHA-256 hash alongside a short
display prefix -- nothing on disk can be turned back into a usable key. No scope is stored
on the key: the workspaces it reaches are read from the owning user's memberships on every
request, so demoting the user, disabling them, or revoking the key each narrow the next
tool call on their own.

A key reaches exactly two things: `/mcp`, and the one HTTP route `get_document_link`
points at -- `GET /v1/workspaces/{id}/documents/{id}/download`, which is why that route
accepts a key where every other route still requires the dashboard's JWT. It exists so an
agent can fetch the bytes a tool pointed it at without the file passing through the model.
That is the entire blast radius: an agent key can read and download, and reaches no write
endpoint, no other user's data, and nothing outside the holder's workspaces.

The signed `link` the tool hands out is a third thing a holder of a document's address can
do, and it is deliberately weaker than the key: it names one object, cannot be narrowed,
and dies on its own. Revoking the key does not revoke a link already issued, which is
the one guarantee an operator cannot have here.

## The first admin

A fresh deployment has no users and no self-registration. The login screen asks
`GET /v1/setup/status`; when no administrator exists, it replaces the sign-in form
with a one-time create-administrator form. `POST /v1/setup/admin` creates the user
with role `admin` and returns a session.

`system_state.admin_created_at` is the setup gate. The first successful creation
sets it, and later requests return `409 setup_already_completed`. Deleting the
administrator does not reopen setup, because the gate remains set. Clearing the
gate is a deliberate database operation, not something the dashboard can do.

`RETRIV_ALLOW_WEB_SETUP=false` disables the form. In that case an operator must
seed an administrator directly. No startup code reads an administrator username or
password from the environment.

The admin can create workspaces and assign their first owner through `/v1/admin`:
`POST /v1/admin/workspaces` and `PUT /v1/admin/workspaces/{id}/members/{user_id}`.

## The shape of the data

```mermaid
erDiagram
    users ||--o{ workspace_memberships : "joins"
    workspaces ||--o{ workspace_memberships : "has"
    workspaces ||--o{ document_workspaces : "links"
    documents ||--o{ document_workspaces : "is linked from"
    users ||--o{ document_workspaces : "added, nullable"
    users ||--o{ api_keys : "owns"
    documents ||--o{ processing_runs : "is processed by"
    processing_runs ||--o{ document_chunks : "produces, PDF or DOCX"
    processing_runs ||--o{ document_rows : "produces, row-stored"
    document_chunks ||--o{ chunk_embeddings : "is embedded as"

    users {
        uuid id PK
        text username UK
        text role "admin or user"
        int auth_version "bumped to revoke tokens"
    }
    api_keys {
        uuid id PK
        uuid user_id FK
        text key_prefix "displayed only"
        text key_hash UK "SHA-256 of the key"
        timestamptz revoked_at
    }
    workspace_memberships {
        uuid user_id PK
        uuid workspace_id PK
        text role "owner, editor, or viewer"
    }
    documents {
        uuid id PK
        uuid origin_workspace_id FK "origin workspace, not access scope"
        uuid created_by_user_id FK "null for external sources"
        text sha256 UK "one canonical document per content"
        text bucket
        text object_key
        uuid active_processing_run_id "the run whose chunks are live"
        timestamptz deleted_at "a tombstone, not a hard delete"
    }
    document_workspaces {
        uuid workspace_id PK
        uuid document_id PK
        text filename "name in this workspace"
        uuid created_by_user_id FK "null for external sources"
        timestamptz deleted_at "per-workspace unlink"
    }
    processing_runs {
        uuid id PK
        uuid document_id FK
        uuid origin_workspace_id
        text job_kind "extract or delete"
        text status "12 states"
        int attempts
        timestamptz lease_until
        uuid lease_token
        timestamptz available_at
        int chunk_count "0 for a row-stored file"
        int row_count "0 for a document"
        jsonb csv_columns "labels each returned cell"
    }
    document_rows {
        uuid id PK
        uuid document_id FK
        uuid processing_run_id FK
        int row_number
        jsonb data "one row, verbatim"
    }
    document_chunks {
        uuid id PK
        uuid processing_run_id FK
        int ordinal
        text text
        jsonb section_path "ancestor heading path"
        text section_key "JSON text of section_path"
        bool is_heading_only
        text content_hash
    }
    chunk_embeddings {
        uuid chunk_id PK
        text embedding_profile PK
        text status
    }
```

`documents.status` does not exist. It is derived from `active_processing_run_id`'s run,
in one function, which is why the document and the pipeline cannot disagree.

A document has either `document_chunks` or `document_rows`, never both, and the run
carries the count that says which: `row_count = 320` for a CSV, `chunk_count = 412` for
a PDF. `csv_columns` sits on the run rather than on every row because it labels each
returned cell, and repeating a header across 100k rows is the cost this design avoids.
A workbook stores one catalogue entry per sheet, a JSON payload one per declared table;
`document_rows.sheet` says which one a row came from, and is empty for a CSV or an
unnamed JSON table.

`document_rows.data` is JSONB and read with `->>`, which is why a SQL error saying
`column "year" does not exist` comes back to the model as a hint naming `data->>'Year'`
rather than as a failure. The tool translates the error rather than replaying it,
because the model can fix the second query and cannot fix a bare failure.

## Development

```bash
make check     # pytest, ruff, mypy
```

`tests/test_postgres_integration.py` covers the things SQLite cannot show —
concurrent identical uploads racing on a unique constraint, foreign-key ordering, RLS
against a real `retriv_reader`, and the full row path from HTTP upload through storage
and the worker to a queryable row. It skips unless `TEST_POSTGRES_URL` is set.

Two tests there currently fail and are unrelated to row storage: the concurrent-upload race can
observe a rolled-back duplicate, and one assertion still expects `RUN_CHUNKING` where the
worker now sets `RUN_EMBEDDING` directly.

Tests here are checked by mutation as well as by passing. A test that stays green when
the behaviour it names is reverted is worse than no test, so the citation rules in
particular are verified by reverting each one — a per-row `chunk_id`, `section_path`
repopulated with column names, a dangling separator beside an empty locator — and
confirming the suite fails.
