"""Page: My Performance — measured placement analytics, Plotly charts, and AI interpretation."""

import plotly.graph_objects as go
import streamlit as st

from src.core.config import get_settings
from src.db.session import session_scope
from src.services.analytics_service import AnalyticsError, AnalyticsService
from src.services.gemini_service import (
    AIExtractionError,
    GeminiPlacementService,
    QuotaExhaustedError,
)
from src.ui.state import format_dt, get_current_student, get_session_factory


def _build_participation_chart(report) -> go.Figure:
    p = report.participation
    labels = [
        "Total Drives",
        "Registered",
        "Attended",
        "Selected",
        "Rejected",
        "Ongoing",
        "Opted Out / Missed",
    ]
    values = [
        p.total_drives,
        p.registered_count,
        p.attended_count,
        p.selected_count,
        p.rejected_count,
        p.ongoing_count,
        p.opted_out_count + p.not_attended_count,
    ]
    colors = ["#4F46E5", "#2563EB", "#0EA5E9", "#10B981", "#EF4444", "#F59E0B", "#6B7280"]
    fig = go.Figure(
        data=[
            go.Bar(
                x=labels,
                y=values,
                marker_color=colors,
                text=values,
                textposition="auto",
            )
        ]
    )
    fig.update_layout(
        title="Drive Participation & Outcome Counts (Measured)",
        yaxis_title="Drives",
        margin={"l": 20, "r": 20, "t": 50, "b": 20},
        height=340,
    )
    return fig


def _build_round_breakdown_chart(report) -> go.Figure:
    categories = [s.round_type.upper() for s in report.round_type_stats]
    fig = go.Figure()
    series = [
        ("Cleared", [s.cleared for s in report.round_type_stats], "#10B981"),
        ("Failed", [s.failed for s in report.round_type_stats], "#EF4444"),
        ("Pending", [s.pending for s in report.round_type_stats], "#F59E0B"),
        ("Not Attended", [s.not_attended for s in report.round_type_stats], "#9CA3AF"),
    ]
    for name, vals, color in series:
        fig.add_trace(go.Bar(name=name, x=categories, y=vals, marker_color=color))
    fig.update_layout(
        barmode="stack",
        title="Round-Wise Outcomes by Category (Measured)",
        yaxis_title="Rounds",
        margin={"l": 20, "r": 20, "t": 50, "b": 20},
        height=340,
    )
    return fig


def _build_pass_rate_chart(report) -> go.Figure | None:
    decided = [s for s in report.round_type_stats if s.pass_rate_pct is not None]
    if not decided:
        return None
    cats = [s.round_type.upper() for s in decided]
    rates = [s.pass_rate_pct for s in decided]
    hover = [f"{s.cleared}/{s.decided_count} decided rounds cleared" for s in decided]
    fig = go.Figure(
        data=[
            go.Bar(
                x=cats,
                y=rates,
                text=[f"{r:.1f}%" for r in rates],
                textposition="auto",
                hovertext=hover,
                marker_color="#2563EB",
            )
        ]
    )
    fig.update_layout(
        title="Success Rate by Round Type (Cleared / Decided)",
        yaxis_title="Pass Rate (%)",
        yaxis_range=[0, 105],
        margin={"l": 20, "r": 20, "t": 50, "b": 20},
        height=340,
    )
    return fig


def _build_trend_chart(report) -> go.Figure | None:
    if not report.round_trends and not report.mock_trends:
        return None
    fig = go.Figure()
    if report.round_trends:
        fig.add_trace(
            go.Scatter(
                x=[pt.timestamp for pt in report.round_trends],
                y=[pt.cumulative_pass_rate_pct for pt in report.round_trends],
                mode="lines+markers",
                name="Cumulative Round Pass Rate (%)",
                text=[
                    f"{pt.company_name} — {pt.round_name} ({pt.result_status})"
                    for pt in report.round_trends
                ],
                hovertemplate="%{text}<br>Cumulative Pass Rate: %{y:.1f}%<extra></extra>",
                line={"color": "#10B981", "width": 2},
            )
        )
    if report.mock_trends:
        fig.add_trace(
            go.Scatter(
                x=[pt.taken_at for pt in report.mock_trends],
                y=[pt.percentage for pt in report.mock_trends],
                mode="lines+markers",
                name="Mock Test Score (%)",
                text=[
                    f"{pt.test_name} ({pt.category}: {pt.score}/{pt.max_score})"
                    for pt in report.mock_trends
                ],
                hovertemplate="%{text}<br>Score: %{y:.1f}%<extra></extra>",
                line={"color": "#6366F1", "width": 2, "dash": "dot"},
            )
        )
    fig.update_layout(
        title="Performance Trend Over Time (Measured)",
        yaxis_title="Percentage (%)",
        yaxis_range=[0, 105],
        margin={"l": 20, "r": 20, "t": 50, "b": 20},
        height=360,
    )
    return fig


def render() -> None:
    student = get_current_student()
    if not student:
        st.warning("Please log in to view your performance analytics.")
        return

    st.title("My Performance")
    st.caption(
        "Measured statistics below are calculated strictly from your recorded placement "
        "drives, round results, and mock-test scores."
    )

    settings = get_settings()
    factory = get_session_factory()

    with session_scope(factory) as session:
        report = AnalyticsService.compute_performance_report(session, student_id=student.id)
        cached_ai = AnalyticsService.get_cached_ai_interpretation(
            session, student_id=student.id, snapshot_hash=report.snapshot_hash
        )

    # --- Section 1: Measured Performance Metrics ---
    st.subheader("1. Measured Performance Statistics")
    if not report.has_any_drives and not report.has_mock_tests:
        st.info(
            "No placement drives, round results, or mock tests are recorded for your account yet. "
            "Sync placement emails or add drives and record round outcomes in **Drive & Round Tracker** "
            "to populate your analytics."
        )
        return

    p = report.participation
    decided_total = (
        report.overall_round_counts["cleared"] + report.overall_round_counts["failed"]
    )
    k1, k2, k3, k4, k5 = st.columns(5)
    k1.metric("Tracked Drives", p.total_drives)
    k2.metric("Registered / Attended", f"{p.registered_count} / {p.attended_count}")
    k3.metric("Decided Rounds", decided_total)
    k4.metric(
        "Round Pass Rate",
        f"{report.overall_round_pass_rate_pct:.1f}%"
        if report.overall_round_pass_rate_pct is not None
        else "N/A",
    )
    k5.metric(
        "Mock Test Avg",
        f"{report.mock_avg_percentage:.1f}%"
        if report.mock_avg_percentage is not None
        else "N/A",
    )

    c_left, c_right = st.columns(2)
    with c_left:
        st.plotly_chart(_build_participation_chart(report), width="stretch")
    with c_right:
        if report.round_type_stats:
            st.plotly_chart(_build_round_breakdown_chart(report), width="stretch")
        else:
            st.info(
                "No selection rounds recorded yet. Add rounds in **Review & Edit Drives** and "
                "update outcomes in **Drive & Round Tracker**."
            )

    pass_rate_fig = _build_pass_rate_chart(report)
    trend_fig = _build_trend_chart(report)
    if pass_rate_fig or trend_fig:
        t_left, t_right = st.columns(2)
        with t_left:
            if pass_rate_fig:
                st.plotly_chart(pass_rate_fig, width="stretch")
            else:
                st.info("No cleared or failed rounds recorded yet to calculate pass rates.")
        with t_right:
            if trend_fig:
                st.plotly_chart(trend_fig, width="stretch")
            else:
                st.info("Insufficient chronological results to plot a trend.")
    elif not report.has_decided_rounds and not report.has_mock_tests:
        st.info(
            "All recorded rounds are currently pending or unattempted. Record `cleared` or "
            "`failed` outcomes in **Drive & Round Tracker** to view success rates and trends."
        )

    # --- Measured Strengths & Weaknesses ---
    st.subheader("2. Measured Strengths & Weaknesses")
    if not report.findings:
        st.info("Insufficient round or mock-test data to classify strengths or weaknesses yet.")
    else:
        badge_map = {
            "strength": "Strength",
            "weakness": "Needs Focus",
            "neutral": "Moderate",
            "insufficient_data": "Insufficient Data",
        }
        for finding in report.findings:
            label = badge_map.get(finding.status, finding.status)
            src = "Rounds" if finding.source == "rounds" else "Mock Tests"
            with st.container(border=True):
                st.markdown(f"**{finding.category.upper()}** ({src}) — `{label}`")
                st.write(finding.evidence)

    st.divider()

    # --- Section 2: Optional AI-Generated Interpretation (Strictly Separated) ---
    st.subheader("3. AI Performance Interpretation (Advisory)")
    st.caption(
        "AI-generated commentary below is strictly separated from your measured statistics above. "
        "Results are cached by data snapshot to protect Gemini free-tier quota."
    )

    can_run_ai = report.has_decided_rounds or report.has_mock_tests
    if not can_run_ai:
        st.info(
            "AI interpretation is disabled until at least one decided placement round "
            "(`cleared`/`failed`) or mock-test score is recorded."
        )
        return

    btn_col1, btn_col2 = st.columns([2, 2])
    trigger_generate = btn_col1.button(
        "Generate AI Interpretation" if cached_ai is None else "Load / Refresh AI Interpretation",
        type="primary",
        disabled=not settings.is_gemini_configured,
        key="perf_ai_gen_btn",
    )
    force_refresh = btn_col2.checkbox(
        "Force fresh Gemini call (bypass cache)",
        value=False,
        disabled=cached_ai is None or not settings.is_gemini_configured,
        key="perf_ai_force_refresh",
    )

    if not settings.is_gemini_configured:
        st.warning("Configure `GEMINI_API_KEY` in `.env` to enable optional AI interpretations.")

    if trigger_generate:
        try:
            gemini_svc = GeminiPlacementService(
                api_key=settings.gemini_api_key,
                model=settings.gemini_model,
                request_delay_seconds=settings.gemini_request_delay_seconds,
            )
            with session_scope(factory) as session:
                interp, model_used, created_at, from_cache = (
                    AnalyticsService.generate_ai_interpretation(
                        session,
                        student_id=student.id,
                        report=report,
                        gemini_service=gemini_svc,
                        force_refresh=force_refresh,
                    )
                )
            cached_ai = (interp, model_used, created_at)
            st.success(
                "Loaded cached AI interpretation."
                if from_cache
                else f"Generated fresh AI interpretation using `{model_used}`."
            )
        except QuotaExhaustedError as exc:
            st.warning(f"Gemini free-tier quota reached: {exc}")
        except (AIExtractionError, AnalyticsError) as exc:
            st.error(str(exc))

    if cached_ai is not None:
        interp, model_used, created_at = cached_ai
        with st.container(border=True):
            st.caption(
                f"AI-Generated Output | Model: `{model_used}` | Generated: {format_dt(created_at)}"
            )
            st.markdown(f"**Summary:** {interp.summary}")
            if interp.observed_patterns:
                st.markdown("**Observed Patterns:**")
                for pat in interp.observed_patterns:
                    st.write(f"- {pat}")
            if interp.data_gaps:
                st.markdown("**Data Gaps:**")
                for gap in interp.data_gaps:
                    st.write(f"- {gap}")
            st.info(f"Note: {interp.caution_note}")
