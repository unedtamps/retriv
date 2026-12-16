"""Bitemporal ``as_of`` filtering across the agent harness and MCP surface.

The lower layers are exercised by their own suites; what is checked here is the
surface this worker owns: the ``as_of`` argument parser, the four tool
definitions that forward it, the text the model reads, the structured payload a
client validates, and the ``tools/list`` schema that advertises it.

Every assertion for the ``as_of is None`` path pins the pre-existing output, so
a caller that never passes a date sees exactly the text it saw before.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, date, datetime
from types import SimpleNamespace
from typing import Any
from uuid import UUID, uuid4

import pytest

from app.agents import toolkit as toolkit_module
from app.agents.harness import _date_argument, _execute_tool, _tool_specs
from app.agents.toolkit import AgentToolKit, ToolRejection
from app.db.models import VERSION_RELATION_SUPERSEDES, Workspace
from app.documents.search import DocumentSummary
from app.documents.version_temporal import temporal_status_at
from app.documents.version_types import (
    DocumentVersionSignal,
    VersionGroupDetail,
    VersionMemberInfo,
)
from app.documents.versions import link_document_versions
from app.mcp.documents import format_documents
from app.mcp.overview import DocumentReport, format_document_report
from app.mcp.schemas import DescribeDocumentOutput, FindDocumentsOutput
from tests.test_mcp import McpEnv, _seed_processed_document, text_of
from tests.test_mcp import mcp as _shared_mcp_fixture  # noqa: F401

AS_OF = date(2026, 7, 5)


# --- _date_argument ---------------------------------------------------------


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("2026-07-05", AS_OF),
        (" 2026-01-01 ", date(2026, 1, 1)),
        (AS_OF, AS_OF),
        (None, None),
    ],
    ids=["iso", "padded", "date", "none"],
)
def test_date_argument_accepts_iso_dates(raw: Any, expected: date | None) -> None:
    assert _date_argument({"as_of": raw}, "as_of") == expected


def test_date_argument_is_none_when_the_key_is_absent() -> None:
    assert _date_argument({}, "as_of") is None


@pytest.mark.parametrize(
    "raw",
    ["2026-02-30", "July 5", "2026/07/05", "05-07-2026", 123, "", True],
    ids=["impossible-day", "month-name", "slashes", "day-first", "int", "empty", "bool"],
)
def test_date_argument_rejects_anything_but_an_iso_date(raw: Any) -> None:
    with pytest.raises(ToolRejection) as raised:
        _date_argument({"as_of": raw}, "as_of")

    assert str(raised.value) == ("The 'as_of' argument must be an ISO date in YYYY-MM-DD format.")


# --- _execute_tool forwarding ----------------------------------------------


class _RecordingKit:
    """Records the keyword arguments ``_execute_tool`` forwards to the kit."""

    default_search_limit = 5

    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []

    async def search_context(self, **kwargs: Any) -> str:
        self.calls.append(("search_context", kwargs))
        return "ok"

    async def search_text(self, **kwargs: Any) -> str:
        self.calls.append(("search_text", kwargs))
        return "ok"

    async def find_documents(self, **kwargs: Any) -> str:
        self.calls.append(("find_documents", kwargs))
        return "ok"

    async def describe_document(self, **kwargs: Any) -> str:
        self.calls.append(("describe_document", kwargs))
        return "ok"


_AS_OF_TOOLS: dict[str, dict[str, Any]] = {
    "search_context": {"query": "revenue"},
    "search_text": {"query": "Pasal 7"},
    "find_documents": {"pattern": "policy"},
    "describe_document": {"document_id": str(uuid4())},
}


@pytest.mark.parametrize("name", sorted(_AS_OF_TOOLS))
async def test_execute_tool_forwards_a_valid_as_of(name: str) -> None:
    kit: Any = _RecordingKit()
    await _execute_tool(kit, name, {**_AS_OF_TOOLS[name], "as_of": "2026-07-05"})

    recorded = kit.calls[0][1]
    assert recorded["as_of"] == AS_OF


@pytest.mark.parametrize("name", sorted(_AS_OF_TOOLS))
async def test_execute_tool_omits_as_of_when_the_call_does(name: str) -> None:
    kit: Any = _RecordingKit()
    await _execute_tool(kit, name, dict(_AS_OF_TOOLS[name]))

    assert kit.calls[0][1]["as_of"] is None


@pytest.mark.parametrize("name", sorted(_AS_OF_TOOLS))
async def test_execute_tool_rejects_an_invalid_as_of_before_calling_the_kit(name: str) -> None:
    kit: Any = _RecordingKit()
    with pytest.raises(ToolRejection):
        await _execute_tool(kit, name, {**_AS_OF_TOOLS[name], "as_of": "2026-02-30"})

    assert kit.calls == []


def test_the_harness_tool_schemas_advertise_as_of() -> None:
    by_name = {
        spec["function"]["name"]: spec["function"]["parameters"]
        for spec in _tool_specs(row_queries=False)
    }
    for name in _AS_OF_TOOLS:
        assert "as_of" in by_name[name]["properties"], name
        assert "as_of" not in by_name[name].get("required", []), name
    assert "as_of" not in by_name["read_document"]["properties"]


# --- describe_document structured output -----------------------------------


@dataclass
class _StubDocument:
    id: UUID
    detected_media_type: str = "application/pdf"
    size_bytes: int = 128
    created_at: datetime = datetime(2025, 6, 1, tzinfo=UTC)
    active_processing_run_id: UUID | None = None
    deleted_at: datetime | None = None


@dataclass
class _StubLink:
    workspace_id: UUID
    filename: str
    deleted_at: datetime | None = None


@dataclass
class _StubWorkspace:
    name: str = "Legal"


class _StubSession:
    async def get(self, model: Any, key: Any) -> Any:
        del key
        return _StubWorkspace() if model is Workspace else None

    async def scalar(self, statement: Any) -> int:
        del statement
        return 0


class _StubNavigator:
    async def outline(self, **_kwargs: Any) -> Any:
        return SimpleNamespace(page_count=4, section_count=2)


def _version_group(document_ids: list[UUID], as_of: date | None) -> VersionGroupDetail:
    """Three superseding members: retired, current, and not yet effective."""
    windows = [
        (date(2025, 1, 1), date(2026, 1, 1)),
        (date(2026, 1, 1), date(2026, 8, 1)),
        (date(2026, 8, 1), None),
    ]
    members = [
        VersionMemberInfo(
            document_id=document_id,
            filename=f"policy-v{rank}.pdf",
            title=None,
            period_label=f"P{rank}",
            effective_date=None,
            version_label=f"v{rank}",
            version_rank=rank,
            is_latest=rank == len(document_ids),
            version_note=None,
            linked_at=datetime(2025, 1, 1, tzinfo=UTC),
            created_at=datetime(2025, 1, 1, tzinfo=UTC),
            valid_from=valid_from,
            valid_to=valid_to,
            temporal_status=(
                temporal_status_at(as_of, valid_from=valid_from, valid_to=valid_to)
                if as_of is not None
                else None
            ),
        )
        for rank, (document_id, (valid_from, valid_to)) in enumerate(
            zip(document_ids, windows, strict=True), start=1
        )
    ]
    return VersionGroupDetail(
        group_id=uuid4(),
        name="Policy",
        relation_kind=VERSION_RELATION_SUPERSEDES,
        members=members,
    )


@asynccontextmanager
async def _kit_for(
    monkeypatch: pytest.MonkeyPatch,
    *,
    document_ids: list[UUID],
    as_of: date | None,
    current: UUID,
) -> AsyncIterator[AgentToolKit]:
    """An ``AgentToolKit`` whose document rows and version group are stubbed."""
    workspace_id = uuid4()
    document = _StubDocument(id=current)
    link = _StubLink(workspace_id=workspace_id, filename="policy-v2.pdf")

    async def fake_scoped_document(*_args: Any, **_kwargs: Any) -> tuple[Any, Any]:
        return document, link

    async def fake_detail(*_args: Any, **kwargs: Any) -> tuple[VersionGroupDetail, None]:
        assert kwargs["as_of"] == as_of
        return _version_group(document_ids, as_of), None

    monkeypatch.setattr(toolkit_module, "_scoped_document", fake_scoped_document)
    monkeypatch.setattr(toolkit_module, "load_document_version_detail", fake_detail)

    @asynccontextmanager
    async def session_factory() -> AsyncIterator[_StubSession]:
        yield _StubSession()

    runtime = SimpleNamespace(
        session_factory=session_factory,
        navigator=_StubNavigator(),
        row_query=None,
    )
    principal = SimpleNamespace(workspace_ids=[workspace_id], user=SimpleNamespace(id=uuid4()))
    yield AgentToolKit(runtime, principal)  # type: ignore[arg-type]


async def test_describe_document_surfaces_temporal_statuses(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    document_ids = [uuid4(), uuid4(), uuid4()]
    async with _kit_for(
        monkeypatch, document_ids=document_ids, as_of=AS_OF, current=document_ids[1]
    ) as kit:
        result = await kit.describe_document_structured(document_id=document_ids[1], as_of=AS_OF)

    assert "as_of: 2026-07-05" in result.text
    assert "status=ACTIVE @ 2026-07-05" in result.text
    assert "(RETIRED," in result.text
    assert "(ACTIVE @ 2026-07-05," in result.text
    assert "(FUTURE," in result.text

    payload = result.structured
    assert payload.as_of == "2026-07-05"
    assert payload.version_temporal_status == "ACTIVE @ 2026-07-05"
    siblings = {item.document_id: item for item in payload.version_siblings}
    retired, active, future = (siblings[str(document_id)] for document_id in document_ids)
    assert retired.temporal_status == "RETIRED"
    assert retired.valid_from == "2025-01-01"
    assert retired.valid_to == "2026-01-01"
    assert active.temporal_status == "ACTIVE @ 2026-07-05"
    assert active.valid_to == "2026-08-01"
    assert future.temporal_status == "FUTURE"
    assert future.valid_from == "2026-08-01"
    assert future.valid_to is None


async def test_describe_document_without_as_of_is_unchanged(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    document_ids = [uuid4(), uuid4(), uuid4()]
    async with _kit_for(
        monkeypatch, document_ids=document_ids, as_of=None, current=document_ids[1]
    ) as kit:
        result = await kit.describe_document_structured(document_id=document_ids[1])

    assert "as_of:" not in result.text
    assert "RETIRED" not in result.text
    assert "FUTURE" not in result.text
    assert "version_group: Policy (relation=supersedes, status=superseded)" in result.text

    payload = result.structured
    assert payload.as_of is None
    assert payload.version_temporal_status is None
    assert all(item.temporal_status is None for item in payload.version_siblings)


# --- format_documents -------------------------------------------------------


def _summary(*, signal: DocumentVersionSignal | None = None) -> DocumentSummary:
    return DocumentSummary(
        document_id=uuid4(),
        workspace_id=uuid4(),
        workspace_name="Legal",
        filename="policy.pdf",
        media_type="application/pdf",
        size_bytes=1024,
        status="ready",
        row_count=0,
        created_at=datetime(2025, 6, 1, tzinfo=UTC),
        version_signal=signal,
    )


def _signal(**overrides: Any) -> DocumentVersionSignal:
    values: dict[str, Any] = {
        "group_id": uuid4(),
        "group_name": "Policy",
        "relation_kind": VERSION_RELATION_SUPERSEDES,
        "version_rank": 2,
        "version_count": 3,
        "is_latest": False,
        "is_superseded": True,
        "latest_document_id": uuid4(),
        "latest_filename": "policy-v3.pdf",
        "latest_period_label": "P3",
    }
    values.update(overrides)
    return DocumentVersionSignal(**values)


def test_format_documents_without_as_of_is_byte_for_byte_the_old_output() -> None:
    sig = _signal()
    summary = _summary(signal=sig)
    body = format_documents([summary], total=1, pattern="policy")

    assert body == (
        "Documents matching 'policy':\n"
        f"  [{summary.document_id}]  policy.pdf  workspace_id={summary.workspace_id}  "
        f'status=ready  1024 bytes  version="superseded (latest: policy-v3.pdf '
        f'[{sig.latest_document_id}])"\n\n'
    )


def test_format_documents_with_as_of_reports_the_temporal_state() -> None:
    summary = _summary(
        signal=_signal(
            temporal_status="ACTIVE @ 2026-07-05",
            valid_from=date(2026, 1, 1),
            valid_to=date(2026, 8, 1),
        )
    )
    body = format_documents([summary], total=1, pattern="policy", as_of=AS_OF)

    assert body.startswith("Documents matching 'policy' (as of 2026-07-05):")
    assert 'version="ACTIVE @ 2026-07-05 (v2 of 3, 2026-01-01 to 2026-08-01)"' in body


def test_format_documents_with_as_of_mentions_the_date_in_the_empty_message() -> None:
    assert format_documents([], total=0, pattern="policy", as_of=AS_OF) == (
        "No document matching 'policy' (by filename or metadata) "
        "is in scope for this API key as of 2026-07-05.\n\n"
    )
    assert format_documents([], total=0, pattern=None, as_of=AS_OF) == (
        "No documents are in scope for this API key as of 2026-07-05.\n\n"
    )


def test_format_documents_empty_message_is_unchanged_without_as_of() -> None:
    assert format_documents([], total=0, pattern="policy") == (
        "No document matching 'policy' (by filename or metadata) is in scope for this API key.\n\n"
    )


# --- format_document_report -------------------------------------------------


def _report(**overrides: Any) -> DocumentReport:
    values: dict[str, Any] = {
        "filename": "policy-v2.pdf",
        "document_id": uuid4(),
        "workspace_name": "Legal",
        "workspace_id": uuid4(),
        "media_type": "application/pdf",
        "size_bytes": 1024,
        "uploaded_at": None,
        "status": "ready",
        "pipeline": None,
        "chunks": 3,
        "embedded_chunks": 3,
        "pages": 4,
        "sections": 2,
        "images": 0,
        "described_images": 0,
        "rows": 0,
        "columns": [],
        "last_error": None,
        "queryable": False,
        "row_stored": False,
        "version_group_name": "Policy",
        "version_relation": "supersedes",
        "version_is_latest": False,
        "version_siblings": ["[id] policy-v1.pdf"],
    }
    values.update(overrides)
    return DocumentReport(**values)


def test_format_document_report_without_as_of_is_unchanged() -> None:
    body = format_document_report(_report())

    assert "as_of:" not in body
    assert "version_group: Policy (relation=supersedes, status=superseded)" in body


def test_format_document_report_with_as_of_reports_the_temporal_state() -> None:
    body = format_document_report(
        _report(as_of=AS_OF, version_temporal_status="ACTIVE @ 2026-07-05")
    )

    assert "as_of: 2026-07-05" in body
    assert "version_group: Policy (relation=supersedes, status=ACTIVE @ 2026-07-05)" in body


def test_format_document_report_with_as_of_keeps_the_derived_state_when_unknown() -> None:
    body = format_document_report(_report(as_of=AS_OF))

    assert "as_of: 2026-07-05" in body
    assert "status=superseded" in body


# --- tools/list: the MCP schema advertises as_of ---------------------------


async def test_mcp_tools_advertise_as_of(mcp: McpEnv) -> None:
    listed = await mcp.session.request(mcp.alice_key, "tools/list", {})
    tools = {tool["name"]: tool for tool in listed["result"]["tools"]}

    for name in _AS_OF_TOOLS:
        schema = tools[name]["inputSchema"]
        assert "as_of" in schema["properties"], name
        assert "YYYY-MM-DD" in schema["properties"]["as_of"]["description"], name
        assert "as_of" not in schema.get("required", []), name
    assert "as_of" not in tools["read_document"]["inputSchema"]["properties"]


# --- real DB: as_of reaches the version loader and the catalogue -----------


async def _seed_two_revisions(mcp: McpEnv) -> tuple[UUID, UUID]:
    """One superseding version group, with ``valid_to`` derived from the link."""
    older = await _seed_processed_document(
        mcp, filename="policy-2024.pdf", entries=[("old", ["Policy"], 1)]
    )
    newer = await _seed_processed_document(
        mcp, filename="policy-2025.pdf", entries=[("new", ["Policy"], 1)]
    )
    async with mcp.session_factory() as session, session.begin():
        await link_document_versions(
            session,
            workspace_id=mcp.entities.legal.id,
            older_document_id=older,
            newer_document_id=newer,
            relation_kind=VERSION_RELATION_SUPERSEDES,
            actor_user_id=mcp.entities.user.id,
            commit=False,
        )
    return older, newer


async def test_describe_document_as_of_reads_the_real_version_group(mcp: McpEnv) -> None:
    older, newer = await _seed_two_revisions(mcp)
    today = datetime.now(UTC).date()

    result = await mcp.session.call(
        mcp.alice_key,
        "describe_document",
        workspace_id=str(mcp.entities.legal.id),
        document_id=str(older),
        as_of=today.isoformat(),
    )
    payload = DescribeDocumentOutput.model_validate(result["structuredContent"])

    assert payload.as_of == today.isoformat()
    assert payload.version_temporal_status == "RETIRED"
    siblings = {item.document_id: item for item in payload.version_siblings}
    assert siblings[str(older)].temporal_status == "RETIRED"
    assert siblings[str(newer)].temporal_status == f"ACTIVE @ {today.isoformat()}"
    assert f"as_of: {today.isoformat()}" in text_of(result)
    assert "status=RETIRED" in text_of(result)


async def test_find_documents_as_of_keeps_only_the_version_current_that_day(
    mcp: McpEnv,
) -> None:
    older, newer = await _seed_two_revisions(mcp)
    today = datetime.now(UTC).date()

    result = await mcp.session.call(mcp.alice_key, "find_documents", as_of=today.isoformat())
    payload = FindDocumentsOutput.model_validate(result["structuredContent"])

    assert payload.as_of == today.isoformat()
    listed = {item.document_id: item for item in payload.documents}
    assert str(newer) in listed
    assert str(older) not in listed
    assert listed[str(newer)].temporal_status == f"ACTIVE @ {today.isoformat()}"
    assert f"(as of {today.isoformat()})" in text_of(result)
