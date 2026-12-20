"""Токены доступа. В БД и конфигурации хранятся только хеши; токены с высокой энтропией
(256 бит), поэтому быстрого SHA-256 достаточно (медленный KDF нужен для паролей, не для них)."""

from __future__ import annotations

import hashlib
import hmac
import secrets


def generate_token(nbytes: int = 32) -> str:
    return secrets.token_urlsafe(nbytes)


def hash_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def verify_token(token: str, expected_hash: str) -> bool:
    """Сравнение с постоянным временем. Пустой ожидаемый хеш никогда не совпадает."""
    if not token or not expected_hash:
        return False
    return hmac.compare_digest(hash_token(token), expected_hash)
