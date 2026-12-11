"""Page 3: Registration, attendance, and manual round-wise result tracking."""

import streamlit as st

from src.db.models import (
    ATTENDANCE_STATUSES,
    FINAL_OUTCOMES,
    REGISTRATION_STATUSES,
    ROUND_RESULT_STATUSES,
)
from src.db.session import session_scope
from src.services.drive_service import DriveService, DriveServiceError
from src.ui.state import format_dt, get_current_student, get_session_factory


def render() -> None:
    student = get_current_student()
    if not student:
        st.warning("Please log in first.")
        return

    st.title("Drive & Round Tracker")
    factory = get_session_factory()

    with session_scope(factory) as session:
        drives = DriveService.list_dashboard_drives(session, student_id=student.id)

    if not drives:
        st.info("No active ongoing drives to track right now.")
        return

    drive_labels = {
        f"{d.company_name} — {d.job_role} ({d.registration_status})": d.id for d in drives
    }
    selected_label = st.selectbox("Select Drive", list(drive_labels.keys()))
    selected_id = drive_labels[selected_label]

    drive = next(d for d in drives if d.id == selected_id)

    st.subheader(f"{drive.company_name} — {drive.job_role}")
    st.caption(
        f"Drive Date: {format_dt(drive.drive_date)} | "
        f"Deadline: {format_dt(drive.registration_deadline)}"
    )

    with st.form(f"participation_form_{drive.id}"):
        st.markdown("#### Registration, Attendance & Final Outcome")
        c1, c2, c3 = st.columns(3)
        reg = c1.selectbox(
            "Registration Status",
            list(REGISTRATION_STATUSES),
            index=REGISTRATION_STATUSES.index(drive.registration_status),
        )
        att = c2.selectbox(
            "Attendance Status",
            list(ATTENDANCE_STATUSES),
            index=ATTENDANCE_STATUSES.index(drive.attendance_status),
        )
        out = c3.selectbox(
            "Final Outcome",
            list(FINAL_OUTCOMES),
            index=FINAL_OUTCOMES.index(drive.final_outcome),
        )
        if st.form_submit_button("Update Participation", type="primary"):
            try:
                with session_scope(factory) as session:
                    DriveService.update_participation(
                        session,
                        student_id=student.id,
                        drive_id=drive.id,
                        registration_status=reg,
                        attendance_status=att,
                        final_outcome=out,
                    )
                st.success("Participation updated.")
                st.rerun()
            except DriveServiceError as exc:
                st.error(str(exc))

    st.markdown("#### Selection Rounds (Manual Result Tracking)")
    if not drive.rounds:
        st.info(
            "No selection rounds defined for this drive yet. Add rounds in **Review & Correct Drives**."
        )
        return

    for rnd in drive.rounds:
        with st.container(border=True):
            rc1, rc2, rc3, rc4 = st.columns([2, 2, 2, 1])
            rc1.markdown(f"**Round {rnd.round_order}: {rnd.round_name}**")
            rc1.caption(f"Type: {rnd.round_type}")
            new_status = rc2.selectbox(
                "Result",
                list(ROUND_RESULT_STATUSES),
                index=ROUND_RESULT_STATUSES.index(rnd.result_status),
                key=f"rnd_status_{rnd.id}",
            )
            new_remarks = rc3.text_input(
                "Remarks", value=rnd.remarks or "", key=f"rnd_remarks_{rnd.id}"
            )
            if rc4.button("Save", key=f"rnd_save_{rnd.id}"):
                try:
                    with session_scope(factory) as session:
                        DriveService.update_round_result(
                            session,
                            student_id=student.id,
                            round_id=rnd.id,
                            result_status=new_status,
                            remarks=new_remarks,
                        )
                    st.success(f"Updated {rnd.round_name}.")
                    st.rerun()
                except DriveServiceError as exc:
                    st.error(str(exc))
