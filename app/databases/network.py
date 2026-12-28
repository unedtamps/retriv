"""SSRF and DSN validation for external workspace database connections.

Validates target URLs both at save-time and right before connecting (mitigating
DNS rebinding). Cloud metadata endpoints are ALWAYS blocked. Loopback, private,
and link-local targets are blocked in production unless explicitly opted in via
``RETRIV_WORKSPACE_DB_ALLOW_PRIVATE_NETWORKS=true``.
"""

from __future__ import annotations

import ipaddress
import socket
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

from app.core.config import Settings
from app.db.models import DATABASE_ENGINE_POSTGRESQL, DATABASE_ENGINE_SQLITE

_METADATA_IPS = frozenset(
    {
        ipaddress.ip_address("169.254.169.254"),
        ipaddress.ip_address("169.254.170.2"),
        ipaddress.ip_address("fd00:ec2::254"),
    }
)
_METADATA_HOSTNAMES = frozenset(
    {
        "metadata.google.internal",
        "metadata.goog",
        "metadata",
        "instance-data",
    }
)


class DatabaseTargetError(ValueError):
    """Raised when a database connection string is invalid or violates network policy."""


@dataclass(frozen=True)
class ParsedDatabaseTarget:
    engine: str
    normalized_dsn: str
    host_summary: str
    sqlite_path: str | None = None


def _allow_private(settings: Settings) -> bool:
    return settings.workspace_db_allow_private_networks or settings.environment in ("local", "test")


def _allow_sqlite(settings: Settings) -> bool:
    return settings.workspace_db_allow_sqlite or settings.environment in ("local", "test")


def _check_ip(ip_str: str, *, allow_private: bool) -> None:
    addr = ipaddress.ip_address(ip_str)
    if addr in _METADATA_IPS:
        raise DatabaseTargetError("Connections to cloud metadata endpoints are forbidden.")
    if addr.is_multicast or addr.is_unspecified:
        raise DatabaseTargetError(f"Database target IP {addr} is not routable.")
    if not allow_private and (
        addr.is_private or addr.is_loopback or addr.is_link_local or addr.is_reserved
    ):
        raise DatabaseTargetError(
            "Connections to private, loopback, or link-local addresses are blocked by policy."
        )


def _validate_host_dns(host: str, port: int, *, allow_private: bool) -> None:
    lowered = host.strip().lower().rstrip(".")
    if not lowered:
        raise DatabaseTargetError("Database URL must specify a host.")
    if lowered in _METADATA_HOSTNAMES:
        raise DatabaseTargetError("Connections to cloud metadata endpoints are forbidden.")
    try:
        _check_ip(lowered, allow_private=allow_private)
        return
    except ValueError:
        pass
    try:
        infos = socket.getaddrinfo(lowered, port, type=socket.SOCK_STREAM)
    except socket.gaierror as exc:
        raise DatabaseTargetError(f"Database host '{host}' could not be resolved.") from exc
    if not infos:
        raise DatabaseTargetError(f"Database host '{host}' resolved to no addresses.")
    for info in infos:
        sockaddr = info[4]
        if sockaddr:
            _check_ip(str(sockaddr[0]), allow_private=allow_private)


def validate_database_target(
    dsn: str,
    *,
    engine: str | None = None,
    settings: Settings,
    resolve_dns: bool = True,
) -> ParsedDatabaseTarget:
    raw = (dsn or "").strip()
    if not raw:
        raise DatabaseTargetError("Database connection string must not be empty.")

    parsed = urlsplit(raw)
    scheme = (parsed.scheme or "").lower()

    if scheme in ("sqlite", "sqlite+aiosqlite"):
        if not _allow_sqlite(settings):
            raise DatabaseTargetError(
                "SQLite workspace connections are disabled in this environment."
            )
        if engine is not None and engine != DATABASE_ENGINE_SQLITE:
            raise DatabaseTargetError(
                "Connection string scheme does not match engine 'postgresql'."
            )
        # Extract file path: sqlite:///abs/path.db or sqlite:////abs/path.db
        path_part = parsed.path or ""
        if parsed.netloc and parsed.netloc != "":
            raise DatabaseTargetError(
                "SQLite URL must be a local path (e.g. sqlite:///path/to/db.sqlite)."
            )
        if path_part in ("", "/:memory:", ":memory:"):
            raise DatabaseTargetError(
                "In-memory SQLite databases cannot be persisted as workspace connections."
            )
        # Normalize leading slash for sqlite:///abs/path -> /abs/path
        file_path = path_part[1:] if path_part.startswith("//") else path_part
        resolved = str(Path(file_path).resolve())
        summary = f"sqlite://{Path(resolved).name}"
        return ParsedDatabaseTarget(
            engine=DATABASE_ENGINE_SQLITE,
            normalized_dsn=f"sqlite:///{resolved.lstrip('/')}",
            host_summary=summary,
            sqlite_path=resolved,
        )

    if scheme in ("postgres", "postgresql", "postgresql+asyncpg"):
        if engine is not None and engine != DATABASE_ENGINE_POSTGRESQL:
            raise DatabaseTargetError("Connection string scheme does not match engine 'sqlite'.")
        host = parsed.hostname
        if not host:
            raise DatabaseTargetError("PostgreSQL connection URL must include a hostname.")
        port = parsed.port or 5432
        db_name = (parsed.path or "").lstrip("/")
        if not db_name:
            raise DatabaseTargetError("PostgreSQL connection URL must include a database name.")
        if resolve_dns:
            _validate_host_dns(host, port, allow_private=_allow_private(settings))
        user_prefix = f"{parsed.username}@" if parsed.username else ""
        summary = f"postgresql://{user_prefix}{host}:{port}/{db_name}"
        # Normalize scheme to plain postgresql:// for asyncpg
        rest = raw.split("://", 1)[1]
        return ParsedDatabaseTarget(
            engine=DATABASE_ENGINE_POSTGRESQL,
            normalized_dsn=f"postgresql://{rest}",
            host_summary=summary,
        )

    raise DatabaseTargetError(
        f"Unsupported database URL scheme '{scheme or 'none'}'. "
        "Use postgresql:// (or sqlite:// in dev)."
    )
