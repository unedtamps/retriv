"""Behavioral prompt-caching and tool-dedup guarantees for the agent loop."""

from __future__ import annotations

import json
from typing import Any, cast
from uuid import UUID

from app.agents.chat import ChatProvider, ChatTurn, ToolCall, UsageStats
from app.agents.harness import (
    _assistant_message,
    _system_prompt,
    _tool_specs,
    run_agent,
)
from app.agents.toolkit import AgentToolKit, ServedSource, ToolOutcome
from tests.helpers import make_served_source

_DOC_A = UUID("00000000-0000-0000-0000-00000000000a")
_WORKSPACE = UUID("00000000-0000-0000-0000-0000000000ff")


def _tool_turn(*calls: tuple[str, str, dict[str, Any]]) -> ChatTurn:
    return ChatTurn(
        content=None,
        tool_calls=[
            ToolCall(id=call_id, name=name, arguments=arguments)
            for call_id, name, arguments in calls
        ],
    )


class _ScriptedProvider:
    """A chat provider that replays turns and records every request."""

    supports_tool_choice = False

    def __init__(self, turns: list[ChatTurn]) -> None:
        self.turns = list(turns)
        self.prompts: list[list[dict[str, Any]]] = []
        self.requests: list[dict[str, Any]] = []

    async def complete(
        self,
        *,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        temperature: float | None = None,
        tool_choice: str | None = None,
    ) -> ChatTurn:
        del temperature
        self.prompts.append(json.loads(json.dumps(messages)))
        self.requests.append({"tools": tools, "tool_choice": tool_choice})
        return self.turns.pop(0)

    async def aclose(self) -> None:
        return None


class _RecordingKit:
    """A tool kit whose read-only tools return canned, citable output."""

    row_queries = True
    default_search_limit = 8

    def __init__(self) -> None:
        self.find_documents_calls = 0

    def _source(self) -> ServedSource:
        return make_served_source(
            index=1,
            chunk_id=UUID("00000000-0000-0000-0000-0000000000c1"),
            document_id=_DOC_A,
            workspace_id=_WORKSPACE,
            filename="report.pdf",
            ordinal=3,
            section_path=["Revenue"],
            page_numbers=[2],
        )

    async def search_context(self, **kwargs: Any) -> ToolOutcome:
        del kwargs
        body = "Net revenue rose by a tenth in the period under review. " * 40
        return ToolOutcome(text=f"[1] {body}", sources=(self._source(),))

    async def read_document(self, **kwargs: Any) -> ToolOutcome:
        del kwargs
        body = "Section text continues with detail about the reported figures. " * 40
        return ToolOutcome(text=f"[1] {body}", sources=(self._source(),))

    async def find_documents(self, **kwargs: Any) -> str:
        del kwargs
        self.find_documents_calls += 1
        return "report.pdf  document_id=" + str(_DOC_A)


async def _collect(
    provider: _ScriptedProvider,
    kit: Any,
    *,
    history: list[dict[str, Any]],
    message: str,
    session_summary: str | None = None,
    turn_context: str | None = None,
    max_turns: int = 10,
) -> list[dict[str, Any]]:
    events: list[dict[str, Any]] = []
    async for event in run_agent(
        provider=cast(ChatProvider, provider),
        kit=cast(AgentToolKit, kit),
        history=history,
        message=message,
        max_turns=max_turns,
        session_summary=session_summary,
        turn_context=turn_context,
    ):
        events.append(event)
    return events


def test_all_tool_array_schemas_define_items() -> None:
    """OpenAI and Gemini gateways reject JSON Schema arrays lacking ``items``."""

    def _walk(node: Any, path: str) -> None:
        if isinstance(node, dict):
            if node.get("type") == "array":
                assert isinstance(node.get("items"), dict), f"Missing items at {path}"
            for key, value in node.items():
                _walk(value, f"{path}.{key}")
        elif isinstance(node, list):
            for idx, item in enumerate(node):
                _walk(item, f"{path}[{idx}]")

    for spec in _tool_specs(row_queries=True):
        _walk(spec["function"]["parameters"], spec["function"]["name"])


def test_canonical_tool_call_arguments_are_stable() -> None:
    turn = _tool_turn(("call-1", "search_context", {"query": "x", "limit": 5}))
    serialized = _assistant_message(turn)["tool_calls"][0]["function"]["arguments"]
    assert serialized == '{"limit":5,"query":"x"}'
    assert _assistant_message(turn)["tool_calls"][0]["function"]["arguments"] == serialized


async def test_turn_context_never_splits_the_shared_prefix() -> None:
    summary = (
        "Earlier conversation summary (context only; verify factual claims with tools):\n"
        + "Key facts and figures established so far. " * 20
    )

    def history_until(count: int) -> list[dict[str, Any]]:
        turns: list[dict[str, Any]] = []
        for index in range(count):
            turns.append({"role": "user", "content": f"Question {index}"})
            turns.append({"role": "assistant", "content": f"Answer {index}"})
        return turns

    providers = [_ScriptedProvider([ChatTurn(content="ok", tool_calls=[])]) for _ in range(3)]
    prompts: list[list[dict[str, Any]]] = []
    for index, provider in enumerate(providers):
        await _collect(
            provider,
            _RecordingKit(),
            history=history_until(index),
            message=f"Question {index}",
            session_summary=summary,
            turn_context=(
                "Recently referenced documents (re-verify via tools):\n"
                f"- report{index}.pdf (document_id={_DOC_A})"
            ),
        )
        prompts.append(provider.prompts[0])

    system_prompt = _system_prompt()
    for prompt, provider in zip(prompts, providers, strict=True):
        assert prompt[0] == {"role": "system", "content": system_prompt}
        assert prompt[1] == {"role": "system", "content": summary}
        assert provider.requests[0]["tools"] == _tool_specs(row_queries=True)
        assert "Recently referenced documents" in prompt[-1]["content"]
        for earlier in prompt[:-1]:
            assert "Recently referenced documents" not in earlier.get("content", "")

    prefixes = [prompt[:-1] for prompt in prompts]
    assert prefixes[0] == prefixes[1][: len(prefixes[0])]
    assert prefixes[1] == prefixes[2][: len(prefixes[1])]


async def test_citation_retry_keeps_tools_and_forces_no_tool_choice() -> None:
    kit = _RecordingKit()
    provider = _ScriptedProvider(
        [
            _tool_turn(("call-1", "search_context", {"query": "revenue"})),
            ChatTurn(content="Revenue rose.", tool_calls=[]),
            ChatTurn(content="Revenue rose by a tenth [1].", tool_calls=[]),
        ]
    )
    provider.supports_tool_choice = True

    events = await _collect(provider, kit, history=[], message="How did revenue move?")
    assert events[-1]["type"] == "final"
    assert events[-1]["content"] == "Revenue rose by a tenth [1]."
    assert len(provider.requests) == 3

    retry_request = provider.requests[2]
    assert retry_request["tools"] == _tool_specs(row_queries=True)
    assert retry_request["tool_choice"] == "none"
    assert provider.requests[1]["tool_choice"] is None

    previous = provider.prompts[1]
    retried = provider.prompts[2]
    assert retried[: len(previous)] == previous
    assert retried[-1]["role"] == "user"
    assert "did not include inline source citations" in retried[-1]["content"]


async def test_repeated_read_tool_is_answered_from_memory() -> None:
    kit = _RecordingKit()
    provider = _ScriptedProvider(
        [
            _tool_turn(
                ("call-1", "find_documents", {"pattern": "report", "limit": 20}),
                ("call-2", "find_documents", {"limit": 20, "pattern": "report"}),
            ),
            ChatTurn(content="Done.", tool_calls=[]),
        ]
    )

    events = await _collect(provider, kit, history=[], message="Find the report")
    tool_results = [event for event in events if event["type"] == "tool_result"]
    assert len(tool_results) == 2
    assert kit.find_documents_calls == 1
    assert "Already retrieved earlier in this turn" in tool_results[1]["preview"]


async def test_usage_is_summed_across_turns_and_reported_on_final() -> None:
    kit = _RecordingKit()
    provider = _ScriptedProvider(
        [
            ChatTurn(
                content=None,
                tool_calls=[
                    ToolCall(id="call-1", name="find_documents", arguments={"pattern": "report"})
                ],
                usage=UsageStats(prompt_tokens=100, completion_tokens=10, cached_tokens=60),
            ),
            ChatTurn(
                content="Done.",
                tool_calls=[],
                usage=UsageStats(
                    prompt_tokens=140,
                    completion_tokens=20,
                    cached_tokens=100,
                    cache_write_tokens=7,
                ),
            ),
        ]
    )

    events = await _collect(provider, kit, history=[], message="Find the report")
    final = events[-1]
    assert final["type"] == "final"
    assert final["usage"] == {
        "prompt_tokens": 240,
        "completion_tokens": 30,
        "cached_tokens": 160,
        "cache_write_tokens": 7,
        "cache_hit_ratio": round(160 / 240, 4),
    }


async def test_final_event_omits_usage_without_provider_counters() -> None:
    provider = _ScriptedProvider([ChatTurn(content="ok", tool_calls=[])])
    events = await _collect(provider, _RecordingKit(), history=[], message="hi")
    assert events[-1]["type"] == "final"
    assert "usage" not in events[-1]
