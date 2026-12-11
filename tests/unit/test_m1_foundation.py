"""Tests for Milestone 1: Config, Crypto, Schema, Constraints & Tenant Isolation."""

from datetime import UTC, datetime
from pathlib import Path

import pytest
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from src.core.config import Settings
from src.core.crypto import CryptoError, TokenCipher, generate_encryption_key
from src.db.repositories import (
    OAuthTokenRepository,
    PlacementDriveRepository,
    StudentRepository,
    TrustedSenderRepository,
)


def test_token_cipher_roundtrip() -> None:
    key = generate_encryption_key()
    cipher = TokenCipher(key)
    secret = "ya29.a0AfH6SM_test_access_token"
    encrypted = cipher.encrypt(secret)
    assert encrypted != secret
    assert cipher.decrypt(encrypted) == secret


def test_token_cipher_rejects_wrong_key_and_missing_key() -> None:
    with pytest.raises(CryptoError):
        TokenCipher("")

    cipher1 = TokenCipher(generate_encryption_key())
    cipher2 = TokenCipher(generate_encryption_key())
    ciphertext = cipher1.encrypt("refresh_token_123")
    with pytest.raises(CryptoError):
        cipher2.decrypt(ciphertext)


def test_settings_defaults_without_credentials(monkeypatch: pytest.MonkeyPatch) -> None:
    for var in (
        "GEMINI_API_KEY",
        "GEMINI_MODEL",
        "GEMINI_REQUEST_DELAY_SECONDS",
        "EMAIL_SYNC_BATCH_SIZE",
        "GOOGLE_CLIENT_ID",
        "GOOGLE_CLIENT_SECRET",
        "TOKEN_ENCRYPTION_KEY",
    ):
        monkeypatch.delenv(var, raising=False)
    settings = Settings(_env_file=None)
    assert settings.is_gmail_configured is False
    assert settings.is_gemini_configured is False
    assert settings.gemini_model == "gemini-3.5-flash-lite"
    assert settings.email_sync_batch_size == 5
    assert settings.gemini_request_delay_seconds == 1.5
    assert settings.database_url.startswith("sqlite:///")


def test_dotenv_overrides_stale_os_env_when_non_empty_and_falls_back_when_blank(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env_file = tmp_path / ".env"
    env_file.write_text(
        "GEMINI_API_KEY=dotenv_fresh_key_value\n"
        "GOOGLE_CLIENT_ID=\n"
        "GEMINI_MODEL=gemini-3.5-flash-lite\n"
        "EMAIL_SYNC_BATCH_SIZE=8\n"
        "GEMINI_REQUEST_DELAY_SECONDS=2.5\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("GEMINI_API_KEY", "stale_os_key_value")
    monkeypatch.setenv("GOOGLE_CLIENT_ID", "os_client_id")

    settings = Settings(_env_file=env_file)
    assert settings.gemini_api_key == "dotenv_fresh_key_value"
    assert settings.google_client_id == "os_client_id"
    assert settings.gemini_model == "gemini-3.5-flash-lite"
    assert settings.email_sync_batch_size == 8
    assert settings.gemini_request_delay_seconds == 2.5


def test_student_unique_email_and_cascade_delete(db_session: Session, token_cipher: TokenCipher) -> None:
    s1 = StudentRepository.create(
        db_session,
        email="Student1@College.edu",
        full_name="Student One",
        password_hash="hashed_pw",
    )
    db_session.commit()
    assert s1.email == "student1@college.edu"

    with pytest.raises(IntegrityError):
        StudentRepository.create(
            db_session,
            email="student1@college.edu",
            full_name="Duplicate",
            password_hash="hashed_pw",
        )
        db_session.commit()
    db_session.rollback()

    OAuthTokenRepository.upsert(
        db_session,
        student_id=s1.id,
        provider="google",
        connected_email="student1@college.edu",
        encrypted_access_token=token_cipher.encrypt("acc"),
        encrypted_refresh_token=token_cipher.encrypt("ref"),
        token_expiry=datetime.now(UTC),
        scopes="gmail.readonly",
    )
    TrustedSenderRepository.create(
        db_session,
        student_id=s1.id,
        sender_email="tpo@college.edu",
        sender_name="Placement Cell",
        role_type="placement_cell",
    )
    db_session.commit()

    db_session.delete(s1)
    db_session.commit()

    assert OAuthTokenRepository.get_for_student(db_session, s1.id) is None
    assert TrustedSenderRepository.list_for_student(db_session, s1.id) == []


def test_student_isolation_for_senders_and_drives(db_session: Session) -> None:
    s1 = StudentRepository.create(
        db_session, email="a@college.edu", full_name="Alice", password_hash="h1"
    )
    s2 = StudentRepository.create(
        db_session, email="b@college.edu", full_name="Bob", password_hash="h2"
    )
    sender_s1 = TrustedSenderRepository.create(
        db_session,
        student_id=s1.id,
        sender_email="hod.cse@college.edu",
        sender_name="HOD CSE",
        role_type="hod",
    )
    db_session.commit()

    assert TrustedSenderRepository.get_for_student(db_session, s2.id, sender_s1.id) is None
    assert TrustedSenderRepository.delete_for_student(db_session, s2.id, sender_s1.id) is False
    assert PlacementDriveRepository.list_for_student(db_session, s2.id) == []
