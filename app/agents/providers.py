from dataclasses import dataclass
from urllib.parse import urlparse


@dataclass(frozen=True)
class BuiltinProvider:
    label: str
    base_url: str
    default_model: str
    key_hint: str
    session_header: str | None = None


BUILTIN_PROVIDERS: dict[str, BuiltinProvider] = {
    "opencode-go": BuiltinProvider(
        label="OpenCode Go",
        base_url="https://opencode.ai/zen/go/v1",
        default_model="deepseek-v4.1-flash",
        key_hint="Create a subscription key at opencode.ai/auth.",
        session_header="x-opencode-session",
    ),
    "deepseek": BuiltinProvider(
        label="DeepSeek",
        base_url="https://api.deepseek.com",
        default_model="deepseek-chat",
        key_hint="Create an API key at platform.deepseek.com.",
    ),
}

CUSTOM_PROVIDER = "custom"


def session_header_for(provider: str) -> str | None:
    """OpenCode Go rejects requests that do not carry one stable session id
    per conversation -- the id is how it routes and keeps its prompt cache
    warm.
    """
    preset = BUILTIN_PROVIDERS.get(provider)
    return preset.session_header if preset is not None else None


def prompt_cache_key_for(provider: str, base_url: str, session_id: str | None) -> str | None:
    """Stable prompt-cache routing key for providers that accept it.

    Only ``api.openai.com`` honors ``prompt_cache_key``; other OpenAI-compatible
    gateways (DeepSeek, OpenCode Go, or unknown custom hosts) may reject
    unrecognized request fields with HTTP 400.
    """
    if not session_id or not session_id.strip():
        return None
    if provider in BUILTIN_PROVIDERS:
        preset_host = urlparse(BUILTIN_PROVIDERS[provider].base_url).hostname
        if preset_host != "api.openai.com":
            return None
    if urlparse(base_url).hostname == "api.openai.com":
        return f"retriv:{session_id}"
    return None


def resolve_base_url(provider: str, base_url: str | None) -> str:
    """The endpoint a configuration means, given the provider choice.

    A preset owns its URL outright: one that was typed alongside it is
    ignored rather than half-honored. ``custom`` is the only provider that
    reads the typed value, and it has nothing to fall back to.
    """
    preset = BUILTIN_PROVIDERS.get(provider)
    if preset is not None:
        return preset.base_url
    if provider != CUSTOM_PROVIDER:
        raise ValueError(f"Unknown provider: {provider}")
    if base_url is None or not base_url.strip():
        raise ValueError("A custom provider needs a base URL.")
    normalized = base_url.strip().rstrip("/")
    if not normalized.startswith(("http://", "https://")):
        raise ValueError("Base URL must start with http:// or https://")
    return normalized
