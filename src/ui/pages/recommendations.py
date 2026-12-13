"""Page: AI Recommendations — snapshot-cached, evidence-grounded preparation guidance."""

import streamlit as st

from src.core.config import get_settings
from src.db.session import session_scope
from src.services.gemini_service import (
    AIExtractionError,
    GeminiPlacementService,
    QuotaExhaustedError,
)
from src.services.recommendation_service import (
    RecommendationError,
    RecommendationService,
)
from src.ui.state import format_dt, get_current_student, get_session_factory


def render() -> None:
    """Render Personalized AI Recommendations grounded strictly in measured DB records."""
    student = get_current_student()
    if not student:
        return

    settings = get_settings()
    factory = get_session_factory()

    st.title("AI Recommendations")
    st.caption(
        "Personalized topic, aptitude, coding, and interview guidance. All evidence shown is "
        "verified against your actual database records and separated from AI commentary."
    )

    with session_scope(factory) as session:
        report, upcoming_drives, _snapshot_input, cache_key = (
            RecommendationService.build_context_and_hash(session, student_id=student.id)
        )
        cached_rec = RecommendationService.get_cached_recommendations(
            session, student_id=student.id, cache_key=cache_key
        )
        upcoming_rows = [
            {
                "id": d.id,
                "company_name": d.company_name,
                "job_role": d.job_role,
                "drive_date": d.drive_date.isoformat() if d.drive_date else "TBA",
            }
            for d in upcoming_drives
        ]

    # --- Section 1: Measured DB Context ---
    st.subheader("1. Measured Context Summary")
    decided_count = sum(s.cleared + s.failed for s in report.round_type_stats)
    mock_count = sum(m.attempt_count for m in report.mock_category_stats)
    weak_count = sum(1 for f in report.findings if f.status == "weakness")

    c1, c2, c3, c4 = st.columns(4)
    c1.metric("Upcoming Drives", len(upcoming_rows))
    c2.metric("Decided Rounds", decided_count)
    c3.metric("Mock Tests", mock_count)
    c4.metric("Weakness Signals", weak_count)

    if report.findings:
        with st.expander("Measured Strengths & Weaknesses Used as Input", expanded=False):
            for finding in report.findings:
                st.write(
                    f"- **{finding.category.upper()}** ({finding.source}, `{finding.status}`): "
                    f"{finding.evidence}"
                )

    if upcoming_rows:
        with st.expander("Upcoming Ongoing Drives Used as Input", expanded=False):
            for row in upcoming_rows:
                st.write(
                    f"- **{row['company_name']}** — {row['job_role']} "
                    f"(Drive Date: `{row['drive_date']}`)"
                )

    st.divider()

    # --- Section 2: User-Triggered AI Recommendations ---
    st.subheader("2. Personalized AI Preparation Guidance")
    st.caption(
        "Requests run only when you click Generate/Refresh and are cached by student data "
        "snapshot hash to protect Gemini free-tier quota."
    )

    can_generate = bool(upcoming_rows) or report.has_decided_rounds or report.has_mock_tests
    if not can_generate:
        st.info(
            "Insufficient data: add at least one upcoming placement drive or record round / "
            "mock-test outcomes before generating personalized recommendations."
        )
        return

    btn_col1, btn_col2 = st.columns([2, 2])
    trigger_generate = btn_col1.button(
        "Generate AI Recommendations"
        if cached_rec is None
        else "Load / Refresh AI Recommendations",
        type="primary",
        disabled=not settings.is_gemini_configured,
        key="rec_ai_gen_btn",
    )
    force_refresh = btn_col2.checkbox(
        "Force fresh Gemini call (bypass cache)",
        value=False,
        disabled=cached_rec is None or not settings.is_gemini_configured,
        key="rec_ai_force_refresh",
    )

    if not settings.is_gemini_configured:
        st.warning("Configure `GEMINI_API_KEY` in `.env` to enable AI recommendations.")

    if trigger_generate:
        try:
            gemini_svc = GeminiPlacementService(
                api_key=settings.gemini_api_key,
                model=settings.gemini_model,
                request_delay_seconds=settings.gemini_request_delay_seconds,
            )
            with session_scope(factory) as session:
                payload, model_used, created_at, from_cache = (
                    RecommendationService.generate_recommendations(
                        session,
                        student_id=student.id,
                        gemini_service=gemini_svc,
                        force_refresh=force_refresh,
                    )
                )
            cached_rec = (payload, model_used, created_at)
            st.success(
                "Loaded cached AI recommendations for current data snapshot."
                if from_cache
                else f"Generated fresh AI recommendations using `{model_used}`."
            )
        except QuotaExhaustedError as exc:
            st.warning(f"Gemini free-tier quota reached: {exc}")
        except (AIExtractionError, RecommendationError) as exc:
            st.error(str(exc))

    if cached_rec is None:
        st.info("Click **Generate AI Recommendations** above when you are ready.")
        return

    payload, model_used, created_at = cached_rec
    st.caption(
        f"AI-Generated Output | Model: `{model_used}` | Generated: {format_dt(created_at)}"
    )
    with st.container(border=True):
        st.markdown(f"**Overall Preparation Focus:** {payload.overall_focus_summary}")
        st.info(f"Data Basis & Limitations: {payload.data_limitations_note}")

    st.markdown("### Prioritized Focus Areas & Verified Evidence")
    if not payload.skill_gaps:
        st.info("No specific skill gaps returned.")
    else:
        for gap in payload.skill_gaps:
            with st.container(border=True):
                st.markdown(f"**{gap.area}** — Priority: `{gap.priority.upper()}`")
                st.markdown(f"**Verified Database Evidence:** {gap.verified_evidence}")

    st.markdown("### Recommended Subjects & Topics")
    if not payload.recommended_topics:
        st.info("No topic recommendations returned.")
    else:
        for topic in payload.recommended_topics:
            with st.container(border=True):
                drives_str = (
                    ", ".join(topic.target_drives)
                    if topic.target_drives
                    else "General Placement Readiness"
                )
                st.markdown(
                    f"**{topic.topic}** — `{topic.category.upper()}` | "
                    f"Priority: `{topic.priority.upper()}`"
                )
                st.caption(f"Target Drives: {drives_str}")
                st.write(topic.why_recommended)

    st.markdown("### Suggested Practice Activities")
    if not payload.practice_actions:
        st.info("No practice actions returned.")
    else:
        for action in payload.practice_actions:
            with st.container(border=True):
                st.markdown(
                    f"**{action.activity}** — `{action.category.upper()}` | "
                    f"Suggested: `{action.suggested_minutes} min`"
                )
                st.write(action.why_recommended)
