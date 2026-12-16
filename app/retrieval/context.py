import hashlib
import logging
import math
import re
from collections import OrderedDict
from collections.abc import Sequence
from datetime import date
from time import monotonic
from typing import Any
from uuid import UUID

import httpx
from sqlalchemy import (
    JSON,
    Boolean,
    Date,
    Float,
    RowMapping,
    String,
    Uuid,
    and_,
    bindparam,
    case,
    exists,
    func,
    or_,
    select,
    text,
)
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncEngine, async_sessionmaker

from app.core.config import Settings
from app.db.models import (
    EMBEDDING_INDEXED,
    VERSION_RELATION_PERIODIC_SERIES,
    VERSION_RELATION_SUPERSEDES,
    ChunkEmbedding,
    Document,
    DocumentChunk,
    DocumentProfile,
    DocumentVersionGroup,
    DocumentVersionMember,
    DocumentWorkspace,
    RetrievalSetting,
)
from app.documents.version_temporal import parse_as_of_date
from app.documents.versions import load_workspace_version_signals
from app.embeddings.base import EmbeddingProviderError
from app.embeddings.openai_compatible import truncate_normalize
from app.embeddings.pgvector import vector_literal
from app.retrieval.rerank import BgeReranker, LayaReranker, RerankConfig
from app.retrieval.schemas import ContextSource
from app.retrieval.sql import escape_like
from app.sections import LIKE_ESCAPE, section_descends_from, subtree_pattern

logger = logging.getLogger(__name__)

BM25_QUERY_RE = re.compile(r"[a-z0-9]+(?:[._/-][a-z0-9]+)*")

QUERY_CACHE_MAX_ENTRIES = 256
QUERY_CACHE_TTL_SECONDS = 900.0

# Shared workspace-link visibility predicate. It is spliced into every place a
# query decides whether a chunk's document is visible through a workspace link.
#
# With no ``as_of`` it is exactly the historical rule: hide superseded members
# unless ``include_superseded`` was requested. With ``as_of`` it ignores both
# ``include_superseded`` and ``is_latest`` and instead keeps a document when its
# half-open validity interval ``[valid_from, valid_to)`` covers the requested
# day -- or, for documents outside a ``supersedes`` group, when the profile's
# ISO ``effective_date`` is not in the future. ``document_profiles`` is always
# named (never conditionally) because SQLite resolves every table at prepare
# time, even inside a branch that cannot run.
_LINK_VISIBILITY_SQL = """
    (
        (
            CAST(:as_of AS date) IS NULL
            AND (
                :include_superseded
                OR NOT EXISTS (
                    SELECT 1
                    FROM document_version_members AS dvm
                    JOIN document_version_groups AS dvg ON dvg.id = dvm.group_id
                    WHERE dvm.workspace_id = link.workspace_id
                      AND dvm.document_id = link.document_id
                      AND dvg.relation_kind = 'supersedes'
                      AND dvm.is_latest = FALSE
                )
            )
        )
        OR (
            CAST(:as_of AS date) IS NOT NULL
            AND NOT EXISTS (
                SELECT 1
                FROM document_version_members AS dvm
                JOIN document_version_groups AS dvg ON dvg.id = dvm.group_id
                WHERE dvm.workspace_id = link.workspace_id
                  AND dvm.document_id = link.document_id
                  AND dvg.relation_kind = 'supersedes'
                  AND (
                      dvm.valid_from IS NULL
                      OR dvm.valid_from > :as_of
                      OR (
                          dvm.valid_to IS NOT NULL
                          AND dvm.valid_to <= :as_of
                      )
                  )
            )
            AND (
                EXISTS (
                    SELECT 1
                    FROM document_version_members AS gdvm
                    JOIN document_version_groups AS gdvg ON gdvg.id = gdvm.group_id
                    WHERE gdvm.workspace_id = link.workspace_id
                      AND gdvm.document_id = link.document_id
                      AND gdvg.relation_kind = 'supersedes'
                )
                OR NOT EXISTS (
                    SELECT 1
                    FROM document_profiles AS dp
                    WHERE dp.document_id = link.document_id
                      AND dp.effective_date IS NOT NULL
                      AND length(dp.effective_date) >= 10
                      AND substr(dp.effective_date, 5, 1) = '-'
                      AND substr(dp.effective_date, 8, 1) = '-'
                      AND substr(dp.effective_date, 1, 4) BETWEEN '0001' AND '9999'
                      AND substr(dp.effective_date, 6, 2) BETWEEN '01' AND '12'
                      AND substr(dp.effective_date, 9, 2) BETWEEN '01' AND '31'
                      AND substr(dp.effective_date, 1, 10) > CAST(:as_of_iso AS text)
                )
            )
        )
    )
"""

_SEARCH_VECTORS_SQL = """
    WITH nearest AS MATERIALIZED (
        SELECT
            embedding.chunk_id,
            embedding.content_hash AS embedding_content_hash,
            1 - (embedding.embedding <=> CAST(:query_vector AS vector)) AS score
        FROM chunk_embeddings AS embedding
        WHERE embedding.embedding_profile = :embedding_profile
          AND embedding.model = :embedding_model
          AND embedding.dimensions = :embedding_dimensions
          AND embedding.status = 'indexed'
          AND embedding.embedding IS NOT NULL
          AND (:document_id IS NULL OR embedding.document_id = :document_id)
          AND EXISTS (
              SELECT 1
              FROM document_workspaces AS link
              WHERE link.document_id = embedding.document_id
                AND link.workspace_id IN :workspace_ids
                AND link.deleted_at IS NULL
                AND {_LINK_VISIBILITY_SQL}
          )
        ORDER BY embedding.embedding <=> CAST(:query_vector AS vector)
        LIMIT :candidate_limit
    )
    SELECT
        nearest.score,
        chunk.id AS chunk_id,
        (
            SELECT link.workspace_id
            FROM document_workspaces AS link
            WHERE link.document_id = chunk.document_id
              AND link.workspace_id IN :workspace_ids
              AND link.deleted_at IS NULL
              AND {_LINK_VISIBILITY_SQL}
            ORDER BY link.workspace_id
            LIMIT 1
        ) AS workspace_id,
        chunk.origin_workspace_id AS origin_workspace_id,
        chunk.document_id,
        chunk.processing_run_id,
        chunk.ordinal,
        chunk.text,
        chunk.token_count,
        chunk.content_hash,
        chunk.section_path,
        chunk.section_key,
        chunk.is_heading_only,
        chunk.page_numbers,
        (
            SELECT link.filename
            FROM document_workspaces AS link
            WHERE link.document_id = chunk.document_id
              AND link.workspace_id IN :workspace_ids
              AND link.deleted_at IS NULL
              AND {_LINK_VISIBILITY_SQL}
            ORDER BY link.workspace_id
            LIMIT 1
        ) AS filename
    FROM nearest
    JOIN document_chunks AS chunk
      ON chunk.id = nearest.chunk_id
    JOIN documents AS document
      ON document.id = chunk.document_id
    WHERE chunk.content_hash = nearest.embedding_content_hash
      AND document.deleted_at IS NULL
      AND document.active_processing_run_id = chunk.processing_run_id
      AND (:document_id IS NULL OR chunk.document_id = :document_id)
      AND EXISTS (
          SELECT 1
          FROM document_workspaces AS link
          WHERE link.document_id = chunk.document_id
            AND link.workspace_id IN :workspace_ids
            AND link.deleted_at IS NULL
            AND {_LINK_VISIBILITY_SQL}
      )
    ORDER BY nearest.score DESC
    LIMIT :limit
    """.replace("{_LINK_VISIBILITY_SQL}", _LINK_VISIBILITY_SQL)

SEARCH_VECTORS = (
    text(_SEARCH_VECTORS_SQL)
    .bindparams(
        bindparam("workspace_ids", type_=Uuid(as_uuid=True), expanding=True),
        bindparam("document_id", type_=Uuid(as_uuid=True)),
        bindparam("include_superseded", type_=Boolean()),
        bindparam("as_of", type_=Date()),
        bindparam("as_of_iso", type_=String()),
    )
    .columns(
        score=Float(),
        chunk_id=Uuid(as_uuid=True),
        workspace_id=Uuid(as_uuid=True),
        origin_workspace_id=Uuid(as_uuid=True),
        document_id=Uuid(as_uuid=True),
        processing_run_id=Uuid(as_uuid=True),
        section_path=JSON(),
        section_key=String(),
        is_heading_only=Boolean(),
        page_numbers=JSON(),
        filename=String(),
    )
)


def _not_superseded_link_clause() -> Any:
    return ~exists().where(
        DocumentVersionMember.workspace_id == DocumentWorkspace.workspace_id,
        DocumentVersionMember.document_id == DocumentWorkspace.document_id,
        DocumentVersionMember.is_latest.is_(False),
        DocumentVersionGroup.id == DocumentVersionMember.group_id,
        DocumentVersionGroup.relation_kind == VERSION_RELATION_SUPERSEDES,
    )


def _iso_effective_date_after_clause(as_of: date) -> Any:
    """Exclude documents whose ISO ``effective_date`` is after ``as_of``.

    ``effective_date`` is free-form text, so only values shaped exactly like an
    ISO day are compared. Non-ISO text ("Q1 2026") and blanks never exclude.
    """
    effective = DocumentProfile.effective_date
    as_of_iso = as_of.isoformat()
    looks_like_iso_day = and_(
        effective.is_not(None),
        func.length(effective) >= 10,
        func.substr(effective, 5, 1) == "-",
        func.substr(effective, 8, 1) == "-",
        func.substr(effective, 1, 4).between("0001", "9999"),
        func.substr(effective, 6, 2).between("01", "12"),
        func.substr(effective, 9, 2).between("01", "31"),
        func.substr(effective, 1, 10) > as_of_iso,
    )
    return ~exists().where(
        DocumentProfile.document_id == DocumentWorkspace.document_id,
        looks_like_iso_day,
    )


def _as_of_link_clause(as_of: date) -> Any:
    """Keep only the version that was current on ``as_of``.

    Bitemporal ``as_of`` takes precedence over ``is_latest`` and
    ``include_superseded``: a superseded member is kept only while
    ``[valid_from, valid_to)`` covers the day, and a document outside a
    ``supersedes`` group is kept unless its ISO ``effective_date`` is later.
    """
    in_supersedes_group = exists().where(
        DocumentVersionMember.workspace_id == DocumentWorkspace.workspace_id,
        DocumentVersionMember.document_id == DocumentWorkspace.document_id,
        DocumentVersionGroup.id == DocumentVersionMember.group_id,
        DocumentVersionGroup.relation_kind == VERSION_RELATION_SUPERSEDES,
    )
    invalid_interval = exists().where(
        DocumentVersionMember.workspace_id == DocumentWorkspace.workspace_id,
        DocumentVersionMember.document_id == DocumentWorkspace.document_id,
        DocumentVersionGroup.id == DocumentVersionMember.group_id,
        DocumentVersionGroup.relation_kind == VERSION_RELATION_SUPERSEDES,
        or_(
            DocumentVersionMember.valid_from.is_(None),
            DocumentVersionMember.valid_from > as_of,
            and_(
                DocumentVersionMember.valid_to.is_not(None),
                DocumentVersionMember.valid_to <= as_of,
            ),
        ),
    )
    return and_(
        ~invalid_interval,
        or_(in_supersedes_group, _iso_effective_date_after_clause(as_of)),
    )


async def attach_version_signals(
    session: Any,
    sources: list[ContextSource],
    *,
    as_of: date | None = None,
) -> list[ContextSource]:
    if not sources:
        return sources
    signals = await load_workspace_version_signals(
        session,
        workspace_ids=[source.workspace_id for source in sources],
        document_ids=[source.document_id for source in sources],
        as_of=as_of,
    )
    if not signals:
        return sources
    enriched: list[ContextSource] = []
    for source in sources:
        signal = signals.get((source.workspace_id, source.document_id))
        if signal is None:
            enriched.append(source)
            continue
        if signal.is_superseded:
            status = "superseded"
        elif signal.relation_kind == VERSION_RELATION_PERIODIC_SERIES:
            status = "series_latest" if signal.is_latest else "series_member"
        else:
            status = "latest" if signal.is_latest else "superseded"
        enriched.append(
            source.model_copy(
                update={
                    "version_status": status,
                    "version_group_name": signal.group_name,
                    "version_rank": signal.version_rank,
                    "version_count": signal.version_count,
                    "latest_document_id": signal.latest_document_id,
                    "latest_filename": signal.latest_filename,
                    "valid_from": signal.valid_from,
                    "valid_to": signal.valid_to,
                    "temporal_status": signal.temporal_status,
                }
            )
        )
    return enriched


def section_anchors(sources: Sequence[ContextSource]) -> list[str]:
    anchors: list[str] = []
    seen: set[str] = set()
    for source in sources:
        key = source.section_key
        if not key or key in seen:
            continue
        seen.add(key)
        anchors.append(key)
    return anchors


def _section_clause(anchors: Sequence[str]) -> Any:
    return or_(
        *(
            or_(
                DocumentChunk.section_key == key,
                DocumentChunk.section_key.like(subtree_pattern(key), escape=LIKE_ESCAPE),
            )
            for key in anchors
        )
    )


class RetrievalUnavailable(RuntimeError):
    """Raised when embedding, vector search, or row validation cannot complete."""


class ContextRetriever:
    def __init__(
        self,
        settings: Settings,
        engine: AsyncEngine,
        *,
        embedding_client: httpx.AsyncClient | None = None,
    ) -> None:
        self._settings = settings
        self._engine = engine
        self._is_postgres = engine.dialect.name == "postgresql"
        self._sessions = async_sessionmaker(engine, expire_on_commit=False)
        self._embedding_client = embedding_client or httpx.AsyncClient(
            base_url=f"{settings.embedding_base_url.rstrip('/')}/",
            headers={"Authorization": f"Bearer {settings.embedding_api_key.get_secret_value()}"},
            timeout=settings.embedding_timeout_seconds,
        )
        self._rerank_client = httpx.AsyncClient(
            base_url=f"{settings.rerank_base_url.rstrip('/')}/",
            timeout=settings.embedding_timeout_seconds,
        )
        self._bm25_available = False
        self._query_cache: OrderedDict[tuple[str, str, int, str], tuple[list[float], float]] = (
            OrderedDict()
        )

    async def _rerank_config(self) -> RerankConfig | None:
        try:
            async with self._sessions() as session:
                row = await session.get(RetrievalSetting, 1)
        except SQLAlchemyError:
            logger.warning("retrieval settings could not be read; reranking stays off")
            return None
        if row is None or not row.rerank_enabled:
            return None
        return RerankConfig(
            model=row.rerank_model,
            candidates=max(1, min(row.rerank_candidates, 100)),
            concurrency=max(1, min(row.rerank_concurrency, 16)),
            min_score=row.rerank_min_score,
            timeout_ms=max(100, min(row.rerank_timeout_ms, 60_000)),
            provider=row.rerank_provider,
            blend=min(1.0, max(0.0, row.rerank_blend)),
        )

    async def _rerank(
        self,
        query: str,
        sources: list[ContextSource],
        *,
        limit: int,
        config: RerankConfig,
    ) -> list[ContextSource]:
        if config.provider == "bge":
            result = await BgeReranker(self._rerank_client, config).rerank(
                query, sources, limit=limit
            )
        else:
            result = await LayaReranker(self._embedding_client, config).rerank(
                query, sources, limit=limit
            )
        return result.sources

    async def retrieve(
        self,
        query: str,
        workspace_ids: list[UUID],
        limit: int,
        *,
        budget: int | None = None,
        min_score: float | None = None,
        document_id: UUID | None = None,
        include_superseded: bool = False,
        as_of: date | None = None,
    ) -> list[ContextSource]:
        if not workspace_ids:
            raise RetrievalUnavailable("A verified non-empty workspace scope is required")
        if len(workspace_ids) != len(set(workspace_ids)):
            raise RetrievalUnavailable("The workspace scope contains duplicate IDs")

        as_of = parse_as_of_date(as_of)
        effective_include_superseded = include_superseded or document_id is not None
        width = self._settings.section_expand_chunks
        cap = limit if budget is None else min(limit + width, budget)
        floor = self._settings.min_relevance_score if min_score is None else min_score
        rerank = await self._rerank_config()
        pool = max(limit, rerank.candidates) if rerank is not None else limit

        try:
            vector = await self._embed_query(query)
            sources = await self._search_vectors(
                vector,
                workspace_ids,
                pool,
                min_score=floor,
                document_id=document_id,
                include_superseded=effective_include_superseded,
                as_of=as_of,
            )
            completed = await self._complete_sections(
                sources,
                workspace_ids,
                min_score=floor,
                document_id=document_id,
                include_superseded=effective_include_superseded,
                as_of=as_of,
            )
            if rerank is None:
                room = max(0, cap - len(sources))
                selected = sources + completed[:room]
            else:
                candidates = sources + completed[: max(0, pool - len(sources))]
                selected = await self._rerank(query, candidates, limit=cap, config=rerank)
            return await self._attach_signals(selected, as_of=as_of)
        except (
            EmbeddingProviderError,
            httpx.HTTPError,
            SQLAlchemyError,
            IndexError,
            KeyError,
            TypeError,
            ValueError,
        ) as exc:
            raise RetrievalUnavailable("Scoped context retrieval failed validation") from exc

    async def _attach_signals(
        self, sources: list[ContextSource], *, as_of: date | None = None
    ) -> list[ContextSource]:
        if not sources:
            return sources
        try:
            async with self._sessions() as session:
                return await attach_version_signals(session, sources, as_of=as_of)
        except SQLAlchemyError:
            logger.debug("version signals could not be read; serving sources without version tags")
            return sources

    async def _has_bm25(self) -> bool:
        if not self._is_postgres or self._bm25_available:
            return self._bm25_available
        try:
            async with self._sessions() as session:
                found = await session.scalar(
                    text(
                        "SELECT 1 FROM pg_extension "
                        "WHERE extname = 'pg_search' "
                        "AND to_regclass('public.document_chunks_bm25') IS NOT NULL"
                    )
                )
        except SQLAlchemyError:
            found = None
        self._bm25_available = found is not None
        return self._bm25_available

    def _text_select(
        self,
        workspace_ids: list[UUID],
        *,
        include_superseded: bool = False,
        as_of: date | None = None,
    ) -> Any:
        link_conditions: list[Any] = [
            DocumentWorkspace.document_id == DocumentChunk.document_id,
            DocumentWorkspace.workspace_id.in_(workspace_ids),
            DocumentWorkspace.deleted_at.is_(None),
        ]
        if as_of is not None:
            link_conditions.append(_as_of_link_clause(as_of))
        elif not include_superseded:
            link_conditions.append(_not_superseded_link_clause())

        link_workspace = (
            select(DocumentWorkspace.workspace_id)
            .where(*link_conditions)
            .order_by(DocumentWorkspace.workspace_id)
            .limit(1)
            .scalar_subquery()
        )
        link_filename = (
            select(DocumentWorkspace.filename)
            .where(*link_conditions)
            .order_by(DocumentWorkspace.workspace_id)
            .limit(1)
            .scalar_subquery()
        )
        return (
            select(
                DocumentChunk.id,
                link_workspace.label("workspace_id"),
                DocumentChunk.document_id,
                DocumentChunk.processing_run_id,
                DocumentChunk.ordinal,
                DocumentChunk.text,
                DocumentChunk.token_count,
                DocumentChunk.content_hash,
                DocumentChunk.section_path,
                DocumentChunk.section_key,
                DocumentChunk.is_heading_only,
                DocumentChunk.page_numbers,
                link_filename.label("filename"),
            )
            .join(Document, Document.id == DocumentChunk.document_id)
            .where(
                exists().where(*link_conditions),
                Document.deleted_at.is_(None),
                Document.active_processing_run_id == DocumentChunk.processing_run_id,
            )
        )

    async def _bm25_search_text(
        self,
        query: str,
        workspace_ids: list[UUID],
        document_id: UUID | None,
        limit: int,
        *,
        include_superseded: bool = False,
        as_of: date | None = None,
    ) -> list[ContextSource]:
        bm25_query = " ".join(BM25_QUERY_RE.findall(query.lower()))
        if not bm25_query:
            return []
        statement = (
            self._text_select(workspace_ids, include_superseded=include_superseded, as_of=as_of)
            .where(DocumentChunk.text.op("|||")(bm25_query))
            .order_by(
                func.pdb.score(DocumentChunk.id).desc(),
                DocumentChunk.document_id,
                DocumentChunk.ordinal,
            )
            .limit(limit)
        )
        if document_id is not None:
            statement = statement.where(DocumentChunk.document_id == document_id)
        try:
            async with self._sessions() as session:
                rows = (await session.execute(statement)).all()
        except SQLAlchemyError as exc:
            logger.warning("BM25 text search failed; exact matches only: %s", exc)
            return []
        return self._text_sources(rows)

    async def search_text(
        self,
        query: str,
        workspace_ids: list[UUID],
        limit: int,
        *,
        document_id: UUID | None = None,
        include_superseded: bool = False,
        as_of: date | None = None,
    ) -> list[ContextSource]:
        if not workspace_ids:
            raise RetrievalUnavailable("A verified non-empty workspace scope is required")
        if len(workspace_ids) != len(set(workspace_ids)):
            raise RetrievalUnavailable("The workspace scope contains duplicate IDs")
        if not query.strip():
            raise RetrievalUnavailable("A non-empty text query is required")

        as_of = parse_as_of_date(as_of)
        effective_include_superseded = include_superseded or document_id is not None
        rerank = await self._rerank_config()
        pool = max(limit, min(rerank.candidates, 20)) if rerank is not None else limit
        pattern = f"%{escape_like(query)}%"
        statement = (
            self._text_select(
                workspace_ids,
                include_superseded=effective_include_superseded,
                as_of=as_of,
            )
            .where(DocumentChunk.text.ilike(pattern, escape="\\"))
            .order_by(
                case((DocumentChunk.text.like(pattern, escape="\\"), 0), else_=1),
                DocumentChunk.document_id,
                DocumentChunk.ordinal,
            )
            .limit(pool)
        )
        if document_id is not None:
            statement = statement.where(DocumentChunk.document_id == document_id)

        try:
            async with self._sessions() as session:
                rows = (await session.execute(statement)).all()
        except (SQLAlchemyError, IndexError, KeyError, TypeError, ValueError) as exc:
            raise RetrievalUnavailable("Scoped text search failed validation") from exc
        sources = self._text_sources(rows)
        if not sources and await self._has_bm25():
            sources = await self._bm25_search_text(
                query,
                workspace_ids,
                document_id,
                pool,
                include_superseded=effective_include_superseded,
                as_of=as_of,
            )
        if rerank is not None:
            sources = await self._rerank(query, sources, limit=limit, config=rerank)
        return await self._attach_signals(sources, as_of=as_of)

    async def _embed_query(self, query: str) -> list[float]:
        key = (
            self._settings.embedding_model,
            self._settings.embedding_profile,
            self._settings.embedding_dimensions,
            query,
        )
        now = monotonic()
        cached = self._query_cache.get(key)
        if cached is not None and cached[1] > now:
            self._query_cache.move_to_end(key)
            return cached[0]

        response = await self._embedding_client.post(
            "embeddings",
            json={"model": self._settings.embedding_model, "input": [query]},
        )
        response.raise_for_status()
        payload: Any = response.json()
        if not isinstance(payload, dict) or not isinstance(payload.get("data"), list):
            raise ValueError("Embedding response is missing its data array")
        data = payload["data"]
        if len(data) != 1 or not isinstance(data[0], dict):
            raise ValueError("Embedding response must contain exactly one vector")
        if data[0].get("index") != 0:
            raise ValueError("Embedding response has an invalid vector index")
        raw_vector = data[0].get("embedding")
        if (
            not isinstance(raw_vector, list)
            or len(raw_vector) < self._settings.embedding_dimensions
        ):
            raise ValueError("Embedding response dimensions do not match the configured profile")
        vector: list[float] = []
        for value in raw_vector:
            if isinstance(value, bool) or not isinstance(value, int | float):
                raise ValueError("Embedding response contains a non-numeric vector value")
            number = float(value)
            if not math.isfinite(number):
                raise ValueError("Embedding response contains a non-finite vector value")
            vector.append(number)
        vector = truncate_normalize(vector, self._settings.embedding_dimensions)

        self._query_cache[key] = (vector, now + QUERY_CACHE_TTL_SECONDS)
        self._query_cache.move_to_end(key)
        while len(self._query_cache) > QUERY_CACHE_MAX_ENTRIES:
            self._query_cache.popitem(last=False)
        return vector

    async def _search_vectors(
        self,
        vector: list[float],
        workspace_ids: list[UUID],
        limit: int,
        *,
        min_score: float,
        document_id: UUID | None,
        include_superseded: bool = False,
        as_of: date | None = None,
    ) -> list[ContextSource]:
        rows = await self._fetch_vector_rows(
            vector,
            workspace_ids,
            limit,
            document_id=document_id,
            include_superseded=include_superseded,
            as_of=as_of,
        )
        return self._validated_sources(rows, min_score=min_score)

    async def _fetch_vector_rows(
        self,
        vector: list[float],
        workspace_ids: list[UUID],
        limit: int,
        *,
        document_id: UUID | None,
        include_superseded: bool = False,
        as_of: date | None = None,
    ) -> list[RowMapping]:
        as_of = parse_as_of_date(as_of)
        candidate_limit = min(
            max(limit * self._settings.retrieval_candidate_multiplier, 32),
            1_000,
        )
        async with self._sessions() as session:
            if self._is_postgres:
                # The nearest-first CTE only helps if the planner takes the
                # HNSW path. On a small corpus it otherwise estimates a
                # sequential scan plus sort as cheaper; forcing the ordered
                # index path is what makes the candidate list the driving
                # relation. These are transaction-local and this session runs
                # one retrieval query.
                await session.execute(
                    text(
                        "SELECT "
                        "set_config('jit', 'off', true), "
                        "set_config('enable_sort', 'off', true), "
                        "set_config('enable_seqscan', 'off', true), "
                        "set_config('enable_bitmapscan', 'off', true), "
                        "set_config('hnsw.ef_search', :ef_search, true)"
                    ),
                    {"ef_search": str(candidate_limit)},
                )
            result = await session.execute(
                SEARCH_VECTORS,
                {
                    "query_vector": vector_literal(vector),
                    "workspace_ids": workspace_ids,
                    "embedding_profile": self._settings.embedding_profile,
                    "embedding_model": self._settings.embedding_model,
                    "embedding_dimensions": self._settings.embedding_dimensions,
                    "document_id": document_id,
                    "include_superseded": include_superseded,
                    "as_of": as_of,
                    "as_of_iso": as_of.isoformat() if as_of is not None else None,
                    "candidate_limit": candidate_limit,
                    "limit": limit,
                },
            )
            return list(result.mappings())

    def _validated_sources(
        self, rows: Sequence[RowMapping], *, min_score: float
    ) -> list[ContextSource]:
        sources: list[ContextSource] = []
        for row in rows:
            score = float(row["score"])
            if not math.isfinite(score) or score < min_score:
                continue
            text_hash = hashlib.sha256(str(row["text"]).encode()).hexdigest()
            if text_hash != row["content_hash"]:
                raise RetrievalUnavailable("PostgreSQL chunk text does not match its content hash")
            sources.append(
                ContextSource(
                    workspace_id=UUID(str(row["workspace_id"])),
                    document_id=UUID(str(row["document_id"])),
                    processing_run_id=UUID(str(row["processing_run_id"])),
                    chunk_id=UUID(str(row["chunk_id"])),
                    ordinal=int(row["ordinal"]),
                    score=score,
                    content_hash=str(row["content_hash"]),
                    filename=row["filename"],
                    section_path=list(row["section_path"] or []),
                    section_key=str(row["section_key"] or ""),
                    is_heading_only=bool(row["is_heading_only"]),
                    page_numbers=list(row["page_numbers"] or []),
                    text=str(row["text"]),
                    token_count=int(row["token_count"]),
                )
            )
        return sources

    def _text_sources(self, rows: Sequence[Any]) -> list[ContextSource]:
        sources: list[ContextSource] = []
        for row in rows:
            text_value = str(row[5])
            if hashlib.sha256(text_value.encode()).hexdigest() != row[7]:
                raise RetrievalUnavailable("PostgreSQL chunk text does not match its content hash")
            sources.append(
                ContextSource(
                    workspace_id=UUID(str(row[1])),
                    document_id=UUID(str(row[2])),
                    processing_run_id=UUID(str(row[3])),
                    chunk_id=UUID(str(row[0])),
                    ordinal=int(row[4]),
                    score=1.0,
                    content_hash=str(row[7]),
                    filename=row[12],
                    section_path=list(row[8] or []),
                    section_key=str(row[9] or ""),
                    is_heading_only=bool(row[10]),
                    page_numbers=list(row[11] or []),
                    text=text_value,
                    token_count=int(row[6]),
                )
            )
        return sources

    async def _complete_sections(
        self,
        sources: Sequence[ContextSource],
        workspace_ids: list[UUID],
        *,
        min_score: float,
        document_id: UUID | None,
        include_superseded: bool = False,
        as_of: date | None = None,
    ) -> list[ContextSource]:
        anchors = section_anchors(sources)
        width = self._settings.section_expand_chunks
        if not anchors or width <= 0:
            return []

        existing = {source.chunk_id for source in sources}
        link_conditions: list[Any] = [
            DocumentWorkspace.document_id == DocumentChunk.document_id,
            DocumentWorkspace.workspace_id.in_(workspace_ids),
            DocumentWorkspace.deleted_at.is_(None),
        ]
        if as_of is not None:
            link_conditions.append(_as_of_link_clause(as_of))
        elif not include_superseded:
            link_conditions.append(_not_superseded_link_clause())

        link_workspace = (
            select(DocumentWorkspace.workspace_id)
            .where(*link_conditions)
            .order_by(DocumentWorkspace.workspace_id)
            .limit(1)
            .scalar_subquery()
        )
        link_filename = (
            select(DocumentWorkspace.filename)
            .where(*link_conditions)
            .order_by(DocumentWorkspace.workspace_id)
            .limit(1)
            .scalar_subquery()
        )
        statement = (
            select(
                DocumentChunk.id,
                link_workspace.label("workspace_id"),
                DocumentChunk.document_id,
                DocumentChunk.processing_run_id,
                DocumentChunk.ordinal,
                DocumentChunk.text,
                DocumentChunk.token_count,
                DocumentChunk.content_hash,
                DocumentChunk.section_path,
                DocumentChunk.section_key,
                DocumentChunk.page_numbers,
                link_filename.label("filename"),
            )
            .join(
                ChunkEmbedding,
                and_(
                    ChunkEmbedding.chunk_id == DocumentChunk.id,
                    ChunkEmbedding.origin_workspace_id == DocumentChunk.origin_workspace_id,
                    ChunkEmbedding.document_id == DocumentChunk.document_id,
                    ChunkEmbedding.processing_run_id == DocumentChunk.processing_run_id,
                ),
            )
            .join(
                Document,
                Document.id == DocumentChunk.document_id,
            )
            .where(
                _section_clause(anchors),
                exists().where(*link_conditions),
                Document.deleted_at.is_(None),
                Document.active_processing_run_id == DocumentChunk.processing_run_id,
                ChunkEmbedding.embedding_profile == self._settings.embedding_profile,
                ChunkEmbedding.model == self._settings.embedding_model,
                ChunkEmbedding.dimensions == self._settings.embedding_dimensions,
                ChunkEmbedding.status == EMBEDDING_INDEXED,
                ChunkEmbedding.content_hash == DocumentChunk.content_hash,
            )
            .order_by(
                case((DocumentChunk.section_key.in_(anchors), 0), else_=1),
                DocumentChunk.ordinal,
            )
        )
        if document_id is not None:
            statement = statement.where(DocumentChunk.document_id == document_id)

        async with self._sessions() as session:
            result = await session.execute(statement)
            rows = result.all()

        added: list[ContextSource] = []
        taken_per_anchor: dict[str, int] = dict.fromkeys(anchors, 0)
        for row in rows:
            chunk_id = row[0]
            if chunk_id in existing:
                continue
            section_key = str(row[9])
            owner = next(
                (key for key in anchors if section_descends_from(section_key, key)),
                None,
            )
            if owner is None:
                raise RetrievalUnavailable(
                    "A completed section row does not descend from any anchor"
                )
            if taken_per_anchor[owner] >= width:
                continue
            taken_per_anchor[owner] += 1
            text_value = str(row[5])
            if hashlib.sha256(text_value.encode()).hexdigest() != row[7]:
                raise RetrievalUnavailable(
                    "PostgreSQL section chunk text does not match its content hash"
                )
            added.append(
                ContextSource(
                    workspace_id=row[1],
                    document_id=row[2],
                    processing_run_id=row[3],
                    chunk_id=chunk_id,
                    ordinal=int(row[4]),
                    score=min_score,
                    content_hash=str(row[7]),
                    filename=row[11],
                    section_path=list(row[8] or []),
                    section_key=section_key,
                    page_numbers=list(row[10] or []),
                    text=text_value,
                    token_count=int(row[6]),
                )
            )
            existing.add(chunk_id)
        return added

    async def aclose(self) -> None:
        await self._embedding_client.aclose()
        await self._rerank_client.aclose()
        await self._engine.dispose()
