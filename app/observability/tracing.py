from __future__ import annotations

from typing import Any

from opentelemetry import trace
from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor, SpanProcessor
from opentelemetry.sdk.trace.sampling import ParentBased, TraceIdRatioBased

from app.core.config import Settings
from app.telegram.redaction import redact_telegram_bot_url

_provider: TracerProvider | None = None


def _redact_telegram_url(span: Any, request_info: Any) -> None:
    """Keep the Bot API token out of exported spans.

    The instrumentation has already written ``http.url``/``url.full`` when the
    request hook runs, so overwrite those attributes with a redacted URL.
    """
    url = str(getattr(request_info, "url", ""))
    if "/bot" not in url:
        return
    sanitized = redact_telegram_bot_url(url)
    attributes = getattr(span, "attributes", None) or {}
    for key in ("http.url", "url.full"):
        if key in attributes:
            span.set_attribute(key, sanitized)


async def _redact_telegram_url_async(span: Any, request_info: Any) -> None:
    """The async-client counterpart of :func:`_redact_telegram_url`.

    The instrumentor selects hooks by function kind, and the Telegram client
    is an ``httpx.AsyncClient``, so a synchronous hook alone would never run.
    """
    _redact_telegram_url(span, request_info)


def configure_tracing(
    settings: Settings,
    service_name: str,
    *,
    app: Any = None,
    engine: Any = None,
    span_processor: SpanProcessor | None = None,
) -> None:
    global _provider
    if not settings.tracing_enabled:
        return
    provider = TracerProvider(
        resource=Resource.create(
            {
                "service.name": service_name,
                "deployment.environment": settings.environment,
            }
        ),
        sampler=ParentBased(TraceIdRatioBased(settings.tracing_sample_ratio)),
    )
    provider.add_span_processor(
        span_processor or BatchSpanProcessor(OTLPSpanExporter(endpoint=settings.tracing_endpoint))
    )
    trace.set_tracer_provider(provider)
    _provider = provider

    from opentelemetry.instrumentation.botocore import BotocoreInstrumentor
    from opentelemetry.instrumentation.fastapi import FastAPIInstrumentor
    from opentelemetry.instrumentation.httpx import HTTPXClientInstrumentor
    from opentelemetry.instrumentation.sqlalchemy import SQLAlchemyInstrumentor

    if app is not None:
        FastAPIInstrumentor.instrument_app(app, excluded_urls="health")
    HTTPXClientInstrumentor().instrument(
        request_hook=_redact_telegram_url,
        async_request_hook=_redact_telegram_url_async,
    )
    BotocoreInstrumentor().instrument()
    if engine is not None:
        SQLAlchemyInstrumentor().instrument(engine=engine.sync_engine)


def get_tracer(name: str) -> trace.Tracer:
    return trace.get_tracer(name)


def shutdown_tracing() -> None:
    global _provider
    if _provider is None:
        return
    _provider.shutdown()
    _provider = None
