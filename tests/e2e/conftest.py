"""Real-request E2E harness for Retriv.

Runs against a dedicated scratch PostgreSQL database (``E2E_POSTGRES_URL``), a live
``uvicorn`` FastAPI server over localhost TCP, a real ``ProcessingWorker`` with
``SandboxedExtractor``, a local disk-backed HTTP object store (so Cloudflare R2 is never
touched), real ClamAV when reachable, and the **real embedding endpoint** configured in
``.env`` / environment (``RETRIV_EMBEDDING_BASE_URL`` — zero embedding mocks).

All tests in ``tests/e2e/`` skip cleanly during plain ``uv run pytest`` when
``E2E_POSTGRES_URL`` is unset. Run them via ``make test-e2e``.
"""

from __future__ import annotations

import asyncio
import hashlib
import io
import json
import os
import shutil
import socket
import threading
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from email.parser import BytesParser
from email.policy import default as email_default_policy
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import quote, unquote, urlsplit, urlunsplit

import docx
import httpx
import openpyxl
import pymupdf
import pytest
import pytest_asyncio
import uvicorn
from pydantic import SecretStr
from sqlalchemy import text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

import app.db.session as db_session_module
import app.main as app_main_module
from app.core.config import Settings
from app.db.session import Base, get_session
from app.embeddings.openai_compatible import OpenAICompatibleEmbeddingProvider
from app.extraction.sandbox import SandboxedExtractor
from app.infrastructure.scanner import (
    ClamAVScanner,
    DisabledMalwareScanner,
    MalwareScanner,
    get_malware_scanner,
)
from app.infrastructure.storage import (
    DownloadResult,
    ObjectNotFoundError,
    ObjectTooLargeError,
    ReadableObject,
    get_artifact_storage,
    get_object_storage,
)
from app.processing.worker import ProcessingWorker

pytestmark = pytest.mark.e2e


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _tcp_reachable(host: str, port: int, timeout: float = 0.5) -> bool:
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def _e2e_database_url() -> str:
    url = os.environ.get("E2E_POSTGRES_URL", "").strip()
    if not url:
        pytest.skip("Set E2E_POSTGRES_URL (or run `make test-e2e`) to execute real-request E2E")
    parsed = make_url(url)
    if parsed.database == "retriv":
        pytest.fail(
            "Refusing to run E2E tests against the 'retriv' application database; "
            "point E2E_POSTGRES_URL at a scratch database such as 'retriv_e2e'."
        )
    return url


def _derive_sql_reader_url(admin_url: str) -> str:
    explicit = os.environ.get("E2E_SQL_DATABASE_URL", "").strip()
    if explicit:
        return explicit
    parsed = urlsplit(admin_url)
    user = os.environ.get("RETRIV_SQL_READER_USER", "retriv_reader")
    password = os.environ.get("RETRIV_SQL_READER_PASSWORD", "e2e-reader-password")
    host = parsed.hostname or "127.0.0.1"
    port = f":{parsed.port}" if parsed.port else ""
    netloc = f"{quote(user, safe='')}:{quote(password, safe='')}@{host}{port}"
    return urlunsplit((parsed.scheme, netloc, parsed.path, parsed.query, parsed.fragment))


# ---------------------------------------------------------------------------
# Local disk-backed HTTP object storage (keeps real Cloudflare R2 untouched)
# ---------------------------------------------------------------------------


class LocalHttpObjectStorage:
    """Stores objects on a temporary directory and serves presigned GET URLs over HTTP."""

    def __init__(self, root: Path) -> None:
        self._root = root
        self._root.mkdir(parents=True, exist_ok=True)
        self._port = _free_port()
        storage_root = self._root

        class _Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:  # noqa: N802
                rel = unquote(self.path.lstrip("/").split("?", 1)[0])
                target = (storage_root / rel).resolve()
                if not str(target).startswith(str(storage_root.resolve())) or not target.is_file():
                    self.send_response(404)
                    self.end_headers()
                    return
                data = target.read_bytes()
                self.send_response(200)
                self.send_header("Content-Type", "application/octet-stream")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                del format, args

        self._server = ThreadingHTTPServer(("127.0.0.1", self._port), _Handler)
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()

    def close(self) -> None:
        self._server.shutdown()
        self._server.server_close()

    def _path(self, bucket: str, key: str) -> Path:
        return self._root / bucket / key

    def exists(self, *, bucket: str, key: str) -> bool:
        return self._path(bucket, key).is_file()

    def upload_file(
        self,
        path: Path,
        *,
        bucket: str,
        key: str,
        content_type: str,
        sha256: str,
    ) -> None:
        del content_type, sha256
        dest = self._path(bucket, key)
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(path, dest)

    def open_object(self, *, bucket: str, key: str) -> ReadableObject:
        target = self._path(bucket, key)
        if not target.is_file():
            raise ObjectNotFoundError(f"Missing object {bucket}/{key}")
        return target.open("rb")

    def presign_get(self, *, bucket: str, key: str, expires_in: int) -> str:
        target = self._path(bucket, key)
        if not target.is_file():
            raise ObjectNotFoundError(f"Missing object {bucket}/{key}")
        encoded = quote(f"{bucket}/{key}", safe="/")
        return f"http://127.0.0.1:{self._port}/{encoded}?expires={expires_in}"

    def delete_object(self, *, bucket: str, key: str) -> None:
        target = self._path(bucket, key)
        if target.is_file():
            target.unlink()

    def delete_prefix(self, *, bucket: str, prefix: str) -> None:
        bucket_dir = self._root / bucket
        if not bucket_dir.exists():
            return
        for item in list(bucket_dir.rglob("*")):
            if item.is_file():
                rel = item.relative_to(bucket_dir).as_posix()
                if rel.startswith(prefix):
                    item.unlink()

    def check_health(self, *, bucket: str) -> None:
        (self._root / bucket).mkdir(parents=True, exist_ok=True)

    def download_file(
        self,
        destination: Path,
        *,
        bucket: str,
        key: str,
        max_bytes: int,
    ) -> DownloadResult:
        target = self._path(bucket, key)
        if not target.is_file():
            raise ObjectNotFoundError(f"Missing object {bucket}/{key}")
        data = target.read_bytes()
        if len(data) > max_bytes:
            raise ObjectTooLargeError("Object exceeds processing limit")
        destination.write_bytes(data)
        return DownloadResult(size_bytes=len(data), sha256=hashlib.sha256(data).hexdigest())

    def put_bytes(
        self,
        data: bytes,
        *,
        bucket: str,
        key: str,
        content_type: str,
        content_encoding: str | None,
        sha256: str,
    ) -> None:
        del content_type, content_encoding, sha256
        dest = self._path(bucket, key)
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(data)


# ---------------------------------------------------------------------------
# Local deterministic OpenAI-compatible HTTP chat server (for agent E2E)
# ---------------------------------------------------------------------------


ChatHandler = Callable[[dict[str, Any], int], dict[str, Any]]


class LocalChatServer:
    """Real localhost HTTP server implementing ``POST /v1/chat/completions``.

    Used for agent chat E2E tests so Retriv exercises its real HTTP client, admin
    connection test, tool-call loop, and SSE streaming without external LLM flakiness.
    """

    def __init__(self) -> None:
        self._port = _free_port()
        self.requests: list[dict[str, Any]] = []
        self._handler: ChatHandler | None = None
        parent = self

        class _Handler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:  # noqa: N802
                if not self.path.rstrip("/").endswith("/chat/completions"):
                    self.send_response(404)
                    self.end_headers()
                    return
                length = int(self.headers.get("Content-Length", "0"))
                body = json.loads(self.rfile.read(length).decode("utf-8"))
                parent.requests.append(body)
                model = str(body.get("model", "e2e-chat-model"))

                # Admin connection test probe (no tools, tiny prompt)
                messages = body.get("messages", [])
                if (
                    not body.get("tools")
                    and len(messages) == 1
                    and "Reply with the single word: ok" in str(messages[0].get("content", ""))
                ):
                    self._send_json(
                        {
                            "id": "chatcmpl-probe",
                            "object": "chat.completion",
                            "model": model,
                            "choices": [
                                {
                                    "index": 0,
                                    "message": {"role": "assistant", "content": "ok"},
                                    "finish_reason": "stop",
                                }
                            ],
                            "usage": {"prompt_tokens": 5, "completion_tokens": 1},
                        }
                    )
                    return

                assert parent._handler is not None, "Set chat_server.set_handler(...) before chat"
                turn = parent._handler(body, len(parent.requests) - 1)
                if body.get("stream"):
                    self._send_sse(model, turn)
                else:
                    self._send_json(self._build_completion(model, turn))

            def _build_completion(self, model: str, turn: dict[str, Any]) -> dict[str, Any]:
                msg: dict[str, Any] = {"role": "assistant", "content": turn.get("content")}
                if turn.get("tool_calls"):
                    msg["tool_calls"] = turn["tool_calls"]
                return {
                    "id": "chatcmpl-e2e",
                    "object": "chat.completion",
                    "model": model,
                    "choices": [
                        {
                            "index": 0,
                            "message": msg,
                            "finish_reason": "tool_calls" if turn.get("tool_calls") else "stop",
                        }
                    ],
                    "usage": {"prompt_tokens": 40, "completion_tokens": 12},
                }

            def _send_json(self, payload: dict[str, Any]) -> None:
                raw = json.dumps(payload).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def _send_sse(self, model: str, turn: dict[str, Any]) -> None:
                chunks: list[bytes] = []
                content = turn.get("content")
                if content:
                    chunks.append(
                        f"data: {
                            json.dumps(
                                {
                                    'id': 'chatcmpl-e2e',
                                    'object': 'chat.completion.chunk',
                                    'model': model,
                                    'choices': [
                                        {
                                            'index': 0,
                                            'delta': {'role': 'assistant', 'content': content},
                                            'finish_reason': None,
                                        }
                                    ],
                                }
                            )
                        }\n\n".encode()
                    )
                for idx, tc in enumerate(turn.get("tool_calls") or []):
                    chunks.append(
                        f"data: {
                            json.dumps(
                                {
                                    'id': 'chatcmpl-e2e',
                                    'object': 'chat.completion.chunk',
                                    'model': model,
                                    'choices': [
                                        {
                                            'index': 0,
                                            'delta': {
                                                'role': 'assistant',
                                                'tool_calls': [
                                                    {
                                                        'index': idx,
                                                        'id': tc['id'],
                                                        'type': 'function',
                                                        'function': tc['function'],
                                                    }
                                                ],
                                            },
                                            'finish_reason': None,
                                        }
                                    ],
                                }
                            )
                        }\n\n".encode()
                    )
                chunks.append(
                    f"data: {
                        json.dumps(
                            {
                                'id': 'chatcmpl-e2e',
                                'object': 'chat.completion.chunk',
                                'model': model,
                                'choices': [
                                    {
                                        'index': 0,
                                        'delta': {},
                                        'finish_reason': (
                                            'tool_calls' if turn.get('tool_calls') else 'stop'
                                        ),
                                    }
                                ],
                                'usage': {'prompt_tokens': 40, 'completion_tokens': 12},
                            }
                        )
                    }\n\n".encode()
                )
                chunks.append(b"data: [DONE]\n\n")
                payload = b"".join(chunks)
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                del format, args

        self._server = ThreadingHTTPServer(("127.0.0.1", self._port), _Handler)
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self._port}/v1"

    def set_handler(self, handler: ChatHandler) -> None:
        self.requests.clear()
        self._handler = handler

    def close(self) -> None:
        self._server.shutdown()
        self._server.server_close()


# ---------------------------------------------------------------------------
# Local Telegram Bot API HTTP server (drives real TelegramPoller + TelegramBot)
# ---------------------------------------------------------------------------


def _parse_multipart_form(
    content_type: str, raw_body: bytes
) -> tuple[dict[str, str], dict[str, tuple[str, bytes]]]:
    """Parse a multipart/form-data request body into text fields and uploaded files."""
    header = f"Content-Type: {content_type}\r\nMIME-Version: 1.0\r\n\r\n".encode()
    msg = BytesParser(policy=email_default_policy).parsebytes(header + raw_body)
    fields: dict[str, str] = {}
    files: dict[str, tuple[str, bytes]] = {}
    for part in msg.iter_parts():
        name = part.get_param("name", header="content-disposition")
        if not isinstance(name, str):
            continue
        payload = part.get_payload(decode=True)
        raw = payload if isinstance(payload, bytes) else b""
        filename = part.get_filename()
        if filename is not None:
            files[name] = (filename, raw)
        else:
            fields[name] = raw.decode("utf-8", errors="replace")
    return fields, files


class LocalTelegramApiServer:
    """Real localhost HTTP server emulating the Telegram Bot API endpoints.

    Retriv's real ``TelegramPoller`` long-polls ``/bot<token>/getUpdates`` here,
    and ``TelegramBot`` sends real ``sendMessage``, ``sendPhoto``, ``sendDocument``,
    ``answerCallbackQuery``, ``sendChatAction``, and ``deleteMessage`` HTTP requests.
    """

    def __init__(self, token: str = "123456:e2e-telegram-test-token") -> None:
        self.token = token
        self._port = _free_port()
        self._cond = threading.Condition()
        self._closed = False
        self._next_update_id = 1
        self._next_message_id = 100
        self._pending_updates: list[dict[str, Any]] = []
        self.calls: list[dict[str, Any]] = []
        parent = self

        class _Handler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:  # noqa: N802
                prefix = f"/bot{parent.token}/"
                if not self.path.startswith(prefix):
                    self._send_json(401, {"ok": False, "description": "Unauthorized"})
                    return
                method = self.path[len(prefix) :].split("?", 1)[0]
                length = int(self.headers.get("Content-Length", "0"))
                raw_body = self.rfile.read(length) if length > 0 else b""
                content_type = self.headers.get("Content-Type", "")

                if "multipart/form-data" in content_type:
                    fields, files = _parse_multipart_form(content_type, raw_body)
                    payload: dict[str, Any] = dict(fields)
                else:
                    payload = json.loads(raw_body.decode("utf-8")) if raw_body else {}
                    files = {}

                if method == "getUpdates":
                    offset = int(payload.get("offset", 0))
                    poll_timeout = min(float(payload.get("timeout", 1)), 5.0)
                    updates = parent._pop_updates(offset, timeout=poll_timeout)
                    self._send_json(200, {"ok": True, "result": updates})
                    return

                with parent._cond:
                    msg_id = parent._next_message_id
                    parent._next_message_id += 1
                    record: dict[str, Any] = {
                        "method": method,
                        "payload": payload,
                        "files": files,
                        "message_id": msg_id,
                    }
                    parent.calls.append(record)
                    parent._cond.notify_all()

                if method == "sendDocument":
                    file_id = (
                        payload["document"]
                        if isinstance(payload.get("document"), str)
                        else f"tg-file-{msg_id}"
                    )
                    self._send_json(
                        200,
                        {
                            "ok": True,
                            "result": {
                                "message_id": msg_id,
                                "document": {"file_id": file_id},
                            },
                        },
                    )
                elif method in ("sendMessage", "sendPhoto"):
                    self._send_json(200, {"ok": True, "result": {"message_id": msg_id}})
                else:
                    self._send_json(200, {"ok": True, "result": True})

            def _send_json(self, status: int, body: dict[str, Any]) -> None:
                raw = json.dumps(body).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                del format, args

        self._server = ThreadingHTTPServer(("127.0.0.1", self._port), _Handler)
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self._port}"

    def _pop_updates(self, offset: int, *, timeout: float) -> list[dict[str, Any]]:
        with self._cond:
            self._pending_updates = [
                u for u in self._pending_updates if int(u["update_id"]) >= offset
            ]
            if not self._pending_updates and not self._closed:
                self._cond.wait(timeout=timeout)
            ready = [u for u in self._pending_updates if int(u["update_id"]) >= offset]
            if ready:
                max_id = max(int(u["update_id"]) for u in ready)
                self._pending_updates = [
                    u for u in self._pending_updates if int(u["update_id"]) > max_id
                ]
            return ready

    def push_message(
        self,
        text: str,
        *,
        user_id: int = 555,
        chat_id: int = 555,
        username: str = "e2etguser",
        chat_type: str = "private",
    ) -> int:
        with self._cond:
            update_id = self._next_update_id
            self._next_update_id += 1
            msg_id = self._next_message_id
            self._next_message_id += 1
            self._pending_updates.append(
                {
                    "update_id": update_id,
                    "message": {
                        "message_id": msg_id,
                        "from": {
                            "id": user_id,
                            "is_bot": False,
                            "username": username,
                        },
                        "chat": {"id": chat_id, "type": chat_type},
                        "text": text,
                    },
                }
            )
            self._cond.notify_all()
            return msg_id

    def push_callback_query(
        self,
        data: str,
        *,
        user_id: int = 555,
        chat_id: int = 555,
        message_id: int = 100,
        username: str = "e2etguser",
    ) -> str:
        with self._cond:
            update_id = self._next_update_id
            self._next_update_id += 1
            cb_id = f"cb-{update_id}"
            self._pending_updates.append(
                {
                    "update_id": update_id,
                    "callback_query": {
                        "id": cb_id,
                        "from": {
                            "id": user_id,
                            "is_bot": False,
                            "username": username,
                        },
                        "message": {
                            "message_id": message_id,
                            "chat": {"id": chat_id, "type": "private"},
                        },
                        "data": data,
                    },
                }
            )
            self._cond.notify_all()
            return cb_id

    def calls_for(self, method: str) -> list[dict[str, Any]]:
        with self._cond:
            return [c for c in self.calls if c["method"] == method]

    async def wait_for_call(
        self,
        method: str,
        *,
        count: int = 1,
        max_wait_seconds: float = 15.0,
    ) -> dict[str, Any]:
        loop = asyncio.get_running_loop()
        deadline = loop.time() + max_wait_seconds
        while loop.time() < deadline:
            matching = self.calls_for(method)
            if len(matching) >= count:
                return matching[count - 1]
            await asyncio.sleep(0.05)
        raise AssertionError(
            f"Timed out waiting for Telegram {method} call #{count}; "
            f"recorded calls: {[c['method'] for c in self.calls]}"
        )

    def close(self) -> None:
        with self._cond:
            self._closed = True
            self._cond.notify_all()
        self._server.shutdown()
        self._server.server_close()


# ---------------------------------------------------------------------------
# E2E bundle & helpers
# ---------------------------------------------------------------------------


@dataclass
class E2EEnv:
    base_url: str
    client: httpx.AsyncClient
    worker: ProcessingWorker
    storage: LocalHttpObjectStorage
    chat_server: LocalChatServer
    settings: Settings
    session_factory: async_sessionmaker[AsyncSession]
    telegram_server: LocalTelegramApiServer | None = None
    _mcp_sessions: dict[str, str] = field(default_factory=dict)

    async def drain_worker(self, *, max_jobs: int = 25) -> int:
        processed = 0
        for _ in range(max_jobs):
            did_work = await self.worker.run_once()
            if not did_work:
                break
            processed += 1
        return processed

    async def bootstrap_admin(
        self,
        username: str = "admin",
        password: str = "AdminPassword!2026",
    ) -> dict[str, str]:
        resp = await self.client.post(
            "/v1/setup/admin",
            json={"username": username, "password": password},
        )
        assert resp.status_code == 201, resp.text
        return {"Authorization": f"Bearer {resp.json()['access_token']}"}

    async def login(self, username: str, password: str) -> dict[str, Any]:
        resp = await self.client.post(
            "/v1/auth/token",
            data={"username": username, "password": password},
        )
        assert resp.status_code == 200, resp.text
        return dict(resp.json())

    async def login_headers(self, username: str, password: str) -> dict[str, str]:
        tokens = await self.login(username, password)
        return {"Authorization": f"Bearer {tokens['access_token']}"}

    async def create_user(
        self,
        admin_headers: dict[str, str],
        *,
        username: str,
        role: str = "user",
    ) -> dict[str, Any]:
        resp = await self.client.post(
            "/v1/admin/users",
            headers=admin_headers,
            json={"username": username, "role": role},
        )
        assert resp.status_code == 201, resp.text
        return dict(resp.json())

    async def create_workspace(
        self,
        admin_headers: dict[str, str],
        *,
        slug: str,
        name: str,
        owner_user_id: str,
        description: str = "",
    ) -> dict[str, Any]:
        resp = await self.client.post(
            "/v1/admin/workspaces",
            headers=admin_headers,
            json={
                "slug": slug,
                "name": name,
                "owner_user_id": owner_user_id,
                "description": description,
            },
        )
        assert resp.status_code == 201, resp.text
        return dict(resp.json())

    async def set_member(
        self,
        admin_headers: dict[str, str],
        *,
        workspace_id: str,
        user_id: str,
        role: str,
    ) -> None:
        resp = await self.client.put(
            f"/v1/admin/workspaces/{workspace_id}/members/{user_id}",
            headers=admin_headers,
            json={"role": role},
        )
        assert resp.status_code in (200, 201), resp.text

    async def create_api_key(self, headers: dict[str, str], name: str = "e2e-key") -> str:
        resp = await self.client.post("/v1/api-keys", headers=headers, json={"name": name})
        assert resp.status_code == 201, resp.text
        return str(resp.json()["key"])

    async def mcp_initialize(self, api_key: str) -> str:
        resp = await self.client.post(
            "/mcp",
            headers={
                "Authorization": f"Bearer {api_key}",
                "Accept": "application/json, text/event-stream",
            },
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {
                    "protocolVersion": "2025-03-26",
                    "capabilities": {},
                    "clientInfo": {"name": "retriv-e2e", "version": "1.0"},
                },
            },
        )
        assert resp.status_code == 200, resp.text
        session_id = resp.headers["mcp-session-id"]
        self._mcp_sessions[api_key] = session_id
        notif = await self.client.post(
            "/mcp",
            headers={
                "Authorization": f"Bearer {api_key}",
                "Accept": "application/json, text/event-stream",
                "Mcp-Session-Id": session_id,
            },
            json={"jsonrpc": "2.0", "method": "notifications/initialized"},
        )
        assert notif.status_code in (200, 202), notif.text
        return session_id

    async def mcp_request(
        self,
        api_key: str,
        method: str,
        params: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        session_id = self._mcp_sessions.get(api_key)
        if session_id is None:
            session_id = await self.mcp_initialize(api_key)
        resp = await self.client.post(
            "/mcp",
            headers={
                "Authorization": f"Bearer {api_key}",
                "Accept": "application/json, text/event-stream",
                "Mcp-Session-Id": session_id,
            },
            json={"jsonrpc": "2.0", "id": 2, "method": method, "params": params or {}},
        )
        assert resp.status_code == 200, resp.text
        content_type = resp.headers.get("content-type", "")
        if "text/event-stream" in content_type:
            for line in resp.text.splitlines():
                if line.startswith("data:"):
                    payload = json.loads(line[5:].strip())
                    if "result" in payload or "error" in payload:
                        return dict(payload)
            raise AssertionError(f"No JSON-RPC payload in SSE response: {resp.text!r}")
        return dict(resp.json())

    async def mcp_call_tool(
        self,
        api_key: str,
        name: str,
        arguments: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        envelope = await self.mcp_request(
            api_key,
            "tools/call",
            {"name": name, "arguments": arguments or {}},
        )
        assert "result" in envelope, envelope
        return dict(envelope["result"])


def make_pdf_bytes(title: str, paragraphs: list[str]) -> bytes:
    """Create a real multi-paragraph PDF with extractable text."""
    doc = pymupdf.open()
    try:
        page = doc.new_page(width=595, height=842)
        page.insert_text((50, 60), title, fontsize=18)
        y = 110
        for para in paragraphs:
            rect = pymupdf.Rect(50, y, 545, y + 140)
            page.insert_textbox(rect, para, fontsize=11)
            y += 145
            if y > 700:
                page = doc.new_page(width=595, height=842)
                y = 60
        return bytes(doc.tobytes())
    finally:
        doc.close()


def make_docx_bytes(title: str, sections: list[tuple[str, str]]) -> bytes:
    """Create a real Word document with headings and body paragraphs."""
    document = docx.Document()
    document.add_heading(title, level=1)
    for heading, body in sections:
        document.add_heading(heading, level=2)
        document.add_paragraph(body)
    buf = io.BytesIO()
    document.save(buf)
    return buf.getvalue()


def make_xlsx_bytes(sheets: dict[str, list[list[Any]]]) -> bytes:
    """Create a real Excel workbook with named sheets."""
    wb = openpyxl.Workbook()
    first = True
    for sheet_name, rows in sheets.items():
        ws = wb.active if first else wb.create_sheet(title=sheet_name)
        assert ws is not None
        if first:
            ws.title = sheet_name
            first = False
        for row in rows:
            ws.append(row)
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def parse_sse_events(raw: str) -> list[dict[str, Any]]:
    events: list[dict[str, Any]] = []
    for line in raw.splitlines():
        if line.startswith("data:"):
            data = line[5:].strip()
            if data and data != "[DONE]":
                events.append(json.loads(data))
    return events


async def _truncate_all_tables(engine: AsyncEngine) -> None:
    table_names = [table.name for table in Base.metadata.sorted_tables]
    quoted = ", ".join(f'"{name}"' for name in table_names)
    async with engine.begin() as conn:
        await conn.execute(text(f"TRUNCATE TABLE {quoted} RESTART IDENTITY CASCADE"))


async def _ensure_reader_role(engine: AsyncEngine, reader_url: str) -> None:
    parsed = make_url(reader_url)
    role = parsed.username or "retriv_reader"
    password = parsed.password or "e2e-reader-password"
    db_name = parsed.database or "retriv_e2e"
    quoted_pw = password.replace("'", "''")
    async with engine.begin() as conn:
        exists = await conn.scalar(text("SELECT 1 FROM pg_roles WHERE rolname = :r"), {"r": role})
        if not exists:
            await conn.execute(text(f"CREATE ROLE \"{role}\" LOGIN PASSWORD '{quoted_pw}'"))
        await conn.execute(text(f'GRANT CONNECT ON DATABASE "{db_name}" TO "{role}"'))
        await conn.execute(text(f'GRANT USAGE ON SCHEMA public TO "{role}"'))
        await conn.execute(text(f'GRANT SELECT ON TABLE document_rows TO "{role}"'))


def _build_e2e_settings(
    db_url: str,
    sql_reader_url: str,
    *,
    telegram_server: LocalTelegramApiServer | None = None,
) -> Settings:
    clamd_host = os.environ.get("RETRIV_CLAMD_HOST", "127.0.0.1")
    clamd_port = int(os.environ.get("RETRIV_CLAMD_PORT", "4410"))
    use_clamav = os.environ.get("E2E_ANTIVIRUS_ENABLED", "auto").lower()
    antivirus_enabled = (
        _tcp_reachable(clamd_host, clamd_port)
        if use_clamav == "auto"
        else use_clamav in ("1", "true", "yes")
    )
    return Settings(
        environment="test",
        database_url=db_url,
        sql_database_url=sql_reader_url,
        sql_reader_user=make_url(sql_reader_url).username or "retriv_reader",
        sql_reader_password=SecretStr(make_url(sql_reader_url).password or "e2e-reader-password"),
        jwt_secret=SecretStr("e2e-jwt-secret-" + "a" * 52),
        allow_web_setup=True,
        antivirus_enabled=antivirus_enabled,
        clamd_host=clamd_host,
        clamd_port=clamd_port,
        tracing_enabled=False,
        telegram_bot_token=(
            SecretStr(telegram_server.token) if telegram_server is not None else None
        ),
        telegram_api_base_url=(
            telegram_server.base_url if telegram_server is not None else "https://api.telegram.org"
        ),
        telegram_poll_timeout_seconds=2,
        image_processing_enabled=False,
        s3_raw_bucket="e2e-raw",
        s3_artifact_bucket="e2e-artifacts",
        # Real embedding endpoint from .env / environment — NEVER mocked!
        embedding_base_url=os.environ.get("RETRIV_EMBEDDING_BASE_URL", "http://127.0.0.1:1234/v1"),
        embedding_api_key=SecretStr(
            os.environ.get(
                "RETRIV_EMBEDDING_API_KEY",
                "change-this-lm-studio-token-do-not-use-in-production",
            )
        ),
        embedding_model=os.environ.get(
            "RETRIV_EMBEDDING_MODEL", "text-embedding-qwen3-embedding-8b"
        ),
        embedding_profile=os.environ.get("RETRIV_EMBEDDING_PROFILE", "qwen3-embedding-8b-2000-v1"),
        embedding_dimensions=int(os.environ.get("RETRIV_EMBEDDING_DIMENSIONS", "2000")),
        embedding_timeout_seconds=int(os.environ.get("RETRIV_EMBEDDING_TIMEOUT_SECONDS", "60")),
    )


@pytest_asyncio.fixture
async def require_real_embeddings() -> None:
    """Probe the real embedding endpoint and fail loudly with setup instructions if unreachable."""
    db_url = _e2e_database_url()
    settings = _build_e2e_settings(db_url, _derive_sql_reader_url(db_url))
    provider = OpenAICompatibleEmbeddingProvider(
        base_url=settings.embedding_base_url,
        api_key=settings.embedding_api_key.get_secret_value(),
        model=settings.embedding_model,
        dimensions=settings.embedding_dimensions,
        timeout_seconds=10,
    )
    try:
        vectors = await provider.embed(["retriv real embedding health probe"])
    except Exception as exc:
        pytest.fail(
            f"Real embedding endpoint {settings.embedding_base_url} "
            f"(model={settings.embedding_model}) is unreachable or failed: {exc}\n"
            "Start your local embedding server (e.g. LM Studio on 127.0.0.1:1234) or set "
            "RETRIV_EMBEDDING_BASE_URL to your deployed embedding API, then re-run `make test-e2e`."
        )
    finally:
        await provider.aclose()
    assert len(vectors) == 1 and len(vectors[0]) == settings.embedding_dimensions


@asynccontextmanager
async def _start_e2e_env(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    enable_telegram: bool = False,
) -> AsyncIterator[E2EEnv]:
    """Spin up a live FastAPI uvicorn server + real ProcessingWorker + scratch Postgres."""
    db_url = _e2e_database_url()
    sql_reader_url = _derive_sql_reader_url(db_url)
    telegram_server = LocalTelegramApiServer() if enable_telegram else None
    settings = _build_e2e_settings(db_url, sql_reader_url, telegram_server=telegram_server)

    engine = create_async_engine(db_url, pool_pre_ping=True)
    session_factory = async_sessionmaker(engine, expire_on_commit=False)
    await _ensure_reader_role(engine, sql_reader_url)
    await _truncate_all_tables(engine)

    storage = LocalHttpObjectStorage(tmp_path / "objects")
    chat_server = LocalChatServer()
    scanner: MalwareScanner = (
        ClamAVScanner(settings.clamd_host, settings.clamd_port, settings.clamd_timeout_seconds)
        if settings.antivirus_enabled
        else DisabledMalwareScanner()
    )

    # Wire the live app factory to our scratch Postgres engine and local disk object store.
    monkeypatch.setattr(db_session_module, "engine", engine)
    monkeypatch.setattr(db_session_module, "session_factory", session_factory)
    monkeypatch.setattr(app_main_module, "engine", engine)
    monkeypatch.setattr(app_main_module, "session_factory", session_factory)
    monkeypatch.setattr(app_main_module, "get_object_storage", lambda: storage)
    monkeypatch.setattr(app_main_module, "get_artifact_storage", lambda: storage)

    fastapi_app = app_main_module.create_app(settings)

    async def _override_session() -> AsyncIterator[AsyncSession]:
        async with session_factory() as session:
            yield session

    fastapi_app.dependency_overrides[get_session] = _override_session
    fastapi_app.dependency_overrides[get_object_storage] = lambda: storage
    fastapi_app.dependency_overrides[get_artifact_storage] = lambda: storage
    fastapi_app.dependency_overrides[get_malware_scanner] = lambda: scanner

    api_port = _free_port()
    uv_config = uvicorn.Config(
        fastapi_app,
        host="127.0.0.1",
        port=api_port,
        log_level="warning",
        lifespan="on",
    )
    server = uvicorn.Server(uv_config)
    server_task = asyncio.create_task(server.serve())

    base_url = f"http://127.0.0.1:{api_port}"
    async with httpx.AsyncClient(base_url=base_url, timeout=30.0) as client:
        for _ in range(100):
            if server_task.done():
                exc = server_task.exception()
                raise RuntimeError(f"E2E uvicorn server exited prematurely: {exc}") from exc
            try:
                live = await client.get("/health/live")
                if live.status_code == 200:
                    break
            except httpx.HTTPError:
                pass
            await asyncio.sleep(0.05)
        else:
            raise RuntimeError("Timed out waiting for E2E uvicorn server")

        embedding_provider = OpenAICompatibleEmbeddingProvider(
            base_url=settings.embedding_base_url,
            api_key=settings.embedding_api_key.get_secret_value(),
            model=settings.embedding_model,
            dimensions=settings.embedding_dimensions,
            timeout_seconds=settings.embedding_timeout_seconds,
        )
        extractor = SandboxedExtractor(
            chunk_max_tokens=settings.chunk_max_tokens,
            tokenizer_name=settings.chunk_tokenizer,
            scan_text_threshold=settings.native_scan_text_threshold,
            scan_page_describe=False,
            timeout_seconds=settings.processing_timeout_seconds,
            memory_limit_bytes=settings.parser_memory_limit_bytes,
            max_processes=settings.parser_max_processes,
            max_artifact_bytes=settings.max_artifact_bytes,
            max_chunk_payload_bytes=settings.max_chunk_payload_bytes,
            max_extracted_text_bytes=settings.max_extracted_text_bytes,
            max_chunks=settings.max_chunks_per_document,
            picture_images_enabled=False,
            image_render_scale=settings.image_render_scale,
            image_min_pixels=settings.image_min_pixels,
            max_images=0,
            max_image_bytes=settings.max_image_bytes,
            max_total_image_bytes=settings.max_total_image_bytes,
            layout_model_path=settings.layout_model_path,
            layout_min_score=settings.layout_min_score,
        )
        worker = ProcessingWorker(
            session_factory,
            storage,
            extractor,
            settings,
            embedding_provider,
            vision_provider=None,
        )

        env = E2EEnv(
            base_url=base_url,
            client=client,
            worker=worker,
            storage=storage,
            chat_server=chat_server,
            settings=settings,
            session_factory=session_factory,
            telegram_server=telegram_server,
        )
        try:
            yield env
        finally:
            await embedding_provider.aclose()
            if telegram_server is not None:
                telegram_server.close()
            server.should_exit = True
            await server_task
            chat_server.close()
            storage.close()
            await _truncate_all_tables(engine)
            await engine.dispose()


@pytest_asyncio.fixture
async def e2e(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> AsyncIterator[E2EEnv]:
    async with _start_e2e_env(tmp_path, monkeypatch, enable_telegram=False) as env:
        yield env


@pytest_asyncio.fixture
async def e2e_telegram(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> AsyncIterator[E2EEnv]:
    async with _start_e2e_env(tmp_path, monkeypatch, enable_telegram=True) as env:
        yield env
