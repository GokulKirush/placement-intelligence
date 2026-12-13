"""Symmetric encryption and signed-state helpers for OAuth tokens."""

import hashlib
import hmac
import secrets
import time

from cryptography.fernet import Fernet, InvalidToken


class CryptoError(Exception):
    """Raised when encryption configuration or token decryption fails."""


def generate_encryption_key() -> str:
    """Generate a new URL-safe base64 Fernet encryption key."""
    return Fernet.generate_key().decode("utf-8")


def hash_oauth_state(state: str) -> str:
    """Return a SHA-256 hex digest of an OAuth state token for server-side lookup."""
    return hashlib.sha256(state.encode("utf-8")).hexdigest()


def hash_token(token: str) -> str:
    """Return a SHA-256 hex digest of a sensitive registration/push token."""
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def sign_oauth_state(student_id: int, secret_key: str) -> str:
    """Create an HMAC-signed OAuth state token bound to student_id and timestamp."""
    if not secret_key or not secret_key.strip():
        raise CryptoError("TOKEN_ENCRYPTION_KEY is required to sign OAuth state.")
    nonce = secrets.token_urlsafe(16)
    ts = str(int(time.time()))
    payload = f"{student_id}:{ts}:{nonce}"
    sig = hmac.new(
        secret_key.strip().encode("utf-8"), payload.encode("utf-8"), hashlib.sha256
    ).hexdigest()
    return f"{payload}:{sig}"


def verify_oauth_state(state: str, secret_key: str, max_age_seconds: int = 600) -> int:
    """Verify signed OAuth state and return the bound student_id."""
    if not state or not secret_key or not secret_key.strip():
        raise CryptoError("Missing OAuth state or encryption key.")
    parts = state.split(":")
    if len(parts) != 4:
        raise CryptoError("Malformed OAuth state.")
    student_id_str, ts_str, nonce, sig = parts
    payload = f"{student_id_str}:{ts_str}:{nonce}"
    expected_sig = hmac.new(
        secret_key.strip().encode("utf-8"), payload.encode("utf-8"), hashlib.sha256
    ).hexdigest()
    if not hmac.compare_digest(sig, expected_sig):
        raise CryptoError("OAuth state signature mismatch.")
    try:
        issued_at = int(ts_str)
        student_id = int(student_id_str)
    except ValueError as exc:
        raise CryptoError("Invalid OAuth state payload.") from exc
    if time.time() - issued_at > max_age_seconds:
        raise CryptoError("OAuth state expired. Please retry connecting Gmail.")
    return student_id


def sign_push_token(student_id: int, secret_key: str) -> str:
    """Create a domain-separated HMAC token authorizing browser FCM registration."""
    if not secret_key or not secret_key.strip():
        raise CryptoError("TOKEN_ENCRYPTION_KEY is required to sign push registration tokens.")
    nonce = secrets.token_urlsafe(16)
    ts = str(int(time.time()))
    payload = f"fcm_register:{student_id}:{ts}:{nonce}"
    sig = hmac.new(
        secret_key.strip().encode("utf-8"), payload.encode("utf-8"), hashlib.sha256
    ).hexdigest()
    return f"{payload}:{sig}"


def verify_push_token(token: str, secret_key: str, max_age_seconds: int = 600) -> int:
    """Verify a signed push registration token and return the bound student_id."""
    if not token or not secret_key or not secret_key.strip():
        raise CryptoError("Missing push registration token or encryption key.")
    parts = token.split(":")
    if len(parts) != 5 or parts[0] != "fcm_register":
        raise CryptoError("Malformed or wrong-purpose push registration token.")
    purpose, student_id_str, ts_str, nonce, sig = parts
    payload = f"{purpose}:{student_id_str}:{ts_str}:{nonce}"
    expected_sig = hmac.new(
        secret_key.strip().encode("utf-8"), payload.encode("utf-8"), hashlib.sha256
    ).hexdigest()
    if not hmac.compare_digest(sig, expected_sig):
        raise CryptoError("Push registration token signature mismatch.")
    try:
        issued_at = int(ts_str)
        student_id = int(student_id_str)
    except ValueError as exc:
        raise CryptoError("Invalid push registration token payload.") from exc
    if time.time() - issued_at > max_age_seconds:
        raise CryptoError("Push registration link expired. Open a fresh link from Notifications.")
    return student_id


class TokenCipher:
    """Encrypts and decrypts sensitive tokens using Fernet (AES-128-CBC + HMAC)."""

    def __init__(self, key: str) -> None:
        if not key or not key.strip():
            raise CryptoError(
                "TOKEN_ENCRYPTION_KEY is not configured. Generate one with "
                "cryptography.fernet.Fernet.generate_key()."
            )
        try:
            self._fernet = Fernet(key.strip().encode("utf-8"))
        except Exception as exc:
            raise CryptoError("Invalid TOKEN_ENCRYPTION_KEY format.") from exc

    def encrypt(self, plaintext: str) -> str:
        """Encrypt a plaintext secret and return a UTF-8 ciphertext string."""
        if plaintext is None:
            raise CryptoError("Cannot encrypt None value.")
        return self._fernet.encrypt(plaintext.encode("utf-8")).decode("utf-8")

    def decrypt(self, ciphertext: str) -> str:
        """Decrypt a ciphertext string back to plaintext."""
        if not ciphertext:
            raise CryptoError("Cannot decrypt empty ciphertext.")
        try:
            return self._fernet.decrypt(ciphertext.encode("utf-8")).decode("utf-8")
        except InvalidToken as exc:
            raise CryptoError(
                "Failed to decrypt token. Ensure TOKEN_ENCRYPTION_KEY matches the key "
                "used during encryption."
            ) from exc
