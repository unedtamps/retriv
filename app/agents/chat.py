import asyncio
import json
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from typing import Any, Protocol

import httpx

from app.vision.openai_compatible import chat_completions_url

# Shared keep-alive HTTP clients keyed by (base_url, api_key, timeout_seconds) so
# consecutive agent runs reuse TCP+TLS connections instead of handshaking every turn.
_SHARED_CLIENTS: dict[
    tuple[str, str, float, tuple[tuple[str, str], ...]], httpx.AsyncClient
] = {}
# Endpoints known to reject ``stream_options`` (HTTP 400/422) so we never repeat
# the failed probe roundtrip on subsequent runs.
_STREAM_OPTIONS_UNSUPPORTED: set[str] = set()


def _shared_http_client(
    base_url: str,
    api_key: str,
    timeout_seconds: float,
    extra_headers: dict[str, str],
) -> httpx.AsyncClient:
    extra_key = tuple(sorted(extra_headers.items()))
    key = (base_url, api_key, timeout_seconds, extra_key)
    client = _SHARED_CLIENTS.get(key)
    if client is None or client.is_closed:
        if len(_SHARED_CLIENTS) >= 32:
            oldest_key = next(iter(_SHARED_CLIENTS))
            _SHARED_CLIENTS.pop(oldest_key, None)
        client = httpx.AsyncClient(
            headers={"Authorization": f"Bearer {api_key}", **extra_headers},
            timeout=timeout_seconds,
            limits=httpx.Limits(max_connections=32, max_keepalive_connections=16),
        )
        _SHARED_CLIENTS[key] = client
    return client


async def close_shared_chat_clients() -> None:
    clients = list(_SHARED_CLIENTS.values())
    _SHARED_CLIENTS.clear()
    for client in clients:
        if not client.is_closed:
            await client.aclose()


class ChatProviderError(RuntimeError):
    def __init__(self, message: str, *, retryable: bool) -> None:
        super().__init__(message)
        self.retryable = retryable


@dataclass(frozen=True)
class ToolCall:
    """One tool the model asked for, arguments already parsed."""

    id: str
    name: str
    arguments: dict[str, Any]


@dataclass(frozen=True)
class UsageStats:
    """Token counts and prompt-cache telemetry for one or more model turns."""

    prompt_tokens: int = 0
    completion_tokens: int = 0
    cached_tokens: int = 0
    cache_write_tokens: int = 0

    def add(self, other: "UsageStats | None") -> "UsageStats":
        if other is None:
            return self
        return UsageStats(
            prompt_tokens=self.prompt_tokens + other.prompt_tokens,
            completion_tokens=self.completion_tokens + other.completion_tokens,
            cached_tokens=self.cached_tokens + other.cached_tokens,
            cache_write_tokens=self.cache_write_tokens + other.cache_write_tokens,
        )

    @property
    def cache_hit_ratio(self) -> float:
        return self.cached_tokens / self.prompt_tokens if self.prompt_tokens > 0 else 0.0


def _non_neg_int(value: Any) -> int | None:
    if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
        return value
    return None


def _parse_usage(raw: Any) -> UsageStats | None:
    if not isinstance(raw, dict):
        return None
    prompt = _non_neg_int(raw.get("prompt_tokens"))
    completion = _non_neg_int(raw.get("completion_tokens"))
    details = raw.get("prompt_tokens_details")
    details_cached = details.get("cached_tokens") if isinstance(details, dict) else None
    cached = next(
        (
            value
            for value in (
                _non_neg_int(details_cached),
                _non_neg_int(raw.get("prompt_cache_hit_tokens")),
                _non_neg_int(raw.get("cache_read_input_tokens")),
            )
            if value is not None
        ),
        None,
    )
    cache_write = _non_neg_int(raw.get("cache_creation_input_tokens"))
    if prompt is None and completion is None and cached is None and cache_write is None:
        return None
    return UsageStats(
        prompt_tokens=prompt or 0,
        completion_tokens=completion or 0,
        cached_tokens=cached or 0,
        cache_write_tokens=cache_write or 0,
    )


@dataclass(frozen=True)
class ChatTurn:
    content: str | None
    tool_calls: list[ToolCall] = field(default_factory=list)
    usage: UsageStats | None = None


class ChatProvider(Protocol):
    async def complete(
        self,
        *,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        temperature: float | None = None,
    ) -> ChatTurn: ...

    async def aclose(self) -> None: ...


class OpenAICompatibleChatProvider:
    supports_tool_choice: bool = True

    def __init__(
        self,
        *,
        base_url: str,
        api_key: str,
        model: str,
        timeout_seconds: float = 180.0,
        stream_idle_timeout_seconds: float | None = 45.0,
        session_header: str | None = None,
        session_id: str | None = None,
        prompt_cache_key: str | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._url = chat_completions_url(base_url)
        self._model = model
        self._prompt_cache_key = prompt_cache_key or None
        self._stream_options_supported = self._url not in _STREAM_OPTIONS_UNSUPPORTED
        # Time-to-first-token is allowed the full ``timeout_seconds``: thinking
        # models on large tool contexts can legitimately take a while before the
        # first frame. Once the stream is flowing, a silent gap means the
        # connection died mid-answer, so fail fast instead of waiting out the
        # (much longer) request timeout. ``None`` or a non-positive value
        # disables the idle check.
        self._stream_idle_timeout_seconds = (
            float(stream_idle_timeout_seconds)
            if stream_idle_timeout_seconds is not None and stream_idle_timeout_seconds > 0
            else None
        )
        self._extra_headers: dict[str, str] = {}
        if session_header and session_id:
            self._extra_headers[session_header] = session_id

        if transport is not None:
            headers = {"Authorization": f"Bearer {api_key}", **self._extra_headers}
            self._client = httpx.AsyncClient(
                headers=headers,
                timeout=timeout_seconds,
                transport=transport,
            )
            self._owns_client = True
        else:
            self._client = _shared_http_client(
                self._url, api_key, timeout_seconds, self._extra_headers
            )
            self._owns_client = False

    async def aclose(self) -> None:
        if self._owns_client:
            await self._client.aclose()

    async def complete(
        self,
        *,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        temperature: float | None = None,
        tool_choice: str | None = None,
    ) -> ChatTurn:
        body: dict[str, Any] = {"model": self._model, "messages": messages}
        if temperature is not None:
            body["temperature"] = temperature
        if tools:
            body["tools"] = tools
            body["tool_choice"] = tool_choice or "auto"
        if self._prompt_cache_key is not None:
            body["prompt_cache_key"] = self._prompt_cache_key
        parsed = await self._post(body)
        return self._read_turn(parsed)

    async def stream_turn(
        self,
        *,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        tool_choice: str | None = None,
    ) -> AsyncIterator[dict[str, Any]]:
        """One model turn over a streaming response.

        Yields ``{"kind": "delta", "text": chunk}`` as prose tokens arrive,
        then exactly one ``{"kind": "turn", "turn": ChatTurn}`` carrying the
        fully-assembled turn -- content and parsed tool calls together -- so
        the caller runs the same logic it runs after ``complete``. Tool call
        fragments arrive spread across many frames keyed by index; their
        arguments string is only valid JSON once the stream has finished,
        which is why nothing is parsed before the final frame.
        """
        body: dict[str, Any] = {
            "model": self._model,
            "messages": messages,
            "stream": True,
        }
        if tools:
            body["tools"] = tools
            body["tool_choice"] = tool_choice or "auto"
        if self._prompt_cache_key is not None:
            body["prompt_cache_key"] = self._prompt_cache_key

        async def frames() -> AsyncIterator[dict[str, Any]]:
            try:
                for attempt in range(2):
                    request_body = dict(body)
                    sent_stream_options = self._stream_options_supported and attempt == 0
                    if sent_stream_options:
                        request_body["stream_options"] = {"include_usage": True}
                    retry_without_stream_options = False
                    async with self._client.stream(
                        "POST",
                        self._url,
                        json=request_body,
                        headers=self._extra_headers or None,
                    ) as response:
                        if response.status_code >= 400:
                            await response.aread()
                            if sent_stream_options and response.status_code in {400, 422}:
                                # Strict gateways reject stream_options with 400/422; remember
                                # that and retry once without it before any delta is yielded.
                                self._stream_options_supported = False
                                if not self._owns_client:
                                    _STREAM_OPTIONS_UNSUPPORTED.add(self._url)
                                retry_without_stream_options = True
                            else:
                                raise self._error_for_status(response)
                        if not retry_without_stream_options:
                            lines = response.aiter_lines()
                            idle_timeout = self._stream_idle_timeout_seconds
                            first_frame_seen = False
                            while True:
                                try:
                                    if first_frame_seen and idle_timeout is not None:
                                        line = await asyncio.wait_for(
                                            anext(lines), timeout=idle_timeout
                                        )
                                    else:
                                        line = await anext(lines)
                                except StopAsyncIteration:
                                    return
                                except TimeoutError as exc:
                                    raise ChatProviderError(
                                        "The model endpoint stalled while streaming",
                                        retryable=True,
                                    ) from exc
                                if not line.startswith("data:"):
                                    continue
                                payload = line[len("data:") :].strip()
                                if not payload or payload == "[DONE]":
                                    continue
                                try:
                                    frame = json.loads(payload)
                                except ValueError as exc:
                                    raise ChatProviderError(
                                        "The model endpoint streamed a frame that is not JSON",
                                        retryable=True,
                                    ) from exc
                                # From here on the stream is expected to keep
                                # producing frames; a long silence is a stall.
                                first_frame_seen = True
                                yield frame
                            return
            except httpx.TimeoutException as exc:
                raise ChatProviderError("The model endpoint timed out", retryable=True) from exc
            except httpx.HTTPError as exc:
                raise ChatProviderError(
                    f"The model endpoint could not be reached: {exc}", retryable=True
                ) from exc

        content_parts: list[str] = []
        fragments: dict[int, dict[str, Any]] = {}
        fragment_order: list[int] = []
        answered_by: str | None = None
        latest_usage: UsageStats | None = None
        async for frame in frames():
            model = frame.get("model")
            if isinstance(model, str) and model.strip():
                answered_by = model.strip()
            frame_usage = _parse_usage(frame.get("usage"))
            if frame_usage is not None:
                latest_usage = frame_usage
            choices = frame.get("choices")
            if not isinstance(choices, list) or not choices:
                continue
            delta = choices[0].get("delta")
            if not isinstance(delta, dict):
                continue
            chunk = delta.get("content")
            if isinstance(chunk, str) and chunk:
                content_parts.append(chunk)
                yield {"kind": "delta", "text": chunk}
            raw_calls = delta.get("tool_calls")
            if not isinstance(raw_calls, list):
                continue
            for raw in raw_calls:
                if not isinstance(raw, dict):
                    continue
                index = raw.get("index", 0)
                slot = fragments.get(index)
                if slot is None:
                    slot = {"id": None, "name": None, "arguments": ""}
                    fragments[index] = slot
                    fragment_order.append(index)
                identifier = raw.get("id")
                if isinstance(identifier, str) and identifier:
                    slot["id"] = identifier
                function = raw.get("function")
                if not isinstance(function, dict):
                    continue
                name = function.get("name")
                if isinstance(name, str) and name:
                    slot["name"] = name
                arguments = function.get("arguments")
                if isinstance(arguments, str):
                    slot["arguments"] += arguments

        if (
            answered_by is not None
            and answered_by.strip()
            and answered_by.strip().lower() != self._model.strip().lower()
        ):
            raise ChatProviderError(
                f"The endpoint answered with model '{answered_by.strip()}' "
                f"instead of '{self._model}'",
                retryable=False,
            )

        content = "".join(content_parts) or None
        calls: list[ToolCall] = []
        for index in fragment_order:
            slot = fragments[index]
            name = slot["name"]
            if not isinstance(name, str) or not name:
                continue
            try:
                arguments = json.loads(slot["arguments"]) if slot["arguments"].strip() else {}
            except ValueError as exc:
                raise ChatProviderError(
                    f"The model returned malformed arguments for tool '{name}': {exc}",
                    retryable=False,
                ) from exc
            if not isinstance(arguments, dict):
                arguments = {}
            calls.append(
                ToolCall(
                    id=slot["id"] or f"call_{len(calls)}",
                    name=name,
                    arguments=arguments,
                )
            )
        yield {
            "kind": "turn",
            "turn": ChatTurn(content=content, tool_calls=calls, usage=latest_usage),
        }

    async def test_connection(self) -> str:
        """One minimal completion; answers with the model that produced it.

        This is the check the admin sees: a configured endpoint that answers
        with a different model than the one named is a misconfiguration, and
        it is caught here rather than the first time a user asks a question.
        """
        parsed = await self._post(
            {
                "model": self._model,
                "messages": [{"role": "user", "content": "Reply with the single word: ok"}],
                "max_tokens": 16,
            }
        )
        answered_by = parsed.get("model")
        if not isinstance(answered_by, str) or not answered_by.strip():
            raise ChatProviderError(
                "The model endpoint did not name the model that answered",
                retryable=False,
            )
        return answered_by.strip()

    async def _post(self, body: dict[str, Any]) -> dict[str, Any]:
        try:
            response = await self._client.post(
                self._url,
                json=body,
                headers=self._extra_headers or None,
            )
        except httpx.TimeoutException as exc:
            raise ChatProviderError("The model endpoint timed out", retryable=True) from exc
        except httpx.HTTPError as exc:
            raise ChatProviderError(
                f"The model endpoint could not be reached: {exc}", retryable=True
            ) from exc
        if response.status_code >= 400:
            raise self._error_for_status(response)
        try:
            parsed = response.json()
        except ValueError as exc:
            raise ChatProviderError(
                "The model endpoint returned a response that is not JSON",
                retryable=True,
            ) from exc
        return parsed

    def _read_turn(self, body: dict[str, Any]) -> ChatTurn:
        answered_by = body.get("model")
        if (
            isinstance(answered_by, str)
            and answered_by.strip()
            and answered_by.strip().lower() != self._model.strip().lower()
        ):
            raise ChatProviderError(
                f"The endpoint answered with model '{answered_by.strip()}' "
                f"instead of '{self._model}'",
                retryable=False,
            )
        choices = body.get("choices")
        if not isinstance(choices, list) or not choices:
            raise ChatProviderError("The model endpoint returned no choices", retryable=True)
        message = choices[0].get("message")
        if not isinstance(message, dict):
            raise ChatProviderError(
                "The model endpoint returned an unexpected choice shape",
                retryable=True,
            )
        content = message.get("content")
        if not isinstance(content, str) or not content.strip():
            content = None
        calls: list[ToolCall] = []
        raw_calls = message.get("tool_calls")
        if isinstance(raw_calls, list):
            for raw in raw_calls:
                if not isinstance(raw, dict):
                    continue
                function = raw.get("function")
                if not isinstance(function, dict):
                    continue
                name = function.get("name")
                if not isinstance(name, str) or not name:
                    continue
                arguments_raw = function.get("arguments")
                if isinstance(arguments_raw, str) and arguments_raw.strip():
                    try:
                        arguments = json.loads(arguments_raw)
                    except ValueError as exc:
                        raise ChatProviderError(
                            f"The model returned malformed arguments for tool '{name}': {exc}",
                            retryable=False,
                        ) from exc
                else:
                    arguments = {}
                if not isinstance(arguments, dict):
                    arguments = {}
                calls.append(
                    ToolCall(
                        id=raw.get("id") or f"call_{len(calls)}",
                        name=name,
                        arguments=arguments,
                    )
                )
        return ChatTurn(
            content=content,
            tool_calls=calls,
            usage=_parse_usage(body.get("usage")),
        )

    def _error_for_status(self, response: httpx.Response) -> ChatProviderError:
        status = response.status_code
        detail = response.text[:200]
        if status in {401, 403}:
            return ChatProviderError(
                f"The model endpoint rejected the API key (status {status}): {detail}",
                retryable=False,
            )
        if status == 429:
            return ChatProviderError(
                f"The model endpoint is rate limiting requests (status {status})",
                retryable=True,
            )
        if status >= 500:
            return ChatProviderError(
                f"The model endpoint failed (status {status}): {detail}",
                retryable=True,
            )
        return ChatProviderError(
            f"The model endpoint rejected the request (status {status}): {detail}",
            retryable=False,
        )
