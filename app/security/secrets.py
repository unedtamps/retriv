"""Symmetric at-rest encryption for workspace external credentials (DB DSNs, etc.).

Ciphertexts carry a ``v1:`` prefix so future key-rotation or cipher upgrades
can coexist cleanly. In production, ``RETRIV_CREDENTIALS_ENCRYPTION_KEY`` must
be explicitly configured; in local/test environments a deterministic Fernet key
is derived via HKDF-SHA256 from ``RETRIV_JWT_SECRET`` so tests and dev setups
work without extra boilerplate.
"""

from __future__ import annotations

import base64

from cryptography.fernet import Fernet, InvalidToken
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

from app.core.config import Settings

_CIPHERTEXT_PREFIX = "v1:"
_HKDF_SALT = b"retriv-credentials-v1"
_HKDF_INFO = b"retriv.workspace_database_credentials"


class SecretCryptoError(RuntimeError):
    """Raised when a secret cannot be encrypted or decrypted safely."""


def _fernet_for_settings(settings: Settings) -> Fernet:
    raw_key = (
        settings.credentials_encryption_key.get_secret_value().strip()
        if settings.credentials_encryption_key is not None
        else ""
    )
    if raw_key:
        try:
            return Fernet(raw_key.encode("utf-8"))
        except Exception:
            # Accept arbitrary passphrase/hex material by deriving a 32-byte Fernet key.
            derived = HKDF(
                algorithm=hashes.SHA256(),
                length=32,
                salt=_HKDF_SALT,
                info=_HKDF_INFO,
            ).derive(raw_key.encode("utf-8"))
            return Fernet(base64.urlsafe_b64encode(derived))

    if settings.environment == "production":
        raise SecretCryptoError(
            "RETRIV_CREDENTIALS_ENCRYPTION_KEY must be configured in production "
            "before storing or using encrypted database credentials."
        )

    fallback_seed = settings.jwt_secret.get_secret_value().encode("utf-8")
    derived = HKDF(
        algorithm=hashes.SHA256(),
        length=32,
        salt=_HKDF_SALT,
        info=_HKDF_INFO,
    ).derive(fallback_seed)
    return Fernet(base64.urlsafe_b64encode(derived))


def encrypt_secret(plaintext: str, settings: Settings) -> str:
    if not plaintext:
        raise SecretCryptoError("Secret value must not be empty.")
    token = _fernet_for_settings(settings).encrypt(plaintext.encode("utf-8")).decode("ascii")
    return f"{_CIPHERTEXT_PREFIX}{token}"


def decrypt_secret(ciphertext: str, settings: Settings) -> str:
    if not ciphertext.startswith(_CIPHERTEXT_PREFIX):
        raise SecretCryptoError("Encrypted credential has an unsupported format.")
    token = ciphertext.removeprefix(_CIPHERTEXT_PREFIX).encode("ascii")
    try:
        return _fernet_for_settings(settings).decrypt(token).decode("utf-8")
    except InvalidToken as exc:
        raise SecretCryptoError(
            "Stored database credential could not be decrypted with the current encryption key."
        ) from exc
