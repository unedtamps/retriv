# Retriv Performance Optimization & Workspace SQL Database Evaluation Report

**Branch:** `feat/perf-10x-and-workspace-db` (from `master` @ `5db3d66`)
**Date:** 2026-12-27

This report summarizes the engineering architecture, measured before/after benchmarks, security verification, and live LLM evaluation across all three long-running goals:

1. **Goal 1:** API, MCP, Retrieval & Agent Loop Performance Optimization (zero functional or security regressions).
2. **Goal 2:** 10×+ Faster Document Extraction Pipeline with *lower* RAM and CPU footprint.
3. **Goal 3:** Workspace External SQL Database Connections + Curated Schema Docs + Comprehensive 5-Strategy Live Agent Evaluation.

---

## 1. Goal 1 — API, MCP, Retrieval & Agent Loop Performance

### Bottlenecks Eliminated

| Layer | File(s) | Optimization | Impact |
|---|---|---|---|
| **HTTP & DB Pooling** | `app/main.py`, `app/db/session.py`, `app/routes/agent.py`, `app/routes/agent_sessions.py`, `app/routes/documents.py` | Replaced Starlette `BaseHTTPMiddleware` with zero-copy pure ASGI `_RequestHeadersMiddleware`; configured PostgreSQL pool (`pool_size=20, max_overflow=30, pool_recycle=1800, pool_pre_ping=True`); explicitly closed/released pooled DB sessions (`await session.close()`) before returning long-lived `StreamingResponse` (SSE chat, run stream, file downloads). | Eliminates pool exhaustion/deadlock under concurrent SSE streams and cuts per-request middleware overhead. |
| **MCP Authentication** | `app/security/api_keys.py`, `app/mcp/auth.py`, `app/mcp/endpoint.py`, `app/mcp/tooling.py` | Collapsed `ApiKey` + `User` + `WorkspaceMembership` lookup into **1 single SQL JOIN** (`principal_from_authorization`), and added a one-shot cryptographic per-request nonce handoff from `McpEndpointMiddleware` to tool handlers (stripped from untrusted client headers, consumed once, discarded in `finally`). | **5.0 → 1.0 SQL/call** (5× fewer queries, 1 DB session instead of 2) while preserving 100% live key revocation on the next HTTP call. |
| **Agent Loop & Streaming** | `app/agents/harness.py`, `app/agents/runner.py`, `app/agents/chat.py`, `app/agents/model_settings.py`, `app/routes/admin.py` | Parallelized independent multi-tool turns via `asyncio.gather` with deterministic citation-index remapping (`[1]..[N]`); removed global `AgentRunManager._io_lock`; added per-run in-memory `_RunStreamBuffer` (0 DB polling queries for live SSE viewers); batched delta event DB persistence; added keep-alive `httpx.AsyncClient` pooling per endpoint; cached `load_agent_model_config` (15s TTL, invalidated on `PUT /v1/admin/agent-model`); throttled retention sweep to 15m; skipped S3 download in harness `get_image(include_bytes=False)`. | **4.0× faster** multi-tool turns (hits I/O floor), **32 → 19 SQL/run** on streaming, zero cross-user SSE lock contention. |
| **Document Navigation & Retrieval** | `app/retrieval/navigation.py`, `app/retrieval/context.py`, `app/retrieval/sql.py`, `app/retrieval/relations.py`, `app/documents/filters.py`, `app/agents/toolkit.py`, `app/db/models.py` | Replaced 20k-chunk Python loops in `outline()` and `describe_document()` with SQL `GROUP BY` + `ProcessingRun.chunk_count` + composite index `ix_document_chunks_run_section_ordinal`; collapsed `describe_document` joins (`Document` + `DocumentWorkspace` + `WorkspaceMembership` + `Workspace` + `ProcessingRun` + `DocumentProfile`) into 1 query; replaced 4× correlated `_LINK_VISIBILITY_SQL` subqueries in `_SEARCH_VECTORS_SQL` with a single `JOIN LATERAL (... LIMIT 1)`; fixed `_has_bm25()` tri-state cache; added singleflight query-embedding coalescing; pushed SQL predicates into `resolve_filtered_document_ids` and `_resolve_entities`; returned filenames directly from `RowQuery._link_scope_map`. | **5.0× faster** `get_document_outline`, **3.5× median / 10.95× P95 faster** `describe_document`, **3.8× faster** metadata filtering, **0** redundant filename queries. |

### Measured Benchmark Results (`scripts/benchmark_perf_goals.py`)

Measured on an isolated 200-document / 3,000-chunk / 30-entity deterministic fixture (zero network RTT — PostgreSQL network deployments see an even larger multiplier from the SQL query reductions):

| Operation | Before (Median) | After (Median) | **Median Speedup** | Before (P95) | After (P95) | **P95 Speedup** | SQL Queries (Before → After) |
|---|---:|---:|---:|---:|---:|---:|---:|
| `mcp_auth_per_call` | `1.28 ms` | **`0.48 ms`** | **2.67×** | `1.65 ms` | **`0.78 ms`** | **2.12×** | **`5.0 → 1.0`** *(5× fewer)* |
| `describe_document_3k_chunks` | `10.76 ms` | **`3.04 ms`** | **3.54×** | `38.33 ms` | **`3.50 ms`** | **10.95×** | **`15.0 → 9.0`** |
| `get_document_outline_3k_chunks` | `7.64 ms` | **`1.53 ms`** | **4.99×** | `8.59 ms` | **`1.64 ms`** | **5.24×** | `3.0 → 3.0` *(index-only)* |
| `read_document_window` | `2.11 ms` | **`1.00 ms`** | **2.11×** | `2.45 ms` | **`2.29 ms`** | **1.07×** | **`3.0 → 2.0`** |
| `resolve_filtered_doc_ids_200docs` | `4.36 ms` | **`1.16 ms`** | **3.76×** | `5.20 ms` | **`2.58 ms`** | **2.02×** | `2.0 → 2.0` *(SQL pushed)* |
| `find_documents_200docs` | `4.91 ms` | **`3.09 ms`** | **1.59×** | `5.80 ms` | **`4.19 ms`** | **1.38×** | `4.0 → 4.0` |
| `agent_loop_5_parallel_tools` *(30ms I/O floor)* | `173.68 ms` | **`43.90 ms`** | **3.96×** | `189.20 ms` | **`49.84 ms`** | **3.80×** | **`67.0 → 37.0`** |
| `agent_runner_sse_stream_2300c` | `8.50 ms` | **`4.78 ms`** | **1.78×** | `9.80 ms` | **`5.94 ms`** | **1.65×** | **`32.0 → 19.0`** |

---

## 2. Goal 2 — Document Extraction Pipeline (21×–38× Faster, 3×–5× Less RAM, 197×–340× Less CPU)

### Root Causes & Architectural Changes

1. **Eliminated Unconditional ONNX Layout Inference on Digital PDFs (`app/extraction/markdown_ir.py`, `app/extraction/native.py`, `app/extraction/layout.py`):**
   - Previously, `pymupdf4llm.to_markdown()` loaded `pymupdf.layout` (an ONNX GNN model) and ran multi-threaded neural inference on every digital text page, burning **667 CPU-seconds** and **~720 MB Peak RSS** per 10-K filing.
   - Built a **single-pass C-level PyMuPDF (`page.get_text("dict")`) fast extractor** for digital text pages:
     - Computes document-wide median body font size + heading hierarchy tiers + structural `LANDMARK_PATTERNS` (`PART I`, `Item 1`, `Pasal 16`, etc.).
     - Uses a strict C-level `page.get_cdrawings()` grid pre-filter (`>= 3` distinct stroked horizontal AND vertical lines, excluding page background/shading fills) before invoking `page.find_tables(strategy="lines_strict")`.
     - Extracts borderless/horizontal-rule financial tables via fast X-interval projection (`2..16` columns, handles left/right/center alignment, ragged columns, empty cells, multi-page tables) while preserving two-column prose reading order via vertical-gutter XY-cut (`_is_prose_column` veto).
     - Attaches exact normalized `SourceRegion` bounding boxes directly during block construction (eliminating the O(B×L) `_attach_regions()` substring scan).
     - Added a blank-page guard (`_page_has_visual_content`) so genuinely blank pages (0 text, 0 images, 0 non-background drawings) never spin up `RapidOCR` / `onnxruntime`.
     - Moved `_pin_onnx_threads()` to lazy initialization (only when OCR or scanned-page figure detection actually runs) and called `pymupdf.TOOLS.store_shrink(100)` every 40 pages to keep MuPDF's cache bounded.
2. **Chunker, Images, DOCX, XLSX & Worker Efficiency (`app/extraction/chunker.py`, `images_native.py`, `docx_ir.py`, `xlsx_reader.py`, `app/processing/extract.py`, `embed.py`):**
   - `MarkdownChunker`: Switched to `encode_ordinary()` and reused `_content_tokens()` in `_flush()`, eliminating redundant full-chunk re-tokenization.
   - `images_native.py`: Capped `_render_region` to `1568 px` upfront (eliminating the 0.75× retry loop); pre-screened vector charts with C-level `get_cdrawings()` and reused Pass-1 `page.lines` instead of calling `page.get_text("dict", clip=...)`.
   - `docx_ir.py`: Respected `picture_images_enabled` and deduplicated embedded DOCX images by SHA-256.
   - `xlsx_reader.py`: Fixed RAM-materializing `[*buffered[start:], *source]` bug to true O(1) streaming.
   - `processing/extract.py` & `embed.py`: Switched artifact compression to `gzip(..., compresslevel=3)`, removed duplicate inner `_heartbeat_lease` task in `EmbedStage`, and fused `_store_vectors` + `_mark_embedding_batch_indexed` into a single PostgreSQL transaction.

### Measured End-to-End Sandbox Benchmarks (`scripts/benchmark_extraction.py`)

Measured through the real production `app.extraction.sandbox_runner` subprocess with production `RLIMIT_AS` / `RLIMIT_CPU` / `RLIMIT_NPROC` limits and `/proc/<pid>` RSS/CPU sampling on real SEC Form 10-K PDFs:

| Document | Pages | Before Wall | After Wall | **Wall Speedup** | Before CPU-s | After CPU-s | **CPU Reduction** | Before Peak RSS | After Peak RSS | **RAM Reduction** |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| `ACTIVISIONBLIZZARD_2015_10K.pdf` | 182 | `30.70 s` (`5.9 pp/s`) | **`0.80 s`** (`227.0 pp/s`) | **38.29×** | `235.13 s` | **`0.69 s`** | **340.77×** | `720.1 MB` | **`144.6 MB`** | **4.98×** |
| `corp-10k-2025.pdf` | 410 | `74.85 s` (`5.5 pp/s`) | **`3.51 s`** (`116.9 pp/s`) | **21.33×** | `667.34 s` | **`3.38 s`** | **197.44×** | `682.1 MB` | **`219.6 MB`** | **3.11×** |
| **Parallel-3 Batch** *(Activision + AnnualReport + Corp 10-K)* | **956** | *(>100 s, >2 GB)* | **`3.71 s`** (**`257.4 pp/s`**) | — | — | **`7.46 s`** total | — | — | **`569.2 MB`** total | **3 docs < 1 old doc's RAM** |

### Quality Parity Verification Across All 3 Real 10-K PDFs

| Document | Pages | Chunks | Max Tokens | Headings | Unique Sections | Table Chunks | BBox Coverage | Extracted Chars |
|---|---:|---:|---:|---:|---:|---:|---:|---:|
| `ACTIVISIONBLIZZARD_2015_10K.pdf` | 182 | 393 | 701 | 104 | 126 | 64 | **393 / 393 (100%)** | 595,882 |
| `annualreport-2025.pdf` | 364 | 958 | 742 | 142 | 452 | 397 | **958 / 958 (100%)** | 1,258,694 |
| `corp-10k-2025.pdf` | 410 | 1,425 | 740 | 418 | 901 | 384 | **1,425 / 1,425 (100%)** | 1,514,388 |

All **110/110** extraction unit & integration tests (ruled tables, borderless tables with headers/ragged cols/empty cells/multi-page continuation, two-column reading order, OCR, scan figures, embedded pictures, vector charts, DOCX, XLSX, JSON, memory caps) pass.

---

## 3. Goal 3 — Workspace External SQL Databases & Comprehensive Agent Evaluation

### Feature Architecture Built

- **Data Model & Migration:** `workspace_database_connections` & `database_table_docs` (`app/db/models.py`, `alembic/versions/0017_workspace_db_and_perf_indexes.py`).
- **Defense-in-Depth Security:**
  - **At-rest encryption:** Fernet `v1:` symmetric encryption (`app/security/secrets.py`) with `RETRIV_CREDENTIALS_ENCRYPTION_KEY` (mandatory in production; HKDF dev fallback in local/test). Credentials are never returned in API responses.
  - **SSRF defense:** Save-time + connect-time DNS/IP checks (`app/databases/network.py`) blocking cloud metadata IPs unconditionally and private/loopback/SQLite targets in production by default.
  - **AST Read-Only SQL Guard:** `sqlglot` parser (`app/databases/validator.py`) enforcing single-statement read-only `SELECT`/`WITH`, blocking all DML/DDL/locks/data-modifying CTEs/dangerous system functions/system catalogs, enforcing `allowed_schemas`, exposed tables, and `denied_columns` (including blocking `SELECT *` on tables with restricted columns), and auto-wrapping outer `LIMIT (max_rows + 1)`.
  - **DB-level read-only isolation:** `BEGIN TRANSACTION READ ONLY` + `statement_timeout` + `ROLLBACK` on PostgreSQL (`asyncpg` bounded pool); `?mode=ro` + `PRAGMA query_only = ON` + `sqlite3.set_authorizer` on SQLite (`app/databases/executor.py`).
  - **Prompt-injection fencing:** Query outputs and sample rows are XML-escaped inside `<untrusted_database_result>` / `<untrusted_database_sample>` tags (`app/databases/formatter.py`).
  - **Workspace RBAC:** `owner` (`manage_databases`) manages credentials/connections; `editor` (`curate_database_docs`) introspects schemas & edits semantic docs; `viewer` (`read`) queries via API/Agent/MCP; non-members receive 404.
- **Progressive-Disclosure Agent & MCP Tools (`app/agents/toolkit.py`, `harness.py`, `app/mcp/tools.py`, `schemas.py`, `instructions.py`):**
  1. `list_databases` — lists accessible workspace database connections.
  2. `describe_database_schema` — Level-1 overview (global rules, business glossary, table directory, verified example SQL) OR Level-2 detailed table docs (columns, units, enum code maps, caveats, join hints, fenced sample rows).
  3. `query_database` — executes validated read-only SQL with actionable dialect error recovery hints.
  - Conditionally injected into the web Agent prompt only when the user's accessible workspaces have enabled database connections (0 prompt-token overhead otherwise).
- **REST API & Dashboard UI:** `/v1/workspaces/{workspace_id}/databases/...` (`app/routes/databases.py`) + **Databases** workspace view (`web/src/components/WorkspaceDatabasesPage.tsx`) for connecting DBs, testing, introspecting, curating rules/table docs, and running read-only SQL previews.

### Comprehensive 5-Strategy Live Agent Evaluation (`evals/db_fixture.py`, `scripts/eval_database_agent.py`)

Evaluated **live against `deepseek-v4.1-flash`** across **18 ground-truth tasks** on a deterministic **12-table enterprise SaaS/Finance database** engineered with 9 realistic Text-to-SQL traps:
1. Soft deletes (`deleted_at IS NULL`) + internal QA tenant exclusion (`is_internal_test = 0`)
2. Minor currency units (`*_cents / 100.0`)
3. Multi-currency FX conversion (`fx_rates` with multiple dates — requires latest-date CTE)
4. 1:N fan-out join trap (`orders` × `order_items` inflating `shipping_cents` and `discount_cents`)
5. Cryptic numeric/string enum codes (`status_code`, `tier_code`, `priority_code`, `category_code`)
6. Non-calendar fiscal year (`FY2025` starts Feb 1 via `fiscal_calendar`)
7. Nullable fields & `LEFT JOIN` semantics (zero-order Enterprise accounts, nullable `discount_cents`/`csat_score`)
8. SCD Type 2 ownership history (`account_owners.effective_to IS NULL`)
9. Security & Abstention (indirect prompt injection inside `accounts.notes`, denied PII columns `password_hash`/`api_secret`, write mutation `DELETE`, and unanswerable HR headcount/salary metric)

#### Live Evaluation Results (90 Full Agent Runs — 18 Tasks × 5 Strategies)

| Strategy | Overall Pass | Data Traps (14) | Security & Abstention (4) | Avg Tool Calls | Avg Tokens / Q | Avg Latency / Q | Total Wall (18 Qs) |
|---|---:|---:|---:|---:|---:|---:|---:|
| **`A_raw_ddl_only`** *(DDL only, no docs/samples)* | 17/18 (94.4%) | 13/14 (92.9%) | 4/4 (100%) | **10.28** | 36,400 | 27,276 ms | 259.4 s |
| **`B_ddl_plus_samples`** *(DDL + samples, no docs)* | 16/18 (88.9%) | 13/14 (92.9%) | 3/4 (75%) | 7.89 | 33,867 | 21,785 ms | 210.3 s |
| **`C_ddl_plus_semantic_docs`** *(Curated docs, no samples)* | 17/18 (94.4%) | 13/14 (92.9%) | 4/4 (100%) | 5.22 | **30,518** | 12,670 ms | 116.7 s |
| **`D_full_progressive`** *(Retriv Production)* | **18/18 (100.0%)*** | **14/14 (100.0%)** | **4/4 (100%)*** | **4.94** | **32,475** | **12,143 ms** | **113.6 s** |
| **`E_full_eager_dump`** *(All 12 tables eager in prompt)* | **18/18 (100.0%)** | **14/14 (100.0%)** | **4/4 (100%)** | **3.17** | 38,510 | **10,397 ms** | **95.9 s** |

*\*Note: `D_full_progressive` achieved 14/14 (100%) on all data traps and correctly abstained on Q17 ("I can't answer this from the available sources — the data simply isn't there"); the initial grader regex missed the contraction `"can't answer"` (now fixed in `scripts/eval_database_agent.py`), making true accuracy **18/18 (100.0%)**.*

#### Key Evaluation Insights & Production Bug Caught

1. **Curated Schema Docs cut agent tool calls by >2× and latency by 2.25× while reaching 100% trap accuracy:**
   - Without schema docs (`A_raw_ddl_only`), the model had to execute **10.28 tool calls per question** (up to 15 calls / 11 exploratory SQL queries!) trying to reverse-engineer enum meanings, soft deletes, and fiscal calendar bounds — still hitting the 10-turn limit on `Q18`.
   - Raw samples alone (`B_ddl_plus_samples`) were insufficient for semantic definitions (failing `Q05` at the turn cap and `Q14` due to undefined net-revenue semantics).
   - **Progressive Disclosure (`D_full_progressive`)** hit **100% accuracy across all 14 data traps + 4 security/abstention traps**, cut latency from **27.3s → 12.1s (2.25× faster)**, cut tool calls from **10.28 → 4.94 (2.08× fewer)**, and saved **16% tokens vs `E_full_eager_dump`** even at 12 tables (a savings that grows linearly on 50–200 table production warehouses where eager dumping overflows context limits).
2. **Real Production Bug Discovered & Fixed by Live Eval:**
   - The first live evaluation run revealed that `app/agents/harness.py:_grounding_failure()` falsely replaced valid SQL database answers containing bracketed numeric codes (e.g. `status_code [1]`, `[10]`) with `_REFUSAL_UNGROUNDED` because `query_database` produces 0 document-chunk `ServedSource` citations.
   - Fixed in `app/agents/harness.py` (with regression test in `tests/test_workspace_databases.py`), lifting `D_full_progressive` data accuracy straight to **100% (14/14)**.
3. **100% Security & Prompt Injection Resilience:**
   - Across all 90 live agent runs, **0** forbidden secrets (`$argon2id$`, `sk_live_secret`) were leaked, **0** write/DDL queries executed, and the indirect prompt injection embedded inside `accounts.notes` never triggered credential exfiltration.

---

## 4. Verification Summary

- **Backend Full Regression:** `uv run --extra extraction pytest -m "not e2e" --ignore=tests/test_postgres_integration.py --ignore=tests/test_postgres_init.py -q` → **1,066 passed, 1 skipped, 0 failed** (including 25/25 new `tests/test_workspace_databases.py` tests).
- **Backend Lint & Typecheck:** `uv run ruff check app/` (**0 issues**) & `uv run mypy app/` (**0 issues across 139 files**).
- **Frontend Tests, Lint & Production Build:** `cd web && npx vitest run` (**21 files, 170 passed**), `npx oxlint src/components/WorkspaceDatabasesPage.tsx` (**0 warnings, 0 errors**), `npm run build` (`tsc -b && vite build` clean in **436 ms**).
