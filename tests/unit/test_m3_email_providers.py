"""Tests for Milestone 3: Email Parsing, Mock Provider & Gmail OAuth Provider."""

import base64
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import MagicMock, patch
from urllib.parse import parse_qs, urlparse

import pytest
from sqlalchemy.orm import Session

from src.core.config import Settings
from src.core.crypto import TokenCipher, hash_oauth_state, verify_oauth_state
from src.db.repositories import OAuthPendingFlowRepository, OAuthTokenRepository
from src.services.auth_service import AuthService
from src.services.email_provider import (
    EmailProviderError,
    extract_body_from_gmail_payload,
    html_to_clean_text,
)
from src.services.gmail_provider import (
    GmailProvider,
    complete_oauth_callback,
    start_oauth_authorization,
)
from src.services.mock_provider import MockEmailProvider


def test_html_to_clean_text_strips_scripts_and_tags() -> None:
    html = (
        "<html><head><style>.a{color:red}</style></head>"
        "<body><script>alert(1)</script><h1>Drive Notice</h1><p>CTC: 12 LPA</p></body></html>"
    )
    cleaned = html_to_clean_text(html)
    assert "alert" not in cleaned
    assert "color:red" not in cleaned
    assert "Drive Notice" in cleaned
    assert "CTC: 12 LPA" in cleaned


def test_extract_body_from_gmail_payload_prefers_plain_and_detects_attachment() -> None:
    encoded = base64.urlsafe_b64encode(b"Hello Student\nDrive on 2026-12-20").decode("utf-8")
    payload = {
        "mimeType": "multipart/mixed",
        "parts": [
            {"mimeType": "text/plain", "body": {"data": encoded}},
            {
                "mimeType": "application/pdf",
                "filename": "JD.pdf",
                "body": {"attachmentId": "att-1"},
            },
        ],
    }
    text, has_att = extract_body_from_gmail_payload(payload)
    assert "Hello Student" in text
    assert has_att is True


def test_mock_email_provider_loads_fixtures() -> None:
    provider = MockEmailProvider()
    result = provider.fetch_recent_messages(lookback_days=365, max_results=20)
    assert len(result.messages) >= 5
    assert all(m.source == "mock" for m in result.messages)


def test_oauth_callback_rejects_state_mismatch(
    db_session: Session, token_cipher: TokenCipher
) -> None:
    student = AuthService.register_student(
        db_session, email="s@college.edu", full_name="Student", password="Password123"
    )
    db_session.commit()
    settings = Settings(_env_file=None, google_client_id="cid", google_client_secret="csec")

    with pytest.raises(EmailProviderError, match="CSRF"):
        complete_oauth_callback(
            db_session,
            student_id=student.id,
            code="auth-code",
            state="wrong",
            expected_state="expected",
            settings=settings,
            cipher=token_cipher,
        )


def test_oauth_pkce_roundtrip_and_replay_protection(
    db_session: Session, token_cipher: TokenCipher, encryption_key: str
) -> None:
    student = AuthService.register_student(
        db_session, email="pkce@college.edu", full_name="PKCE Student", password="Password123"
    )
    db_session.commit()
    settings = Settings(_env_file=None, google_client_id="cid", google_client_secret="csec")

    auth_url = start_oauth_authorization(
        db_session,
        student_id=student.id,
        settings=settings,
        cipher=token_cipher,
        state_secret_key=encryption_key,
    )
    db_session.commit()

    parsed = urlparse(auth_url)
    params = parse_qs(parsed.query)
    assert params["redirect_uri"] == ["http://localhost:8501/"]
    assert params["code_challenge_method"] == ["S256"]
    assert "code_challenge" in params
    assert "code_verifier" not in auth_url

    state = params["state"][0]
    assert verify_oauth_state(state, encryption_key) == student.id

    pending = OAuthPendingFlowRepository.get_by_state_hash_for_student(
        db_session, student_id=student.id, state_hash=hash_oauth_state(state)
    )
    assert pending is not None
    expected_verifier = token_cipher.decrypt(pending.encrypted_code_verifier)
    assert pending.encrypted_code_verifier != expected_verifier

    captured_fetch_kwargs: dict[str, object] = {}
    mock_flow = MagicMock()
    mock_flow.credentials = SimpleNamespace(
        token="access-123",
        refresh_token="refresh-456",
        expiry=datetime.now(UTC) + timedelta(hours=1),
        scopes=["https://www.googleapis.com/auth/gmail.readonly"],
    )

    def _fake_fetch_token(**kwargs: object) -> None:
        captured_fetch_kwargs.update(kwargs)

    mock_flow.fetch_token.side_effect = _fake_fetch_token
    mock_gmail_service = MagicMock()
    mock_gmail_service.users().getProfile().execute.return_value = {
        "emailAddress": "pkce.student@gmail.com"
    }

    with (
        patch(
            "src.services.gmail_provider.create_oauth_flow", return_value=mock_flow
        ) as mock_create_flow,
        patch("src.services.gmail_provider.build", return_value=mock_gmail_service),
    ):
        connected = complete_oauth_callback(
            db_session,
            student_id=student.id,
            code="google-auth-code",
            state=state,
            expected_state=state,
            settings=settings,
            cipher=token_cipher,
        )
    db_session.commit()

    assert connected == "pkce.student@gmail.com"
    mock_create_flow.assert_called_once_with(
        settings, state=state, code_verifier=expected_verifier
    )
    assert captured_fetch_kwargs == {
        "code": "google-auth-code",
        "code_verifier": expected_verifier,
    }

    token_row = OAuthTokenRepository.get_for_student(db_session, student.id, "google")
    assert token_row is not None
    assert token_cipher.decrypt(token_row.encrypted_access_token) == "access-123"
    assert pending.consumed_at is not None

    # Replay attempt with the exact same state & code must be rejected before calling fetch_token
    with (
        patch("src.services.gmail_provider.create_oauth_flow") as replay_flow,
        pytest.raises(EmailProviderError, match="already been used"),
    ):
        complete_oauth_callback(
            db_session,
            student_id=student.id,
            code="google-auth-code",
            state=state,
            expected_state=state,
            settings=settings,
            cipher=token_cipher,
        )
    replay_flow.assert_not_called()


def test_oauth_callback_rejects_missing_corrupt_expired_or_wrong_student_verifier(
    db_session: Session, token_cipher: TokenCipher, encryption_key: str
) -> None:
    s1 = AuthService.register_student(
        db_session, email="s1@college.edu", full_name="Student 1", password="Password123"
    )
    s2 = AuthService.register_student(
        db_session, email="s2@college.edu", full_name="Student 2", password="Password123"
    )
    db_session.commit()
    settings = Settings(_env_file=None, google_client_id="cid", google_client_secret="csec")

    # 1. Missing pending PKCE transaction
    with pytest.raises(EmailProviderError, match="not found"):
        complete_oauth_callback(
            db_session,
            student_id=s1.id,
            code="auth-code",
            state="unknown-state",
            expected_state="unknown-state",
            settings=settings,
            cipher=token_cipher,
        )

    # 2. Student isolation: Student 2 cannot redeem Student 1's state
    auth_url = start_oauth_authorization(
        db_session,
        student_id=s1.id,
        settings=settings,
        cipher=token_cipher,
        state_secret_key=encryption_key,
    )
    state = parse_qs(urlparse(auth_url).query)["state"][0]
    with pytest.raises(EmailProviderError, match="not found"):
        complete_oauth_callback(
            db_session,
            student_id=s2.id,
            code="auth-code",
            state=state,
            expected_state=state,
            settings=settings,
            cipher=token_cipher,
        )

    # 3. Corrupted verifier ciphertext fails safely
    pending = OAuthPendingFlowRepository.get_by_state_hash_for_student(
        db_session, student_id=s1.id, state_hash=hash_oauth_state(state)
    )
    assert pending is not None
    pending.encrypted_code_verifier = "not-valid-fernet-ciphertext"
    db_session.flush()
    with pytest.raises(EmailProviderError, match="corrupted PKCE"):
        complete_oauth_callback(
            db_session,
            student_id=s1.id,
            code="auth-code",
            state=state,
            expected_state=state,
            settings=settings,
            cipher=token_cipher,
        )

    # 4. Expired pending PKCE transaction fails safely (uses fresh unclaimed flow)
    expired_url = start_oauth_authorization(
        db_session,
        student_id=s1.id,
        settings=settings,
        cipher=token_cipher,
        state_secret_key=encryption_key,
    )
    expired_state = parse_qs(urlparse(expired_url).query)["state"][0]
    expired_pending = OAuthPendingFlowRepository.get_by_state_hash_for_student(
        db_session, student_id=s1.id, state_hash=hash_oauth_state(expired_state)
    )
    assert expired_pending is not None
    expired_pending.expires_at = datetime.now(UTC) - timedelta(minutes=1)
    db_session.flush()
    with pytest.raises(EmailProviderError, match="expired"):
        complete_oauth_callback(
            db_session,
            student_id=s1.id,
            code="auth-code",
            state=expired_state,
            expected_state=expired_state,
            settings=settings,
            cipher=token_cipher,
        )


def test_gmail_provider_encrypts_tokens_and_fetches_messages(
    db_session: Session, token_cipher: TokenCipher
) -> None:
    student = AuthService.register_student(
        db_session, email="s@college.edu", full_name="Student", password="Password123"
    )
    OAuthTokenRepository.upsert(
        db_session,
        student_id=student.id,
        provider="google",
        connected_email="s@gmail.com",
        encrypted_access_token=token_cipher.encrypt("valid-access"),
        encrypted_refresh_token=token_cipher.encrypt("valid-refresh"),
        token_expiry=datetime.now(UTC) + timedelta(hours=1),
        scopes="https://www.googleapis.com/auth/gmail.readonly",
    )
    db_session.commit()

    encoded_body = base64.urlsafe_b64encode(b"Drive details inside").decode("utf-8")
    mock_service = MagicMock()
    mock_service.users().getProfile().execute.return_value = {
        "emailAddress": "s@gmail.com",
        "historyId": "999",
    }
    mock_service.users().messages().list().execute.return_value = {
        "messages": [{"id": "gm-1"}]
    }
    mock_service.users().messages().get().execute.return_value = {
        "id": "gm-1",
        "threadId": "th-1",
        "internalDate": "1796800000000",
        "payload": {
            "mimeType": "text/plain",
            "headers": [
                {"name": "From", "value": "tpo@college.edu"},
                {"name": "Subject", "value": "Acme Drive"},
            ],
            "body": {"data": encoded_body},
        },
    }

    settings = Settings(_env_file=None, google_client_id="cid", google_client_secret="csec")
    provider = GmailProvider(
        db_session, student_id=student.id, settings=settings, cipher=token_cipher
    )

    with patch("src.services.gmail_provider.build", return_value=mock_service):
        result = provider.fetch_recent_messages(lookback_days=30, max_results=10)

    assert result.new_history_id == "999"
    assert len(result.messages) == 1
    assert result.messages[0].subject == "Acme Drive"
    assert "Drive details inside" in result.messages[0].body_text
