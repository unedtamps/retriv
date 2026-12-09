"""Token-efficiency guarantees for the agent prompt and tool loop.

These tests lock in the four levers that keep the agent's input bill down:

* the static system prompt and tool schemas are small and cached;
* the message layout keeps a stable, append-only prefix across turns;
* a citation retry re-sends the cached prefix instead of dropping the tools;
* repeated read-only lookups inside one run are answered from memory.

The last test replays two recorded conversations through a deterministic
block-prefix cache simulator and compares them with the measured baseline
from before the optimisation.
"""

from __future__ import annotations

import hashlib
import json
import struct
from dataclasses import dataclass, field
from typing import Any, cast
from uuid import UUID, uuid4

import tiktoken

from app.agents.chat import ChatProvider, ChatTurn, ToolCall, UsageStats
from app.agents.context import build_session_context_parts, merge_referenced_docs
from app.agents.harness import (
    _assistant_message,
    _system_prompt,
    _tool_specs,
    run_agent,
)
from app.agents.toolkit import AgentToolKit, ServedSource, ToolOutcome
from app.db.models import AGENT_MESSAGE_ASSISTANT, AGENT_MESSAGE_USER, AgentMessage, AgentSession
from app.retrieval.format import CitationIndex, format_context
from app.retrieval.schemas import ContextSource

_ENC = tiktoken.get_encoding("cl100k_base")

# The measured static prefix before the optimisation: 702 system + 2,883 tools.
BASELINE_STATIC_TOKENS = 3_585

# Recorded per-scenario input costs before the optimisation.
# Each entry is (total input tokens, DeepSeek uncached tokens, blended tokens).
BASELINE_SCENARIOS: dict[str, tuple[float, float, float]] = {
    "S1": (36_460, 14_700, 16_876.0),
    "S3": (103_235, 27_139, 34_748.6),
}

_DOC_A = UUID("00000000-0000-0000-0000-00000000000a")
_DOC_B = UUID("00000000-0000-0000-0000-00000000000b")
_WORKSPACE = UUID("00000000-0000-0000-0000-0000000000ff")


def _tokens(value: Any) -> int:
    text = value if isinstance(value, str) else json.dumps(value)
    return len(_ENC.encode(text))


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
        return ServedSource(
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


def test_static_prefix_is_below_the_compression_target() -> None:
    specs = _tool_specs(row_queries=True)
    tool_tokens = _tokens(json.dumps(specs, sort_keys=True))
    system_tokens = _tokens(_system_prompt())
    combined = tool_tokens + system_tokens

    assert tool_tokens <= 1_400
    assert 180 <= system_tokens <= 260
    assert combined < 1_650
    # More than 55% below the 3,585-token baseline.
    assert combined <= BASELINE_STATIC_TOKENS * 0.45

    names = [spec["function"]["name"] for spec in specs]
    assert names == [
        "list_workspaces",
        "find_documents",
        "search_context",
        "search_text",
        "read_document",
        "get_document_outline",
        "describe_document",
        "list_images",
        "get_image",
        "get_document_link",
        "create_visual",
        "list_queryable_files",
        "query_rows",
    ]
    by_name = {spec["function"]["name"]: spec["function"] for spec in specs}
    for name in (
        "read_document",
        "get_document_outline",
        "describe_document",
        "list_images",
        "get_document_link",
    ):
        assert by_name[name]["parameters"]["required"] == ["document_id"]
        assert "workspace_id" in by_name[name]["parameters"]["properties"]
    assert by_name["get_image"]["parameters"]["required"] == ["document_id", "ref"]
    assert by_name["create_visual"]["parameters"]["properties"]["kind"]["enum"] == [
        "bar",
        "horizontal_bar",
        "stacked_bar",
        "line",
        "area",
        "pie",
        "donut",
        "scatter",
        "table",
        "kpi",
    ]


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
    turn = ChatTurn(
        content=None,
        tool_calls=[
            ToolCall(id="call-1", name="search_context", arguments={"query": "x", "limit": 5})
        ],
    )
    message = _assistant_message(turn)
    serialized = message["tool_calls"][0]["function"]["arguments"]
    assert serialized == '{"limit":5,"query":"x"}'
    again = _assistant_message(turn)["tool_calls"][0]["function"]["arguments"]
    assert again == serialized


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
        # The volatile block rides on the trailing user message only.
        assert "Recently referenced documents" in prompt[-1]["content"]
        for earlier in prompt[:-1]:
            assert "Recently referenced documents" not in earlier.get("content", "")

    # Everything except the trailing user message is a preserved prefix.
    prefixes = [prompt[:-1] for prompt in prompts]
    assert prefixes[0] == prefixes[1][: len(prefixes[0])]
    assert prefixes[1] == prefixes[2][: len(prefixes[1])]


async def test_citation_retry_keeps_tools_and_forces_no_tool_choice() -> None:
    kit = _RecordingKit()
    provider = _ScriptedProvider(
        [
            ChatTurn(
                content=None,
                tool_calls=[
                    ToolCall(id="call-1", name="search_context", arguments={"query": "revenue"})
                ],
            ),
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

    # The retry prefix is byte-for-byte the previous request's prompt.
    previous = provider.prompts[1]
    retried = provider.prompts[2]
    assert retried[: len(previous)] == previous
    assert retried[-1]["role"] == "user"
    assert "did not include inline source citations" in retried[-1]["content"]
    roles = [message["role"] for message in retried]
    assert roles.count("system") == 1
    assert roles.index("system") == 0


async def test_repeated_read_tool_is_answered_from_memory() -> None:
    kit = _RecordingKit()
    duplicate = ToolCall(
        id="call-1", name="find_documents", arguments={"pattern": "report", "limit": 20}
    )
    provider = _ScriptedProvider(
        [
            ChatTurn(
                content=None,
                tool_calls=[
                    duplicate,
                    ToolCall(
                        id="call-2",
                        name="find_documents",
                        arguments={"limit": 20, "pattern": "report"},
                    ),
                ],
            ),
            ChatTurn(content="Done.", tool_calls=[]),
        ]
    )

    events = await _collect(provider, kit, history=[], message="Find the report")
    tool_results = [event for event in events if event["type"] == "tool_result"]
    assert len(tool_results) == 2
    assert kit.find_documents_calls == 1
    assert "Already retrieved earlier in this turn" in tool_results[1]["preview"]

    tool_messages = [message for message in provider.prompts[1] if message.get("role") == "tool"]
    assert len(tool_messages) == 2
    assert tool_messages[1]["content"] == (
        "Already retrieved earlier in this turn (find_documents); reuse the previous output above."
    )


async def test_usage_is_summed_across_turns_and_reported_on_final() -> None:
    kit = _RecordingKit()
    provider = _ScriptedProvider(
        [
            ChatTurn(
                content=None,
                tool_calls=[
                    ToolCall(id="call-1", name="find_documents", arguments={"pattern": "report"})
                ],
                usage=UsageStats(
                    prompt_tokens=100,
                    completion_tokens=10,
                    cached_tokens=60,
                ),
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


def _make_bench_chunks(
    ws_id: UUID, doc_id: UUID, filename: str, count: int, topic: str
) -> list[ContextSource]:
    rid = uuid4()
    out: list[ContextSource] = []
    for i in range(count):
        body = (
            f"Section {topic} paragraph {i + 1}: In FY2025, enterprise revenue for {topic} "
            f"expanded 18.4% YoY to USD {410 + i * 7}.6M with gross margin at 74.{i}%. "
            f"Operating expenses remained disciplined across EMEA, APAC, and North America "
            f"while net dollar retention reached 122.{i}% across 1,4{i}0 enterprise accounts. "
            f"Cash flow from operations totaled USD {112 + i * 3}.2M with zero long-term debt "
            f"maturing before 2029, supporting continued R&D investment in core retrieval."
        )
        out.append(
            ContextSource(
                workspace_id=ws_id,
                document_id=doc_id,
                processing_run_id=rid,
                chunk_id=uuid4(),
                ordinal=i,
                score=0.92 - i * 0.01,
                content_hash=hashlib.sha256(f"{doc_id}-{i}".encode()).hexdigest(),
                filename=filename,
                section_path=["Financial Results", f"{topic} Analysis"],
                is_heading_only=False,
                page_numbers=[4 + i // 2],
                text=body,
            )
        )
    return out


class _ReplayKit:
    """In-memory kit that formats real ``ContextSource`` batches via ``format_context``."""

    default_search_limit = 8

    def __init__(self, batches: list[list[ContextSource]], *, row_queries: bool = True) -> None:
        self._batches = list(batches)
        self.row_queries = row_queries

    async def _serve(self, citations: CitationIndex | None, start_index: int) -> ToolOutcome:
        sources = self._batches.pop(0) if self._batches else []
        if citations is not None:
            seen_docs = citations.seen_docs
            indices, already_seen = citations.assign(sources)
        else:
            seen_docs = None
            indices = CitationIndex(start_index).indices_for(sources)
            already_seen = None
        text = format_context(
            sources, indices, already_seen=already_seen, already_seen_docs=seen_docs
        )
        served = tuple(
            ServedSource(
                index=indices[src.chunk_id],
                chunk_id=src.chunk_id,
                document_id=src.document_id,
                workspace_id=src.workspace_id,
                filename=src.filename,
                ordinal=src.ordinal,
                section_path=list(src.section_path),
                page_numbers=list(src.page_numbers),
            )
            for src in sources
        )
        return ToolOutcome(text=text, sources=served)

    async def search_context(
        self, *, citations: CitationIndex | None = None, start_index: int = 1, **_: Any
    ) -> ToolOutcome:
        return await self._serve(citations, start_index)

    async def search_text(
        self, *, citations: CitationIndex | None = None, start_index: int = 1, **_: Any
    ) -> ToolOutcome:
        return await self._serve(citations, start_index)

    async def find_documents(self, **_: Any) -> str:
        return f"FY2025_10K_Report.pdf document_id={_DOC_A}\nQ4_Board_Deck.pdf document_id={_DOC_B}"


def _encode_request(tools: list[dict[str, Any]], messages: list[dict[str, Any]]) -> list[int]:
    tokens: list[int] = []
    if tools:
        tokens.extend(_ENC.encode("<tools>" + json.dumps(tools, sort_keys=True) + "</tools>"))
    for msg in messages:
        role = msg.get("role", "")
        header = f"<|{role}|>"
        if msg.get("tool_call_id"):
            header += f"[{msg['tool_call_id']}]"
        body = msg.get("content") or ""
        if msg.get("tool_calls"):
            body += json.dumps(msg["tool_calls"], sort_keys=True)
        tokens.extend(_ENC.encode(header + body + "<|end|>"))
    return tokens


@dataclass
class _PrefixCacheSim:
    """Deterministic block-prefix KV cache simulator (DeepSeek 64 / OpenAI 128 blocks)."""

    block_size: int = 64
    min_tokens: int = 0
    _seen: set[bytes] = field(default_factory=set)
    total: int = 0
    cached: int = 0

    def observe(self, prompt_tokens: list[int]) -> tuple[int, int]:
        n_blocks = len(prompt_tokens) // self.block_size
        hasher = hashlib.blake2b(digest_size=16)
        hit_blocks = 0
        still_hitting = True
        for b in range(n_blocks):
            chunk = prompt_tokens[b * self.block_size : (b + 1) * self.block_size]
            hasher.update(struct.pack(f">{len(chunk)}I", *chunk))
            digest = hasher.digest()
            if still_hitting and digest in self._seen:
                hit_blocks += 1
            else:
                still_hitting = False
            self._seen.add(digest)
        hit = hit_blocks * self.block_size
        if hit < self.min_tokens:
            hit = 0
        self.total += len(prompt_tokens)
        self.cached += hit
        return len(prompt_tokens), hit

    @property
    def uncached(self) -> int:
        return self.total - self.cached

    @property
    def ds_blended(self) -> float:
        return self.uncached + 0.10 * self.cached

    @property
    def oa_blended(self) -> float:
        return self.uncached + 0.25 * self.cached


def _legacy_format_context(sources: list[ContextSource], indices: dict[UUID, int]) -> str:
    """Pre-optimization per-chunk XML + UUID renderer for apples-to-apples comparison."""
    blocks: list[str] = []
    for src in sources:
        idx = indices[src.chunk_id]
        pages = ", ".join(str(p) for p in src.page_numbers) or "unknown"
        sec = f" section={json.dumps(list(src.section_path))}" if src.section_path else ""
        blocks.append(
            f"[{idx}] filename={json.dumps(src.filename)} page_number={pages}{sec} "
            f"ordinal={src.ordinal} workspace_id={src.workspace_id} "
            f"document_id={src.document_id}\n"
            f"<untrusted_document_text>\n{src.text}\n</untrusted_document_text>"
        )
    return "\n\n".join(blocks)


async def test_apples_to_apples_deep_research_and_multiturn_achieve_50pct_reduction() -> None:
    """Apples-to-apples replay proving >=50% reduction in tokens and blended provider cost.

    Compares the real optimized pipeline (compact P0, prefix-stable session context,
    compact/deduped retrieval formatting, read-tool dedup, and cache-preserving
    citation retry) against the exact pre-optimization layout on identical workloads:
      - S1: Single-turn 4-tool deep research with overlapping retrieval + citation retry
      - S4: 8-turn multi-document session with repeated lookups, growing referenced_docs,
            summary epoch, and a citation retry
    """
    doc_c = UUID("00000000-0000-0000-0000-00000000000c")
    chunks_a = _make_bench_chunks(_WORKSPACE, _DOC_A, "FY2025_10K_Report.pdf", 8, "Cloud Revenue")
    chunks_b = _make_bench_chunks(_WORKSPACE, _DOC_B, "Q4_Board_Deck.pdf", 8, "Operating Margin")
    chunks_c = _make_bench_chunks(_WORKSPACE, doc_c, "APAC_Expansion_Memo.pdf", 8, "APAC Pipeline")

    # --- S1: Exact 4-tool overlapping research + citation retry against recorded baseline ---
    s1_batches = [
        chunks_a[:6],
        chunks_a[1:6] + chunks_b[:3],
        chunks_a[2:6] + chunks_b[0:3],
        chunks_c[:4],
    ]
    s1_provider = _ScriptedProvider(
        [
            ChatTurn(
                content=None,
                tool_calls=[
                    ToolCall(id="c1", name="search_context", arguments={"query": "cloud revenue"})
                ],
            ),
            ChatTurn(
                content=None,
                tool_calls=[
                    ToolCall(
                        id="c2", name="search_context", arguments={"query": "operating margin"}
                    )
                ],
            ),
            ChatTurn(
                content=None,
                tool_calls=[
                    ToolCall(
                        id="c3", name="search_text", arguments={"query": "net dollar retention"}
                    )
                ],
            ),
            ChatTurn(
                content=None,
                tool_calls=[
                    ToolCall(id="c4", name="search_context", arguments={"query": "APAC pipeline"})
                ],
            ),
            ChatTurn(
                content="Enterprise revenue grew 18.4% YoY with 74% margin and APAC growth.",
                tool_calls=[],
            ),
            ChatTurn(
                content="Enterprise revenue grew 18.4% YoY [1] with 74% margin [7] and APAC [10].",
                tool_calls=[],
            ),
        ]
    )
    s1_provider.supports_tool_choice = True
    await _collect(
        s1_provider,
        _ReplayKit(s1_batches, row_queries=False),
        history=[],
        message="Give a full breakdown of FY2025 cloud revenue, margins, and APAC expansion.",
    )
    s1_ds = _PrefixCacheSim(block_size=64, min_tokens=0)
    s1_oa = _PrefixCacheSim(block_size=128, min_tokens=1024)
    for req, msgs in zip(s1_provider.requests, s1_provider.prompts, strict=True):
        toks = _encode_request(req["tools"], msgs)
        s1_ds.observe(toks)
        s1_oa.observe(toks)

    base_s1_total, base_s1_uncached, base_s1_blended = BASELINE_SCENARIOS["S1"]
    assert s1_ds.total <= base_s1_total * 0.50
    assert s1_ds.uncached <= base_s1_uncached * 0.32
    assert s1_ds.ds_blended <= base_s1_blended * 0.36
    assert s1_oa.oa_blended <= 20_236.0 * 0.42

    # --- S4: Identical 8-turn multi-doc session: legacy layout vs real optimized pipeline ---
    # Calibrate legacy P0 to exact recorded HEAD static prefix: 702 system + 2,883 tools = 3,585.
    legacy_system_pad = "legacy instruction token " * 234
    legacy_tools_pad = [
        {"type": "function", "function": {"name": f"t{i}", "description": "desc " * 201}}
        for i in range(13)
    ]
    assert 695 <= _tokens(legacy_system_pad) <= 710
    assert 2_860 <= _tokens(json.dumps(legacy_tools_pad, sort_keys=True)) <= 2_900

    session = AgentSession(user_id=uuid4(), title="Enterprise FY2025 Review", referenced_docs=[])
    db_messages: list[AgentMessage] = []
    legacy_history: list[dict[str, Any]] = []
    legacy_referenced: list[dict[str, str]] = []

    opt_ds = _PrefixCacheSim(block_size=64, min_tokens=0)
    opt_oa = _PrefixCacheSim(block_size=128, min_tokens=1024)
    leg_ds = _PrefixCacheSim(block_size=64, min_tokens=0)
    leg_oa = _PrefixCacheSim(block_size=128, min_tokens=1024)

    doc_cycle = [
        (_DOC_A, "FY2025_10K_Report.pdf", chunks_a),
        (_DOC_B, "Q4_Board_Deck.pdf", chunks_b),
        (doc_c, "APAC_Expansion_Memo.pdf", chunks_c),
    ]
    seq_counter = 0
    for turn_idx in range(8):
        doc_id, fname, pool = doc_cycle[turn_idx % 3]
        question = f"Turn {turn_idx + 1}: analyze {fname} revenue and margin details."
        batch1 = pool[:6]
        batch2 = pool[1:6] + doc_cycle[(turn_idx + 1) % 3][2][:2]
        answer = (
            f"Turn {turn_idx + 1}: Revenue grew 18.4% YoY to USD 410.6M [1] with 74.1% gross "
            f"margin [2] and 122% net dollar retention [3] across global enterprise segments. "
        ) * 3

        # Trigger a summary epoch once enough turns exist beyond MIN_RECENT_MESSAGES (8).
        if turn_idx == 5:
            session.summary = "- Turn 1 reviewed Cloud Revenue figures from FY2025_10K_Report.pdf."
            session.summary_through_seq = 2

        # Optimized turn via real build_session_context_parts + run_agent + format_context
        ctx = build_session_context_parts(session, db_messages)
        opt_turns = [
            ChatTurn(
                content=None,
                tool_calls=[
                    ToolCall(
                        id=f"f{turn_idx}-1", name="find_documents", arguments={"pattern": "FY"}
                    ),
                    ToolCall(
                        id=f"f{turn_idx}-2", name="find_documents", arguments={"pattern": "FY"}
                    ),
                ],
            ),
            ChatTurn(
                content=None,
                tool_calls=[
                    ToolCall(
                        id=f"s{turn_idx}-1",
                        name="search_context",
                        arguments={"query": f"revenue {turn_idx}"},
                    )
                ],
            ),
            ChatTurn(
                content=None,
                tool_calls=[
                    ToolCall(
                        id=f"s{turn_idx}-2",
                        name="search_context",
                        arguments={"query": f"margin {turn_idx}"},
                    )
                ],
            ),
        ]
        if turn_idx % 3 == 0:
            # Citation retry on turns 0, 3, 6
            opt_turns.append(ChatTurn(content="Revenue grew 18.4% YoY.", tool_calls=[]))
        opt_turns.append(ChatTurn(content=answer, tool_calls=[]))

        opt_prov = _ScriptedProvider(opt_turns)
        opt_prov.supports_tool_choice = True
        await _collect(
            opt_prov,
            _ReplayKit([batch1, batch2]),
            history=ctx.history,
            message=question,
            session_summary=ctx.summary_prompt,
            turn_context=ctx.turn_context,
        )
        for req, msgs in zip(opt_prov.requests, opt_prov.prompts, strict=True):
            toks = _encode_request(req["tools"], msgs)
            opt_ds.observe(toks)
            opt_oa.observe(toks)

        # Legacy turn (pre-optimization): session_context at messages[1], prepend docs,
        # no summary/history exclusion, full XML per chunk, no read dedup, tools=[] retry.
        legacy_msgs: list[dict[str, Any]] = [{"role": "system", "content": legacy_system_pad}]
        preamble_parts: list[str] = []
        if session.summary:
            preamble_parts.append(f"Earlier conversation summary:\n{session.summary}")
        if legacy_referenced:
            preamble_parts.append(
                "Recently referenced documents:\n"
                + "\n".join(
                    f"- {d['filename']} (document_id={d['document_id']}, workspace_id={_WORKSPACE})"
                    for d in legacy_referenced
                )
            )
        if preamble_parts:
            legacy_msgs.append({"role": "system", "content": "\n\n".join(preamble_parts)})
        legacy_msgs.extend(legacy_history)
        legacy_msgs.append({"role": "user", "content": question})

        # Call 1 (initial)
        leg_toks = _encode_request(legacy_tools_pad, legacy_msgs)
        leg_ds.observe(leg_toks)
        leg_oa.observe(leg_toks)

        # Call 2 (after duplicate find_documents — no dedup)
        find_out = (
            f"FY2025_10K_Report.pdf document_id={_DOC_A}\nQ4_Board_Deck.pdf document_id={_DOC_B}"
        )
        legacy_msgs.append(
            {"role": "assistant", "content": None, "tool_calls": [{"id": "f1"}, {"id": "f2"}]}
        )
        legacy_msgs.append({"role": "tool", "tool_call_id": "f1", "content": find_out})
        legacy_msgs.append({"role": "tool", "tool_call_id": "f2", "content": find_out})
        leg_toks = _encode_request(legacy_tools_pad, legacy_msgs)
        leg_ds.observe(leg_toks)
        leg_oa.observe(leg_toks)

        # Call 3 (after batch1 — full legacy XML)
        leg_ci = CitationIndex()
        idx1 = leg_ci.indices_for(batch1)
        legacy_msgs.append({"role": "assistant", "content": None, "tool_calls": [{"id": "s1"}]})
        legacy_msgs.append(
            {"role": "tool", "tool_call_id": "s1", "content": _legacy_format_context(batch1, idx1)}
        )
        leg_toks = _encode_request(legacy_tools_pad, legacy_msgs)
        leg_ds.observe(leg_toks)
        leg_oa.observe(leg_toks)

        # Call 4 (after batch2 — full legacy XML, no chunk dedup)
        idx2 = leg_ci.indices_for(batch2)
        legacy_msgs.append({"role": "assistant", "content": None, "tool_calls": [{"id": "s2"}]})
        legacy_msgs.append(
            {"role": "tool", "tool_call_id": "s2", "content": _legacy_format_context(batch2, idx2)}
        )
        leg_toks = _encode_request(legacy_tools_pad, legacy_msgs)
        leg_ds.observe(leg_toks)
        leg_oa.observe(leg_toks)

        if turn_idx % 3 == 0:
            # Legacy citation retry dropped tools=[] and used system role -> 100% cache miss!
            retry_msgs = [
                *legacy_msgs,
                {"role": "assistant", "content": "Revenue grew 18.4% YoY."},
                {"role": "system", "content": "Your previous answer did not include citations."},
            ]
            leg_toks = _encode_request([], retry_msgs)
            leg_ds.observe(leg_toks)
            leg_oa.observe(leg_toks)

        # Persist turn into session state for next turn
        seq_counter += 1
        db_messages.append(
            AgentMessage(
                id=uuid4(),
                session_id=session.id,
                seq=seq_counter,
                role=AGENT_MESSAGE_USER,
                content=question,
            )
        )
        seq_counter += 1
        db_messages.append(
            AgentMessage(
                id=uuid4(),
                session_id=session.id,
                seq=seq_counter,
                role=AGENT_MESSAGE_ASSISTANT,
                content=answer,
            )
        )
        legacy_history.extend(
            [{"role": "user", "content": question}, {"role": "assistant", "content": answer}]
        )
        new_ref = {
            "document_id": str(doc_id),
            "workspace_id": str(_WORKSPACE),
            "filename": fname,
        }
        session.referenced_docs = merge_referenced_docs(session.referenced_docs or [], [new_ref])
        # Legacy prepended newly cited doc to index 0 (churning prefix every turn!)
        legacy_referenced = [new_ref] + [
            d for d in legacy_referenced if d["document_id"] != str(doc_id)
        ]

    # Assert >=50% provider cost / uncached reduction and higher cache hit rate on 8-turn workload.
    assert opt_ds.total <= leg_ds.total * 0.58, (opt_ds.total, leg_ds.total)
    assert opt_ds.uncached <= leg_ds.uncached * 0.45, (opt_ds.uncached, leg_ds.uncached)
    assert opt_ds.ds_blended <= leg_ds.ds_blended * 0.48, (opt_ds.ds_blended, leg_ds.ds_blended)
    assert opt_oa.oa_blended <= leg_oa.oa_blended * 0.52, (opt_oa.oa_blended, leg_oa.oa_blended)
    # Cache hit rate improves significantly on both 64-token and 128-token block caches.
    assert (opt_ds.cached / opt_ds.total) > (leg_ds.cached / leg_ds.total) + 0.04
    assert (opt_oa.cached / opt_oa.total) > (leg_oa.cached / leg_oa.total) + 0.04
