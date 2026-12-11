"""Page 4: Completed placement history and round-by-round outcomes."""

import streamlit as st

from src.db.session import session_scope
from src.services.drive_service import DriveService
from src.ui.state import format_dt, get_current_student, get_session_factory


def render() -> None:
    student = get_current_student()
    if not student:
        st.warning("Please log in first.")
        return

    st.title("Placement History")
    factory = get_session_factory()

    with session_scope(factory) as session:
        history = DriveService.list_history_drives(session, student_id=student.id)

    if not history:
        st.info(
            "No completed drives in your history yet. Once you set a final outcome "
            "(selected, rejected, not_attended, or withdrawn) in the Drive Tracker, it appears here."
        )
        return

    selected_count = sum(1 for d in history if d.final_outcome == "selected")
    rejected_count = sum(1 for d in history if d.final_outcome == "rejected")
    attended_count = sum(1 for d in history if d.attendance_status == "attended")

    c1, c2, c3, c4 = st.columns(4)
    c1.metric("Completed Drives", len(history))
    c2.metric("Attended", attended_count)
    c3.metric("Selected", selected_count)
    c4.metric("Rejected", rejected_count)

    outcome_filter = st.selectbox(
        "Filter by Outcome",
        ["All", "selected", "rejected", "not_attended", "withdrawn"],
    )

    for drive in history:
        if outcome_filter != "All" and drive.final_outcome != outcome_filter:
            continue
        with st.expander(
            f"{drive.company_name} — {drive.job_role} | Outcome: {drive.final_outcome}",
            expanded=False,
        ):
            st.write(f"**Package:** {drive.package_details or 'Not specified'}")
            st.write(f"**Drive Date:** {format_dt(drive.drive_date)}")
            st.write(
                f"**Registration:** `{drive.registration_status}` | "
                f"**Attendance:** `{drive.attendance_status}`"
            )
            if drive.student_notes:
                st.write(f"**Notes:** {drive.student_notes}")
            if drive.rounds:
                st.markdown("**Round Outcomes:**")
                for rnd in drive.rounds:
                    remarks_part = f" — {rnd.remarks}" if rnd.remarks else ""
                    st.write(
                        f"- Round {rnd.round_order} ({rnd.round_name}): "
                        f"`{rnd.result_status}`{remarks_part}"
                    )
            if st.button("Reopen to Active Dashboard", key=f"reopen_{drive.id}"):
                with session_scope(factory) as session:
                    DriveService.update_participation(
                        session,
                        student_id=student.id,
                        drive_id=drive.id,
                        registration_status=drive.registration_status,
                        attendance_status=drive.attendance_status,
                        final_outcome="ongoing",
                        is_archived=False,
                    )
                st.rerun()
