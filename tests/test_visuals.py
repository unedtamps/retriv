from __future__ import annotations

import json
from typing import Any, cast

import pytest
from httpx import AsyncClient
from pydantic import ValidationError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.agents.chat import ChatTurn, ToolCall
from app.agents.harness import run_agent
from app.agents.runner import AgentRunManager
from app.agents.toolkit import AgentToolKit
from app.core.config import Settings
from app.infrastructure.storage import ArtifactStorage, ObjectStorage
from app.mcp.auth import McpPrincipal
from app.mcp.runtime import McpRuntime
from app.retrieval.navigation import DocumentNavigator
from app.retrieval.sql import CatalogueReader
from app.visuals import (
    VisualValidationError,
    render_visual_png,
    render_visual_svg,
    validate_visual_spec,
)
from app.visuals.renderer import _format_cell, _nice_ticks
from app.visuals.spec import VisualSpec
from tests.conftest import SeededEntities
from tests.test_agent import FakeChatProvider, FakeRetriever, seed_retrieval_result
from tests.test_agent_sessions import OWNER_PASSWORD, _login, _seed_model_config

ALL_KIND_SAMPLES: list[dict[str, Any]] = [
    {
        "kind": "bar",
        "title": "Quarterly Revenue",
        "subtitle": "FY24 vs FY25",
        "unit": "USD M",
        "labels": ["Q1", "Q2", "Q3", "Q4"],
        "series": [
            {"name": "FY24", "values": [120, 145, 160, 190], "color": "blue"},
            {"name": "FY25", "values": [135, 165, 185, 220], "color": "#2f7d6d"},
        ],
        "citations": [1, 2],
        "footnote": "Consolidated income statement",
    },
    {
        "kind": "horizontal_bar",
        "title": "Regional Revenue",
        "labels": ["North America", "EMEA", "APAC"],
        "series": [{"name": "Sales", "values": [61.3, 38.1, 42.5]}],
    },
    {
        "kind": "stacked_bar",
        "title": "Operating Cost Mix",
        "labels": ["2023", "2024", "2025"],
        "series": [
            {"name": "COGS", "values": [50, 55, 58]},
            {"name": "OpEx", "values": [30, 32, 35]},
        ],
    },
    {
        "kind": "line",
        "title": "Operating Margin",
        "unit": "%",
        "labels": ["Q1", "Q2", "Q3", "Q4"],
        "series": [{"name": "Margin", "values": [18.2, None, 21.0, 22.4]}],
    },
    {
        "kind": "area",
        "title": "Cumulative Free Cash Flow",
        "labels": ["Jan", "Feb", "Mar", "Apr"],
        "series": [{"name": "FCF", "values": [10, 24, 41, 65]}],
    },
    {
        "kind": "pie",
        "title": "Revenue Share",
        "labels": ["Cloud", "License", "Services"],
        "series": [{"name": "Share", "values": [58, 27, 15]}],
    },
    {
        "kind": "donut",
        "title": "Expense Breakdown",
        "unit": "USD M",
        "labels": ["R&D", "S&M", "G&A"],
        "series": [{"name": "Cost", "values": [44, 31, 15]}],
    },
    {
        "kind": "scatter",
        "title": "Growth vs Operating Margin",
        "x_label": "YoY Growth %",
        "y_label": "Margin %",
        "scatter_series": [
            {
                "name": "Segments",
                "points": [
                    {"x": 18.4, "y": 31.2, "label": "Cloud"},
                    {"x": 5.1, "y": 14.8, "label": "Legacy"},
                ],
            }
        ],
    },
    {
        "kind": "kpi",
        "title": "FY2025 Highlights",
        "metrics": [
            {
                "label": "Total Revenue",
                "value": "$391B",
                "delta": "+8.2%",
                "tone": "positive",
                "note": "YoY",
            },
            {
                "label": "Net Margin",
                "value": "25.4%",
                "delta": "-0.3pp",
                "tone": "negative",
            },
        ],
    },
    {
        "kind": "table",
        "title": "Segment Summary",
        "unit": "USD",
        "columns": [
            {"label": "Segment", "align": "left"},
            {"label": "Revenue", "align": "right", "format": "currency"},
            {"label": "YoY", "align": "right", "format": "percent"},
        ],
        "rows": [
            ["Cloud", 142.5, 18.4],
            ["Enterprise", 98.0, 7.2],
        ],
    },
]


@pytest.mark.parametrize("sample", ALL_KIND_SAMPLES, ids=[s["kind"] for s in ALL_KIND_SAMPLES])
def test_every_visual_kind_validates_and_renders_to_png(sample: dict[str, Any]) -> None:
    spec = validate_visual_spec(sample, visual_id="vis-1")
    rendered = render_visual_png(spec)
    assert rendered.spec.id == "vis-1"
    assert rendered.svg.startswith("<svg ")
    assert rendered.svg.endswith("</svg>")
    assert rendered.png.startswith(b"\x89PNG\r\n\x1a\n")
    assert rendered.width > 400
    assert rendered.height > 200
    assert sample["title"] in rendered.summary


def test_table_string_column_shorthand_and_named_colors() -> None:
    spec = validate_visual_spec(
        {
            "kind": "table",
            "title": "Compact Table",
            "columns": ["Product", "Units"],
            "rows": [["Widget A", 42], ["Widget B", 17]],
        }
    )
    assert [col.label for col in spec.columns] == ["Product", "Units"]

    bar = validate_visual_spec(
        {
            "kind": "bar",
            "title": "Named Color",
            "labels": ["A", "B"],
            "series": [{"name": "S1", "values": [1, 2], "color": "coral"}],
        }
    )
    assert bar.series[0].color == "#b3402a"


@pytest.mark.parametrize(
    "bad_payload,expected_fragment",
    [
        (
            {
                "kind": "bar",
                "title": "Mismatch",
                "labels": ["A", "B"],
                "series": [{"name": "S", "values": [1]}],
            },
            "entries",
        ),
        (
            {
                "kind": "bar",
                "title": "NaN",
                "labels": ["A"],
                "series": [{"name": "S", "values": [float("nan")]}],
            },
            "finite",
        ),
        (
            {
                "kind": "pie",
                "title": "Neg Pie",
                "labels": ["A", "B"],
                "series": [{"name": "S", "values": [10, -2]}],
            },
            "negative",
        ),
        (
            {
                "kind": "pie",
                "title": "Two Series Pie",
                "labels": ["A"],
                "series": [{"name": "S1", "values": [10]}, {"name": "S2", "values": [5]}],
            },
            "exactly one series",
        ),
        (
            {
                "kind": "stacked_bar",
                "title": "Neg Stack",
                "labels": ["A"],
                "series": [{"name": "S1", "values": [-5]}],
            },
            "non-negative",
        ),
        (
            {
                "kind": "table",
                "title": "Bad Row",
                "columns": ["A", "B"],
                "rows": [["only-one-cell"]],
            },
            "cells",
        ),
        (
            {"kind": "kpi", "title": "No Metrics", "metrics": []},
            "metrics",
        ),
        (
            {
                "kind": "bar",
                "title": "Bad Color",
                "labels": ["A"],
                "series": [{"name": "S", "values": [1], "color": "javascript:alert(1)"}],
            },
            "Invalid color",
        ),
    ],
)
def test_visual_spec_validation_rejects_malformed_inputs(
    bad_payload: dict[str, Any], expected_fragment: str
) -> None:
    with pytest.raises(VisualValidationError, match=expected_fragment):
        validate_visual_spec(bad_payload)


def test_visuals_reject_extreme_floats_and_format_percent() -> None:
    with pytest.raises(ValidationError):
        VisualSpec.model_validate(
            {
                "kind": "bar",
                "title": "Extreme",
                "labels": ["A", "B"],
                "series": [{"name": "S1", "values": [1e308, -1e308]}],
            }
        )
    lo, hi, ticks = _nice_ticks(-1e308, 1e308)
    assert len(ticks) >= 2
    assert lo <= hi
    assert _format_cell(12.0, "percent") == "12%"
    assert _format_cell(12.5, "percent") == "12.5%"


def test_svg_escapes_untrusted_text_and_truncates_large_static_tables() -> None:
    spec = validate_visual_spec(
        {
            "kind": "table",
            "title": 'Sales <script>alert("xss")</script> & More',
            "columns": ["Item", "Amount"],
            "rows": [[f"Row {i}", i * 10] for i in range(40)],
        }
    )
    svg = render_visual_svg(spec)
    assert "<script>" not in svg
    assert "&lt;script&gt;" in svg
    assert "Showing 28 of 40 rows" in svg


def _test_runtime(
    db_session_factory: async_sessionmaker[AsyncSession],
    settings: Settings,
    retriever: FakeRetriever,
) -> McpRuntime:
    return McpRuntime(
        settings=settings,
        session_factory=db_session_factory,
        retriever=retriever,
        navigator=cast(DocumentNavigator, None),
        row_query=None,
        catalogue_reader=cast(CatalogueReader, None),
        storage=cast(ObjectStorage, None),
        artifact_storage=cast(ArtifactStorage, None),
    )


async def test_agent_harness_streams_visual_event_and_cleans_citations(
    db_session_factory: async_sessionmaker[AsyncSession],
    entities: SeededEntities,
    settings: Settings,
) -> None:
    retriever = FakeRetriever()
    await seed_retrieval_result(retriever, entities.finance.id)
    runtime = _test_runtime(db_session_factory, settings, retriever)
    kit = AgentToolKit(
        runtime, McpPrincipal(user=entities.user, workspace_ids=[entities.finance.id])
    )
    provider = FakeChatProvider(
        [
            ChatTurn(
                content="",
                tool_calls=[
                    ToolCall(id="c1", name="search_context", arguments={"query": "revenue"})
                ],
            ),
            ChatTurn(
                content="",
                tool_calls=[
                    ToolCall(
                        id="c2",
                        name="create_visual",
                        arguments={
                            "kind": "bar",
                            "title": "Quarterly Revenue",
                            "unit": "USD M",
                            "labels": ["Q1", "Q2"],
                            "series": [{"name": "Revenue", "values": [120, 145]}],
                            "citations": [1, 99],
                        },
                    )
                ],
            ),
            ChatTurn(
                content="Q1 revenue was $120M and Q2 revenue grew to $145M [1].",
                tool_calls=[],
            ),
        ]
    )

    events = [
        event
        async for event in run_agent(
            provider=provider,
            kit=kit,
            history=[],
            message="Plot quarterly revenue from the Q4 report.",
        )
    ]

    visual_events = [event for event in events if event["type"] == "visual"]
    assert len(visual_events) == 1
    assert visual_events[0]["visual"]["id"] == "vis-1"
    assert visual_events[0]["visual"]["kind"] == "bar"

    final = events[-1]
    assert final["type"] == "final"
    assert len(final["visuals"]) == 1
    assert final["visuals"][0]["citations"] == [1]
    assert [source["index"] for source in final["sources"]] == [1]


async def test_agent_harness_recovers_when_create_visual_args_are_invalid(
    db_session_factory: async_sessionmaker[AsyncSession],
    entities: SeededEntities,
    settings: Settings,
) -> None:
    runtime = _test_runtime(db_session_factory, settings, FakeRetriever())
    kit = AgentToolKit(
        runtime, McpPrincipal(user=entities.user, workspace_ids=[entities.finance.id])
    )
    provider = FakeChatProvider(
        [
            ChatTurn(
                content="",
                tool_calls=[
                    ToolCall(
                        id="c1",
                        name="create_visual",
                        arguments={
                            "kind": "bar",
                            "title": "Broken",
                            "labels": ["Q1", "Q2"],
                            "series": [{"name": "S", "values": [10]}],
                        },
                    )
                ],
            ),
            ChatTurn(
                content="",
                tool_calls=[
                    ToolCall(
                        id="c2",
                        name="create_visual",
                        arguments={
                            "kind": "bar",
                            "title": "Fixed",
                            "labels": ["Q1", "Q2"],
                            "series": [{"name": "S", "values": [10, 20]}],
                        },
                    )
                ],
            ),
            ChatTurn(content="Here is the corrected bar chart.", tool_calls=[]),
        ]
    )

    events = [
        event
        async for event in run_agent(
            provider=provider,
            kit=kit,
            history=[],
            message="Make a bar chart",
        )
    ]

    tool_results = [event for event in events if event["type"] == "tool_result"]
    assert tool_results[0]["preview"].startswith("Rejected: Invalid visual specification:")
    assert "Visual vis-1 created" in tool_results[1]["preview"]
    assert "Already rendered to the user as an interactive card." in tool_results[1]["preview"]
    assert "Do not repeat its table or rows in Markdown" in tool_results[1]["preview"]
    assert events[-1]["type"] == "final"
    assert len(events[-1]["visuals"]) == 1
    assert events[-1]["visuals"][0]["title"] == "Fixed"


async def test_persistent_agent_session_stores_and_reloads_visuals(
    client: AsyncClient,
    app: Any,
    db_session_factory: async_sessionmaker[AsyncSession],
    entities: SeededEntities,
    settings: Settings,
) -> None:
    await _seed_model_config(db_session_factory)
    retriever = FakeRetriever()
    await seed_retrieval_result(retriever, entities.finance.id)
    app.state.mcp.set(_test_runtime(db_session_factory, settings, retriever))
    fake_provider = FakeChatProvider(
        [
            ChatTurn(
                content="",
                tool_calls=[ToolCall(id="c1", name="search_context", arguments={"query": "ARR"})],
            ),
            ChatTurn(
                content="",
                tool_calls=[
                    ToolCall(
                        id="c2",
                        name="create_visual",
                        arguments={
                            "kind": "kpi",
                            "title": "Key Metrics",
                            "metrics": [
                                {
                                    "label": "ARR",
                                    "value": "$42M",
                                    "delta": "+19% YoY",
                                    "tone": "positive",
                                }
                            ],
                            "citations": [1],
                        },
                    )
                ],
            ),
            ChatTurn(content="ARR reached $42M (+19% YoY) [1].", tool_calls=[]),
        ]
    )
    app.state.agent_runs = AgentRunManager(
        db_session_factory,
        provider_factory=lambda _cfg, _sid: fake_provider,
    )

    headers = await _login(client, entities.user.username, OWNER_PASSWORD)
    created = await client.post("/v1/agent/sessions", headers=headers, json={"title": "KPI check"})
    assert created.status_code == 201, created.text
    session_id = created.json()["id"]

    started = await client.post(
        f"/v1/agent/sessions/{session_id}/messages",
        headers=headers,
        json={"message": "Show ARR KPIs"},
    )
    assert started.status_code == 202, started.text
    run_id = started.json()["run"]["id"]

    stream = await client.get(f"/v1/agent/runs/{run_id}/events", headers=headers)
    assert stream.status_code == 200
    parsed_events = [
        json.loads(line.removeprefix("data: "))
        for line in stream.text.splitlines()
        if line.startswith("data: ")
    ]
    assert any(ev["type"] == "visual" and ev["visual"]["kind"] == "kpi" for ev in parsed_events)
    final_ev = parsed_events[-1]
    assert final_ev["type"] == "final"
    assert len(final_ev["visuals"]) == 1

    detail = await client.get(f"/v1/agent/sessions/{session_id}", headers=headers)
    assert detail.status_code == 200
    assistant_msgs = [m for m in detail.json()["messages"] if m["role"] == "assistant"]
    assert len(assistant_msgs) == 1
    assert len(assistant_msgs[0]["visuals"]) == 1
    assert assistant_msgs[0]["visuals"][0]["title"] == "Key Metrics"
    assert assistant_msgs[0]["visuals"][0]["metrics"][0]["value"] == "$42M"
