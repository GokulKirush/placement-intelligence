"""Streamlit entry point for the AI-Powered Placement Intelligence Platform (Phase 1)."""

import streamlit as st

from src.core.config import get_settings
from src.db.session import session_scope
from src.services.auth_service import AuthError, AuthService
from src.ui.pages import (
    calendar_integration,
    dashboard,
    drive_tracker,
    history,
    notifications,
    performance,
    preparation_progress,
    recommendations,
    review_queue,
    study_plan,
)
from src.ui.pages import settings as settings_page
from src.ui.state import (
    get_current_student,
    get_session_factory,
    handle_oauth_callback_if_present,
    set_current_student,
)

st.set_page_config(
    page_title="Placement Intelligence Platform",
    page_icon="🎓",
    layout="wide",
)


def _render_auth_screen(factory) -> None:
    st.title("AI-Powered Placement Intelligence Platform")
    st.caption("Phase 1 — Core Placement Management System")

    tab_login, tab_register = st.tabs(["Login", "Register"])

    with tab_login, st.form("login_form"):
        email = st.text_input("College Email")
        password = st.text_input("Password", type="password")
        if st.form_submit_button("Sign In", type="primary"):
            try:
                with session_scope(factory) as session:
                    student = AuthService.authenticate(
                        session, email=email, password=password
                    )
                set_current_student(student)
                st.rerun()
            except AuthError as exc:
                st.error(str(exc))

    with tab_register, st.form("register_form"):
        full_name = st.text_input("Full Name *", key="reg_full_name")
        email = st.text_input("College Email *", key="reg_email")
        c1, c2, c3 = st.columns(3)
        roll_no = c1.text_input("Roll Number", key="reg_roll_number")
        dept = c2.text_input("Department", placeholder="CSE", key="reg_department")
        grad_year = c3.number_input("Graduation Year", min_value=2020, max_value=2035, value=2027)
        password = st.text_input(
            "Password * (min 8 chars, letters + numbers)",
            type="password",
            key="reg_password",
        )
        confirm = st.text_input("Confirm Password *", type="password", key="reg_confirm")
        if st.form_submit_button("Create Account", type="primary"):
            if password != confirm:
                st.error("Passwords do not match.")
            else:
                try:
                    with session_scope(factory) as session:
                        student = AuthService.register_student(
                            session,
                            email=email,
                            full_name=full_name,
                            password=password,
                            college_roll_no=roll_no or None,
                            department=dept or None,
                            graduation_year=int(grad_year),
                        )
                    set_current_student(student)
                    st.success("Account created! Welcome.")
                    st.rerun()
                except AuthError as exc:
                    st.error(str(exc))


def main() -> None:
    factory = get_session_factory()
    handle_oauth_callback_if_present(factory)

    student = get_current_student()
    if not student:
        _render_auth_screen(factory)
        return

    settings = get_settings()
    with st.sidebar:
        st.markdown(f"**{student.full_name}**")
        st.caption(student.email)
        if student.department or student.graduation_year:
            st.caption(f"{student.department or ''} • Batch {student.graduation_year or ''}")
        st.divider()
        st.caption(
            f"Gmail OAuth: {'Configured' if settings.is_gmail_configured else 'Mock Mode'}\n\n"
            f"Gemini AI: {'Configured' if settings.is_gemini_configured else 'Offline Fallback'}"
        )
        if st.button("Logout", use_container_width=True):
            set_current_student(None)
            st.rerun()

    nav = st.navigation(
        [
            st.Page(dashboard.render, title="Dashboard", url_path="dashboard", default=True),
            st.Page(review_queue.render, title="Review & Edit Drives", url_path="review"),
            st.Page(drive_tracker.render, title="Drive & Round Tracker", url_path="tracker"),
            st.Page(history.render, title="Placement History", url_path="history"),
            st.Page(performance.render, title="My Performance", url_path="performance"),
            st.Page(
                recommendations.render, title="AI Recommendations", url_path="recommendations"
            ),
            st.Page(study_plan.render, title="My Study Plan", url_path="study-plan"),
            st.Page(
                preparation_progress.render,
                title="Preparation Progress",
                url_path="progress",
            ),
            st.Page(notifications.render, title="Notifications", url_path="notifications"),
            st.Page(
                calendar_integration.render,
                title="Calendar Integration",
                url_path="calendar",
            ),
            st.Page(settings_page.render, title="Settings & Gmail", url_path="settings"),
        ]
    )
    nav.run()


if __name__ == "__main__":
    main()
