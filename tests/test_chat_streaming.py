"""Streaming behaviour of the OpenAI-compatible chat provider.

The interesting case is a stream that starts and then goes silent: an SSE
connection that stops producing frames is how a stalled upstream endpoint
shows up, and it must fail fast instead of hanging until the (much longer)
request timeout expires.
"""

import asyncio
import json
import time
from collections.abc import AsyncIterator
from types import SimpleNamespace

import httpx
import pytest

from app.agents.chat import (
    ChatProviderError,
    ChatTurn,
    OpenAICompatibleChatProvider,
    UsageStats,
)
from app.agents.harness import run_agent

MODEL = "test-model"


class _ScriptedByteStream(httpx.AsyncByteStream):
    """A response body that yields prepared chunks, pausing before each one."""

    def __init__(self, chunks: list[tuple[float, bytes]]) -> None:
        self._chunks = chunks

    async def __aiter__(self) -> AsyncIterator[bytes]:
        for delay, data in self._chunks:
            if delay > 0:
                await asyncio.sleep(delay)
            yield data


class _ScriptedTransport(httpx.AsyncBaseTransport):
    """Answers every request with the same scripted SSE stream."""

    def __init__(self, chunks: list[tuple[float, bytes]]) -> None:
        self._chunks = chunks

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            stream=_ScriptedByteStream(self._chunks),
        )


def _frame(text: str) -> bytes:
    payload = {
        "model": MODEL,
        "choices": [{"index": 0, "delta": {"content": text}}],
    }
    return f"data: {json.dumps(payload)}\n\n".encode()


def _usage_frame(usage: dict[str, int]) -> bytes:
    payload = {"model": MODEL, "choices": [], "usage": usage}
    return f"data: {json.dumps(payload)}\n\n".encode()


DONE = b"data: [DONE]\n\n"


def _provider(
    chunks: list[tuple[float, bytes]],
    *,
    stream_idle_timeout_seconds: float | None = 0.05,
    timeout_seconds: float = 5.0,
) -> OpenAICompatibleChatProvider:
    return OpenAICompatibleChatProvider(
        base_url="https://gateway.test/v1",
        api_key="k",
        model=MODEL,
        timeout_seconds=timeout_seconds,
        stream_idle_timeout_seconds=stream_idle_timeout_seconds,
        transport=_ScriptedTransport(chunks),
    )


async def _collect(
    provider: OpenAICompatibleChatProvider,
) -> tuple[list[str], ChatTurn | None]:
    deltas: list[str] = []
    turn: ChatTurn | None = None
    async for piece in provider.stream_turn(
        messages=[{"role": "user", "content": "hi"}], tools=[]
    ):
        if piece["kind"] == "delta":
            deltas.append(piece["text"])
        else:
            turn = piece["turn"]
    return deltas, turn


async def test_stream_turn_yields_all_deltas_and_usage() -> None:
    usage = {"prompt_tokens": 10, "completion_tokens": 5}
    provider = _provider(
        [
            (0.001, _frame("Hel")),
            (0.001, _frame("lo")),
            (0.001, _usage_frame(usage)),
            (0.001, DONE),
        ]
    )
    try:
        deltas, turn = await _collect(provider)
    finally:
        await provider.aclose()

    assert deltas == ["Hel", "lo"]
    assert turn == ChatTurn(
        content="Hello",
        tool_calls=[],
        usage=UsageStats(prompt_tokens=10, completion_tokens=5),
    )


async def test_stream_turn_fails_fast_when_stream_stalls_mid_answer() -> None:
    provider = _provider(
        [
            (0.001, _frame("partial")),
            # Silence far longer than the idle timeout: the upstream died.
            (5.0, DONE),
        ]
    )
    started = time.monotonic()
    try:
        with pytest.raises(ChatProviderError) as exc_info:
            await _collect(provider)
    finally:
        await provider.aclose()
    elapsed = time.monotonic() - started

    assert exc_info.value.retryable is True
    assert "stalled while streaming" in str(exc_info.value)
    # Far below the 5s body gap and the 5s httpx timeout.
    assert elapsed < 1.0


async def test_stream_turn_allows_slow_first_token() -> None:
    """A long pause before the first frame is not a stall: that is thinking."""
    provider = _provider(
        [
            (0.2, _frame("slow but fine")),
            (0.001, DONE),
        ],
        stream_idle_timeout_seconds=0.05,
        timeout_seconds=5.0,
    )
    try:
        deltas, turn = await _collect(provider)
    finally:
        await provider.aclose()

    assert deltas == ["slow but fine"]
    assert turn == ChatTurn(content="slow but fine", tool_calls=[], usage=None)


@pytest.mark.parametrize("idle_timeout", [None, 0.0, -1.0])
async def test_non_positive_idle_timeout_disables_the_check(
    idle_timeout: float | None,
) -> None:
    provider = _provider(
        [
            (0.001, _frame("a")),
            (0.2, _frame("b")),
            (0.001, DONE),
        ],
        stream_idle_timeout_seconds=idle_timeout,
        timeout_seconds=5.0,
    )
    try:
        deltas, turn = await _collect(provider)
    finally:
        await provider.aclose()

    assert deltas == ["a", "b"]
    assert turn == ChatTurn(content="ab", tool_calls=[], usage=None)


async def test_harness_turns_mid_stream_stall_into_a_retryable_error() -> None:
    """A stalled stream must reach the run loop as ``error``, not hang it."""
    provider = _provider(
        [
            (0.001, _frame("partial")),
            (5.0, DONE),
        ]
    )
    kit = SimpleNamespace(row_queries=False)
    events: list[dict[str, object]] = []
    try:
        async for event in run_agent(  # type: ignore[arg-type]
            provider=provider,
            kit=kit,
            history=[],
            message="hi",
        ):
            events.append(event)
    finally:
        await provider.aclose()

    assert [event["type"] for event in events] == ["turn_start", "message_delta", "error"]
    error = events[-1]
    assert error["retryable"] is True
    assert "stalled while streaming" in str(error["message"])

