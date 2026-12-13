"""Shared Streamlit session state, database wiring, and UI formatting helpers."""

from datetime import UTC, datetime

import streamlit as st
from sqlalchemy.orm import Session, sessionmaker

from src.core.config import Settings, get_settings
from src.core.crypto import CryptoError, TokenCipher, hash_oauth_state, verify_oauth_state
from src.db.repositories import OAuthPendingFlowRepository
from src.db.session import build_engine, create_session_factory, init_db, session_scope
from src.services.auth_service import AuthenticatedStudent
from src.services.email_provider import EmailProviderError
from src.services.gemini_service import (
    GeminiPlacementService,
    OfflineRuleExtractor,
)
from src.services.gmail_provider import GmailProvider, complete_oauth_callback
from src.services.google_calendar_client import (
    CALENDAR_PROVIDER,
    CalendarAuthError,
    complete_calendar_oauth_callback,
)
from src.services.mock_provider import MockEmailProvider
from src.services.sync_orchestrator import PlacementExtractorProtocol, SyncOrchestrator


@st.cache_resource
def get_session_factory() -> sessionmaker[Session]:
    """Initialize database tables once and return a cached SQLAlchemy session factory."""
    settings = get_settings()
    engine = build_engine(settings.database_url)
    init_db(engine)
    return create_session_factory(engine)


def get_current_student() -> AuthenticatedStudent | None:
    """Return the logged-in student from Streamlit session state."""
    return st.session_state.get("authenticated_student")


def set_current_student(student: AuthenticatedStudent | None) -> None:
    """Store or clear the authenticated student in session state."""
    st.session_state["authenticated_student"] = student


def format_dt(dt: datetime | None) -> str:
    """Format a UTC datetime for display."""
    if dt is None:
        return "Not specified"
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt.strftime("%Y-%m-%d %H:%M UTC")


def days_until_label(dt: datetime | None) -> str:
    """Return a concise relative countdown string for deadlines/drives."""
    if dt is None:
        return "TBD"
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    delta = dt - datetime.now(UTC)
    days = delta.days
    if days < 0:
        return f"Passed ({abs(days)}d ago)"
    if days == 0:
        return "Today"
    if days == 1:
        return "Tomorrow"
    return f"In {days} days"


def build_sync_orchestrator(
    session: Session, *, student_id: int, settings: Settings, use_mock: bool
) -> tuple[SyncOrchestrator, str]:
    """Construct SyncOrchestrator with either Gmail+Gemini or explicit Mock/Offline fallback."""
    if use_mock or not settings.is_gmail_configured:
        provider = MockEmailProvider()
        mode_note = "Mock Email Fixtures"
    else:
        cipher = TokenCipher(settings.token_encryption_key)
        provider = GmailProvider(
            session, student_id=student_id, settings=settings, cipher=cipher
        )
        mode_note = "Live Gmail (OAuth Read-Only)"

    extractor: PlacementExtractorProtocol
    if settings.is_gemini_configured:
        extractor = GeminiPlacementService(
            api_key=settings.gemini_api_key,
            model=settings.gemini_model,
            request_delay_seconds=settings.gemini_request_delay_seconds,
        )
        mode_note += " + Gemini AI"
    else:
        extractor = OfflineRuleExtractor()
        mode_note += " + Offline Rule Extractor (GEMINI_API_KEY not set)"

    return SyncOrchestrator(provider=provider, extractor=extractor), mode_note


def resolve_and_complete_oauth_callback(
    factory: sessionmaker[Session],
    *,
    code: str,
    state: str,
    current_student_id: int | None,
    settings: Settings | None = None,
) -> tuple[str, str]:
    """Validate OAuth state, ownership, and atomic server-side provider before dispatch.

    Never trusts URL query parameters to select provider and never logs in a user from
    an unauthenticated redirect URL. Returns `(status, message)` where status is
    `'completed'` or `'needs_login'`.
    """
    cfg = settings or get_settings()
    state_student_id = verify_oauth_state(state, cfg.token_encryption_key)
    state_digest = hash_oauth_state(state)

    if current_student_id is None:
        with session_scope(factory) as session:
            pending = OAuthPendingFlowRepository.get_by_state_hash_any_provider(
                session, student_id=state_student_id, state_hash=state_digest
            )
            if not pending or pending.consumed_at is not None:
                raise EmailProviderError(
                    "OAuth session is missing, expired, or already used. Please sign in and retry."
                )
            exp = pending.expires_at
            if exp.tzinfo is None:
                exp = exp.replace(tzinfo=UTC)
            if exp < datetime.now(UTC):
                raise EmailProviderError("OAuth session expired. Please sign in and retry.")
        return (
            "needs_login",
            "Session expired during Google sign-in — please log in to finish connecting.",
        )

    if current_student_id != state_student_id:
        raise EmailProviderError(
            "OAuth callback rejected: authorization belongs to a different student account."
        )

    cipher = TokenCipher(cfg.token_encryption_key)
    with session_scope(factory) as session:
        pending = OAuthPendingFlowRepository.get_by_state_hash_any_provider(
            session, student_id=current_student_id, state_hash=state_digest
        )
        if not pending:
            raise EmailProviderError(
                "OAuth PKCE session not found or does not match the authenticated student."
            )
        provider = pending.provider
        if provider == "google":
            connected_email = complete_oauth_callback(
                session,
                student_id=current_student_id,
                code=code,
                state=state,
                expected_state=state,
                settings=cfg,
                cipher=cipher,
            )
            label = f"Connected Gmail account: {connected_email}"
        elif provider == CALENDAR_PROVIDER:
            connected_email = complete_calendar_oauth_callback(
                session,
                student_id=current_student_id,
                code=code,
                state=state,
                expected_state=state,
                settings=cfg,
                cipher=cipher,
            )
            label = f"Connected Google Calendar account: {connected_email}"
        else:
            raise EmailProviderError(f"Unsupported OAuth provider: {provider}")

    return "completed", label


def handle_oauth_callback_if_present(factory: sessionmaker[Session]) -> None:
    """Complete Google OAuth callback when redirected back or after pending re-login."""
    params = st.query_params
    code = params.get("code")
    state = params.get("state")

    current_student = get_current_student()
    if (not code or not state) and current_student is not None:
        held = st.session_state.pop("pending_oauth_callback", None)
        if isinstance(held, dict):
            code = held.get("code")
            state = held.get("state")

    if not code or not state:
        return

    try:
        status, msg = resolve_and_complete_oauth_callback(
            factory,
            code=code,
            state=state,
            current_student_id=current_student.id if current_student else None,
        )
        if status == "needs_login":
            st.session_state["pending_oauth_callback"] = {"code": code, "state": state}
            st.query_params.clear()
            st.info(msg)
            return

        st.session_state.pop("gmail_oauth_pending", None)
        st.session_state.pop("calendar_oauth_pending", None)
        st.session_state.pop("pending_oauth_callback", None)
        st.query_params.clear()
        st.success(msg)
    except (CryptoError, EmailProviderError, CalendarAuthError) as exc:
        st.session_state.pop("gmail_oauth_pending", None)
        st.session_state.pop("calendar_oauth_pending", None)
        st.session_state.pop("pending_oauth_callback", None)
        st.query_params.clear()
        st.error(f"Google OAuth connection failed: {exc}")
