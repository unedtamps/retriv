import json
from typing import Any

import httpx
import pytest

from app.agents.chat import (
    ChatProviderError,
    ChatTurn,
    OpenAICompatibleChatProvider,
    UsageStats,
    _parse_usage,
)
from app.agents.model_settings import AgentModelConfig, provider_for
from app.agents.providers import prompt_cache_key_for


def test_usage_stats_add_and_cache_hit_ratio() -> None:
    first = UsageStats(
        prompt_tokens=1000,
        completion_tokens=100,
        cached_tokens=800,
        cache_write_tokens=200,
    )
    second = UsageStats(
        prompt_tokens=500,
        completion_tokens=50,
        cached_tokens=200,
        cache_write_tokens=0,
    )
    combined = first.add(second)
    assert combined == UsageStats(
        prompt_tokens=1500,
        completion_tokens=150,
        cached_tokens=1000,
        cache_write_tokens=200,
    )
    assert first.add(None) == first
    assert first.cache_hit_ratio == pytest.approx(0.8)
    assert UsageStats().cache_hit_ratio == 0.0


def test_parse_usage_variants_and_invalid_inputs() -> None:
    assert _parse_usage(None) is None
    assert _parse_usage("not-a-dict") is None
    assert _parse_usage({}) is None
    assert _parse_usage({"prompt_tokens": -1, "completion_tokens": "bad"}) is None
    assert _parse_usage({"prompt_tokens": True}) is None

    assert _parse_usage(
        {
            "prompt_tokens": 1200,
            "completion_tokens": 45,
            "prompt_tokens_details": {"cached_tokens": 900},
        }
    ) == UsageStats(prompt_tokens=1200, completion_tokens=45, cached_tokens=900)

    assert _parse_usage(
        {
            "prompt_tokens": 800,
            "completion_tokens": 30,
            "prompt_tokens_details": None,
            "prompt_cache_hit_tokens": 640,
        }
    ) == UsageStats(prompt_tokens=800, completion_tokens=30, cached_tokens=640)

    assert _parse_usage(
        {
            "prompt_tokens": 500,
            "completion_tokens": 20,
            "cache_read_input_tokens": 300,
            "cache_creation_input_tokens": 150,
        }
    ) == UsageStats(
        prompt_tokens=500,
        completion_tokens=20,
        cached_tokens=300,
        cache_write_tokens=150,
    )


@pytest.mark.parametrize(
    ("raw_usage", "expected"),
    [
        (
            {
                "prompt_tokens": 1000,
                "completion_tokens": 50,
                "prompt_tokens_details": {"cached_tokens": 750},
            },
            UsageStats(prompt_tokens=1000, completion_tokens=50, cached_tokens=750),
        ),
        (
            {
                "prompt_tokens": 1000,
                "completion_tokens": 50,
                "prompt_cache_hit_tokens": 600,
            },
            UsageStats(prompt_tokens=1000, completion_tokens=50, cached_tokens=600),
        ),
        (
            {
                "prompt_tokens": 1000,
                "completion_tokens": 50,
                "cache_read_input_tokens": 400,
                "cache_creation_input_tokens": 250,
            },
            UsageStats(
                prompt_tokens=1000,
                completion_tokens=50,
                cached_tokens=400,
                cache_write_tokens=250,
            ),
        ),
    ],
)
async def test_complete_and_stream_turn_parse_usage_across_providers(
    raw_usage: dict[str, Any],
    expected: UsageStats,
) -> None:
    def complete_handler(request: httpx.Request) -> httpx.Response:
        del request
        return httpx.Response(
            200,
            json={
                "model": "test-model",
                "choices": [{"message": {"role": "assistant", "content": "ok"}}],
                "usage": raw_usage,
            },
        )

    provider = OpenAICompatibleChatProvider(
        base_url="https://gateway.test/v1",
        api_key="k",
        model="test-model",
        transport=httpx.MockTransport(complete_handler),
    )
    try:
        turn = await provider.complete(messages=[{"role": "user", "content": "hi"}], tools=[])
    finally:
        await provider.aclose()

    assert turn == ChatTurn(content="ok", tool_calls=[], usage=expected)

    sse_body = (
        'data: {"model":"test-model","choices":[{"index":0,"delta":'
        '{"role":"assistant","content":"Hel"}}],"usage":null}\n\n'
        'data: {"model":"test-model","choices":[{"index":0,"delta":'
        '{"content":"lo"}}]}\n\n'
        f"data: {json.dumps({'model': 'test-model', 'choices': [], 'usage': raw_usage})}\n\n"
        "data: [DONE]\n\n"
    )
    seen_bodies: list[dict[str, Any]] = []

    def stream_handler(request: httpx.Request) -> httpx.Response:
        seen_bodies.append(json.loads(request.content))
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            content=sse_body,
        )

    stream_provider = OpenAICompatibleChatProvider(
        base_url="https://gateway.test/v1",
        api_key="k",
        model="test-model",
        transport=httpx.MockTransport(stream_handler),
    )
    deltas: list[str] = []
    streamed_turn: ChatTurn | None = None
    try:
        async for piece in stream_provider.stream_turn(
            messages=[{"role": "user", "content": "hi"}], tools=[]
        ):
            if piece["kind"] == "delta":
                deltas.append(piece["text"])
            else:
                streamed_turn = piece["turn"]
    finally:
        await stream_provider.aclose()

    assert "".join(deltas) == "Hello"
    assert streamed_turn == ChatTurn(content="Hello", tool_calls=[], usage=expected)
    assert seen_bodies[0]["stream_options"] == {"include_usage": True}


@pytest.mark.parametrize("error_status", [400, 422])
async def test_stream_turn_falls_back_once_when_stream_options_rejected(
    error_status: int,
) -> None:
    seen_bodies: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content)
        seen_bodies.append(payload)
        if "stream_options" in payload:
            return httpx.Response(
                error_status,
                json={"error": {"message": "Unknown parameter: stream_options"}},
            )
        sse_body = (
            'data: {"model":"test-model","choices":[{"index":0,"delta":'
            '{"role":"assistant","content":"Fallback ok"}}]}\n\n'
            "data: [DONE]\n\n"
        )
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            content=sse_body,
        )

    provider = OpenAICompatibleChatProvider(
        base_url="https://strict-gateway.test/v1",
        api_key="k",
        model="test-model",
        transport=httpx.MockTransport(handler),
    )
    try:
        first_turn: ChatTurn | None = None
        async for piece in provider.stream_turn(
            messages=[{"role": "user", "content": "first"}], tools=[]
        ):
            if piece["kind"] == "turn":
                first_turn = piece["turn"]

        second_turn: ChatTurn | None = None
        async for piece in provider.stream_turn(
            messages=[{"role": "user", "content": "second"}], tools=[]
        ):
            if piece["kind"] == "turn":
                second_turn = piece["turn"]
    finally:
        await provider.aclose()

    assert first_turn == ChatTurn(content="Fallback ok", tool_calls=[], usage=None)
    assert second_turn == ChatTurn(content="Fallback ok", tool_calls=[], usage=None)
    assert len(seen_bodies) == 3
    assert "stream_options" in seen_bodies[0]
    assert "stream_options" not in seen_bodies[1]
    assert "stream_options" not in seen_bodies[2]


async def test_stream_turn_does_not_swallow_genuine_400_on_retry() -> None:
    seen_bodies: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_bodies.append(json.loads(request.content))
        return httpx.Response(400, json={"error": {"message": "Invalid model"}})

    provider = OpenAICompatibleChatProvider(
        base_url="https://strict-gateway.test/v1",
        api_key="k",
        model="bad-model",
        transport=httpx.MockTransport(handler),
    )
    try:
        with pytest.raises(ChatProviderError) as exc_info:
            async for _ in provider.stream_turn(
                messages=[{"role": "user", "content": "hi"}], tools=[]
            ):
                pass
    finally:
        await provider.aclose()

    assert exc_info.value.retryable is False
    assert "status 400" in str(exc_info.value)
    assert len(seen_bodies) == 2
    assert "stream_options" in seen_bodies[0]
    assert "stream_options" not in seen_bodies[1]


async def test_complete_sends_tool_choice_when_tools_present() -> None:
    bodies: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        bodies.append(json.loads(request.content))
        return httpx.Response(
            200,
            json={
                "model": "test-model",
                "choices": [{"message": {"role": "assistant", "content": "done"}}],
            },
        )

    provider = OpenAICompatibleChatProvider(
        base_url="https://gateway.test/v1",
        api_key="k",
        model="test-model",
        transport=httpx.MockTransport(handler),
    )
    specs = [{"type": "function", "function": {"name": "search_context", "parameters": {}}}]
    try:
        assert provider.supports_tool_choice is True
        await provider.complete(
            messages=[{"role": "user", "content": "q"}],
            tools=specs,
            tool_choice="none",
        )
        await provider.complete(
            messages=[{"role": "user", "content": "q"}],
            tools=specs,
        )
        await provider.complete(
            messages=[{"role": "user", "content": "q"}],
            tools=[],
            tool_choice="none",
        )
    finally:
        await provider.aclose()

    assert bodies[0]["tools"] == specs
    assert bodies[0]["tool_choice"] == "none"
    assert bodies[1]["tools"] == specs
    assert bodies[1]["tool_choice"] == "auto"
    assert "tools" not in bodies[2]
    assert "tool_choice" not in bodies[2]


async def test_prompt_cache_key_sent_only_for_api_openai_com() -> None:
    assert prompt_cache_key_for("custom", "https://api.openai.com/v1", "sess-1") == "retriv:sess-1"
    assert prompt_cache_key_for("custom", "https://api.openai.com/v1", None) is None
    assert prompt_cache_key_for("custom", "https://api.openai.com/v1", "") is None
    assert prompt_cache_key_for("deepseek", "https://api.deepseek.com", "sess-1") is None
    assert prompt_cache_key_for("opencode-go", "https://opencode.ai/zen/go/v1", "sess-1") is None
    assert prompt_cache_key_for("custom", "https://openrouter.ai/api/v1", "sess-1") is None

    cases = [
        ("custom", "https://api.openai.com/v1", "retriv:conv-42"),
        ("deepseek", "https://api.deepseek.com", None),
        ("opencode-go", "https://opencode.ai/zen/go/v1", None),
        ("custom", "https://llm-proxy.internal/v1", None),
    ]

    for provider_name, base_url, expected_key in cases:
        seen_bodies: list[dict[str, Any]] = []

        def make_handler(target: list[dict[str, Any]]) -> Any:
            def handler(request: httpx.Request) -> httpx.Response:
                body = json.loads(request.content)
                target.append(body)
                if body.get("stream"):
                    return httpx.Response(
                        200,
                        headers={"content-type": "text/event-stream"},
                        content=(
                            'data: {"model":"m","choices":[{"index":0,"delta":'
                            '{"role":"assistant","content":"ok"}}]}\n\ndata: [DONE]\n\n'
                        ),
                    )
                return httpx.Response(
                    200,
                    json={
                        "model": "m",
                        "choices": [{"message": {"role": "assistant", "content": "ok"}}],
                    },
                )

            return handler

        built = provider_for(
            AgentModelConfig(
                provider=provider_name,
                base_url=base_url,
                api_key="k",
                model="m",
            ),
            session_id="conv-42",
        )
        await built.aclose()

        provider = OpenAICompatibleChatProvider(
            base_url=base_url,
            api_key="k",
            model="m",
            prompt_cache_key=built._prompt_cache_key,
            transport=httpx.MockTransport(make_handler(seen_bodies)),
        )
        try:
            await provider.complete(messages=[{"role": "user", "content": "hi"}], tools=[])
            async for _ in provider.stream_turn(
                messages=[{"role": "user", "content": "hi"}], tools=[]
            ):
                pass
        finally:
            await provider.aclose()

        assert len(seen_bodies) == 2
        for body in seen_bodies:
            if expected_key is None:
                assert "prompt_cache_key" not in body
            else:
                assert body["prompt_cache_key"] == expected_key
