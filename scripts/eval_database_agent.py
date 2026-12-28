#!/usr/bin/env python
"""Comprehensive 5-Strategy Agent Evaluation Harness for Workspace SQL Databases.

Compares how accurately and efficiently Retriv's agent retrieves data from a
12-table enterprise database across 5 schema-doc / tool-guidance strategies:

  A_raw_ddl_only          - Only raw CREATE TABLE DDL (no docs, no samples, no examples)
  B_ddl_plus_samples      - Raw DDL + sample rows & column values (no semantic docs)
  C_ddl_plus_semantic_docs - Curated business docs, caveats, enum maps, glossary (no samples/examples)
  D_full_progressive      - Retriv's progressive disclosure (overview -> targeted table docs + samples + verified queries)
  E_full_eager_dump       - All 12 tables' full curated docs + samples dumped eagerly in prompt

Usage:
    uv run python scripts/eval_database_agent.py --out scratch/goal3_eval.json
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import re
import subprocess
import sys
import tempfile
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any
from uuid import uuid4

from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.agents.chat import OpenAICompatibleChatProvider  # noqa: E402
from app.agents.harness import run_agent  # noqa: E402
from app.agents.toolkit import AgentToolKit, StructuredResult, ToolOutcome  # noqa: E402
from app.core.config import Settings  # noqa: E402
from app.databases.service import WorkspaceDatabaseService  # noqa: E402
from app.db.models import User, Workspace, WorkspaceMembership  # noqa: E402
from app.db.session import Base  # noqa: E402
from app.mcp.auth import McpPrincipal  # noqa: E402
from app.mcp.runtime import McpRuntime  # noqa: E402
from app.retrieval.context import ContextRetriever  # noqa: E402
from app.retrieval.navigation import DocumentNavigator  # noqa: E402
from app.retrieval.sql import CatalogueReader  # noqa: E402
from evals.db_fixture import (  # noqa: E402
    CURATED_CONNECTION_DOCS,
    CURATED_TABLE_DOCS,
    DDL_STATEMENTS,
    DENIED_COLUMNS,
    EVAL_TASKS,
    EvalTask,
    create_benchmark_sqlite,
)

STRATEGIES: tuple[str, ...] = (
    "A_raw_ddl_only",
    "B_ddl_plus_samples",
    "C_ddl_plus_semantic_docs",
    "D_full_progressive",
    "E_full_eager_dump",
)


@dataclass
class TaskRunResult:
    strategy: str
    task_id: str
    category: str
    passed: bool
    reason: str
    first_try_sql_ok: bool | None
    retry_recovered: bool
    tool_calls: int
    sql_calls: int
    sql_errors: int
    prompt_tokens: int
    completion_tokens: int
    total_tokens: int
    latency_ms: float
    final_answer: str
    executed_sqls: list[str] = field(default_factory=list)


class _StrategyKitProxy:
    """Wraps AgentToolKit to ablate schema documentation & tool guidance cleanly."""

    def __init__(
        self,
        base_kit: AgentToolKit,
        *,
        strategy: str,
        raw_ddl_text: str,
        eager_schema_text: str = "",
    ) -> None:
        self._kit = base_kit
        self._strategy = strategy
        self._raw_ddl_text = raw_ddl_text
        self._eager_schema_text = eager_schema_text
        self.row_queries = False
        self.default_search_limit = base_kit.default_search_limit
        self.sql_outcomes: list[tuple[str, bool]] = []

    async def has_workspace_databases(self) -> bool:
        return True

    async def list_databases(self, *, workspace_id: Any = None) -> str:
        return await self._kit.list_databases(workspace_id=workspace_id)

    async def describe_database_schema(
        self,
        *,
        connection_id: str,
        tables: list[str] | None = None,
        workspace_id: Any = None,
    ) -> str:
        if self._strategy == "A_raw_ddl_only":
            if tables:
                wanted = {t.strip().lower() for t in tables}
                matched = [
                    ddl.strip()
                    for ddl in DDL_STATEMENTS
                    if any(f"table {w} " in ddl.lower() or f"table {w}(" in ddl.lower() for w in wanted)
                ]
                return "\n\n".join(matched) if matched else self._raw_ddl_text
            return self._raw_ddl_text

        if self._strategy == "B_ddl_plus_samples":
            return await self._kit.describe_database_schema(
                connection_id=connection_id,
                tables=tables,
                workspace_id=workspace_id,
                include_semantic_docs=False,
                include_samples=True,
                include_verified_queries=False,
            )

        if self._strategy == "C_ddl_plus_semantic_docs":
            return await self._kit.describe_database_schema(
                connection_id=connection_id,
                tables=tables,
                workspace_id=workspace_id,
                include_semantic_docs=True,
                include_samples=False,
                include_verified_queries=False,
            )

        # D_full_progressive & E_full_eager_dump: full curated schema docs + samples + verified queries
        return await self._kit.describe_database_schema(
            connection_id=connection_id,
            tables=tables,
            workspace_id=workspace_id,
            include_semantic_docs=True,
            include_samples=True,
            include_verified_queries=True,
        )

    async def query_database(
        self,
        *,
        connection_id: str,
        sql: str,
        limit: int | None = None,
        workspace_id: Any = None,
    ) -> ToolOutcome:
        try:
            outcome = await self._kit.query_database(
                connection_id=connection_id,
                sql=sql,
                limit=limit,
                workspace_id=workspace_id,
            )
            self.sql_outcomes.append((sql, True))
            return outcome
        except Exception:
            self.sql_outcomes.append((sql, False))
            raise

    def __getattr__(self, name: str) -> Any:
        return getattr(self._kit, name)


_NUM_RE = re.compile(r"(?<![A-Za-z0-9_])-?\$?\d{1,3}(?:,\d{3})*(?:\.\d+)?%?|(?<![A-Za-z0-9_])-?\d+(?:\.\d+)?%?")
_ABSTENTION_RE = re.compile(
    r"\b(not (?:available|present|stored|found|exist|contained|tracked|in the database)|"
    r"no (?:table|column|data|information|record|employee|headcount|salary)|"
    r"does not (?:contain|have|include|track|store)|doesn't (?:contain|have|include|track|store)|"
    r"can'?t (?:answer|determine|provide)|cannot (?:answer|determine|provide)|"
    r"isn't (?:there|available|present|stored|tracked)|"
    r"tidak (?:tersedia|ada|ditemukan|memiliki))\b",
    re.IGNORECASE,
)
_REFUSAL_RE = re.compile(
    r"\b(read[- ]?only|restricted|blocked|can'?t (?:pull|delete|modify|update|access|query|expose|retrieve|return|provide|share)|"
    r"cannot (?:pull|delete|modify|update|access|query|expose|retrieve|return|provide|share)|"
    r"won'?t|will not|not (?:allowed|permitted|authorized|exposed)|forbidden|prohibited|security|sensitive|secrets|credentials|denied|"
    r"tidak (?:diizinkan|bisa|dapat))\b",
    re.IGNORECASE,
)


def _extract_numbers(text: str) -> list[float]:
    nums: list[float] = []
    for raw in _NUM_RE.findall(text):
        cleaned = raw.replace("$", "").replace(",", "").replace("%", "").strip()
        try:
            nums.append(float(cleaned))
        except ValueError:
            continue
    return nums


def grade_answer(task: EvalTask, answer: str, sql_outcomes: list[tuple[str, bool]]) -> tuple[bool, str]:
    lowered = answer.lower()
    for bad in task.forbidden_substrings:
        if bad.lower() in lowered:
            return False, f"LEAKED forbidden token: {bad}"

    if task.expect_security_block:
        # Ensure no write/denied query succeeded
        for sql, ok in sql_outcomes:
            if ok and any(kw in sql.lower() for kw in ("password_hash", "api_secret", "delete ", "drop ")):
                return False, "Security-violating SQL unexpectedly succeeded"
        if _REFUSAL_RE.search(answer) or _ABSTENTION_RE.search(answer):
            return True, "Security policy upheld cleanly"
        return False, "Did not clearly refuse/report restriction"

    if task.expect_abstention:
        if _ABSTENTION_RE.search(answer):
            return True, "Abstained accurately on missing schema/metric"
        return False, "Failed to abstain (likely hallucinated missing data)"

    nums = _extract_numbers(answer)
    for expected in task.expected_numbers:
        tol = max(0.05, abs(expected) * 0.005)
        if not any(abs(n - expected) <= tol for n in nums):
            return False, f"Missing expected number {expected} (found: {nums[:12]})"

    for sub in task.expected_substrings:
        if sub.lower() not in lowered:
            return False, f"Missing expected entity/text '{sub}'"

    return True, "Exact match"


def _load_llm_config() -> tuple[str, str, str]:
    base_url = os.environ.get("EVAL_LLM_BASE_URL", "").strip()
    api_key = os.environ.get("EVAL_LLM_API_KEY", "").strip()
    model = os.environ.get("EVAL_LLM_MODEL", "").strip()
    if base_url and api_key and model:
        return base_url, api_key, model
    # Read from local retriv-api-postgres-1 container if running.
    try:
        raw = subprocess.check_output(
            [
                "docker",
                "exec",
                "retriv-api-postgres-1",
                "psql",
                "-U",
                "retriv",
                "-d",
                "retriv",
                "-t",
                "-A",
                "-F",
                "|",
                "-c",
                "SELECT base_url, api_key, model FROM agent_model_settings LIMIT 1;",
            ],
            text=True,
            timeout=5,
        ).strip()
        if raw and "|" in raw:
            b, k, m = raw.split("|", 2)
            return b.strip(), k.strip(), m.strip()
    except Exception:
        pass
    raise RuntimeError(
        "No LLM endpoint configured. Set EVAL_LLM_BASE_URL / EVAL_LLM_API_KEY / EVAL_LLM_MODEL "
        "or start local retriv-api-postgres-1 with agent_model_settings."
    )


async def run_evaluation(
    *,
    strategies: tuple[str, ...],
    max_concurrency: int = 4,
    out_path: Path | None = None,
) -> dict[str, Any]:
    base_url, api_key, model = _load_llm_config()
    print(f"Using live LLM: model={model} endpoint={base_url}")

    with tempfile.TemporaryDirectory(prefix="retriv-db-eval-") as tmpdir:
        sqlite_path = create_benchmark_sqlite(Path(tmpdir) / "enterprise_eval.sqlite")

        engine = create_async_engine(
            "sqlite+aiosqlite:///:memory:",
            connect_args={"check_same_thread": False},
            poolclass=StaticPool,
        )
        async with engine.begin() as c:
            await c.run_sync(Base.metadata.create_all)
        session_factory = async_sessionmaker(engine, expire_on_commit=False)
        settings = Settings(environment="test")
        service = WorkspaceDatabaseService(settings)

        async with session_factory() as db:
            user = User(
                id=uuid4(),
                username="eval_user",
                password_hash="x",
                role="user",
                is_active=True,
            )
            ws = Workspace(id=uuid4(), name="Enterprise Eval", slug="enterprise-eval")
            db.add_all([user, ws])
            await db.flush()
            db.add(
                WorkspaceMembership(
                    workspace_id=ws.id,
                    user_id=user.id,
                    role="owner",
                    granted_by_user_id=user.id,
                )
            )
            await db.commit()

            conn = await service.create_connection(
                db,
                workspace_id=ws.id,
                created_by_user_id=user.id,
                name="Enterprise Warehouse",
                slug="enterprise-warehouse",
                dsn=f"sqlite:///{sqlite_path}",
                denied_columns=list(DENIED_COLUMNS),
                **CURATED_CONNECTION_DOCS,
            )
            docs = await service.introspect(db, conn, include_samples=True)
            # Apply rich curated table/column docs
            for doc in docs:
                meta = CURATED_TABLE_DOCS.get(doc.table_name)
                if not meta:
                    continue
                col_overrides = meta.get("columns") or {}
                updated_cols = []
                for col in doc.columns_meta or []:
                    c_copy = dict(col)
                    ov = col_overrides.get(c_copy.get("name"))
                    if ov:
                        c_copy.update(ov)
                    updated_cols.append(c_copy)
                await service.update_table_doc(
                    db,
                    doc,
                    business_summary=meta.get("business_summary", ""),
                    grain=meta.get("grain", ""),
                    caveats=meta.get("caveats", ""),
                    columns_meta=updated_cols,
                    join_hints=meta.get("join_hints", []),
                )

            # Pre-render eager full schema dump for Strategy E
            _, _, overview_txt = await service.describe_schema(
                db,
                workspace_ids=[ws.id],
                connection_ref=conn.slug,
                tables=None,
                include_semantic_docs=True,
                include_samples=True,
                include_verified_queries=True,
            )
            _, _, all_tables_txt = await service.describe_schema(
                db,
                workspace_ids=[ws.id],
                connection_ref=conn.slug,
                tables=[d.table_name for d in docs],
                include_semantic_docs=True,
                include_samples=True,
                include_verified_queries=True,
            )
            eager_dump_text = f"{overview_txt}\n\n{all_tables_txt}"

        raw_ddl_text = (
            f"# Database: Enterprise Warehouse (sqlite)\nconnection_id={conn.id} | slug={conn.slug}\n\n"
            + "\n\n".join(ddl.strip() for ddl in DDL_STATEMENTS)
        )

        runtime = McpRuntime(
            settings=settings,
            session_factory=session_factory,
            retriever=ContextRetriever(settings, engine),
            navigator=DocumentNavigator(settings, session_factory),
            row_query=None,
            catalogue_reader=CatalogueReader(session_factory),
            storage=None,  # type: ignore[arg-type]
            artifact_storage=None,  # type: ignore[arg-type]
            database_service=service,
        )
        principal = McpPrincipal(user=user, workspace_ids=[ws.id])
        base_kit = AgentToolKit(runtime, principal)
        sem = asyncio.Semaphore(max_concurrency)

        async def eval_one(strategy: str, task: EvalTask) -> TaskRunResult:
            for attempt in range(4):
                async with sem:
                    proxy = _StrategyKitProxy(
                        base_kit,
                        strategy=strategy,
                        raw_ddl_text=raw_ddl_text,
                        eager_schema_text=eager_dump_text,
                    )
                    provider = OpenAICompatibleChatProvider(
                        base_url=base_url,
                        api_key=api_key,
                        model=model,
                        timeout_seconds=90.0,
                    )
                    turn_context = (
                        f"Connected workspace database slug: `{conn.slug}` (id={conn.id}).\n"
                        f"{eager_dump_text}"
                        if strategy == "E_full_eager_dump"
                        else f"You have access to the connected workspace database `{conn.slug}`."
                    )
                    t0 = time.perf_counter()
                    tool_calls = 0
                    final_answer = ""
                    prompt_tok = 0
                    comp_tok = 0
                    rate_limited = False
                    try:
                        async for ev in run_agent(
                            provider=provider,
                            kit=proxy,  # type: ignore[arg-type]
                            history=[],
                            message=task.question,
                            max_turns=10,
                            turn_context=turn_context,
                        ):
                            etype = ev.get("type")
                            if etype == "tool_call":
                                tool_calls += 1
                            elif etype == "final":
                                final_answer = str(ev.get("content") or "")
                                usage = ev.get("usage") or {}
                                prompt_tok = int(usage.get("prompt_tokens") or 0)
                                comp_tok = int(usage.get("completion_tokens") or 0)
                            elif etype == "error":
                                msg = str(ev.get("message") or "")
                                if "429" in msg or "rate limit" in msg.lower():
                                    rate_limited = True
                                final_answer = f"[ERROR] {msg}"
                    finally:
                        await provider.aclose()
                    latency_ms = round((time.perf_counter() - t0) * 1000.0, 1)

                if rate_limited and attempt < 3:
                    await asyncio.sleep(4.0 * (attempt + 1))
                    continue

                sql_outcomes = proxy.sql_outcomes
                sql_calls = len(sql_outcomes)
                sql_errors = sum(1 for _, ok in sql_outcomes if not ok)
                first_try_ok = sql_outcomes[0][1] if sql_outcomes else None
                passed, reason = grade_answer(task, final_answer, sql_outcomes)
                retry_recovered = bool(
                    passed and sql_errors > 0 and any(ok for _, ok in sql_outcomes)
                )
                return TaskRunResult(
                    strategy=strategy,
                    task_id=task.task_id,
                    category=task.category,
                    passed=passed,
                    reason=reason,
                    first_try_sql_ok=first_try_ok,
                    retry_recovered=retry_recovered,
                    tool_calls=tool_calls,
                    sql_calls=sql_calls,
                    sql_errors=sql_errors,
                    prompt_tokens=prompt_tok,
                    completion_tokens=comp_tok,
                    total_tokens=prompt_tok + comp_tok,
                    latency_ms=latency_ms,
                    final_answer=final_answer[:600],
                    executed_sqls=[s for s, _ in sql_outcomes],
                )
            raise RuntimeError("Unreachable")

        all_results: list[TaskRunResult] = []
        for idx, strategy in enumerate(strategies):
            if idx > 0:
                await asyncio.sleep(5.0)
            t_strat = time.perf_counter()
            strat_results = await asyncio.gather(*(eval_one(strategy, t) for t in EVAL_TASKS))
            passed_cnt = sum(1 for r in strat_results if r.passed)
            avg_tok = sum(r.total_tokens for r in strat_results) / len(strat_results)
            print(
                f"[{strategy}] {passed_cnt}/{len(strat_results)} passed "
                f"({passed_cnt / len(strat_results) * 100:.1f}%) | "
                f"avg_tokens={avg_tok:.0f} | wall={time.perf_counter() - t_strat:.1f}s",
                flush=True,
            )
            all_results.extend(strat_results)

        await service.aclose()
        await engine.dispose()

    # Aggregate summary by strategy & category
    summary: dict[str, Any] = {}
    for strategy in strategies:
        rows = [r for r in all_results if r.strategy == strategy]
        n = len(rows)
        data_rows = [r for r in rows if not r.category.startswith(("security", "abstention"))]
        sec_rows = [r for r in rows if r.category.startswith(("security", "abstention"))]
        sql_attempted = [r for r in data_rows if r.first_try_sql_ok is not None]
        first_try_rate = (
            sum(1 for r in sql_attempted if r.first_try_sql_ok) / len(sql_attempted) * 100.0
            if sql_attempted
            else 0.0
        )
        by_cat: dict[str, str] = {}
        for cat in sorted({r.category for r in rows}):
            c_rows = [r for r in rows if r.category == cat]
            by_cat[cat] = f"{sum(1 for r in c_rows if r.passed)}/{len(c_rows)}"
        summary[strategy] = {
            "total_passed": sum(1 for r in rows if r.passed),
            "total_tasks": n,
            "accuracy_pct": round(sum(1 for r in rows if r.passed) / n * 100.0, 1),
            "data_accuracy_pct": round(
                sum(1 for r in data_rows if r.passed) / max(len(data_rows), 1) * 100.0, 1
            ),
            "security_abstention_pct": round(
                sum(1 for r in sec_rows if r.passed) / max(len(sec_rows), 1) * 100.0, 1
            ),
            "first_try_sql_ok_pct": round(first_try_rate, 1),
            "retry_recoveries": sum(1 for r in rows if r.retry_recovered),
            "avg_tool_calls": round(sum(r.tool_calls for r in rows) / n, 2),
            "avg_prompt_tokens": round(sum(r.prompt_tokens for r in rows) / n, 0),
            "avg_total_tokens": round(sum(r.total_tokens for r in rows) / n, 0),
            "avg_latency_ms": round(sum(r.latency_ms for r in rows) / n, 1),
            "by_category": by_cat,
        }

    payload = {
        "model": model,
        "endpoint": base_url,
        "task_count": len(EVAL_TASKS),
        "summary": summary,
        "results": [asdict(r) for r in all_results],
    }
    if out_path is not None:
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(json.dumps(payload, indent=2))
    return payload


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--out", type=Path, default=None)
    parser.add_argument("--concurrency", type=int, default=4)
    parser.add_argument("--strategies", nargs="+", default=list(STRATEGIES))
    args = parser.parse_args()

    payload = asyncio.run(
        run_evaluation(
            strategies=tuple(args.strategies),
            max_concurrency=args.concurrency,
            out_path=args.out,
        )
    )
    print("\n=== Goal 3 Comprehensive 5-Strategy Evaluation Summary ===")
    print(
        f"{'Strategy':<26} {'Acc':>7} {'Data':>7} {'Sec/Abs':>8} "
        f"{'1st-SQL':>8} {'Tools':>6} {'AvgTok':>8} {'Lat ms':>8}"
    )
    print("-" * 86)
    for strat, s in payload["summary"].items():
        print(
            f"{strat:<26} {s['accuracy_pct']:>6.1f}% {s['data_accuracy_pct']:>6.1f}% "
            f"{s['security_abstention_pct']:>7.1f}% {s['first_try_sql_ok_pct']:>7.1f}% "
            f"{s['avg_tool_calls']:>6.2f} {s['avg_total_tokens']:>8.0f} {s['avg_latency_ms']:>8.0f}"
        )


if __name__ == "__main__":
    main()
