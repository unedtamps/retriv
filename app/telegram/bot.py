from __future__ import annotations

import logging
from typing import Any, Protocol

import httpx
from pydantic import SecretStr

from app.telegram.redaction import redact_telegram_bot_url

_HTTP_LOGGERS = ("httpx", "httpcore")
_DEFAULT_SEND_TIMEOUT = httpx.Timeout(connect=10.0, read=60.0, write=60.0, pool=10.0)


class _TelegramTokenLogFilter(logging.Filter):
    """Strip the bot token from httpx's request log lines.

    httpx logs `HTTP Request: POST <url>` at INFO, and the Bot API carries the
    token in that URL. The filter runs before formatting, so the token never
    reaches a handler.
    """

    def filter(self, record: logging.LogRecord) -> bool:
        if isinstance(record.msg, str):
            record.msg = redact_telegram_bot_url(record.msg)
        if isinstance(record.args, tuple):
            record.args = tuple(_redact_value(argument) for argument in record.args)
        elif isinstance(record.args, dict):
            record.args = {key: _redact_value(value) for key, value in record.args.items()}
        return True


def _redact_value(value: object) -> object:
    if isinstance(value, str):
        return redact_telegram_bot_url(value)
    if isinstance(value, httpx.URL):
        return redact_telegram_bot_url(str(value))
    return value


class TelegramApiError(RuntimeError):
    """A Telegram Bot API call failed.

    The message never carries the request URL: that URL embeds the bot token.
    Callers can log this error as-is.
    """


class TelegramSender(Protocol):
    async def send_message(
        self,
        *,
        chat_id: int,
        text: str,
        message_thread_id: int | None = None,
        parse_mode: str | None = None,
        reply_markup: dict[str, Any] | None = None,
        reply_to_message_id: int | None = None,
    ) -> None: ...

    async def send_photo(
        self,
        *,
        chat_id: int,
        photo: bytes,
        caption: str | None = None,
        message_thread_id: int | None = None,
        parse_mode: str | None = None,
        reply_to_message_id: int | None = None,
    ) -> None: ...

    async def send_document(
        self,
        *,
        chat_id: int,
        document: bytes | str,
        filename: str = "document",
        content_type: str = "application/octet-stream",
        caption: str | None = None,
        message_thread_id: int | None = None,
        parse_mode: str | None = None,
        reply_to_message_id: int | None = None,
    ) -> str | None: ...

    async def answer_callback_query(
        self,
        *,
        callback_query_id: str,
        text: str | None = None,
        show_alert: bool = False,
    ) -> None: ...

    async def send_chat_action(
        self,
        *,
        chat_id: int,
        action: str = "typing",
        message_thread_id: int | None = None,
    ) -> None: ...

    async def delete_message(
        self,
        *,
        chat_id: int,
        message_id: int,
    ) -> None: ...


class TelegramUpdates(Protocol):
    async def get_updates(
        self,
        *,
        offset: int,
        poll_timeout: int,
        limit: int = 100,
    ) -> list[dict[str, Any]]: ...


class TelegramBot:
    """A small Bot API client built on the project's existing httpx dependency."""

    def __init__(
        self,
        token: SecretStr | str,
        *,
        base_url: str = "https://api.telegram.org",
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._token = token.get_secret_value() if isinstance(token, SecretStr) else token
        self._base_url = base_url.rstrip("/")
        self._client = httpx.AsyncClient(transport=transport)
        self._log_filter = _TelegramTokenLogFilter()
        for name in _HTTP_LOGGERS:
            logging.getLogger(name).addFilter(self._log_filter)

    async def get_updates(
        self,
        *,
        offset: int,
        poll_timeout: int,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        result = await self._call(
            "getUpdates",
            {
                "offset": offset,
                "timeout": poll_timeout,
                "limit": limit,
                "allowed_updates": ["message", "callback_query"],
            },
            request_timeout=httpx.Timeout(10.0, read=float(poll_timeout) + 10.0),
        )
        if not isinstance(result, list):
            return []
        return [item for item in result if isinstance(item, dict)]

    async def send_message(
        self,
        *,
        chat_id: int,
        text: str,
        message_thread_id: int | None = None,
        parse_mode: str | None = None,
        reply_markup: dict[str, Any] | None = None,
        reply_to_message_id: int | None = None,
    ) -> None:
        payload: dict[str, Any] = {
            "chat_id": chat_id,
            "text": text,
            "disable_web_page_preview": True,
        }
        if message_thread_id is not None:
            payload["message_thread_id"] = message_thread_id
        if parse_mode is not None:
            payload["parse_mode"] = parse_mode
        if reply_markup is not None:
            payload["reply_markup"] = reply_markup
        if reply_to_message_id is not None:
            payload["reply_to_message_id"] = reply_to_message_id
            payload["allow_sending_without_reply"] = True
        await self._call("sendMessage", payload)

    async def send_photo(
        self,
        *,
        chat_id: int,
        photo: bytes,
        caption: str | None = None,
        message_thread_id: int | None = None,
        parse_mode: str | None = None,
        reply_to_message_id: int | None = None,
    ) -> None:
        data: dict[str, Any] = {"chat_id": str(chat_id)}
        if caption:
            data["caption"] = caption
        if message_thread_id is not None:
            data["message_thread_id"] = str(message_thread_id)
        if parse_mode is not None:
            data["parse_mode"] = parse_mode
        if reply_to_message_id is not None:
            data["reply_to_message_id"] = str(reply_to_message_id)
            data["allow_sending_without_reply"] = "true"
        await self._call_multipart(
            "sendPhoto",
            data=data,
            files={"photo": ("visual.png", photo, "image/png")},
        )

    async def send_document(
        self,
        *,
        chat_id: int,
        document: bytes | str,
        filename: str = "document",
        content_type: str = "application/octet-stream",
        caption: str | None = None,
        message_thread_id: int | None = None,
        parse_mode: str | None = None,
        reply_to_message_id: int | None = None,
    ) -> str | None:
        result: Any
        if isinstance(document, str):
            payload: dict[str, Any] = {"chat_id": chat_id, "document": document}
            if caption:
                payload["caption"] = caption
            if message_thread_id is not None:
                payload["message_thread_id"] = message_thread_id
            if parse_mode is not None:
                payload["parse_mode"] = parse_mode
            if reply_to_message_id is not None:
                payload["reply_to_message_id"] = reply_to_message_id
            result = await self._call("sendDocument", payload)
        else:
            data: dict[str, Any] = {"chat_id": str(chat_id)}
            if caption:
                data["caption"] = caption
            if message_thread_id is not None:
                data["message_thread_id"] = str(message_thread_id)
            if parse_mode is not None:
                data["parse_mode"] = parse_mode
            if reply_to_message_id is not None:
                data["reply_to_message_id"] = str(reply_to_message_id)
            result = await self._call_multipart(
                "sendDocument",
                data=data,
                files={"document": (filename, document, content_type)},
            )
        if isinstance(result, dict):
            document_info = result.get("document")
            if isinstance(document_info, dict):
                file_id = document_info.get("file_id")
                if isinstance(file_id, str) and file_id:
                    return file_id
        return None

    async def answer_callback_query(
        self,
        *,
        callback_query_id: str,
        text: str | None = None,
        show_alert: bool = False,
    ) -> None:
        payload: dict[str, Any] = {"callback_query_id": callback_query_id}
        if text:
            payload["text"] = text[:200]
        if show_alert:
            payload["show_alert"] = True
        await self._call("answerCallbackQuery", payload)

    async def send_chat_action(
        self,
        *,
        chat_id: int,
        action: str = "typing",
        message_thread_id: int | None = None,
    ) -> None:
        payload: dict[str, Any] = {"chat_id": chat_id, "action": action}
        if message_thread_id is not None:
            payload["message_thread_id"] = message_thread_id
        await self._call("sendChatAction", payload)

    async def delete_message(self, *, chat_id: int, message_id: int) -> None:
        await self._call(
            "deleteMessage",
            {"chat_id": chat_id, "message_id": message_id},
        )

    async def aclose(self) -> None:
        for name in _HTTP_LOGGERS:
            logging.getLogger(name).removeFilter(self._log_filter)
        await self._client.aclose()

    async def _call(
        self,
        method: str,
        payload: dict[str, Any],
        *,
        request_timeout: httpx.Timeout | None = None,
    ) -> Any:
        return await self._request(
            method,
            json_body=payload,
            request_timeout=request_timeout,
        )

    async def _call_multipart(
        self,
        method: str,
        *,
        data: dict[str, Any],
        files: dict[str, tuple[str, bytes, str]],
    ) -> Any:
        return await self._request(method, data=data, files=files)

    async def _request(
        self,
        method: str,
        *,
        json_body: dict[str, Any] | None = None,
        data: dict[str, Any] | None = None,
        files: dict[str, tuple[str, bytes, str]] | None = None,
        request_timeout: httpx.Timeout | None = None,
    ) -> Any:
        url = f"{self._base_url}/bot{self._token}/{method}"
        timeout = request_timeout if request_timeout is not None else _DEFAULT_SEND_TIMEOUT
        try:
            response = await self._client.post(
                url,
                json=json_body,
                data=data,
                files=files,
                timeout=timeout,
            )
        except (httpx.HTTPError, httpx.InvalidURL) as exc:
            # ``from None`` keeps the URL (and its token) out of tracebacks.
            raise TelegramApiError(
                f"Telegram {method} request failed ({type(exc).__name__})"
            ) from None

        try:
            body = response.json()
        except ValueError:
            body = None

        if response.status_code >= 400 or not isinstance(body, dict) or body.get("ok") is not True:
            description = ""
            if isinstance(body, dict):
                raw_description = body.get("description")
                if isinstance(raw_description, str):
                    description = raw_description[:300]
            suffix = description or "no description"
            raise TelegramApiError(
                f"Telegram {method} failed with HTTP {response.status_code}: {suffix}"
            )
        return body.get("result")
