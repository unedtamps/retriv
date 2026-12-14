"""Real-request end-to-end journeys for Retriv.

Every test here exercises the full stack over real localhost TCP HTTP requests:
FastAPI (``uvicorn``) -> PostgreSQL + pgvector + ``retriv_reader`` RLS ->
real ``ProcessingWorker`` + ``SandboxedExtractor`` -> real embedding API
(``RETRIV_EMBEDDING_BASE_URL``, zero embedding mocks) -> real ``/mcp`` Streamable HTTP
and real agent SSE streaming.
"""

from __future__ import annotations

import json
from typing import Any

import httpx
import pytest

from app.mcp.schemas import (
    DescribeDocumentOutput,
    DocumentLinkOutput,
    DocumentOutlineOutput,
    FindDocumentsOutput,
    ListQueryableFilesOutput,
    ListWorkspacesOutput,
    QueryRowsOutput,
    ReadDocumentOutput,
    SearchChunksOutput,
)
from tests.e2e.conftest import (
    E2EEnv,
    make_docx_bytes,
    make_pdf_bytes,
    make_xlsx_bytes,
    parse_sse_events,
)

pytestmark = pytest.mark.e2e


async def test_e2e_auth_setup_rbac_and_revocation(e2e: E2EEnv) -> None:
    """First-admin setup, JWT + refresh rotation, workspace RBAC, and password-reset revocation."""
    status_before = await e2e.client.get("/v1/setup/status")
    assert status_before.status_code == 200
    assert status_before.json() == {"needs_admin": True, "setup_allowed": True}

    admin_headers = await e2e.bootstrap_admin()
    status_after = await e2e.client.get("/v1/setup/status")
    assert status_after.json()["needs_admin"] is False

    # Setup endpoint refuses a second admin.
    second_admin = await e2e.client.post(
        "/v1/setup/admin",
        json={"username": "admin2", "password": "AnotherPassword!2026"},
    )
    assert second_admin.status_code in (403, 409)

    owner = await e2e.create_user(admin_headers, username="ws_owner")
    alice = await e2e.create_user(admin_headers, username="alice")
    bob = await e2e.create_user(admin_headers, username="bob")
    finance = await e2e.create_workspace(
        admin_headers, slug="finance", name="Finance", owner_user_id=owner["id"]
    )
    legal = await e2e.create_workspace(
        admin_headers, slug="legal", name="Legal", owner_user_id=owner["id"]
    )
    await e2e.set_member(
        admin_headers, workspace_id=finance["id"], user_id=alice["id"], role="editor"
    )
    await e2e.set_member(admin_headers, workspace_id=legal["id"], user_id=bob["id"], role="viewer")

    alice_tokens = await e2e.login("alice", alice["initial_password"])
    alice_headers = {"Authorization": f"Bearer {alice_tokens['access_token']}"}
    bob_tokens = await e2e.login("bob", bob["initial_password"])
    bob_headers = {"Authorization": f"Bearer {bob_tokens['access_token']}"}

    # Refresh token rotates cleanly; replaying the old refresh token is rejected.
    refreshed = await e2e.client.post(
        "/v1/auth/refresh",
        json={"refresh_token": alice_tokens["refresh_token"]},
    )
    assert refreshed.status_code == 200, refreshed.text
    assert refreshed.json()["refresh_token"] != alice_tokens["refresh_token"]
    replayed = await e2e.client.post(
        "/v1/auth/refresh",
        json={"refresh_token": alice_tokens["refresh_token"]},
    )
    assert replayed.status_code == 401

    # Role capabilities & authorization boundaries hold over real HTTP.
    alice_ws = {
        w["slug"]: w
        for w in (await e2e.client.get("/v1/workspaces", headers=alice_headers)).json()["items"]
    }
    bob_ws = {
        w["slug"]: w
        for w in (await e2e.client.get("/v1/workspaces", headers=bob_headers)).json()["items"]
    }
    assert alice_ws["finance"]["can_download"] is True
    assert alice_ws["finance"]["can_delete"] is True
    assert alice_ws["legal"]["can_search_context"] is False
    assert bob_ws["legal"]["can_search_context"] is True
    assert bob_ws["legal"]["can_download"] is False
    assert bob_ws["legal"]["can_delete"] is False
    assert bob_ws["finance"]["can_search_context"] is False

    # Viewer cannot upload to Legal or list Finance documents.
    csv_bytes = b"item,amount\nDesk,120\n"
    bob_upload = await e2e.client.post(
        f"/v1/workspaces/{legal['id']}/documents",
        headers=bob_headers,
        files={"file": ("blocked.csv", csv_bytes, "text/csv")},
    )
    assert bob_upload.status_code == 403
    bob_cross = await e2e.client.get(
        f"/v1/workspaces/{finance['id']}/documents",
        headers=bob_headers,
    )
    assert bob_cross.status_code == 404

    # Password reset bumps auth_version and revokes Alice's JWT and active rk_ API key.
    alice_api_key = await e2e.create_api_key(alice_headers, name="alice-cli")
    listed = await e2e.mcp_call_tool(alice_api_key, "list_workspaces")
    assert listed["isError"] is False

    reset_resp = await e2e.client.post(
        f"/v1/admin/users/{alice['id']}/password",
        headers=admin_headers,
    )
    assert reset_resp.status_code == 200
    assert (await e2e.client.get("/v1/auth/me", headers=alice_headers)).status_code == 401

    revoked_mcp = await e2e.client.post(
        "/mcp",
        headers={"Authorization": f"Bearer {alice_api_key}"},
        json={"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
    )
    assert revoked_mcp.status_code == 401


async def test_e2e_tabular_csv_xlsx_json_and_real_postgres_rls(e2e: E2EEnv) -> None:
    """CSV, XLSX, and retriv-json ingest via real worker and enforce real Postgres RLS."""
    admin_headers = await e2e.bootstrap_admin()
    user_a = await e2e.create_user(admin_headers, username="analyst_a")
    user_b = await e2e.create_user(admin_headers, username="analyst_b")
    ws_a = await e2e.create_workspace(
        admin_headers, slug="ops-a", name="Ops A", owner_user_id=user_a["id"]
    )
    ws_b = await e2e.create_workspace(
        admin_headers, slug="ops-b", name="Ops B", owner_user_id=user_b["id"]
    )

    headers_a = await e2e.login_headers("analyst_a", user_a["initial_password"])
    headers_b = await e2e.login_headers("analyst_b", user_b["initial_password"])

    csv_payload = b"region,revenue\nAPAC,420\nEMEA,580\n"
    xlsx_payload = make_xlsx_bytes(
        {
            "Q1": [["dept", "spend"], ["Eng", 150], ["Sales", 90]],
            "Q2": [["dept", "spend"], ["Eng", 175], ["Sales", 110]],
        }
    )
    json_payload = json.dumps(
        {
            "protocol": "retriv-json",
            "version": 1,
            "tables": [
                {
                    "name": "invoices",
                    "columns": [
                        {"name": "invoice_no", "type": "string", "nullable": False},
                        {"name": "amount", "type": "number", "nullable": False},
                    ],
                    "records": [
                        {"invoice_no": "INV-01", "amount": 1250.5},
                        {"invoice_no": "INV-02", "amount": 875.0},
                    ],
                }
            ],
        }
    ).encode("utf-8")
    secret_csv = b"secret_code,salary\nTOP-SECRET,999999\n"

    up_csv = await e2e.client.post(
        f"/v1/workspaces/{ws_a['id']}/documents",
        headers=headers_a,
        files={"file": ("revenue.csv", csv_payload, "text/csv")},
    )
    up_xlsx = await e2e.client.post(
        f"/v1/workspaces/{ws_a['id']}/documents",
        headers=headers_a,
        files={
            "file": (
                "budget.xlsx",
                xlsx_payload,
                "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            )
        },
    )
    up_json = await e2e.client.post(
        f"/v1/workspaces/{ws_a['id']}/documents",
        headers=headers_a,
        files={"file": ("invoices.json", json_payload, "application/json")},
    )
    up_secret = await e2e.client.post(
        f"/v1/workspaces/{ws_b['id']}/documents",
        headers=headers_b,
        files={"file": ("payroll.csv", secret_csv, "text/csv")},
    )
    for resp in (up_csv, up_xlsx, up_json, up_secret):
        assert resp.status_code == 202, resp.text

    processed = await e2e.drain_worker()
    assert processed == 4

    activity = await e2e.client.get("/v1/processing-runs", headers=headers_a)
    assert activity.status_code == 200
    assert activity.json()["total"] == 0

    key_a = await e2e.create_api_key(headers_a, name="analyst-a-mcp")
    catalogue_res = await e2e.mcp_call_tool(key_a, "list_queryable_files")
    assert catalogue_res["isError"] is False
    catalogue = ListQueryableFilesOutput.model_validate(catalogue_res["structuredContent"])
    names = {item.filename for item in catalogue.files}
    assert names == {"revenue.csv", "budget.xlsx", "invoices.json"}
    assert "payroll.csv" not in names

    # Query CSV, XLSX sheet, and retriv-json table through real retriv_reader PostgreSQL role.
    csv_doc_id = up_csv.json()["id"]
    xlsx_doc_id = up_xlsx.json()["id"]
    json_doc_id = up_json.json()["id"]
    secret_doc_id = up_secret.json()["id"]

    csv_q = await e2e.mcp_call_tool(
        key_a,
        "query_rows",
        {
            "sql": (
                "SELECT SUM((data->>'revenue')::int) AS total "
                f"FROM document_rows WHERE document_id = '{csv_doc_id}'"
            )
        },
    )
    assert csv_q["isError"] is False
    assert QueryRowsOutput.model_validate(csv_q["structuredContent"]).rows == [{"total": 1000}]

    xlsx_q = await e2e.mcp_call_tool(
        key_a,
        "query_rows",
        {
            "sql": (
                "SELECT sheet, COUNT(*) AS cnt FROM document_rows "
                f"WHERE document_id = '{xlsx_doc_id}' GROUP BY sheet ORDER BY sheet"
            )
        },
    )
    assert xlsx_q["isError"] is False
    assert QueryRowsOutput.model_validate(xlsx_q["structuredContent"]).rows == [
        {"sheet": "Q1", "cnt": 2},
        {"sheet": "Q2", "cnt": 2},
    ]

    json_q = await e2e.mcp_call_tool(
        key_a,
        "query_rows",
        {
            "sql": (
                "SELECT data->>'invoice_no' AS inv FROM document_rows "
                f"WHERE document_id = '{json_doc_id}' AND sheet = 'invoices' "
                "ORDER BY row_number"
            )
        },
    )
    assert json_q["isError"] is False
    assert QueryRowsOutput.model_validate(json_q["structuredContent"]).rows == [
        {"inv": "INV-01"},
        {"inv": "INV-02"},
    ]

    # Real PostgreSQL RLS hides Workspace B's rows even if queried directly by document_id.
    cross_rls = await e2e.mcp_call_tool(
        key_a,
        "query_rows",
        {"sql": f"SELECT data FROM document_rows WHERE document_id = '{secret_doc_id}'"},
    )
    assert cross_rls["isError"] is False
    assert QueryRowsOutput.model_validate(cross_rls["structuredContent"]).rows == []

    # Read-only guard rejects writes.
    write_attempt = await e2e.mcp_call_tool(
        key_a,
        "query_rows",
        {"sql": "DELETE FROM document_rows"},
    )
    assert write_attempt["isError"] is True


async def test_e2e_pdf_docx_real_embeddings_semantic_search_download_and_delete(
    e2e: E2EEnv,
    require_real_embeddings: None,
) -> None:
    """PDF/DOCX pipeline with real embeddings, pgvector ranking, download, and cleanup."""
    del require_real_embeddings
    admin_headers = await e2e.bootstrap_admin()
    owner = await e2e.create_user(admin_headers, username="lead")
    ws_eng = await e2e.create_workspace(
        admin_headers, slug="engineering", name="Engineering", owner_user_id=owner["id"]
    )
    ws_hr = await e2e.create_workspace(
        admin_headers, slug="hr", name="HR", owner_user_id=owner["id"]
    )
    owner_headers = await e2e.login_headers("lead", owner["initial_password"])

    finance_pdf = make_pdf_bytes(
        "Treasury & Cash Flow Policy",
        [
            "Quarterly dividend payouts require board approval whenever free cash flow falls "
            "below twenty million dollars. Surplus treasury reserves are invested exclusively "
            "in short-term sovereign treasury bills maturing within ninety days.",
            "Foreign exchange hedging covers seventy-five percent of forecasted euro receivables.",
        ],
    )
    security_docx = make_docx_bytes(
        "Incident Response Playbook",
        [
            (
                "Credential Compromise",
                "Rotate compromised SSH keys and revoke active OAuth refresh tokens within "
                "fifteen minutes of detection. Preserve audit logs in immutable storage.",
            ),
            (
                "Postmortem",
                "Publish a blameless root-cause review within five business days after recovery.",
            ),
        ],
    )
    hr_pdf = make_pdf_bytes(
        "Parental Leave Guide",
        [
            "Full-time employees receive sixteen weeks of paid parental leave within the first "
            "twelve months following birth or adoption."
        ],
    )

    up_fin = await e2e.client.post(
        f"/v1/workspaces/{ws_eng['id']}/documents",
        headers=owner_headers,
        files={"file": ("treasury-policy.pdf", finance_pdf, "application/pdf")},
    )
    up_sec = await e2e.client.post(
        f"/v1/workspaces/{ws_eng['id']}/documents",
        headers=owner_headers,
        files={
            "file": (
                "incident-playbook.docx",
                security_docx,
                "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
            )
        },
    )
    up_hr = await e2e.client.post(
        f"/v1/workspaces/{ws_hr['id']}/documents",
        headers=owner_headers,
        files={"file": ("parental-leave.pdf", hr_pdf, "application/pdf")},
    )
    for resp in (up_fin, up_sec, up_hr):
        assert resp.status_code == 202, resp.text

    processed = await e2e.drain_worker()
    assert processed == 3

    fin_doc_id = up_fin.json()["id"]
    fin_detail = await e2e.client.get(
        f"/v1/workspaces/{ws_eng['id']}/documents/{fin_doc_id}",
        headers=owner_headers,
    )
    assert fin_detail.status_code == 200
    assert fin_detail.json()["status"] == "ready"

    # Real HTTP document search matches uploaded filename.
    doc_search = await e2e.client.get(
        "/v1/documents/search",
        headers=owner_headers,
        params={"q": "treasury"},
    )
    assert doc_search.status_code == 200
    assert any(item["document_id"] == fin_doc_id for item in doc_search.json()["items"])

    # Real semantic search via real embeddings + pgvector ranks the paraphrased finance doc #1.
    api_key = await e2e.create_api_key(owner_headers, name="semantic-key")
    sem_res = await e2e.mcp_call_tool(
        api_key,
        "search_context",
        {
            "query": "rules for investing excess cash reserves and currency hedging",
            "workspace_id": ws_eng["id"],
            "limit": 5,
        },
    )
    assert sem_res["isError"] is False
    sem_out = SearchChunksOutput.model_validate(sem_res["structuredContent"])
    assert len(sem_out.chunks) >= 1
    assert sem_out.chunks[0].document_id == fin_doc_id
    assert all(chunk.workspace_id == ws_eng["id"] for chunk in sem_out.chunks)

    # Literal text search finds exact phrase inside the DOCX.
    txt_res = await e2e.mcp_call_tool(
        api_key,
        "search_text",
        {"query": "blameless root-cause review", "workspace_id": ws_eng["id"]},
    )
    assert txt_res["isError"] is False
    txt_out = SearchChunksOutput.model_validate(txt_res["structuredContent"])
    assert any(chunk.filename == "incident-playbook.docx" for chunk in txt_out.chunks)

    # Direct HTTP download + MCP presigned link both return exact original PDF bytes.
    dl = await e2e.client.get(
        f"/v1/workspaces/{ws_eng['id']}/documents/{fin_doc_id}/download",
        headers=owner_headers,
    )
    assert dl.status_code == 200
    assert dl.content == finance_pdf

    link_res = await e2e.mcp_call_tool(
        api_key,
        "get_document_link",
        {"document_id": fin_doc_id, "workspace_id": ws_eng["id"]},
    )
    assert link_res["isError"] is False
    link_out = DocumentLinkOutput.model_validate(link_res["structuredContent"])
    assert link_out.link is not None
    async with httpx.AsyncClient() as raw_http:
        presigned_dl = await raw_http.get(link_out.link)
    assert presigned_dl.status_code == 200
    assert presigned_dl.content == finance_pdf

    api_key_dl = await e2e.client.get(
        link_out.url,
        headers={"Authorization": f"Bearer {api_key}"},
    )
    assert api_key_dl.status_code == 200
    assert api_key_dl.content == finance_pdf

    # Deduplicated link across 2 workspaces + reference-counted physical cleanup on last unlink.
    dup_link = await e2e.client.post(
        f"/v1/workspaces/{ws_hr['id']}/documents",
        headers=owner_headers,
        files={"file": ("treasury-copy.pdf", finance_pdf, "application/pdf")},
    )
    assert dup_link.status_code == 200
    assert dup_link.json()["id"] == fin_doc_id

    del_first = await e2e.client.delete(
        f"/v1/workspaces/{ws_eng['id']}/documents/{fin_doc_id}",
        headers=owner_headers,
    )
    assert del_first.status_code == 204
    await e2e.drain_worker()

    # Still downloadable from the second workspace!
    still_there = await e2e.client.get(
        f"/v1/workspaces/{ws_hr['id']}/documents/{fin_doc_id}/download",
        headers=owner_headers,
    )
    assert still_there.status_code == 200
    assert still_there.content == finance_pdf

    # Final unlink queues deletion and physically removes the object from storage.
    del_last = await e2e.client.delete(
        f"/v1/workspaces/{ws_hr['id']}/documents/{fin_doc_id}",
        headers=owner_headers,
    )
    assert del_last.status_code == 204
    assert await e2e.drain_worker() >= 1
    gone = await e2e.client.get(
        f"/v1/workspaces/{ws_hr['id']}/documents/{fin_doc_id}",
        headers=owner_headers,
    )
    assert gone.status_code == 404


async def test_e2e_mcp_streamable_http_full_tool_surface(
    e2e: E2EEnv,
    require_real_embeddings: None,
) -> None:
    """Real /mcp Streamable HTTP tools/list outputSchema + structuredContent across core tools."""
    del require_real_embeddings
    admin_headers = await e2e.bootstrap_admin()
    user = await e2e.create_user(admin_headers, username="mcpuser")
    ws = await e2e.create_workspace(
        admin_headers, slug="docs", name="Docs", owner_user_id=user["id"]
    )
    user_headers = await e2e.login_headers("mcpuser", user["initial_password"])

    handbook = make_docx_bytes(
        "Architecture Handbook",
        [
            ("Storage Layer", "All canonical objects are content-addressed by SHA-256 digest."),
            ("Search Layer", "Vector search runs in PostgreSQL over an HNSW pgvector index."),
        ],
    )
    up = await e2e.client.post(
        f"/v1/workspaces/{ws['id']}/documents",
        headers=user_headers,
        files={
            "file": (
                "handbook.docx",
                handbook,
                "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
            )
        },
    )
    assert up.status_code == 202
    doc_id = up.json()["id"]
    await e2e.drain_worker()

    api_key = await e2e.create_api_key(user_headers, name="mcp-surface")
    tools_resp = await e2e.mcp_request(api_key, "tools/list")
    tools = {t["name"]: t for t in tools_resp["result"]["tools"]}
    for expected in (
        "list_workspaces",
        "find_documents",
        "describe_document",
        "get_document_outline",
        "read_document",
        "search_context",
        "search_text",
        "list_queryable_files",
        "query_rows",
        "get_document_link",
        "list_images",
    ):
        assert expected in tools
        assert tools[expected].get("outputSchema", {}).get("type") == "object"

    ws_out = ListWorkspacesOutput.model_validate(
        (await e2e.mcp_call_tool(api_key, "list_workspaces"))["structuredContent"]
    )
    assert [w.slug for w in ws_out.workspaces] == ["docs"]

    found = FindDocumentsOutput.model_validate(
        (await e2e.mcp_call_tool(api_key, "find_documents", {"pattern": "handbook"}))[
            "structuredContent"
        ]
    )
    assert len(found.documents) == 1 and found.documents[0].document_id == doc_id

    desc = DescribeDocumentOutput.model_validate(
        (await e2e.mcp_call_tool(api_key, "describe_document", {"document_id": doc_id}))[
            "structuredContent"
        ]
    )
    assert desc.filename == "handbook.docx" and desc.status == "ready"

    outline = DocumentOutlineOutput.model_validate(
        (await e2e.mcp_call_tool(api_key, "get_document_outline", {"document_id": doc_id}))[
            "structuredContent"
        ]
    )
    assert len(outline.headings) >= 1

    read = ReadDocumentOutput.model_validate(
        (
            await e2e.mcp_call_tool(
                api_key,
                "read_document",
                {"document_id": doc_id, "start_ordinal": 0, "limit": 5},
            )
        )["structuredContent"]
    )
    assert len(read.chunks) >= 1
    assert "SHA-256" in " ".join(c.text for c in read.chunks)


async def test_e2e_agent_chat_sse_grounding_and_persistent_sessions(
    e2e: E2EEnv,
    require_real_embeddings: None,
) -> None:
    """Real agent session -> pgvector/embeddings tool call -> grounded SSE + DB history."""
    del require_real_embeddings
    admin_headers = await e2e.bootstrap_admin()
    user = await e2e.create_user(admin_headers, username="researcher")
    ws = await e2e.create_workspace(
        admin_headers, slug="research", name="Research", owner_user_id=user["id"]
    )
    user_headers = await e2e.login_headers("researcher", user["initial_password"])

    # Configure admin agent model pointing at LocalChatServer (runs real connection probe).
    model_cfg = await e2e.client.put(
        "/v1/admin/agent-model",
        headers=admin_headers,
        json={
            "provider": "custom",
            "base_url": e2e.chat_server.base_url,
            "api_key": "e2e-chat-secret-key-for-local-http-server",
            "model": "e2e-chat-model",
        },
    )
    assert model_cfg.status_code == 200, model_cfg.text
    assert model_cfg.json()["last_test_ok"] is True

    pdf_bytes = make_pdf_bytes(
        "Q4 Performance Summary",
        [
            "Annual recurring revenue reached 48.2 million dollars in Q4, representing a "
            "thirty-one percent year-over-year expansion driven by enterprise renewals."
        ],
    )
    up = await e2e.client.post(
        f"/v1/workspaces/{ws['id']}/documents",
        headers=user_headers,
        files={"file": ("q4-summary.pdf", pdf_bytes, "application/pdf")},
    )
    assert up.status_code == 202
    doc_id = up.json()["id"]
    await e2e.drain_worker()

    # Script deterministic 2-turn tool loop over real HTTP: call search_context -> cite [1].
    def _chat_turns(body: dict[str, Any], _call_idx: int) -> dict[str, Any]:
        has_tool_result = any(m.get("role") == "tool" for m in body.get("messages", []))
        if not has_tool_result:
            return {
                "content": None,
                "tool_calls": [
                    {
                        "id": "call-search-1",
                        "type": "function",
                        "function": {
                            "name": "search_context",
                            "arguments": json.dumps({"query": "Q4 annual recurring revenue"}),
                        },
                    }
                ],
            }
        return {
            "content": "Q4 annual recurring revenue reached 48.2 million dollars [1].",
            "tool_calls": [],
        }

    e2e.chat_server.set_handler(_chat_turns)

    session_resp = await e2e.client.post(
        "/v1/agent/sessions",
        headers=user_headers,
        json={"title": "Q4 ARR Check"},
    )
    assert session_resp.status_code == 201, session_resp.text
    session_id = session_resp.json()["id"]

    start_resp = await e2e.client.post(
        f"/v1/agent/sessions/{session_id}/messages",
        headers=user_headers,
        json={"message": "What was Q4 ARR?"},
    )
    assert start_resp.status_code == 202, start_resp.text
    run_id = start_resp.json()["run"]["id"]

    sse_resp = await e2e.client.get(
        f"/v1/agent/runs/{run_id}/events",
        headers=user_headers,
    )
    assert sse_resp.status_code == 200, sse_resp.text
    events = parse_sse_events(sse_resp.text)
    event_types = [e.get("type") for e in events]
    assert "tool_call" in event_types
    assert "tool_result" in event_types
    assert "final" in event_types

    final_event = next(e for e in events if e.get("type") == "final")
    assert "48.2 million" in final_event["content"]
    assert any(src["document_id"] == doc_id for src in final_event["sources"])

    # Persisted session in Postgres holds both user question and cited assistant answer.
    detail = await e2e.client.get(f"/v1/agent/sessions/{session_id}", headers=user_headers)
    assert detail.status_code == 200
    messages = detail.json()["messages"]
    assert [m["role"] for m in messages] == ["user", "assistant"]
    assert any(src["document_id"] == doc_id for src in messages[1]["sources"])


async def test_e2e_document_version_linking_and_superseded_signals(
    e2e: E2EEnv,
    require_real_embeddings: None,
) -> None:
    """Confirm version link over HTTP and verify superseded version_signal via real MCP search."""
    del require_real_embeddings
    admin_headers = await e2e.bootstrap_admin()
    owner = await e2e.create_user(admin_headers, username="auditor")
    ws = await e2e.create_workspace(
        admin_headers, slug="compliance", name="Compliance", owner_user_id=owner["id"]
    )
    owner_headers = await e2e.login_headers("auditor", owner["initial_password"])

    v1_pdf = make_pdf_bytes(
        "Data Retention Standard 2025",
        [
            "Customer access logs must be retained for ninety days in encrypted cold archives "
            "before scheduled cryptographic erasure under the 2025 retention standard."
        ],
    )
    v2_pdf = make_pdf_bytes(
        "Data Retention Standard 2026",
        [
            "Customer access logs must be retained for one hundred eighty days in encrypted cold "
            "archives before scheduled cryptographic erasure under the 2026 retention standard."
        ],
    )

    up_v1 = await e2e.client.post(
        f"/v1/workspaces/{ws['id']}/documents",
        headers=owner_headers,
        files={"file": ("data-retention-standard-2025.pdf", v1_pdf, "application/pdf")},
    )
    up_v2 = await e2e.client.post(
        f"/v1/workspaces/{ws['id']}/documents",
        headers=owner_headers,
        files={"file": ("data-retention-standard-2026.pdf", v2_pdf, "application/pdf")},
    )
    assert up_v1.status_code == 202 and up_v2.status_code == 202
    v1_id = up_v1.json()["id"]
    v2_id = up_v2.json()["id"]
    await e2e.drain_worker()

    # If the worker auto-detected a pending suggestion, confirm it; otherwise link explicitly.
    suggestions_resp = await e2e.client.get(
        f"/v1/workspaces/{ws['id']}/documents/version-suggestions",
        headers=owner_headers,
    )
    assert suggestions_resp.status_code == 200
    suggestions = suggestions_resp.json()["items"]
    if suggestions:
        confirm_resp = await e2e.client.post(
            f"/v1/workspaces/{ws['id']}/documents/version-suggestions/{suggestions[0]['id']}/confirm",
            headers=owner_headers,
            json={"relation_kind": "supersedes", "newer_document_id": v2_id},
        )
        assert confirm_resp.status_code == 200, confirm_resp.text
    else:
        link_resp = await e2e.client.post(
            f"/v1/workspaces/{ws['id']}/documents/{v2_id}/versions/link",
            headers=owner_headers,
            json={"related_document_id": v1_id, "relation_kind": "supersedes"},
        )
        assert link_resp.status_code == 200, link_resp.text

    # Querying the superseded 2025 document via real MCP surfaces the version_signal!
    api_key = await e2e.create_api_key(owner_headers, name="versions-key")
    res = await e2e.mcp_call_tool(
        api_key,
        "search_context",
        {
            "query": "how long are customer access logs kept in cold archives",
            "document_id": v1_id,
            "include_superseded": True,
        },
    )
    assert res["isError"] is False
    out = SearchChunksOutput.model_validate(res["structuredContent"])
    assert len(out.chunks) >= 1
    signal = out.chunks[0].version_signal
    assert signal is not None
    assert signal.status == "superseded"
    assert signal.latest_document_id == v2_id
    assert signal.latest_filename == "data-retention-standard-2026.pdf"


async def test_e2e_telegram_bot_login_chat_citations_and_logout(
    e2e_telegram: E2EEnv,
    require_real_embeddings: None,
) -> None:
    """Real TelegramPoller + TelegramBot + real embeddings + citation PNG/PDF + logout."""
    del require_real_embeddings
    tg = e2e_telegram.telegram_server
    assert tg is not None

    # Bootstrap admin, user, workspace, real PDF with real embeddings, and agent model.
    admin_headers = await e2e_telegram.bootstrap_admin()
    user = await e2e_telegram.create_user(admin_headers, username="tg_analyst")
    ws = await e2e_telegram.create_workspace(
        admin_headers, slug="tg-finance", name="TG Finance", owner_user_id=user["id"]
    )
    user_headers = await e2e_telegram.login_headers("tg_analyst", user["initial_password"])

    pdf_bytes = make_pdf_bytes(
        "Board Dividend Resolution",
        [
            "The board approved a special dividend of four dollars fifty cents per share "
            "payable on December fifteenth to shareholders of record."
        ],
    )
    up = await e2e_telegram.client.post(
        f"/v1/workspaces/{ws['id']}/documents",
        headers=user_headers,
        files={"file": ("dividend-resolution.pdf", pdf_bytes, "application/pdf")},
    )
    assert up.status_code == 202
    await e2e_telegram.drain_worker()

    model_cfg = await e2e_telegram.client.put(
        "/v1/admin/agent-model",
        headers=admin_headers,
        json={
            "provider": "custom",
            "base_url": e2e_telegram.chat_server.base_url,
            "api_key": "e2e-chat-secret-key-for-telegram-test",
            "model": "e2e-chat-model",
        },
    )
    assert model_cfg.status_code == 200 and model_cfg.json()["last_test_ok"] is True
    api_key = await e2e_telegram.create_api_key(user_headers, name="telegram-bot")

    # 1. Unauthenticated message is prompted to /login.
    tg.push_message("What is the special dividend?")
    unauth_reply = await tg.wait_for_call("sendMessage", count=1)
    assert "/login" in unauth_reply["payload"]["text"]

    # 2. /login <api-key> binds the Telegram account and deletes the message carrying the key.
    login_msg_id = tg.push_message(f"/login {api_key}")
    login_reply = await tg.wait_for_call("sendMessage", count=2)
    assert "tg_analyst" in login_reply["payload"]["text"]
    del_call = await tg.wait_for_call("deleteMessage", count=1)
    assert del_call["payload"]["message_id"] == login_msg_id

    # 3. Ask a question -> real TelegramPoller -> real search_context (real embeddings) ->
    #    HTML reply + inline citation & download buttons.
    def _tg_chat_turns(body: dict[str, Any], _idx: int) -> dict[str, Any]:
        has_tool = any(m.get("role") == "tool" for m in body.get("messages", []))
        if not has_tool:
            return {
                "content": None,
                "tool_calls": [
                    {
                        "id": "tg-call-1",
                        "type": "function",
                        "function": {
                            "name": "search_context",
                            "arguments": json.dumps({"query": "special dividend per share"}),
                        },
                    }
                ],
            }
        return {
            "content": "The board approved a special dividend of $4.50 per share [1].",
            "tool_calls": [],
        }

    e2e_telegram.chat_server.set_handler(_tg_chat_turns)

    tg.push_message("How much is the special dividend?")
    answer_call = await tg.wait_for_call("sendMessage", count=3)
    assert "$4.50" in answer_call["payload"]["text"]
    assert len(tg.calls_for("sendChatAction")) >= 1

    keyboard = answer_call["payload"]["reply_markup"]["inline_keyboard"]
    buttons = [btn for row in keyboard for btn in row]
    cite_btn = next(b for b in buttons if str(b["callback_data"]).startswith("cit:"))
    doc_btn = next(b for b in buttons if str(b["callback_data"]).startswith("doc:"))

    # 4. Tap the [1] citation button -> bot answers callback and uploads a real rendered PNG.
    tg.push_callback_query(cite_btn["callback_data"], message_id=answer_call["message_id"])
    photo_call = await tg.wait_for_call("sendPhoto", count=1)
    assert len(tg.calls_for("answerCallbackQuery")) >= 1
    _photo_name, photo_bytes = photo_call["files"]["photo"]
    assert photo_bytes.startswith(b"\x89PNG\r\n\x1a\n")

    # 5. Tap the document download button twice: 1st uploads real PDF bytes, 2nd reuses file_id.
    tg.push_callback_query(doc_btn["callback_data"], message_id=answer_call["message_id"])
    first_doc = await tg.wait_for_call("sendDocument", count=1)
    uploaded_name, uploaded_bytes = first_doc["files"]["document"]
    assert uploaded_name == "dividend-resolution.pdf"
    assert uploaded_bytes == pdf_bytes

    tg.push_callback_query(doc_btn["callback_data"], message_id=answer_call["message_id"])
    second_doc = await tg.wait_for_call("sendDocument", count=2)
    assert second_doc["files"] == {}
    assert str(second_doc["payload"]["document"]).startswith("tg-file-")

    # 6. /logout disconnects the chat; next question asks to /login again.
    tg.push_message("/logout")
    logout_reply = await tg.wait_for_call("sendMessage", count=4)
    assert "Logged out" in logout_reply["payload"]["text"]

    tg.push_message("Still connected?")
    after_logout = await tg.wait_for_call("sendMessage", count=5)
    assert "/login" in after_logout["payload"]["text"]
