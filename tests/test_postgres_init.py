from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parent.parent / "docker" / "postgres" / "init.sh"

pytestmark = pytest.mark.skipif(shutil.which("sh") is None, reason="no POSIX shell available")


def run_init(env: dict[str, str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["sh", str(SCRIPT)],
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )


BASE: dict[str, str] = {
    "PATH": "/usr/bin:/bin",
    "PGHOST": "postgres",
    "POSTGRES_USER": "retriv",
    "POSTGRES_PASSWORD": "admin-password",
    "POSTGRES_DB": "retriv",
    "RETRIV_ENVIRONMENT": "local",
    "RETRIV_SQL_READER_USER": "retriv_reader",
    "RETRIV_SQL_READER_PASSWORD": "reader-password",
}


def test_the_script_is_syntactically_valid_posix_shell() -> None:
    assert subprocess.run(["sh", "-n", str(SCRIPT)], check=False).returncode == 0


def test_a_missing_reader_password_stops_before_connecting() -> None:
    env = {key: value for key, value in BASE.items() if key != "RETRIV_SQL_READER_PASSWORD"}
    result = run_init(env)
    assert result.returncode != 0
    assert "RETRIV_SQL_READER_PASSWORD" in result.stderr


@pytest.mark.parametrize("field", ["POSTGRES_USER", "POSTGRES_DB", "RETRIV_SQL_READER_USER"])
def test_a_missing_identifier_stops_before_connecting(field: str) -> None:
    env = {key: value for key, value in BASE.items() if key != field}
    result = run_init(env)
    assert result.returncode != 0
    assert field in result.stderr


def test_the_reader_must_not_be_the_superuser() -> None:
    result = run_init({**BASE, "RETRIV_SQL_READER_USER": "retriv"})
    assert result.returncode == 2
    assert "superuser" in result.stderr


@pytest.mark.parametrize(
    "identifier",
    ["retriv reader", 'retriv"reader', "retriv-reader", "retriv;drop", "retriv.reader"],
)
def test_identifiers_are_validated_rather_than_escaped(identifier: str) -> None:
    result = run_init({**BASE, "RETRIV_SQL_READER_USER": identifier})
    assert result.returncode == 2
    assert "Invalid PostgreSQL identifier" in result.stderr


@pytest.mark.parametrize(
    "password",
    ["change-this", "replace-me", "CHANGE_ME", "development"],
)
def test_production_rejects_development_placeholder_passwords(password: str) -> None:
    result = run_init(
        {**BASE, "RETRIV_ENVIRONMENT": "production", "RETRIV_SQL_READER_PASSWORD": password}
    )
    assert result.returncode == 2
    assert "placeholder" in result.stderr


def test_an_empty_identifier_is_rejected() -> None:
    result = run_init({**BASE, "RETRIV_SQL_READER_USER": ""})
    assert result.returncode != 0
    assert "RETRIV_SQL_READER_USER" in result.stderr


def test_production_accepts_a_real_password() -> None:
    result = run_init(
        {
            **BASE,
            "RETRIV_ENVIRONMENT": "production",
            "RETRIV_SQL_READER_PASSWORD": "k3y-with-enough-entropy-here",
        }
    )
    assert "placeholder" not in result.stderr


def test_the_script_never_echoes_a_password() -> None:
    secret = "reader-password"
    source = SCRIPT.read_text()
    for line in source.splitlines():
        if "reader_password" in line and not line.lstrip().startswith("#"):
            assert "echo" not in line and "printf" not in line, line
    assert secret not in source
