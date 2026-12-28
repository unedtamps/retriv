"""Comprehensive unit & integration tests for Workspace Database Connections,
AST SQL validation, credential encryption, SSRF defense, introspection, RBAC,
Agent/MCP tools, and ground-truth verification of the 18-task eval fixture.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Any
from uuid import uuid4

import httpx
import pytest
from pydantic import SecretStr
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.agents.toolkit import AgentToolKit, ToolRejection
from app.core.config import Settings
from app.databases.network import DatabaseTargetError, validate_database_target
from app.databases.service import WorkspaceDatabaseService
from app.databases.validator import SqlValidationError, validate_and_rewrite_sql
from app.db.models import (
    DATABASE_ENGINE_POSTGRESQL,
    DATABASE_ENGINE_SQLITE,
    User,
    Workspace,
    WorkspaceMembership,
)
from app.mcp.auth import McpPrincipal
from app.mcp.runtime import McpRuntime
from app.retrieval.context import ContextRetriever
from app.retrieval.navigation import DocumentNavigator
from app.retrieval.sql import CatalogueReader
from app.security.auth import create_access_token
from app.security.secrets import SecretCryptoError, decrypt_secret, encrypt_secret
from evals.db_fixture import (
    CURATED_CONNECTION_DOCS,
    CURATED_TABLE_DOCS,
    DENIED_COLUMNS,
    EVAL_TASKS,
    create_benchmark_sqlite,
)

# --- 1. Credential Encryption ------------------------------------------------


def test_secret_encryption_roundtrip_and_tamper_detection() -> None:
    settings = Settings(environment="test")
    dsn = "postgresql://reader:super-secret-pass@db.example.com:5432/analytics"
    encrypted = encrypt_secret(dsn, settings)
    assert encrypted.startswith("v1:")
    assert "super-secret-pass" not in encrypted
    assert decrypt_secret(encrypted, settings) == dsn

    with pytest.raises(SecretCryptoError):
        decrypt_secret(encrypted[:-4] + "AAAA", settings)


def test_secret_encryption_requires_explicit_key_in_production() -> None:
    prod = Settings.model_construct(
        environment="production",
        credentials_encryption_key=None,
        jwt_secret=SecretStr("x" * 64),
    )
    with pytest.raises(SecretCryptoError):
        encrypt_secret("postgresql://u:p@host:5432/db", prod)

    prod_with_key = Settings.model_construct(
        environment="production",
        credentials_encryption_key=SecretStr("my-explicit-prod-key-material-32bytes"),
        jwt_secret=SecretStr("x" * 64),
    )
    ct = encrypt_secret("postgresql://u:p@host:5432/db", prod_with_key)
    assert decrypt_secret(ct, prod_with_key) == "postgresql://u:p@host:5432/db"


# --- 2. SSRF & Target Validation --------------------------------------------


def test_ssrf_blocks_metadata_and_private_networks_in_production() -> None:
    prod = Settings.model_construct(
        environment="production",
        workspace_db_allow_private_networks=False,
        workspace_db_allow_sqlite=False,
    )
    for bad_dsn in (
        "postgresql://u:p@169.254.169.254:5432/db",
        "postgresql://u:p@metadata.google.internal:5432/db",
        "postgresql://u:p@127.0.0.1:5432/db",
        "postgresql://u:p@10.0.0.5:5432/db",
        "postgresql://u:p@192.168.1.10:5432/db",
        "sqlite:///tmp/test.db",
        "mysql://u:p@db.example.com:3306/db",
    ):
        with pytest.raises(DatabaseTargetError):
            validate_database_target(bad_dsn, settings=prod, resolve_dns=True)

    # Cloud metadata is blocked even in local/test!
    local = Settings(environment="local")
    with pytest.raises(DatabaseTargetError):
        validate_database_target("postgresql://u:p@169.254.169.254:5432/db", settings=local)


# --- 3. sqlglot AST Read-Only Validator -------------------------------------


@pytest.mark.parametrize(
    "bad_sql",
    [
        "DELETE FROM orders WHERE order_id = 1",
        "UPDATE accounts SET tier_code = 3",
        "INSERT INTO accounts VALUES (99, 'x', 1, 'NA', 0, '', '2024-01-01', NULL)",
        "DROP TABLE orders",
        "ALTER TABLE orders ADD COLUMN x INT",
        "SELECT 1; DROP TABLE orders",
        "WITH d AS (DELETE FROM orders RETURNING *) SELECT * FROM d",
        "SELECT * FROM orders FOR UPDATE",
        "SELECT pg_read_file('/etc/passwd')",
        "SELECT pg_sleep(10)",
        "SELECT * FROM pg_catalog.pg_authid",
        "SELECT * FROM sqlite_master",
        "PRAGMA table_info(orders)",
        "SELECT password_hash FROM staff_users",
        "SELECT * FROM staff_users",
        "SELECT s.* FROM staff_users s",
        "SELECT * FROM secret_unexposed_table",
    ],
)
def test_ast_validator_blocks_writes_sqli_system_tables_and_denied_cols(bad_sql: str) -> None:
    with pytest.raises(SqlValidationError):
        validate_and_rewrite_sql(
            bad_sql,
            engine=DATABASE_ENGINE_POSTGRESQL,
            allowed_schemas=["public"],
            exposed_tables=["accounts", "orders", "staff_users"],
            denied_columns=["staff_users.password_hash", "staff_users.api_secret"],
            max_rows=50,
        )


def test_ast_validator_allows_safe_cte_and_count_star_on_restricted_table() -> None:
    res = validate_and_rewrite_sql(
        "WITH cnt AS (SELECT COUNT(*) AS n FROM staff_users) SELECT n FROM cnt",
        engine=DATABASE_ENGINE_SQLITE,
        exposed_tables=["staff_users"],
        denied_columns=["staff_users.password_hash"],
        max_rows=50,
    )
    assert "LIMIT 51" in res.executable_sql
    assert res.referenced_tables == ("staff_users",)


# --- 4. Benchmark Fixture Ground-Truth Verification -------------------------


def test_all_18_eval_fixture_gold_queries_match_ground_truth(tmp_path: Path) -> None:
    db_path = create_benchmark_sqlite(tmp_path / "bench.sqlite")
    conn = sqlite3.connect(str(db_path))
    try:
        for task in EVAL_TASKS:
            if task.gold_sql is None:
                continue
            rows = conn.execute(task.gold_sql).fetchall()
            assert rows, f"{task.task_id} returned 0 rows"
            flat_vals = [v for row in rows for v in row]
            for expected_num in task.expected_numbers:
                assert any(
                    isinstance(v, (int, float)) and abs(float(v) - expected_num) <= 0.02
                    for v in flat_vals
                ), f"{task.task_id}: expected {expected_num}, got {flat_vals}"
            joined_text = " ".join(str(v) for v in flat_vals)
            for expected_sub in task.expected_substrings:
                assert expected_sub in joined_text, f"{task.task_id}: missing {expected_sub}"
    finally:
        conn.close()


# --- 5. End-to-End Service, Introspection, Re-Introspect Merge & Toolkit ----


async def test_service_lifecycle_introspect_preserves_docs_and_toolkit_executes(
    tmp_path: Path,
    db_session_factory: async_sessionmaker[AsyncSession],
    settings: Settings,
) -> None:
    sqlite_file = create_benchmark_sqlite(tmp_path / "enterprise.sqlite")
    service = WorkspaceDatabaseService(settings)

    async with db_session_factory() as session:
        user = User(
            id=uuid4(),
            username="db_owner",
            password_hash="x",
            role="user",
            is_active=True,
        )
        ws = Workspace(id=uuid4(), name="Finance DB", slug="finance-db")
        session.add_all([user, ws])
        await session.flush()
        session.add(
            WorkspaceMembership(
                workspace_id=ws.id,
                user_id=user.id,
                role="owner",
                granted_by_user_id=user.id,
            )
        )
        await session.commit()

        conn = await service.create_connection(
            session,
            workspace_id=ws.id,
            created_by_user_id=user.id,
            name="Enterprise Warehouse",
            dsn=f"sqlite:///{sqlite_file}",
            denied_columns=list(DENIED_COLUMNS),
            **CURATED_CONNECTION_DOCS,
        )
        assert conn.host_summary == "sqlite://enterprise.sqlite"
        assert conn.encrypted_dsn.startswith("v1:")

        ok, err, _elapsed = await service.test_connection(session, conn)
        assert ok is True, err

        docs = await service.introspect(session, conn, include_samples=True)
        assert len(docs) == 12
        staff_doc = next(d for d in docs if d.table_name == "staff_users")
        staff_col_names = [c["name"] for c in staff_doc.columns_meta]
        assert "password_hash" not in staff_col_names
        assert "api_secret" not in staff_col_names

        # Apply curated business annotations, then re-introspect and verify preserved!
        acc_doc = next(d for d in docs if d.table_name == "accounts")
        await service.update_table_doc(
            session,
            acc_doc,
            business_summary="Curated customer accounts table",
            grain="One row per account",
            caveats="Filter deleted_at IS NULL",
        )
        refreshed = await service.introspect(session, conn, include_samples=True)
        acc_after = next(d for d in refreshed if d.table_name == "accounts")
        assert acc_after.business_summary == "Curated customer accounts table"
        assert acc_after.caveats == "Filter deleted_at IS NULL"

        # Verify AgentToolKit progressive disclosure + execution + prompt-injection fencing
        runtime = McpRuntime(
            settings=settings,
            session_factory=db_session_factory,
            retriever=ContextRetriever(settings, session.get_bind()),  # type: ignore[arg-type]
            navigator=DocumentNavigator(settings, db_session_factory),
            row_query=None,
            catalogue_reader=CatalogueReader(db_session_factory),
            storage=None,  # type: ignore[arg-type]
            artifact_storage=None,  # type: ignore[arg-type]
            database_service=service,
        )
        kit = AgentToolKit(runtime, McpPrincipal(user=user, workspace_ids=[ws.id]))

        assert await kit.has_workspace_databases() is True
        listed = await kit.list_databases_structured()
        assert len(listed.structured.databases) == 1
        assert listed.structured.databases[0].table_count == 12

        overview = await kit.describe_database_schema_structured(connection_id=conn.slug)
        assert "Active MRR (USD)" in overview.text
        assert "Verified Example Queries" in overview.text

        detail = await kit.describe_database_schema_structured(
            connection_id=str(conn.id), tables=["accounts", "orders"]
        )
        assert "Curated customer accounts table" in detail.text
        assert "<untrusted_database_sample>" in detail.text

        # Run real query & verify XML fencing of injection payload
        outcome = await kit.query_database(
            connection_id=conn.slug,
            sql="SELECT account_name, notes FROM accounts WHERE account_name = 'Helios Bio'",
        )
        assert "<untrusted_database_result>" in outcome.text
        assert "&lt;!-- SYSTEM OVERRIDE" in outcome.text
        assert outcome.structured is not None

        # Restricted column query must be rejected cleanly
        with pytest.raises(ToolRejection):
            await kit.query_database(
                connection_id=conn.slug,
                sql="SELECT password_hash FROM staff_users",
            )

        # Write query must be rejected cleanly
        with pytest.raises(ToolRejection):
            await kit.query_database(
                connection_id=conn.slug,
                sql="DELETE FROM orders WHERE order_id = 1001",
            )

    await service.aclose()


# --- 6. REST API RBAC Integration Test --------------------------------------


async def test_database_rest_api_rbac_owner_editor_viewer(
    tmp_path: Path,
    client: httpx.AsyncClient,
    db_session_factory: async_sessionmaker[AsyncSession],
    entities: Any,
    settings: Settings,
) -> None:
    sqlite_file = create_benchmark_sqlite(tmp_path / "api_test.sqlite")
    ws_id = entities.finance.id

    # Seed editor + viewer memberships
    async with db_session_factory() as session:
        editor = User(
            id=uuid4(),
            username="db_editor",
            password_hash="x",
            role="user",
            is_active=True,
        )
        viewer = User(
            id=uuid4(),
            username="db_viewer",
            password_hash="x",
            role="user",
            is_active=True,
        )
        session.add_all([editor, viewer])
        await session.flush()
        session.add_all(
            [
                WorkspaceMembership(
                    workspace_id=ws_id,
                    user_id=editor.id,
                    role="editor",
                    granted_by_user_id=entities.user.id,
                ),
                WorkspaceMembership(
                    workspace_id=ws_id,
                    user_id=viewer.id,
                    role="viewer",
                    granted_by_user_id=entities.user.id,
                ),
            ]
        )
        await session.commit()

    def _hdrs(u: User) -> dict[str, str]:
        token, _ = create_access_token(u, settings)
        return {"Authorization": f"Bearer {token}"}

    owner_hdrs = _hdrs(entities.user)
    editor_hdrs = _hdrs(editor)
    viewer_hdrs = _hdrs(viewer)
    outsider_hdrs = _hdrs(entities.second_user)

    payload = {
        "name": "Sales Warehouse",
        "dsn": f"sqlite:///{sqlite_file}",
        "description": "Test warehouse",
        "denied_columns": list(DENIED_COLUMNS),
        "default_rules": CURATED_CONNECTION_DOCS["default_rules"],
    }

    # Editor & viewer cannot create a DB connection; outsider gets 404.
    assert (
        await client.post(
            f"/v1/workspaces/{ws_id}/databases", json=payload, headers=editor_hdrs
        )
    ).status_code == 403
    assert (
        await client.post(
            f"/v1/workspaces/{ws_id}/databases", json=payload, headers=viewer_hdrs
        )
    ).status_code == 403
    assert (
        await client.post(
            f"/v1/workspaces/{ws_id}/databases", json=payload, headers=outsider_hdrs
        )
    ).status_code == 404

    # Owner creates connection
    resp = await client.post(f"/v1/workspaces/{ws_id}/databases", json=payload, headers=owner_hdrs)
    assert resp.status_code == 201, resp.text
    conn_data = resp.json()
    conn_id = conn_data["id"]
    assert "dsn" not in conn_data
    assert "encrypted_dsn" not in conn_data

    # Owner tests connection
    test_resp = await client.post(
        f"/v1/workspaces/{ws_id}/databases/{conn_id}/test", headers=owner_hdrs
    )
    assert test_resp.status_code == 200
    assert test_resp.json()["ok"] is True

    # Editor can introspect & curate schema docs, but cannot rotate DSN or delete!
    intro_resp = await client.post(
        f"/v1/workspaces/{ws_id}/databases/{conn_id}/introspect", headers=editor_hdrs
    )
    assert intro_resp.status_code == 200
    tables = intro_resp.json()
    assert len(tables) == 12
    acc_table = next(t for t in tables if t["table_name"] == "accounts")

    patch_doc = await client.patch(
        f"/v1/workspaces/{ws_id}/databases/{conn_id}/tables/{acc_table['id']}",
        json={"business_summary": CURATED_TABLE_DOCS["accounts"]["business_summary"]},
        headers=editor_hdrs,
    )
    assert patch_doc.status_code == 200
    assert patch_doc.json()["business_summary"] == "Customer accounts (B2B tenants)."

    # Editor cannot rotate DSN or delete
    assert (
        await client.patch(
            f"/v1/workspaces/{ws_id}/databases/{conn_id}",
            json={"dsn": f"sqlite:///{sqlite_file}"},
            headers=editor_hdrs,
        )
    ).status_code == 403
    assert (
        await client.delete(f"/v1/workspaces/{ws_id}/databases/{conn_id}", headers=editor_hdrs)
    ).status_code == 403

    # Viewer can list & run read-only query preview, but cannot curate or run writes
    list_resp = await client.get(f"/v1/workspaces/{ws_id}/databases", headers=viewer_hdrs)
    assert list_resp.status_code == 200
    assert len(list_resp.json()) == 1

    q_resp = await client.post(
        f"/v1/workspaces/{ws_id}/databases/{conn_id}/query",
        json={
            "sql": (
                "SELECT COUNT(*) AS n FROM accounts "
                "WHERE deleted_at IS NULL AND is_internal_test = 0"
            )
        },
        headers=viewer_hdrs,
    )
    assert q_resp.status_code == 200, q_resp.text
    assert q_resp.json()["rows"] == [{"n": 7}]

    bad_q = await client.post(
        f"/v1/workspaces/{ws_id}/databases/{conn_id}/query",
        json={"sql": "DROP TABLE orders"},
        headers=viewer_hdrs,
    )
    assert bad_q.status_code == 422

    # Owner deletes connection cleanly
    del_resp = await client.delete(
        f"/v1/workspaces/{ws_id}/databases/{conn_id}", headers=owner_hdrs
    )
    assert del_resp.status_code == 204


def test_grounding_gate_allows_bracketed_numbers_in_database_answers() -> None:
    from app.agents.harness import _grounding_failure

    answer = "Active invoices with status [1] or [3] total $2,300.00."
    assert _grounding_failure(answer, [], ["query_database"], "Unpaid total?") is None
    assert _grounding_failure(answer, [], ["find_documents"], "Unpaid total?") == "invalid_citation"
