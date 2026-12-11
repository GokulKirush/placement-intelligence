"""Page 2: Review and correct extracted drive details, selection rounds, or add manually."""

from datetime import UTC, date, datetime, time

import streamlit as st

from src.db.models import ROUND_TYPES
from src.db.session import session_scope
from src.services.drive_service import DriveService, DriveServiceError
from src.ui.state import get_current_student, get_session_factory


def _split_dt(dt: datetime | None, default_date: date) -> tuple[bool, date, time]:
    if dt is None:
        return False, default_date, time(9, 0)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return True, dt.date(), dt.time().replace(tzinfo=None)


def render() -> None:
    student = get_current_student()
    if not student:
        st.warning("Please log in first.")
        return

    st.title("Review & Correct Drives")
    factory = get_session_factory()

    with session_scope(factory) as session:
        all_drives = DriveService.list_dashboard_drives(session, student_id=student.id)

    review_drives = [d for d in all_drives if d.review_status == "needs_review"]
    verified_drives = [d for d in all_drives if d.review_status == "verified"]

    tab_queue, tab_all, tab_manual = st.tabs(
        [
            f"Needs Review ({len(review_drives)})",
            f"Verified Drives ({len(verified_drives)})",
            "Add Drive Manually",
        ]
    )

    with tab_queue:
        if not review_drives:
            st.success("All extracted drives have been reviewed!")
        else:
            _render_drive_editor_list(review_drives, student.id, factory, prefix="q")

    with tab_all:
        if not verified_drives:
            st.info("No verified drives yet.")
        else:
            _render_drive_editor_list(verified_drives, student.id, factory, prefix="v")

    with tab_manual, st.form("manual_add_drive_form"):
        c1, c2 = st.columns(2)
        company = c1.text_input("Company Name *")
        role = c2.text_input("Job Role *")
        pkg = c1.text_input("Package / CTC")
        elig = c2.text_input("Eligibility Criteria")
        d1, d2 = st.columns(2)
        has_dl = d1.checkbox("Set Registration Deadline", value=True)
        dl_date = d1.date_input("Deadline Date", value=date.today())
        has_drv = d2.checkbox("Set Drive Date", value=True)
        drv_date = d2.date_input("Drive Date", value=date.today())
        jd = st.text_area("Job Description")
        submitted = st.form_submit_button("Create Drive", type="primary")
        if submitted:
            try:
                dl_dt = (
                    datetime.combine(dl_date, time(17, 0), tzinfo=UTC)
                    if has_dl
                    else None
                )
                drv_dt = (
                    datetime.combine(drv_date, time(9, 30), tzinfo=UTC)
                    if has_drv
                    else None
                )
                with session_scope(factory) as session:
                    DriveService.create_manual_drive(
                        session,
                        student_id=student.id,
                        company_name=company,
                        job_role=role,
                        package_details=pkg,
                        eligibility_criteria=elig,
                        registration_deadline=dl_dt,
                        drive_date=drv_dt,
                        job_description=jd,
                    )
                st.success("Drive added.")
                st.rerun()
            except DriveServiceError as exc:
                st.error(str(exc))


def _render_drive_editor_list(drives, student_id: int, factory, prefix: str) -> None:
    for drive in drives:
        label = f"{drive.company_name} — {drive.job_role} [{drive.review_status}]"
        with st.expander(label, expanded=(prefix == "q")):
            if drive.source_email:
                st.caption(
                    f"Source Email: {drive.source_email.sender_email} | "
                    f"Subject: {drive.source_email.subject}"
                )
                with st.expander("View Cleaned Source Email Text", expanded=False):
                    st.text(drive.source_email.cleaned_body[:4000])

            with st.form(f"edit_drive_{prefix}_{drive.id}"):
                c1, c2 = st.columns(2)
                company_name = c1.text_input("Company Name *", value=drive.company_name)
                job_role = c2.text_input("Job Role *", value=drive.job_role)
                package_details = c1.text_input(
                    "Package Details", value=drive.package_details or ""
                )
                eligibility = c2.text_input(
                    "Eligibility Criteria", value=drive.eligibility_criteria or ""
                )

                dl_set, dl_d, dl_t = _split_dt(drive.registration_deadline, date.today())
                drv_set, drv_d, drv_t = _split_dt(drive.drive_date, date.today())

                dc1, dc2 = st.columns(2)
                include_dl = dc1.checkbox(
                    "Has Registration Deadline", value=dl_set, key=f"hdl_{prefix}_{drive.id}"
                )
                new_dl_d = dc1.date_input("Deadline Date", value=dl_d, key=f"dld_{prefix}_{drive.id}")
                new_dl_t = dc1.time_input("Deadline Time (UTC)", value=dl_t, key=f"dlt_{prefix}_{drive.id}")

                include_drv = dc2.checkbox(
                    "Has Drive Date", value=drv_set, key=f"hdrv_{prefix}_{drive.id}"
                )
                new_drv_d = dc2.date_input("Drive Date", value=drv_d, key=f"drd_{prefix}_{drive.id}")
                new_drv_t = dc2.time_input("Drive Time (UTC)", value=drv_t, key=f"drt_{prefix}_{drive.id}")

                jd = st.text_area("Job Description", value=drive.job_description or "")
                notes = st.text_area("Personal Notes", value=drive.student_notes or "")

                st.markdown("**Selection Rounds** (one per line: `Round Name | type`, where type is `aptitude`, `coding`, `technical`, `hr`, `gd`, or `other`)")
                rounds_text_default = "\n".join(
                    f"{r.round_name} | {r.round_type}" for r in drive.rounds
                )
                rounds_text = st.text_area(
                    "Rounds", value=rounds_text_default, key=f"rounds_{prefix}_{drive.id}"
                )

                btn1, btn2 = st.columns(2)
                save_verify = btn1.form_submit_button("Save & Mark Verified", type="primary")
                dismiss_btn = btn2.form_submit_button("Dismiss (Not Relevant)")

                if save_verify or dismiss_btn:
                    try:
                        dl_val = (
                            datetime.combine(new_dl_d, new_dl_t, tzinfo=UTC)
                            if include_dl
                            else None
                        )
                        drv_val = (
                            datetime.combine(new_drv_d, new_drv_t, tzinfo=UTC)
                            if include_drv
                            else None
                        )
                        parsed_rounds = []
                        for idx, line in enumerate(rounds_text.splitlines(), start=1):
                            line = line.strip()
                            if not line:
                                continue
                            if "|" in line:
                                rname, rtype = [p.strip() for p in line.split("|", 1)]
                            else:
                                rname, rtype = line, "other"
                            if rtype not in ROUND_TYPES:
                                rtype = "other"
                            existing_id = (
                                drive.rounds[idx - 1].id if idx - 1 < len(drive.rounds) else None
                            )
                            parsed_rounds.append(
                                {"id": existing_id, "round_name": rname, "round_type": rtype}
                            )

                        with session_scope(factory) as session:
                            DriveService.update_drive_details(
                                session,
                                student_id=student_id,
                                drive_id=drive.id,
                                company_name=company_name,
                                job_role=job_role,
                                package_details=package_details,
                                eligibility_criteria=eligibility,
                                drive_date=drv_val,
                                registration_deadline=dl_val,
                                job_description=jd,
                                student_notes=notes,
                                review_status="dismissed" if dismiss_btn else "verified",
                            )
                            if not dismiss_btn:
                                DriveService.sync_rounds(
                                    session,
                                    student_id=student_id,
                                    drive_id=drive.id,
                                    rounds_spec=parsed_rounds,
                                )
                        st.success("Drive updated.")
                        st.rerun()
                    except DriveServiceError as exc:
                        st.error(str(exc))
