"""Encryption for the one genuinely dangerous thing this app stores.

A Google service account key is the keys to somebody's cloud account, and it is
attached to *their* billing. If this database ever leaks, a plaintext key would
let the finder spend their money. So keys are sealed with AES-GCM under a secret
that lives in the environment and never in the database — losing the database
alone gives an attacker nothing usable.

Named secretbox rather than secrets to avoid shadowing the stdlib module that
auth.py depends on for token generation.
"""

from __future__ import annotations

import base64
import os

from cryptography.hazmat.primitives.ciphers.aead import AESGCM

ENV_VAR = "CAPTIONS_SECRET_KEY"
NONCE_BYTES = 12


class NoKeyConfigured(RuntimeError):
    """Raised rather than silently degrading to plaintext."""


def _key() -> bytes:
    raw = os.environ.get(ENV_VAR, "")
    if not raw:
        raise NoKeyConfigured(
            f"{ENV_VAR} is not set — refusing to store credentials unencrypted. "
            f"Generate one with: python -c \"import base64,os;"
            f"print(base64.b64encode(os.urandom(32)).decode())\""
        )
    try:
        key = base64.b64decode(raw, validate=True)
    except Exception as exc:  # noqa: BLE001
        raise NoKeyConfigured(f"{ENV_VAR} is not valid base64: {exc}") from exc
    if len(key) not in (16, 24, 32):
        raise NoKeyConfigured(
            f"{ENV_VAR} decodes to {len(key)} bytes; needs 16, 24 or 32")
    return key


def available() -> bool:
    """Cheap probe so the API can report a misconfiguration instead of 500ing."""
    try:
        _key()
        return True
    except NoKeyConfigured:
        return False


def seal(plaintext: str, aad: str = "") -> tuple[bytes, bytes]:
    """Returns (ciphertext, nonce). `aad` binds the ciphertext to a context —
    we pass the user id, so a row copied onto another user fails to open."""
    nonce = os.urandom(NONCE_BYTES)
    box = AESGCM(_key())
    ct = box.encrypt(nonce, plaintext.encode("utf-8"), aad.encode("utf-8") or None)
    return ct, nonce


def open_(ciphertext: bytes, nonce: bytes, aad: str = "") -> str:
    box = AESGCM(_key())
    return box.decrypt(bytes(nonce), bytes(ciphertext),
                       aad.encode("utf-8") or None).decode("utf-8")
