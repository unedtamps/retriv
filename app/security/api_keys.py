import hashlib
import secrets
from dataclasses import dataclass
from datetime import UTC, datetime
from uuid import UUID

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import ApiKey, User
from app.security.auth import authentication_error

KEY_SCHEME = "rk"
PREFIX_LENGTH = 11
LAST_USED_GRANULARITY_SECONDS = 60

_ALPHABET = "abcdefghijkmnopqrstuvwxyzABCDEFGHJKLMNPQRSTUVWXYZ23456789"


def generate_api_key() -> str:
    body = "".join(secrets.choice(_ALPHABET) for _ in range(43))
    return f"{KEY_SCHEME}_{body}"


def hash_api_key(key: str) -> str:
    return hashlib.sha256(key.encode("utf-8")).hexdigest()


def key_prefix_of(key: str) -> str:
    return key[:PREFIX_LENGTH]


def looks_like_api_key(value: str) -> bool:
    return value.startswith(f"{KEY_SCHEME}_") and len(value) == len(KEY_SCHEME) + 1 + 43


@dataclass(frozen=True)
class MintedApiKey:
    record: ApiKey
    plaintext: str


async def mint_api_key(session: AsyncSession, *, user_id: UUID, name: str) -> MintedApiKey:
    plaintext = generate_api_key()
    record = ApiKey(
        user_id=user_id,
        name=name,
        key_prefix=key_prefix_of(plaintext),
        key_hash=hash_api_key(plaintext),
        created_at=datetime.now(UTC),
    )
    session.add(record)
    await session.flush()
    return MintedApiKey(record=record, plaintext=plaintext)


async def revoke_api_key(session: AsyncSession, *, key_id: UUID, user_id: UUID) -> bool:
    result = await session.execute(
        update(ApiKey)
        .where(
            ApiKey.id == key_id,
            ApiKey.user_id == user_id,
            ApiKey.revoked_at.is_(None),
        )
        .values(revoked_at=datetime.now(UTC))
    )
    return getattr(result, "rowcount", 0) == 1


async def authenticate_api_key(session: AsyncSession, key: str) -> User | None:
    if not looks_like_api_key(key):
        return None
    row = (
        await session.execute(
            select(ApiKey, User)
            .join(User, User.id == ApiKey.user_id)
            .where(ApiKey.key_hash == hash_api_key(key))
        )
    ).first()
    if row is None:
        return None
    record, user = row
    if record.revoked_at is not None or not user.is_active:
        return None
    await touch_api_key(session, record)
    return user


async def touch_api_key(session: AsyncSession, record: ApiKey) -> None:
    now = datetime.now(UTC)
    last_used = record.last_used_at
    if last_used is not None and last_used.tzinfo is None:
        last_used = last_used.replace(tzinfo=UTC)
    if last_used is None or (now - last_used).total_seconds() >= LAST_USED_GRANULARITY_SECONDS:
        record.last_used_at = now
        await session.commit()


def bearer_api_key(authorization: str | None) -> str:
    if not authorization:
        raise authentication_error()
    scheme, _, value = authorization.partition(" ")
    if scheme.lower() != "bearer" or not value.strip():
        raise authentication_error()
    return value.strip()
