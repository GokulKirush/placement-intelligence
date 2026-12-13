"""Page 2: Review and correct extracted drive details, selection rounds, or add manually."""

from dataclasses import dataclass, field
from datetime import UTC, date, datetime, time

import streamlit as st
from sqlalchemy import select

from src.core.config import get_settings
from src.db.models import ROUND_TYPES, CalendarPreference
from src.db.session import session_scope
from src.services.calendar_service import (
    AmbiguousLocalTimeError,
    CalendarDateError,
    resolve_local_confirmation_datetime,
)
from src.services.drive_service import DriveService, DriveServiceError
from src.ui.state import get_current_student, get_session_factory

_FLASH_KEY = "review_queue_flash"
_LEGACY_ACTION_PRESERVE = "Preserve original (leave unconfirmed)"
_LEGACY_ACTION_TIMED = "Confirm as Timed Event"
_LEGACY_ACTION_DATE_ONLY = "Confirm as Date-Only (All-Day)"
_LEGACY_ACTION_CLEAR = "Clear / Remove Date"
_LEGACY_ACTIONS = [
    _LEGACY_ACTION_PRESERVE,
    _LEGACY_ACTION_TIMED,
    _LEGACY_ACTION_DATE_ONLY,
    _LEGACY_ACTION_CLEAR,
]


@dataclass
class _ScheduleFieldState:
    field_key: str
    field_label: str
    kind: str
    raw_dt: datetime | None
    init_d: date
    init_t: time
    include_field: bool = True
    is_date_only: bool = False
    new_d: date = field(default_factory=date.today)
    new_t: time = time(9, 0)
    legacy_action: str = _LEGACY_ACTION_PRESERVE
    legacy_tz: str = "Asia/Kolkata"
    legacy_confirmed: bool = False
    selected_fold: int | None = None
    amb_state_key: str = ""


def _set_flash(level: str, message: str) -> None:
    st.session_state[_FLASH_KEY] = (level, message)


def _render_flash() -> None:
    flash = st.session_state.pop(_FLASH_KEY, None)
    if not flash:
        return
    level, message = flash
    if level == "success":
        st.success(message)
    elif level == "info":
        st.info(message)
    elif level == "warning":
        st.warning(message)
    else:
        st.error(message)


def _split_dt(dt: datetime | None, default_date: date) -> tuple[bool, date, time]:
    if dt is None:
        return False, default_date, time(9, 0)
    return True, dt.date(), dt.time().replace(tzinfo=None)


def _render_schedule_field_controls(
    col,
    *,
    field_key: str,
    field_label: str,
    raw_dt: datetime | None,
    kind: str,
    offset_minutes: int | None,
    prefix: str,
    drive_id: int,
    default_tz: str,
) -> _ScheduleFieldState:
    _, init_d, init_t = _split_dt(raw_dt, date.today())
    amb_state_key = f"rq_amb_{field_key}_{prefix}_{drive_id}"

    if kind != "legacy_ambiguous":
        is_set = raw_dt is not None
        include_field = col.checkbox(
            f"Has {field_label}",
            value=is_set,
            key=f"h{field_key}_{prefix}_{drive_id}",
        )
        is_date_only = col.checkbox(
            f"Date-Only {field_label} (All-Day Event)",
            value=(kind == "date_only"),
            key=f"{field_key}do_{prefix}_{drive_id}",
        )
        new_d = col.date_input(
            f"{field_label} Date",
            value=init_d,
            key=f"{field_key}d_{prefix}_{drive_id}",
        )
        tz_suffix = (
            f"Offset {offset_minutes}m"
            if kind == "timed_offset" and offset_minutes is not None
            else "UTC"
        )
        new_t = col.time_input(
            f"{field_label} Time ({tz_suffix})",
            value=init_t,
            key=f"{field_key}t_{prefix}_{drive_id}",
        )
        return _ScheduleFieldState(
            field_key=field_key,
            field_label=field_label,
            kind=kind,
            raw_dt=raw_dt,
            init_d=init_d,
            init_t=init_t,
            include_field=include_field,
            is_date_only=is_date_only,
            new_d=new_d,
            new_t=new_t,
            amb_state_key=amb_state_key,
        )

    raw_display = raw_dt.strftime("%Y-%m-%d %H:%M") if raw_dt else "unset"
    col.warning(
        f"Legacy {field_label} (`{raw_display}`) is unconfirmed (`legacy_ambiguous`). "
        "It will stay preserved unless you explicitly confirm an interpretation and timezone."
    )
    action = col.radio(
        f"Legacy {field_label} Action",
        _LEGACY_ACTIONS,
        key=f"leg_act_{field_key}_{prefix}_{drive_id}",
    )
    tz_val = col.text_input(
        f"{field_label} Original IANA Timezone",
        value=default_tz,
        help=(
            "Default shown is Asia/Kolkata. Never assume the default proves the original "
            "timezone of historical data — verify before confirming."
        ),
        key=f"leg_tz_{field_key}_{prefix}_{drive_id}",
    )
    new_d = col.date_input(
        f"{field_label} Wall Date",
        value=init_d,
        key=f"{field_key}d_{prefix}_{drive_id}",
    )
    new_t = col.time_input(
        f"{field_label} Wall Time",
        value=init_t,
        key=f"{field_key}t_{prefix}_{drive_id}",
    )
    selected_fold: int | None = None
    amb_options = st.session_state.get(amb_state_key)
    if amb_options:
        labels = [opt["local_display"] for opt in amb_options]
        picked = col.radio(
            f"{field_label} DST Fall-Back Occurrence",
            labels,
            key=f"leg_fold_{field_key}_{prefix}_{drive_id}",
        )
        selected_fold = amb_options[labels.index(picked)]["fold"]

    confirm_checked = col.checkbox(
        f"I explicitly confirm the {field_label} timezone and interpretation",
        value=False,
        key=f"leg_confirm_{field_key}_{prefix}_{drive_id}",
    )
    return _ScheduleFieldState(
        field_key=field_key,
        field_label=field_label,
        kind=kind,
        raw_dt=raw_dt,
        init_d=init_d,
        init_t=init_t,
        new_d=new_d,
        new_t=new_t,
        legacy_action=action,
        legacy_tz=tz_val,
        legacy_confirmed=confirm_checked,
        selected_fold=selected_fold,
        amb_state_key=amb_state_key,
    )


def _resolve_schedule_field_submission(
    state: _ScheduleFieldState,
) -> tuple[datetime | None, bool, bool]:
    """Return `(resolved_dt, is_date_only, confirm_legacy)` for DriveService.update_drive_details."""
    if state.kind != "legacy_ambiguous":
        if not state.include_field:
            return None, False, False
        if (
            state.kind == "timed_offset"
            and (state.new_d, state.new_t) == (state.init_d, state.init_t)
            and not state.is_date_only
        ):
            return state.raw_dt, False, False
        return datetime.combine(state.new_d, state.new_t, tzinfo=UTC), state.is_date_only, False

    if state.legacy_action == _LEGACY_ACTION_PRESERVE:
        if state.legacy_confirmed:
            raise DriveServiceError(
                f"{state.field_label}: select '{_LEGACY_ACTION_TIMED}', "
                f"'{_LEGACY_ACTION_DATE_ONLY}', or '{_LEGACY_ACTION_CLEAR}' when confirming."
            )
        if (state.new_d, state.new_t) != (state.init_d, state.init_t):
            raise DriveServiceError(
                f"{state.field_label} is legacy_ambiguous: choose an interpretation and check "
                "explicit confirmation before saving modified date/time values."
            )
        return state.raw_dt, False, False

    if not state.legacy_confirmed:
        raise DriveServiceError(
            f"{state.field_label}: explicit confirmation checkbox is required before saving "
            "a legacy_ambiguous timestamp."
        )

    if state.legacy_action == _LEGACY_ACTION_CLEAR:
        return None, False, True

    if state.legacy_action == _LEGACY_ACTION_DATE_ONLY:
        return datetime.combine(state.new_d, time(0, 0), tzinfo=UTC), True, True

    if state.legacy_action == _LEGACY_ACTION_TIMED:
        tz_name = state.legacy_tz.strip()
        if not tz_name:
            raise DriveServiceError(
                f"{state.field_label}: enter an IANA timezone before confirming."
            )
        wall_dt = datetime.combine(state.new_d, state.new_t)
        try:
            confirmed_utc = resolve_local_confirmation_datetime(
                wall_dt,
                timezone_name=tz_name,
                selected_fold=state.selected_fold,
            )
        except AmbiguousLocalTimeError as exc:
            st.session_state[state.amb_state_key] = [o.model_dump() for o in exc.options]
            raise
        return confirmed_utc, False, True

    raise DriveServiceError(f"Unsupported legacy confirmation action: {state.legacy_action}")


def _clear_legacy_ui_state(prefix: str, drive_id: int) -> None:
    for field_key in ("dl", "drv"):
        st.session_state.pop(f"rq_amb_{field_key}_{prefix}_{drive_id}", None)
        st.session_state.pop(f"leg_act_{field_key}_{prefix}_{drive_id}", None)
        st.session_state.pop(f"leg_confirm_{field_key}_{prefix}_{drive_id}", None)
        st.session_state.pop(f"leg_tz_{field_key}_{prefix}_{drive_id}", None)
        st.session_state.pop(f"leg_fold_{field_key}_{prefix}_{drive_id}", None)
        st.session_state.pop(f"{field_key}d_{prefix}_{drive_id}", None)
        st.session_state.pop(f"{field_key}t_{prefix}_{drive_id}", None)


def render() -> None:
    student = get_current_student()
    if not student:
        st.warning("Please log in first.")
        return

    st.title("Review & Correct Drives")
    _render_flash()
    settings = get_settings()
    factory = get_session_factory()

    with session_scope(factory) as session:
        all_drives = DriveService.list_dashboard_drives(session, student_id=student.id)
        cal_pref = session.scalar(
            select(CalendarPreference).where(CalendarPreference.student_id == student.id)
        )
        default_tz = cal_pref.timezone if cal_pref else settings.default_timezone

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
            _render_drive_editor_list(
                review_drives, student.id, factory, prefix="q", default_tz=default_tz
            )

    with tab_all:
        if not verified_drives:
            st.info("No verified drives yet.")
        else:
            _render_drive_editor_list(
                verified_drives, student.id, factory, prefix="v", default_tz=default_tz
            )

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


def _render_drive_editor_list(
    drives,
    student_id: int,
    factory,
    prefix: str,
    *,
    default_tz: str = "Asia/Kolkata",
) -> None:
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

            has_legacy = (
                drive.deadline_kind == "legacy_ambiguous"
                or drive.drive_date_kind == "legacy_ambiguous"
            )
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

                dc1, dc2 = st.columns(2)
                dl_state = _render_schedule_field_controls(
                    dc1,
                    field_key="dl",
                    field_label="Registration Deadline",
                    raw_dt=drive.registration_deadline,
                    kind=drive.deadline_kind,
                    offset_minutes=drive.deadline_offset_minutes,
                    prefix=prefix,
                    drive_id=drive.id,
                    default_tz=default_tz,
                )
                drv_state = _render_schedule_field_controls(
                    dc2,
                    field_key="drv",
                    field_label="Drive Date",
                    raw_dt=drive.drive_date,
                    kind=drive.drive_date_kind,
                    offset_minutes=drive.drive_date_offset_minutes,
                    prefix=prefix,
                    drive_id=drive.id,
                    default_tz=default_tz,
                )

                jd = st.text_area("Job Description", value=drive.job_description or "")
                notes = st.text_area("Personal Notes", value=drive.student_notes or "")

                st.markdown(
                    "**Selection Rounds** (one per line: `Round Name | type`, where type is "
                    "`aptitude`, `coding`, `technical`, `hr`, `gd`, or `other`)"
                )
                rounds_text_default = "\n".join(
                    f"{r.round_name} | {r.round_type}" for r in drive.rounds
                )
                rounds_text = st.text_area(
                    "Rounds", value=rounds_text_default, key=f"rounds_{prefix}_{drive.id}"
                )

                if has_legacy:
                    btn1, btn2, btn3 = st.columns(3)
                    save_verify = btn1.form_submit_button(
                        "Save & Mark Verified", type="primary"
                    )
                    dismiss_btn = btn2.form_submit_button("Dismiss (Not Relevant)")
                    cancel_legacy_btn = btn3.form_submit_button(
                        "Cancel Legacy Confirmation"
                    )
                else:
                    btn1, btn2 = st.columns(2)
                    save_verify = btn1.form_submit_button(
                        "Save & Mark Verified", type="primary"
                    )
                    dismiss_btn = btn2.form_submit_button("Dismiss (Not Relevant)")
                    cancel_legacy_btn = False

                if cancel_legacy_btn:
                    _clear_legacy_ui_state(prefix, drive.id)
                    _set_flash(
                        "info",
                        f"Cancelled legacy timestamp confirmation for {drive.company_name}; "
                        "original timestamp and metadata preserved.",
                    )
                    st.rerun()

                if save_verify or dismiss_btn:
                    try:
                        dl_val, dl_date_only, confirm_legacy_dl = (
                            _resolve_schedule_field_submission(dl_state)
                        )
                        drv_val, drv_date_only, confirm_legacy_drv = (
                            _resolve_schedule_field_submission(drv_state)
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
                            updated = DriveService.update_drive_details(
                                session,
                                student_id=student_id,
                                drive_id=drive.id,
                                company_name=company_name,
                                job_role=job_role,
                                package_details=package_details,
                                eligibility_criteria=eligibility,
                                drive_date=drv_val,
                                registration_deadline=dl_val,
                                drive_date_is_date_only=drv_date_only,
                                deadline_is_date_only=dl_date_only,
                                confirm_legacy_drive_date=confirm_legacy_drv,
                                confirm_legacy_deadline=confirm_legacy_dl,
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
                            still_legacy = (
                                updated.deadline_kind == "legacy_ambiguous"
                                or updated.drive_date_kind == "legacy_ambiguous"
                            )

                        _clear_legacy_ui_state(prefix, drive.id)
                        if still_legacy:
                            _set_flash(
                                "info",
                                "Drive saved. Unconfirmed legacy timestamp(s) were preserved "
                                "unchanged (`legacy_ambiguous`).",
                            )
                        else:
                            _set_flash("success", "Drive updated.")
                        st.rerun()
                    except AmbiguousLocalTimeError as exc:
                        _set_flash("warning", str(exc))
                        st.rerun()
                    except (CalendarDateError, DriveServiceError) as exc:
                        st.error(str(exc))
