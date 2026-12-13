"""Page: Preparation Progress — study tasks, completed topics, and mock-test improvements."""

from datetime import UTC, datetime

import plotly.graph_objects as go
import streamlit as st

from src.db.models import PREP_CATEGORIES, TOPIC_STATUSES
from src.db.session import session_scope
from src.services.prep_progress_service import (
    PrepProgressError,
    PrepProgressService,
)
from src.ui.state import format_dt, get_current_student, get_session_factory

_FLASH_KEY = "prep_progress_flash"
_CONFIDENCE_OPTIONS: list[int | None] = [None, 1, 2, 3, 4, 5]


def _set_flash(level: str, message: str) -> None:
    st.session_state[_FLASH_KEY] = (level, message)


def _render_flash() -> None:
    flash = st.session_state.pop(_FLASH_KEY, None)
    if not flash:
        return
    level, message = flash
    if level == "success":
        st.success(message)
    elif level == "warning":
        st.warning(message)
    else:
        st.error(message)


def _confidence_label(val: int | None) -> str:
    return "Unrated" if val is None else f"{val}/5"


def _build_study_category_chart(data) -> go.Figure:
    cats = [c.category.upper() for c in data.study_progress.category_breakdown]
    fig = go.Figure()
    series = [
        ("Completed", [c.completed_tasks for c in data.study_progress.category_breakdown], "#10B981"),
        ("Pending", [c.pending_tasks for c in data.study_progress.category_breakdown], "#F59E0B"),
        ("Skipped", [c.skipped_tasks for c in data.study_progress.category_breakdown], "#9CA3AF"),
    ]
    for name, vals, color in series:
        fig.add_trace(go.Bar(name=name, x=cats, y=vals, marker_color=color))
    fig.update_layout(
        barmode="stack",
        title="Study Tasks by Category",
        yaxis_title="Tasks",
        margin={"l": 20, "r": 20, "t": 50, "b": 20},
        height=320,
    )
    return fig


def _build_topic_category_chart(data) -> go.Figure:
    cats = [c.category.upper() for c in data.topic_progress.category_breakdown]
    fig = go.Figure()
    series = [
        (
            "Completed",
            [c.completed_topics for c in data.topic_progress.category_breakdown],
            "#10B981",
        ),
        (
            "In Progress",
            [c.in_progress_topics for c in data.topic_progress.category_breakdown],
            "#3B82F6",
        ),
        (
            "Not Started",
            [c.not_started_topics for c in data.topic_progress.category_breakdown],
            "#9CA3AF",
        ),
    ]
    for name, vals, color in series:
        fig.add_trace(go.Bar(name=name, x=cats, y=vals, marker_color=color))
    fig.update_layout(
        barmode="stack",
        title="Preparation Topics by Category",
        yaxis_title="Topics",
        margin={"l": 20, "r": 20, "t": 50, "b": 20},
        height=320,
    )
    return fig


def _build_mock_trend_chart(data) -> go.Figure:
    points = data.mock_progress.chronological_points
    fig = go.Figure()
    x_labels = [
        f"{pt.taken_at.strftime('%Y-%m-%d')} ({pt.test_name[:18]})" for pt in points
    ]
    fig.add_trace(
        go.Scatter(
            x=x_labels,
            y=[pt.percentage for pt in points],
            mode="lines+markers",
            name="Score %",
            line={"color": "#4F46E5", "width": 2},
            marker={"size": 8},
            text=[f"{pt.category.upper()}: {pt.score}/{pt.max_score}" for pt in points],
            hovertemplate="%{x}<br>Score: %{y:.1f}%<br>%{text}<extra></extra>",
        )
    )
    fig.update_layout(
        title="Mock-Test Score Improvement Over Time",
        yaxis_title="Score (%)",
        yaxis={"range": [0, 105]},
        margin={"l": 20, "r": 20, "t": 50, "b": 20},
        height=340,
    )
    return fig


def _build_mock_category_chart(data) -> go.Figure:
    cats = [c.category.upper() for c in data.mock_progress.category_breakdown]
    fig = go.Figure()
    fig.add_trace(
        go.Bar(
            name="Average %",
            x=cats,
            y=[c.avg_percentage for c in data.mock_progress.category_breakdown],
            marker_color="#2563EB",
        )
    )
    fig.add_trace(
        go.Bar(
            name="Latest %",
            x=cats,
            y=[c.latest_percentage for c in data.mock_progress.category_breakdown],
            marker_color="#10B981",
        )
    )
    fig.add_trace(
        go.Bar(
            name="Best %",
            x=cats,
            y=[c.best_percentage for c in data.mock_progress.category_breakdown],
            marker_color="#7C3AED",
        )
    )
    fig.update_layout(
        barmode="group",
        title="Mock-Test Performance by Category",
        yaxis_title="Percentage (%)",
        yaxis={"range": [0, 105]},
        margin={"l": 20, "r": 20, "t": 50, "b": 20},
        height=340,
    )
    return fig


def render() -> None:
    """Render Preparation Progress page with task, topic, and mock-test tracking."""
    student = get_current_student()
    if not student:
        return

    factory = get_session_factory()
    today = datetime.now(UTC).date()

    st.title("Preparation Progress")
    st.caption(
        "Private preparation dashboard tracking your study-plan tasks, completed topics, "
        "and mock-test score progression over time."
    )
    _render_flash()

    with session_scope(factory) as session:
        data = PrepProgressService.compute_progress_summary(
            session, student_id=student.id, reference_date=today
        )

    sp = data.study_progress
    tp = data.topic_progress
    mp = data.mock_progress

    # --- Top Overview KPIs ---
    k1, k2, k3, k4 = st.columns(4)
    k1.metric(
        "Study Plan Completion",
        f"{sp.completion_pct:.1f}%" if sp.completion_pct is not None else "No tasks",
        delta=f"{sp.overdue_tasks} overdue" if sp.overdue_tasks > 0 else None,
        delta_color="inverse" if sp.overdue_tasks > 0 else "normal",
    )
    k2.metric(
        "Topics Completed",
        f"{tp.completed_topics}/{tp.total_topics}" if tp.total_topics > 0 else "0",
        delta=f"{tp.in_progress_topics} in progress" if tp.total_topics > 0 else None,
    )
    k3.metric(
        "Mock Test Avg",
        f"{mp.overall_avg_pct:.1f}%" if mp.overall_avg_pct is not None else "N/A",
        delta=f"{mp.total_tests} test(s)" if mp.total_tests > 0 else None,
    )
    if mp.improvement_delta_pct is not None:
        sign = "+" if mp.improvement_delta_pct > 0 else ""
        k4.metric(
            "First to Latest Change",
            f"{mp.latest_pct:.1f}%",
            delta=f"{sign}{mp.improvement_delta_pct:.1f}%",
        )
    else:
        k4.metric(
            "Topic Avg Confidence",
            f"{tp.avg_confidence:.1f}/5" if tp.avg_confidence is not None else "N/A",
        )

    tab_tasks, tab_topics, tab_mocks = st.tabs(
        ["Study Plan Tasks", "Topics Tracker", "Mock-Test Scores"]
    )

    # --- Tab 1: Study Plan Completion & Pending/Overdue Tasks ---
    with tab_tasks:
        st.subheader("Study-Plan Progress Summary")
        if sp.total_tasks == 0:
            st.info(
                "No study tasks recorded yet. Create an AI or manual schedule in **My Study Plan**."
            )
        else:
            st.progress(min(1.0, (sp.completion_pct or 0.0) / 100.0))
            st.caption(
                f"Active Plans: `{sp.active_plans}/{sp.total_plans}` | "
                f"Completed Tasks: `{sp.completed_tasks}/{sp.total_tasks}` | "
                f"Pending: `{sp.pending_tasks}` (`{sp.overdue_tasks}` overdue) | "
                f"Minutes Completed: `{sp.completed_minutes}/{sp.total_minutes}`"
            )
            if sp.category_breakdown:
                st.plotly_chart(_build_study_category_chart(data), width="stretch")

            if sp.pending_tasks_preview:
                st.markdown("**Pending & Overdue Tasks (Active Plans)**")
                for task in sp.pending_tasks_preview:
                    overdue_flag = "OVERDUE | " if task.is_overdue else ""
                    with st.container(border=True):
                        st.markdown(
                            f"**{task.title}** — `{task.category.upper()}` | "
                            f"{overdue_flag}Due `{task.scheduled_date.isoformat()}` | "
                            f"`{task.estimated_minutes} min` *(Plan: {task.plan_title})*"
                        )
            else:
                st.success("All active study-plan tasks are completed or resolved.")

    # --- Tab 2: Topic Mastery Tracker ---
    with tab_topics:
        st.subheader("Topic Mastery Tracker")
        with st.form("pp_add_topic_form"):
            t_col1, t_col2, t_col3, t_col4 = st.columns([3, 1, 1, 1])
            t_name = t_col1.text_input(
                "Topic Name",
                placeholder="e.g., Binary Trees & Graphs",
                key="pp_add_topic_name",
            )
            t_cat = t_col2.selectbox("Category", list(PREP_CATEGORIES), key="pp_add_topic_cat")
            t_status = t_col3.selectbox("Status", list(TOPIC_STATUSES), key="pp_add_topic_status")
            t_conf = t_col4.selectbox(
                "Confidence",
                _CONFIDENCE_OPTIONS,
                format_func=_confidence_label,
                key="pp_add_topic_conf",
            )
            add_topic_btn = st.form_submit_button("Add Topic", type="primary")

        if add_topic_btn:
            try:
                with session_scope(factory) as session:
                    created = PrepProgressService.add_topic(
                        session,
                        student_id=student.id,
                        topic_name=t_name,
                        category=t_cat,
                        status=t_status,
                        confidence_rating=t_conf,
                    )
                    created_name = created.topic_name
                _set_flash("success", f"Added preparation topic: {created_name}")
                st.rerun()
            except PrepProgressError as exc:
                st.error(str(exc))

        if not data.topics:
            st.info("No preparation topics added yet. Add a topic above to track mastery.")
        else:
            if tp.category_breakdown:
                st.plotly_chart(_build_topic_category_chart(data), width="stretch")

            for topic in data.topics:
                with st.container(border=True):
                    c_info, c_stat, c_conf, c_save, c_del = st.columns([3, 1.5, 1.2, 1, 1])
                    completed_note = (
                        f" | Completed: {format_dt(topic.completed_at)}"
                        if topic.completed_at
                        else ""
                    )
                    c_info.markdown(
                        f"**{topic.topic_name}** — `{topic.category.upper()}`{completed_note}"
                    )
                    status_idx = (
                        TOPIC_STATUSES.index(topic.status)
                        if topic.status in TOPIC_STATUSES
                        else 0
                    )
                    new_status = c_stat.selectbox(
                        "Status",
                        list(TOPIC_STATUSES),
                        index=status_idx,
                        key=f"pp_topic_status_{topic.id}",
                        label_visibility="collapsed",
                    )
                    conf_idx = (
                        _CONFIDENCE_OPTIONS.index(topic.confidence_rating)
                        if topic.confidence_rating in _CONFIDENCE_OPTIONS
                        else 0
                    )
                    new_conf = c_conf.selectbox(
                        "Confidence",
                        _CONFIDENCE_OPTIONS,
                        index=conf_idx,
                        format_func=_confidence_label,
                        key=f"pp_topic_conf_{topic.id}",
                        label_visibility="collapsed",
                    )
                    if c_save.button("Update", key=f"pp_topic_save_{topic.id}"):
                        try:
                            with session_scope(factory) as session:
                                PrepProgressService.update_topic(
                                    session,
                                    student_id=student.id,
                                    topic_id=topic.id,
                                    status=new_status,
                                    confidence_rating=new_conf,
                                )
                            _set_flash("success", f"Updated topic: {topic.topic_name}")
                            st.rerun()
                        except PrepProgressError as exc:
                            st.error(str(exc))
                    if c_del.button("Delete", key=f"pp_topic_del_{topic.id}"):
                        with session_scope(factory) as session:
                            PrepProgressService.delete_topic(
                                session, student_id=student.id, topic_id=topic.id
                            )
                        _set_flash("success", f"Deleted topic: {topic.topic_name}")
                        st.rerun()

    # --- Tab 3: Mock-Test Scores & Improvement Charts ---
    with tab_mocks:
        st.subheader("Mock-Test Score Logger & Progression")
        with st.form("pp_add_mock_form"):
            mc1, mc2, mc3, mc4, mc5 = st.columns([2.5, 1.2, 1, 1, 1.3])
            m_name = mc1.text_input(
                "Mock Test Name",
                placeholder="e.g., DSA Timed OA #2",
                key="pp_add_mock_name",
            )
            m_cat = mc2.selectbox("Category", list(PREP_CATEGORIES), key="pp_add_mock_cat")
            m_score = mc3.number_input(
                "Score", min_value=0.0, max_value=1000.0, value=0.0, step=1.0, key="pp_add_mock_score"
            )
            m_max = mc4.number_input(
                "Max Score",
                min_value=1.0,
                max_value=1000.0,
                value=100.0,
                step=1.0,
                key="pp_add_mock_max",
            )
            m_date = mc5.date_input("Date Taken", value=today, key="pp_add_mock_date")
            m_notes = st.text_input("Notes (optional)", key="pp_add_mock_notes")
            add_mock_btn = st.form_submit_button("Record Mock Test", type="primary")

        if add_mock_btn:
            try:
                with session_scope(factory) as session:
                    recorded = PrepProgressService.record_mock_test(
                        session,
                        student_id=student.id,
                        test_name=m_name,
                        category=m_cat,
                        score=float(m_score),
                        max_score=float(m_max),
                        taken_at=m_date,
                        notes=m_notes.strip() or None,
                    )
                    rec_label = f"{recorded.test_name} ({recorded.percentage:.1f}%)"
                _set_flash("success", f"Recorded mock test: {rec_label}")
                st.rerun()
            except PrepProgressError as exc:
                st.error(str(exc))

        if not mp.chronological_points:
            st.info(
                "No mock tests recorded yet. Record your practice scores above to view "
                "progression charts and update **My Performance**."
            )
        else:
            ch1, ch2 = st.columns(2)
            with ch1:
                if len(mp.chronological_points) >= 2:
                    st.plotly_chart(_build_mock_trend_chart(data), width="stretch")
                else:
                    st.info("Record at least 2 mock tests to visualize a chronological score trend.")
            with ch2:
                st.plotly_chart(_build_mock_category_chart(data), width="stretch")

            st.markdown("### Recorded Mock Tests")
            for mt in reversed(mp.chronological_points):
                with st.container(border=True):
                    r_col, del_col = st.columns([5, 1])
                    r_col.markdown(
                        f"**{mt.test_name}** — `{mt.category.upper()}` | "
                        f"Score: `{mt.score:g}/{mt.max_score:g}` (`{mt.percentage:.1f}%`) | "
                        f"Taken: `{mt.taken_at.strftime('%Y-%m-%d')}`"
                    )
                    if mt.notes:
                        r_col.caption(mt.notes)
                    if del_col.button("Delete", key=f"pp_mock_del_{mt.id}"):
                        with session_scope(factory) as session:
                            PrepProgressService.delete_mock_test(
                                session, student_id=student.id, mock_test_id=mt.id
                            )
                        _set_flash("success", f"Deleted mock test: {mt.test_name}")
                        st.rerun()

                    with st.expander("Edit Mock Test", expanded=False):
                        with st.form(f"pp_edit_mock_form_{mt.id}"):
                            ec1, ec2, ec3, ec4, ec5 = st.columns([2.5, 1.2, 1, 1, 1.3])
                            em_name = ec1.text_input(
                                "Test Name", value=mt.test_name, key=f"pp_em_name_{mt.id}"
                            )
                            cat_idx = (
                                PREP_CATEGORIES.index(mt.category)
                                if mt.category in PREP_CATEGORIES
                                else 0
                            )
                            em_cat = ec2.selectbox(
                                "Category",
                                list(PREP_CATEGORIES),
                                index=cat_idx,
                                key=f"pp_em_cat_{mt.id}",
                            )
                            em_score = ec3.number_input(
                                "Score",
                                min_value=0.0,
                                max_value=1000.0,
                                value=float(mt.score),
                                step=1.0,
                                key=f"pp_em_score_{mt.id}",
                            )
                            em_max = ec4.number_input(
                                "Max Score",
                                min_value=1.0,
                                max_value=1000.0,
                                value=float(mt.max_score),
                                step=1.0,
                                key=f"pp_em_max_{mt.id}",
                            )
                            em_date = ec5.date_input(
                                "Date", value=mt.taken_at.date(), key=f"pp_em_date_{mt.id}"
                            )
                            em_notes = st.text_input(
                                "Notes", value=mt.notes or "", key=f"pp_em_notes_{mt.id}"
                            )
                            save_mt = st.form_submit_button("Save Mock Test")

                        if save_mt:
                            try:
                                with session_scope(factory) as session:
                                    PrepProgressService.edit_mock_test(
                                        session,
                                        student_id=student.id,
                                        mock_test_id=mt.id,
                                        test_name=em_name,
                                        category=em_cat,
                                        score=float(em_score),
                                        max_score=float(em_max),
                                        taken_at=em_date,
                                        notes=em_notes.strip() or None,
                                    )
                                _set_flash("success", f"Updated mock test: {em_name.strip()}")
                                st.rerun()
                            except PrepProgressError as exc:
                                st.error(str(exc))
