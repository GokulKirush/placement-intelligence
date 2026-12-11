"""Shared Streamlit session state, database wiring, and UI formatting helpers."""

from datetime import UTC, datetime

import streamlit as st
from sqlalchemy.orm import Session, sessionmaker

from src.core.config import Settings, get_settings
from src.core.crypto import CryptoError, TokenCipher, verify_oauth_state
from src.db.session import build_engine, create_session_factory, init_db, session_scope
from src.services.auth_service import AuthenticatedStudent, AuthService
from src.services.email_provider import EmailProviderError
from src.services.gemini_service import (
    GeminiPlacementService,
    OfflineRuleExtractor,
)
from src.services.gmail_provider import GmailProvider, complete_oauth_callback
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


def handle_oauth_callback_if_present(factory: sessionmaker[Session]) -> None:
    """Complete Google OAuth callback when redirected back with code and state."""
    params = st.query_params
    code = params.get("code")
    state = params.get("state")
    if not code or not state:
        return

    settings = get_settings()
    try:
        student_id = verify_oauth_state(state, settings.token_encryption_key)
        cipher = TokenCipher(settings.token_encryption_key)
        with session_scope(factory) as session:
            connected_email = complete_oauth_callback(
                session,
                student_id=student_id,
                code=code,
                state=state,
                expected_state=state,
                settings=settings,
                cipher=cipher,
            )
            profile = AuthService.get_profile(session, student_id)
        if profile:
            set_current_student(profile)
        st.session_state.pop("gmail_oauth_pending", None)
        st.query_params.clear()
        st.success(f"Connected Gmail account: {connected_email}")
    except (CryptoError, EmailProviderError) as exc:
        st.session_state.pop("gmail_oauth_pending", None)
        st.query_params.clear()
        st.error(f"Gmail OAuth connection failed: {exc}")
