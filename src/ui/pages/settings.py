"""Page 5: Gmail OAuth 2.0 connection, HOD/Placement-cell senders, and sync logs."""

from datetime import UTC, datetime, timedelta

import streamlit as st

from src.core.config import get_settings
from src.core.crypto import CryptoError, TokenCipher
from src.db.models import SENDER_ROLES
from src.db.repositories import IngestedEmailRepository, OAuthTokenRepository
from src.db.session import session_scope
from src.services.gmail_provider import start_oauth_authorization
from src.services.sender_service import SenderService, SenderValidationError
from src.ui.state import format_dt, get_current_student, get_session_factory


def render() -> None:
    student = get_current_student()
    if not student:
        st.warning("Please log in first.")
        return

    st.title("Settings: Gmail & Trusted Senders")
    settings = get_settings()
    factory = get_session_factory()

    # --- Section 1: Gmail OAuth 2.0 ---
    st.subheader("1. Individual Gmail Connection (OAuth 2.0 Read-Only)")
    with session_scope(factory) as session:
        token_rec = OAuthTokenRepository.get_for_student(session, student.id, "google")
        senders = SenderService.list_senders(session, student.id)
        ingested = IngestedEmailRepository.list_for_student(session, student.id, limit=25)

    if token_rec:
        st.success(
            f"Connected Gmail: **{token_rec.connected_email or 'Connected'}** "
            f"(Last synced: {format_dt(token_rec.last_synced_at)})"
        )
        if st.button("Disconnect Gmail Account"):
            with session_scope(factory) as session:
                OAuthTokenRepository.delete_for_student(session, student.id, "google")
            st.session_state.pop("gmail_oauth_pending", None)
            st.info("Gmail disconnected.")
            st.rerun()
    elif settings.is_gmail_configured and settings.token_encryption_key.strip():
        st.info("No Gmail account connected yet. Authorize read-only access below.")
        try:
            now = datetime.now(UTC)
            cached = st.session_state.get("gmail_oauth_pending")
            if (
                cached
                and cached.get("student_id") == student.id
                and cached.get("expires_at") > now + timedelta(minutes=2)
            ):
                auth_url = cached["auth_url"]
            else:
                cipher = TokenCipher(settings.token_encryption_key)
                with session_scope(factory) as session:
                    auth_url = start_oauth_authorization(
                        session,
                        student_id=student.id,
                        settings=settings,
                        cipher=cipher,
                        state_secret_key=settings.token_encryption_key,
                    )
                st.session_state["gmail_oauth_pending"] = {
                    "student_id": student.id,
                    "auth_url": auth_url,
                    "expires_at": now + timedelta(minutes=10),
                }
            st.link_button("Connect Gmail with Google OAuth 2.0", auth_url, type="primary")
        except (CryptoError, Exception) as exc:  # noqa: BLE001 - surface OAuth URL errors in UI
            st.error(f"Could not generate OAuth URL: {exc}")
    else:
        st.warning(
            "Gmail OAuth credentials (`GOOGLE_CLIENT_ID`, `GOOGLE_CLIENT_SECRET`, "
            "`TOKEN_ENCRYPTION_KEY`) are not configured in `.env`. "
            "You can still test the full workflow using **Mock Email Fixtures** on the Dashboard."
        )

    st.divider()

    # --- Section 2: HOD & Placement-Cell Sender Management ---
    st.subheader("2. Trusted HOD & Placement-Cell Senders")
    st.caption(
        "Emails from active trusted senders are prioritised and extracted directly without "
        "spending AI classification calls."
    )

    with st.form("add_sender_form"):
        c1, c2, c3 = st.columns([2, 2, 1])
        sender_email = c1.text_input("Sender Email *", placeholder="placements@college.edu")
        sender_name = c2.text_input("Display Name", placeholder="Training & Placement Cell")
        role_type = c3.selectbox("Role", list(SENDER_ROLES))
        if st.form_submit_button("Add Trusted Sender", type="primary"):
            try:
                with session_scope(factory) as session:
                    SenderService.add_sender(
                        session,
                        student_id=student.id,
                        sender_email=sender_email,
                        sender_name=sender_name,
                        role_type=role_type,
                    )
                st.success("Trusted sender added.")
                st.rerun()
            except SenderValidationError as exc:
                st.error(str(exc))

    if not senders:
        st.info("No trusted senders configured yet.")
    else:
        for s in senders:
            with st.container(border=True):
                sc1, sc2, sc3, sc4 = st.columns([3, 1, 1, 1])
                sc1.write(f"**{s.sender_name or s.sender_email}** (`{s.sender_email}`)")
                sc2.write(f"Role: `{s.role_type}`")
                toggle_label = "Disable" if s.is_active else "Enable"
                if sc3.button(toggle_label, key=f"toggle_s_{s.id}"):
                    with session_scope(factory) as session:
                        SenderService.set_sender_active(
                            session,
                            student_id=student.id,
                            sender_id=s.id,
                            is_active=not s.is_active,
                        )
                    st.rerun()
                if sc4.button("Remove", key=f"del_s_{s.id}"):
                    with session_scope(factory) as session:
                        SenderService.remove_sender(
                            session, student_id=student.id, sender_id=s.id
                        )
                    st.rerun()

    st.divider()

    # --- Section 3: Recent Email Ingestion Audit ---
    st.subheader("3. Recent Ingested Emails")
    if not ingested:
        st.caption("No emails ingested yet.")
    else:
        for mail in ingested:
            badge = "Trusted" if mail.is_trusted_sender else "AI-Screened"
            retry_info = f" | Retries: `{mail.retry_count}`" if mail.retry_count else ""
            err_info = f" | Error: `{mail.last_error}`" if mail.last_error else ""
            st.write(
                f"- **{mail.subject}** | From: `{mail.sender_email}` | "
                f"{badge} | Status: `{mail.classification_status}` | "
                f"Source: `{mail.source}`{retry_info}{err_info}"
            )
