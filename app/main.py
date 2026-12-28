import asyncio
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, suppress
from uuid import uuid4

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from app.agents.runner import AgentRunManager
from app.core.config import Settings, get_settings
from app.core.errors import AppError
from app.databases.service import WorkspaceDatabaseService
from app.db.session import engine, session_factory
from app.http.middleware import UploadSizeLimitMiddleware
from app.infrastructure.storage import get_artifact_storage, get_object_storage
from app.mcp.endpoint import McpEndpointMiddleware
from app.mcp.runtime import McpRuntime, McpRuntimeBox
from app.mcp.server import build_mcp_server
from app.observability.tracing import configure_tracing, shutdown_tracing
from app.processing.events import get_processing_event_hub
from app.retrieval.context import ContextRetriever
from app.retrieval.navigation import DocumentNavigator
from app.retrieval.sql import CatalogueReader, RowQuery, RowQueryError
from app.routes import (
    admin,
    agent,
    agent_sessions,
    api_keys,
    auth,
    databases,
    document_versions,
    documents,
    documents_search,
    health,
    processing_runs,
    setup,
    workspaces,
)
from app.telegram.bot import TelegramBot
from app.telegram.poller import TelegramPoller
from app.telegram.service import TelegramAgentService

logger = logging.getLogger(__name__)


_SECURITY_RESPONSE_HEADERS: tuple[tuple[bytes, bytes], ...] = (
    (b"x-content-type-options", b"nosniff"),
    (b"referrer-policy", b"no-referrer"),
    (b"x-frame-options", b"DENY"),
    (b"permissions-policy", b"camera=(), microphone=(), geolocation=()"),
)


class _RequestHeadersMiddleware:
    """Pure ASGI middleware for X-Request-ID and security headers."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        request_id = str(uuid4())
        state = scope.setdefault("state", {})
        state["request_id"] = request_id
        request_id_bytes = request_id.encode("ascii")

        async def send_with_headers(message: Message) -> None:
            if message["type"] == "http.response.start":
                headers = list(message.get("headers", ()))
                existing = {name.lower() for name, _ in headers}
                if b"x-request-id" not in existing:
                    headers.append((b"x-request-id", request_id_bytes))
                for name, value in _SECURITY_RESPONSE_HEADERS:
                    if name not in existing:
                        headers.append((name, value))
                message = {**message, "headers": headers}
            await send(message)

        await self.app(scope, receive, send_with_headers)


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or get_settings()
    mcp_box = McpRuntimeBox()
    mcp_server, mcp_app = build_mcp_server(settings, mcp_box)

    @asynccontextmanager
    async def lifespan(application: FastAPI) -> AsyncIterator[None]:
        retriever = ContextRetriever(settings, engine)
        navigator = DocumentNavigator(settings, session_factory)
        rows: RowQuery | None = None
        if settings.sql_database_url:
            rows = RowQuery.from_url(
                settings.sql_database_url,
                statement_timeout_ms=settings.sql_statement_timeout_ms,
                max_result_rows=settings.sql_max_result_rows,
            )
            try:
                await rows.verify_reader()
            except RowQueryError as exc:
                await rows.aclose()
                raise RuntimeError("RETRIV_SQL_DATABASE_URL is configured but unusable") from exc
        catalogue_reader = CatalogueReader(session_factory)
        database_service = WorkspaceDatabaseService(settings)
        application.state.database_service = database_service
        runtime = McpRuntime(
            settings=settings,
            session_factory=session_factory,
            retriever=retriever,
            navigator=navigator,
            row_query=rows,
            catalogue_reader=catalogue_reader,
            storage=get_object_storage(),
            artifact_storage=get_artifact_storage(),
            database_service=database_service,
        )
        application.state.mcp.set(runtime)
        run_manager = AgentRunManager(session_factory)
        await run_manager.reconcile_orphaned_runs()
        application.state.agent_runs = run_manager

        telegram_bot: TelegramBot | None = None
        telegram_task: asyncio.Task[None] | None = None
        if settings.telegram_bot_token is not None:
            telegram_bot = TelegramBot(
                settings.telegram_bot_token,
                base_url=settings.telegram_api_base_url,
            )
            telegram_service = TelegramAgentService(
                session_factory=session_factory,
                bot=telegram_bot,
                run_manager=run_manager,
                settings=settings,
                runtime=runtime,
            )
            telegram_poller = TelegramPoller(
                service=telegram_service,
                bot=telegram_bot,
                poll_timeout_seconds=settings.telegram_poll_timeout_seconds,
                max_concurrent_updates=settings.telegram_max_concurrent_updates,
            )
            application.state.telegram_bot = telegram_bot
            application.state.telegram_poller = telegram_poller
            telegram_task = asyncio.create_task(
                telegram_poller.run(),
                name="telegram-poller",
            )
        try:
            async with application.state.mcp_server.session_manager.run():
                yield
        finally:
            if telegram_task is not None:
                telegram_task.cancel()
                with suppress(asyncio.CancelledError):
                    try:
                        await telegram_task
                    except Exception:
                        logger.exception("Telegram poller stopped with an error")
            if telegram_bot is not None:
                await telegram_bot.aclose()
            await run_manager.aclose()
            await get_processing_event_hub().aclose()
            application.state.mcp.set(None)
            await retriever.aclose()
            await database_service.aclose()
            if rows is not None:
                await rows.aclose()
            shutdown_tracing()

    application = FastAPI(
        title=settings.app_name,
        version="0.1.0",
        openapi_url="/openapi.json",
        docs_url="/docs",
        redoc_url=None,
        lifespan=lifespan,
    )
    configure_tracing(settings, "retriv-api", app=application, engine=engine)
    application.state.mcp = mcp_box
    application.state.mcp_server = mcp_server
    application.state.processing_events = get_processing_event_hub()
    if settings is not None:
        application.dependency_overrides[get_settings] = lambda: settings
    application.add_middleware(
        UploadSizeLimitMiddleware,
        settings=settings,
    )
    application.add_middleware(
        McpEndpointMiddleware,
        mcp_app=mcp_app,
        box=mcp_box,
    )
    if settings.cors_allowed_origins:
        application.add_middleware(
            CORSMiddleware,
            allow_origins=settings.cors_allowed_origins,
            allow_credentials=False,
            allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
            allow_headers=["Authorization", "Content-Type"],
            expose_headers=["X-Request-ID"],
        )

    application.include_router(health.router)
    application.include_router(setup.router)
    application.include_router(auth.router)
    application.include_router(admin.router)
    application.include_router(workspaces.router)
    application.include_router(databases.router)
    application.include_router(document_versions.router)
    application.include_router(documents.router)
    application.include_router(documents_search.router)
    application.include_router(agent.router)
    application.include_router(agent_sessions.router)
    application.include_router(agent_sessions.runs_router)
    application.include_router(api_keys.router)
    application.include_router(processing_runs.router)

    application.add_middleware(_RequestHeadersMiddleware)

    @application.exception_handler(AppError)
    async def handle_app_error(request: Request, exc: AppError) -> JSONResponse:
        return JSONResponse(
            status_code=exc.status_code,
            headers=exc.headers,
            content={
                "type": f"/problems/{exc.code}",
                "title": exc.title,
                "status": exc.status_code,
                "detail": exc.detail,
                "code": exc.code,
                "instance": request.url.path,
            },
            media_type="application/problem+json",
        )

    @application.exception_handler(RequestValidationError)
    async def handle_validation_error(
        request: Request, exc: RequestValidationError
    ) -> JSONResponse:
        errors = [
            {
                "field": ".".join(str(part) for part in error["loc"]),
                "message": error["msg"],
            }
            for error in exc.errors()
        ]
        return JSONResponse(
            status_code=422,
            content={
                "type": "/problems/request-validation",
                "title": "Request validation failed",
                "status": 422,
                "detail": "One or more request fields are invalid.",
                "code": "request_validation_failed",
                "instance": request.url.path,
                "errors": errors,
            },
            media_type="application/problem+json",
        )

    return application


app = create_app()
