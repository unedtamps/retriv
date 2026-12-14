from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from pydantic import SecretStr, ValidationError

from app.core.config import Settings


@pytest.fixture(autouse=True)
def no_dotenv(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Iterator[None]:
    monkeypatch.chdir(tmp_path)
    yield


PRODUCTION_BASE: dict[str, Any] = {
    "environment": "production",
    "jwt_secret": SecretStr("g" * 64),
    "database_url": "postgresql+asyncpg://retriv:secure@postgres:5432/retriv",
    "s3_secret_key": SecretStr("production-storage-secret-xxxxxxxxxxxxxxxxxxxx"),
    "s3_endpoint_url": "https://objects.example.test",
    "embedding_base_url": "https://embeddings.example.test/v1",
    "embedding_api_key": SecretStr("production-embedding-key-xxxxxxxxxxxxxxxx"),
    "cors_allowed_origins": ["https://dashboard.example.test"],
}

WORKER_BASE: dict[str, Any] = {
    "environment": "production",
    "component": "worker",
    "database_url": "postgresql+asyncpg://retriv:secure@postgres:5432/retriv",
    "s3_endpoint_url": "https://objects.example.test",
    "s3_secret_key": SecretStr("production-storage-secret-xxxxxxxxxxxxxxxxxxxx"),
    "embedding_base_url": "https://embeddings.example.test/v1",
    "embedding_api_key": SecretStr("production-embedding-key-xxxxxxxxxxxxxxxx"),
    "vlm_base_url": "https://vision.example.test/v1/chat/completions",
    "vlm_api_key": SecretStr("production-vision-key-xxxxxxxxxxxxxxxxxxxx"),
}


def test_default_jwt_secret_is_generated_per_settings_instance(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("RETRIV_JWT_SECRET", raising=False)
    assert (
        Settings(environment="local").jwt_secret.get_secret_value()
        != Settings(environment="local").jwt_secret.get_secret_value()
    )


@pytest.mark.parametrize(
    ("base", "override", "match"),
    [
        (
            PRODUCTION_BASE,
            {"jwt_secret": SecretStr("replace-me-with-a-generated-secret-1234")},
            None,
        ),
        (PRODUCTION_BASE, {"jwt_secret": SecretStr("g" * 40)}, "at least 64"),
        (PRODUCTION_BASE, {"antivirus_enabled": False}, "Antivirus"),
        (PRODUCTION_BASE, {"cors_allowed_origins": ["http://dashboard.example.test"]}, "CORS"),
        (
            PRODUCTION_BASE,
            {"database_url": "postgresql+asyncpg://retriv:retriv@postgres:5432/retriv"},
            "database credentials",
        ),
        (
            PRODUCTION_BASE,
            {"s3_secret_key": SecretStr("change-this-storage-key-do-not-use")},
            "placeholders",
        ),
        (PRODUCTION_BASE, {"s3_endpoint_url": "http://objects.example.test"}, "HTTPS"),
        (PRODUCTION_BASE, {"embedding_base_url": "http://embeddings.example.test"}, "HTTPS"),
        (PRODUCTION_BASE, {"vlm_base_url": "http://vision.example.test"}, "HTTPS"),
        (
            WORKER_BASE,
            {"vlm_base_url": "http://vision.example.test/v1/chat/completions"},
            "HTTPS",
        ),
        (
            WORKER_BASE,
            {"vlm_api_key": SecretStr("change-this-vision-key-do-not-use-in-prod")},
            "placeholders",
        ),
    ],
)
def test_production_fail_closed_guards(
    base: dict[str, Any], override: dict[str, Any], match: str | None
) -> None:
    with pytest.raises(ValidationError, match=match):
        Settings(**{**base, **override})


@pytest.mark.parametrize(
    ("overrides", "match"),
    [
        ({"cors_allowed_origins": ["*"]}, "exact HTTP"),
        ({"cors_allowed_origins": ["https://dashboard.example.test/path"]}, "exact HTTP"),
        ({"s3_endpoint_url": "https://user:password@objects.example.test"}, "credentials"),
        ({"embedding_base_url": "https://user:pass@embeddings.example.test/v1"}, "credentials"),
        ({"s3_raw_bucket": "same", "s3_artifact_bucket": "same"}, "buckets must be different"),
        ({"embedding_api_key": SecretStr("too-short")}, "at least 32"),
    ],
)
def test_security_and_url_validation_guards(overrides: dict[str, Any], match: str) -> None:
    with pytest.raises(ValidationError, match=match):
        Settings(**overrides)


def test_worker_accepts_production_configuration() -> None:
    settings = Settings(**WORKER_BASE)
    assert settings.component == "worker"


def test_json_settings_survive_both_dotenv_parsers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A JSON-array setting must parse cleanly under both pydantic-settings and python-dotenv."""
    monkeypatch.chdir(tmp_path)
    (tmp_path / ".env").write_text(
        "RETRIV_CORS_ALLOWED_ORIGINS='[\"https://a.example.test\"]'\n"
        "RETRIV_VLM_SCAN_PAGE_DESCRIBE=True\n"
    )

    from_settings = Settings()
    assert from_settings.cors_allowed_origins == ["https://a.example.test"]
    assert from_settings.vlm_scan_page_describe is True

    from dotenv import dotenv_values

    parsed = dotenv_values(tmp_path / ".env")
    assert parsed["RETRIV_CORS_ALLOWED_ORIGINS"] == '["https://a.example.test"]'


def _reader_settings(**overrides: Any) -> dict[str, Any]:
    values: dict[str, Any] = {
        "sql_reader_user": "retriv_reader",
        "sql_reader_password": SecretStr("reader-password"),
        "sql_database_url": (
            "postgresql+asyncpg://retriv_reader:reader-password@postgres:5432/retriv"
        ),
    }
    values.update(overrides)
    return values


@pytest.mark.parametrize(
    ("override", "match"),
    [
        ({"sql_reader_password": SecretStr("rotated-but-not-in-the-dsn")}, "does not match"),
        ({"sql_reader_user": "someone_else"}, "postgres-init creates the role"),
        (
            {"sql_database_url": "postgresql+asyncpg://retriv_reader@postgres:5432/retriv"},
            "has no password",
        ),
    ],
)
def test_sql_reader_credential_mismatches_are_rejected(
    override: dict[str, Any], match: str
) -> None:
    with pytest.raises(ValidationError, match=match):
        Settings(**_reader_settings(**override))


def test_sql_reader_accepts_url_encoded_password() -> None:
    Settings(
        **_reader_settings(
            sql_reader_password=SecretStr("p@ss w0rd/with:chars"),
            sql_database_url=(
                "postgresql+asyncpg://retriv_reader:p%40ss%20w0rd%2Fwith%3Achars"
                "@postgres:5432/retriv"
            ),
        )
    )
