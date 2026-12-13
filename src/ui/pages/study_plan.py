"""Page: My Study Plan — AI-generated and manual editable daily/weekly study schedules."""

from datetime import UTC, datetime, timedelta

import streamlit as st

from src.core.config import get_settings
from src.db.models import PLAN_SCOPES, PREP_CATEGORIES, TASK_STATUSES
from src.db.session import session_scope
from src.services.drive_service import DriveService
from src.services.gemini_service import (
    AIExtractionError,
    GeminiPlacementService,
    QuotaExhaustedError,
)
from src.services.study_plan_service import (
    DAILY_HOURS_STEP,
    MAX_DAILY_HOURS,
    MAX_MANUAL_TASK_MINUTES,
    MIN_DAILY_HOURS,
    MIN_MANUAL_TASK_MINUTES,
    StudyPlanError,
    StudyPlanService,
)
from src.ui.state import get_current_student, get_session_factory

_FLASH_KEY = "study_plan_flash"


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


def render() -> None:
    """Render AI-generated and manual study plans with task management controls."""
    student = get_current_student()
    if not student:
        return

    settings = get_settings()
    factory = get_session_factory()
    today = datetime.now(UTC).date()

    st.title("My Study Plan")
    st.caption(
        "Create realistic daily or weekly study plans linked to your upcoming drives. "
        "AI-generated plans and manual edits are clearly distinguished."
    )
    _render_flash()

    with session_scope(factory) as session:
        plans = StudyPlanService.list_plans(session, student_id=student.id, active_only=False)
        upcoming_drives = DriveService.list_dashboard_drives(session, student_id=student.id)
        drive_options: dict[int | None, str] = {None: "None (General Preparation)"}
        for drive in upcoming_drives:
            drive_options[drive.id] = f"{drive.company_name} — {drive.job_role}"

        plan_views: list[dict] = []
        for plan in plans:
            summary = StudyPlanService.compute_plan_summary(plan, reference_date=today)
            sorted_tasks = sorted(plan.tasks, key=lambda t: (t.scheduled_date, t.id))
            task_rows = [
                {
                    "id": t.id,
                    "title": t.title,
                    "category": t.category,
                    "scheduled_date": t.scheduled_date,
                    "estimated_minutes": t.estimated_minutes,
                    "status": t.status,
                    "is_custom_edited": t.is_custom_edited,
                    "drive_id": t.drive_id,
                    "drive_label": drive_options.get(t.drive_id) if t.drive_id else None,
                    "notes": t.notes or "",
                }
                for t in sorted_tasks
            ]
            plan_views.append(
                {
                    "id": plan.id,
                    "title": plan.title,
                    "plan_scope": plan.plan_scope,
                    "start_date": plan.start_date,
                    "end_date": plan.end_date,
                    "target_focus": plan.target_focus or "",
                    "is_active": plan.is_active,
                    "generation_source": plan.generation_source,
                    "is_customized": plan.is_customized,
                    "summary": summary,
                    "tasks": task_rows,
                }
            )

    # --- Plan Creation Tabs ---
    tab_ai, tab_manual = st.tabs(["Generate AI Study Plan", "Create Manual Study Plan"])

    with tab_ai:
        if not settings.is_gemini_configured:
            st.warning(
                "Configure `GEMINI_API_KEY` in `.env` to generate AI study plans, "
                "or create a manual plan in the adjacent tab."
            )
        with st.form("ai_study_plan_form"):
            c1, c2, c3 = st.columns(3)
            ai_scope = c1.selectbox("Schedule Scope", list(PLAN_SCOPES), key="sp_ai_scope")
            ai_start = c2.date_input("Start Date", value=today, key="sp_ai_start")
            ai_hours = c3.slider(
                "Daily Budget (hours)",
                min_value=MIN_DAILY_HOURS,
                max_value=MAX_DAILY_HOURS,
                value=2.0,
                step=DAILY_HOURS_STEP,
                key="sp_ai_hours",
            )
            ai_focus = st.text_input(
                "Custom Focus (optional)",
                placeholder="e.g., Arrays & SQL for upcoming Acme drive",
                key="sp_ai_focus",
            )
            submitted_ai = st.form_submit_button(
                "Generate AI Study Plan",
                type="primary",
                disabled=not settings.is_gemini_configured,
            )

        if submitted_ai:
            try:
                gemini_svc = GeminiPlacementService(
                    api_key=settings.gemini_api_key,
                    model=settings.gemini_model,
                    request_delay_seconds=settings.gemini_request_delay_seconds,
                )
                with session_scope(factory) as session:
                    created_plan = StudyPlanService.generate_ai_study_plan(
                        session,
                        student_id=student.id,
                        gemini_service=gemini_svc,
                        plan_scope=ai_scope,
                        start_date=ai_start,
                        daily_hours_budget=ai_hours,
                        custom_focus=ai_focus.strip() or None,
                    )
                    plan_title = created_plan.title
                _set_flash("success", f"Created AI study plan: {plan_title}")
                st.rerun()
            except QuotaExhaustedError as exc:
                st.warning(f"Gemini free-tier quota reached: {exc}")
            except (AIExtractionError, StudyPlanError) as exc:
                st.error(str(exc))

    with tab_manual:
        with st.form("manual_study_plan_form"):
            m_title = st.text_input(
                "Plan Title",
                placeholder="Week 1 DSA & Core CS Revision",
                key="sp_man_title",
            )
            c1, c2, c3 = st.columns(3)
            m_scope = c1.selectbox("Schedule Scope", list(PLAN_SCOPES), key="sp_man_scope")
            m_start = c2.date_input("Start Date", value=today, key="sp_man_start")
            default_end = today if m_scope == "daily" else today + timedelta(days=6)
            m_end = c3.date_input("End Date", value=default_end, key="sp_man_end")
            m_focus = st.text_input(
                "Target Focus (optional)",
                placeholder="e.g., Aptitude speed + Graph algorithms",
                key="sp_man_focus",
            )
            submitted_manual = st.form_submit_button("Create Manual Plan")

        if submitted_manual:
            try:
                with session_scope(factory) as session:
                    created_plan = StudyPlanService.create_manual_study_plan(
                        session,
                        student_id=student.id,
                        title=m_title,
                        plan_scope=m_scope,
                        start_date=m_start,
                        end_date=m_end,
                        target_focus=m_focus.strip() or None,
                    )
                    plan_title = created_plan.title
                _set_flash("success", f"Created manual study plan: {plan_title}")
                st.rerun()
            except StudyPlanError as exc:
                st.error(str(exc))

    st.divider()

    # --- Existing Study Plans ---
    show_archived = st.checkbox("Show archived plans", value=False, key="sp_show_archived")
    visible_plans = [p for p in plan_views if show_archived or p["is_active"]]

    if not visible_plans:
        st.info("No study plans to display yet. Generate an AI plan or create a manual plan above.")
        return

    drive_ids = list(drive_options.keys())

    for plan in visible_plans:
        summary = plan["summary"]
        status_tag = "Active" if plan["is_active"] else "Archived"
        with st.container(border=True):
            h1, h2 = st.columns([4, 1])
            h1.subheader(plan["title"])
            h1.caption(
                f"Source: `{summary.provenance_label}` | Scope: `{plan['plan_scope'].upper()}` | "
                f"Window: `{plan['start_date'].isoformat()}` to `{plan['end_date'].isoformat()}` | "
                f"Status: `{status_tag}`"
            )
            if plan["target_focus"]:
                h1.write(f"**Focus:** {plan['target_focus']}")

            toggle_label = "Archive Plan" if plan["is_active"] else "Activate Plan"
            if h2.button(toggle_label, key=f"sp_toggle_{plan['id']}"):
                with session_scope(factory) as session:
                    StudyPlanService.set_plan_active(
                        session,
                        student_id=student.id,
                        plan_id=plan["id"],
                        is_active=not plan["is_active"],
                    )
                _set_flash(
                    "success",
                    f"{'Archived' if plan['is_active'] else 'Activated'} plan: {plan['title']}",
                )
                st.rerun()

            m1, m2, m3, m4 = st.columns(4)
            m1.metric("Completion", f"{summary.completion_pct:.0f}%")
            m2.metric("Tasks Done", f"{summary.completed_tasks}/{summary.total_tasks}")
            m3.metric("Overdue Pending", summary.overdue_tasks)
            m4.metric("Minutes Done", f"{summary.completed_minutes}/{summary.total_minutes}")
            st.progress(min(1.0, summary.completion_pct / 100.0))

            # --- Task List ---
            if not plan["tasks"]:
                st.info("No tasks in this plan yet. Use **Add Task** below.")
            for task in plan["tasks"]:
                is_overdue = (
                    task["status"] == "pending" and task["scheduled_date"] < today
                )
                overdue_badge = " | OVERDUE" if is_overdue else ""
                edited_badge = " | Custom Edited" if task["is_custom_edited"] else ""
                drive_text = f" | Drive: {task['drive_label']}" if task["drive_label"] else ""

                with st.container(border=True):
                    t_col, a1, a2, a3 = st.columns([4, 1, 1, 1])
                    t_col.markdown(
                        f"**{task['title']}** — `{task['category'].upper()}` | "
                        f"`{task['scheduled_date'].isoformat()}` | "
                        f"`{task['estimated_minutes']} min` | "
                        f"Status: `{task['status']}`{overdue_badge}{edited_badge}"
                    )
                    if drive_text or task["notes"]:
                        t_col.caption(
                            f"{drive_text.lstrip(' |')}"
                            + (f" — {task['notes']}" if task["notes"] else "")
                        )

                    if task["status"] != "completed":
                        if a1.button("Complete", key=f"sp_done_{task['id']}"):
                            with session_scope(factory) as session:
                                StudyPlanService.set_task_status(
                                    session,
                                    student_id=student.id,
                                    task_id=task["id"],
                                    status="completed",
                                )
                            _set_flash("success", f"Completed task: {task['title']}")
                            st.rerun()
                    else:
                        if a1.button("Reopen", key=f"sp_reopen_{task['id']}"):
                            with session_scope(factory) as session:
                                StudyPlanService.set_task_status(
                                    session,
                                    student_id=student.id,
                                    task_id=task["id"],
                                    status="pending",
                                )
                            _set_flash("success", f"Reopened task: {task['title']}")
                            st.rerun()

                    if a2.button("+1 Day", key=f"sp_postpone_{task['id']}"):
                        with session_scope(factory) as session:
                            StudyPlanService.postpone_task(
                                session,
                                student_id=student.id,
                                task_id=task["id"],
                                days=1,
                            )
                        _set_flash("success", f"Postponed task by 1 day: {task['title']}")
                        st.rerun()

                    if a3.button("Delete", key=f"sp_del_{task['id']}"):
                        with session_scope(factory) as session:
                            StudyPlanService.delete_task(
                                session,
                                student_id=student.id,
                                task_id=task["id"],
                            )
                        _set_flash("success", f"Deleted task: {task['title']}")
                        st.rerun()

                    with st.expander("Edit Task", expanded=False):
                        with st.form(f"sp_edit_task_form_{task['id']}"):
                            e_title = st.text_input(
                                "Task Title", value=task["title"], key=f"sp_et_title_{task['id']}"
                            )
                            ec1, ec2, ec3 = st.columns(3)
                            cat_idx = (
                                PREP_CATEGORIES.index(task["category"])
                                if task["category"] in PREP_CATEGORIES
                                else 0
                            )
                            e_cat = ec1.selectbox(
                                "Category",
                                list(PREP_CATEGORIES),
                                index=cat_idx,
                                key=f"sp_et_cat_{task['id']}",
                            )
                            e_date = ec2.date_input(
                                "Scheduled Date",
                                value=task["scheduled_date"],
                                key=f"sp_et_date_{task['id']}",
                            )
                            e_mins = ec3.number_input(
                                "Minutes",
                                min_value=MIN_MANUAL_TASK_MINUTES,
                                max_value=MAX_MANUAL_TASK_MINUTES,
                                value=int(task["estimated_minutes"]),
                                step=15,
                                key=f"sp_et_mins_{task['id']}",
                            )
                            ec4, ec5 = st.columns(2)
                            drv_idx = (
                                drive_ids.index(task["drive_id"])
                                if task["drive_id"] in drive_ids
                                else 0
                            )
                            e_drive_id = ec4.selectbox(
                                "Linked Drive",
                                drive_ids,
                                index=drv_idx,
                                format_func=lambda did: drive_options.get(did, "None"),
                                key=f"sp_et_drv_{task['id']}",
                            )
                            st_idx = (
                                TASK_STATUSES.index(task["status"])
                                if task["status"] in TASK_STATUSES
                                else 0
                            )
                            e_status = ec5.selectbox(
                                "Status",
                                list(TASK_STATUSES),
                                index=st_idx,
                                key=f"sp_et_status_{task['id']}",
                            )
                            e_notes = st.text_input(
                                "Notes", value=task["notes"], key=f"sp_et_notes_{task['id']}"
                            )
                            save_edit = st.form_submit_button("Save Task Changes")

                        if save_edit:
                            try:
                                with session_scope(factory) as session:
                                    StudyPlanService.edit_task(
                                        session,
                                        student_id=student.id,
                                        task_id=task["id"],
                                        title=e_title,
                                        category=e_cat,
                                        scheduled_date=e_date,
                                        estimated_minutes=int(e_mins),
                                        drive_id=e_drive_id,
                                        notes=e_notes.strip() or None,
                                    )
                                    if e_status != task["status"]:
                                        StudyPlanService.set_task_status(
                                            session,
                                            student_id=student.id,
                                            task_id=task["id"],
                                            status=e_status,
                                        )
                                _set_flash("success", f"Updated task: {e_title.strip()}")
                                st.rerun()
                            except StudyPlanError as exc:
                                st.error(str(exc))

            # --- Add Custom Task ---
            with st.expander("Add Task to Plan", expanded=False):
                with st.form(f"sp_add_task_form_{plan['id']}"):
                    n_title = st.text_input(
                        "New Task Title",
                        placeholder="Solve 5 DP medium problems",
                        key=f"sp_nt_title_{plan['id']}",
                    )
                    nc1, nc2, nc3 = st.columns(3)
                    n_cat = nc1.selectbox(
                        "Category", list(PREP_CATEGORIES), key=f"sp_nt_cat_{plan['id']}"
                    )
                    n_date = nc2.date_input(
                        "Scheduled Date",
                        value=max(today, plan["start_date"]),
                        key=f"sp_nt_date_{plan['id']}",
                    )
                    n_mins = nc3.number_input(
                        "Minutes",
                        min_value=MIN_MANUAL_TASK_MINUTES,
                        max_value=MAX_MANUAL_TASK_MINUTES,
                        value=45,
                        step=15,
                        key=f"sp_nt_mins_{plan['id']}",
                    )
                    n_drive_id = st.selectbox(
                        "Linked Drive",
                        drive_ids,
                        format_func=lambda did: drive_options.get(did, "None"),
                        key=f"sp_nt_drv_{plan['id']}",
                    )
                    n_notes = st.text_input(
                        "Notes (optional)", key=f"sp_nt_notes_{plan['id']}"
                    )
                    submitted_add = st.form_submit_button("Add Task")

                if submitted_add:
                    try:
                        with session_scope(factory) as session:
                            StudyPlanService.add_task(
                                session,
                                student_id=student.id,
                                plan_id=plan["id"],
                                title=n_title,
                                category=n_cat,
                                scheduled_date=n_date,
                                estimated_minutes=int(n_mins),
                                drive_id=n_drive_id,
                                notes=n_notes.strip() or None,
                            )
                        _set_flash("success", f"Added task: {n_title.strip()}")
                        st.rerun()
                    except StudyPlanError as exc:
                        st.error(str(exc))
