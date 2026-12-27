"""Access tokens. Only hashes are stored in the DB and config. Tokens have high entropy
(256 bits), so a fast SHA-256 is enough (a slow KDF is needed for passwords, not for these)."""

from __future__ import annotations

import base64
import hashlib
import hmac
import secrets


def generate_token(nbytes: int = 32) -> str:
    return secrets.token_urlsafe(nbytes)


def derived_token(secret: str, name: bytes) -> str:
    """A token that is as hard to guess as ``secret`` and can be computed again from it, so it need not be stored."""
    return base64.urlsafe_b64encode(hmac.digest(secret.encode(), name, "sha256")).rstrip(b"=").decode()


def hash_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def verify_token(token: str, expected_hash: str) -> bool:
    """Constant-time comparison. An empty expected hash never matches."""
    if not token or not expected_hash:
        return False
    return hmac.compare_digest(hash_token(token), expected_hash)
