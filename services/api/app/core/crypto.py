"""Server-side cryptography derived from APP_SECRET_KEY.

Separate subkeys per purpose (HKDF with distinct ``info``), so a key used for one job can
never validate or decrypt another's data.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import os
from typing import Final

from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

_ENC_PREFIX: Final = "v1:"


class AuthNotConfiguredError(RuntimeError):
    """APP_SECRET_KEY is missing: refuse auth operations instead of weakening them."""


def derive_key(root: str, purpose: str) -> bytes:
    return HKDF(
        algorithm=hashes.SHA256(), length=32, salt=None, info=f"tp:{purpose}".encode()
    ).derive(root.encode())


class SecretBox:
    """AES-256-GCM with the record identity as associated data, so a ciphertext copied
    onto another row fails to decrypt."""

    def __init__(self, root: str, purpose: str) -> None:
        self._aead = AESGCM(derive_key(root, purpose))

    def encrypt(self, plaintext: str, *, context: str) -> str:
        nonce = os.urandom(12)
        ct = self._aead.encrypt(nonce, plaintext.encode(), context.encode())
        return _ENC_PREFIX + base64.urlsafe_b64encode(nonce + ct).decode()

    def decrypt(self, token: str, *, context: str) -> str:
        if not token.startswith(_ENC_PREFIX):
            raise ValueError("unknown ciphertext version")
        raw = base64.urlsafe_b64decode(token[len(_ENC_PREFIX) :])
        return self._aead.decrypt(raw[:12], raw[12:], context.encode()).decode()


def token_digest(token: str) -> bytes:
    """Stored form of a high-entropy random token (session or API token).

    SHA-256 suffices: these tokens carry 256 random bits, so offline guessing is
    infeasible and a slow hash would only cost latency on every request.
    """
    return hashlib.sha256(token.encode()).digest()


def mac(key: bytes, message: bytes) -> str:
    return base64.urlsafe_b64encode(hmac.new(key, message, hashlib.sha256).digest()).decode()
