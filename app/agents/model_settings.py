import time
import uuid as uuid_module
from dataclasses import dataclass
from typing import TYPE_CHECKING

from sqlalchemy.ext.asyncio import AsyncSession

from app.agents.chat import OpenAICompatibleChatProvider
from app.agents.providers import prompt_cache_key_for, session_header_for
from app.db.models import AgentModelSetting
from app.vision.openai_compatible import OpenAICompatibleVisionProvider

if TYPE_CHECKING:
    from app.core.config import Settings

_MODEL_CONFIG_CACHE_TTL_SECONDS = 15.0
_MODEL_CONFIG_CACHE: dict[int, tuple[float, "AgentModelConfig | None"]] = {}


@dataclass(frozen=True)
class AgentModelConfig:
    provider: str
    base_url: str
    api_key: str
    model: str


def invalidate_agent_model_config_cache() -> None:
    _MODEL_CONFIG_CACHE.clear()


async def load_agent_model_config(session: AsyncSession) -> AgentModelConfig | None:
    bind_key = id(session.get_bind())
    now = time.monotonic()
    cached = _MODEL_CONFIG_CACHE.get(bind_key)
    if cached is not None and (now - cached[0]) < _MODEL_CONFIG_CACHE_TTL_SECONDS:
        return cached[1]

    row = await session.get(AgentModelSetting, 1)
    config = (
        None
        if row is None
        else AgentModelConfig(
            provider=row.provider,
            base_url=row.base_url,
            api_key=row.api_key,
            model=row.model,
        )
    )
    if len(_MODEL_CONFIG_CACHE) >= 32:
        _MODEL_CONFIG_CACHE.clear()
    _MODEL_CONFIG_CACHE[bind_key] = (now, config)
    return config


def provider_for(
    config: AgentModelConfig, session_id: str | None = None
) -> OpenAICompatibleChatProvider:
    header = session_header_for(config.provider) or ""
    cache_key = prompt_cache_key_for(config.provider, config.base_url, session_id)
    return OpenAICompatibleChatProvider(
        base_url=config.base_url,
        api_key=config.api_key,
        model=config.model,
        session_header=header,
        session_id=session_id,
        prompt_cache_key=cache_key,
    )


def vision_provider_for(
    config: AgentModelConfig,
    settings: "Settings",
    session_id: str | None = None,
) -> OpenAICompatibleVisionProvider:
    header = session_header_for(config.provider) or ""
    resolved_session = session_id or (fresh_session_id() if header else "")
    return OpenAICompatibleVisionProvider(
        base_url=config.base_url,
        api_key=config.api_key,
        model=config.model,
        timeout_seconds=settings.vlm_timeout_seconds,
        max_tokens=settings.vlm_max_tokens,
        max_tokens_ceiling=settings.vlm_max_tokens_ceiling,
        max_description_chars=settings.vlm_max_description_chars,
        wait_base_seconds=settings.model_wait_base_seconds,
        wait_max_seconds=settings.model_wait_max_seconds,
        wait_timeout_seconds=settings.model_wait_timeout_seconds,
        session_header=header,
        session_id=resolved_session,
    )


def fresh_session_id() -> str:
    return str(uuid_module.uuid4())


def key_preview(api_key: str) -> str:
    if len(api_key) < 4:
        return "…"
    return f"…{api_key[-4:]}"
