"""Page: Calendar Integration — Google Calendar OAuth, DST confirmation, sync & cleanup."""

from datetime import datetime

import streamlit as st

from src.core.config import get_settings
from src.core.crypto import CryptoError, TokenCipher
from src.db.repositories import OAuthTokenRepository
from src.db.session import session_scope
from src.services.calendar_service import (
    MAX_SYNC_WINDOW_DAYS,
    MIN_SYNC_WINDOW_DAYS,
    AmbiguousLocalTimeError,
    CalendarDateError,
    CalendarService,
)
from src.services.google_calendar_client import (
    CALENDAR_PROVIDER,
    CalendarAuthError,
    CalendarError,
    GoogleCalendarClient,
    start_calendar_oauth_authorization,
)
from src.ui.state import format_dt, get_current_student, get_session_factory

_FLASH_KEY = "calendar_flash"
_COMMON_TIMEZONES = [
    "Asia/Kolkata",
    "UTC",
    "America/New_York",
    "America/Los_Angeles",
    "Europe/London",
    "Asia/Singapore",
]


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
    """Render Google Calendar Integration controls cleanly isolated per student."""
    student = get_current_student()
    if not student:
        return

    settings = get_settings()
    factory = get_session_factory()

    st.title("Calendar Integration")
    st.caption(
        "Connect your Google Calendar (`calendar.events` only) independently from Gmail. "
        "Sync upcoming placement drives, registration deadlines, interviews, and study tasks."
    )
    _render_flash()

    with session_scope(factory) as session:
        cal_token = OAuthTokenRepository.get_for_student(
            session, student.id, provider=CALENDAR_PROVIDER
        )
        pref = CalendarService.get_preferences(
            session, student_id=student.id, default_timezone=settings.default_timezone
        )
        legacy_items = CalendarService.list_legacy_ambiguous_fields(
            session, student_id=student.id
        )
        candidates, sync_warnings = CalendarService.list_sync_candidates(
            session, student_id=student.id, default_timezone=settings.default_timezone
        )
        mappings = CalendarService.list_mappings(session, student_id=student.id)

        token_view = (
            {
                "connected_email": cal_token.connected_email or "Connected",
                "scopes": cal_token.scopes,
                "updated_at": cal_token.updated_at,
                "has_refresh_token": bool(cal_token.encrypted_refresh_token),
            }
            if cal_token
            else None
        )
        pref_view = {
            "sync_drives": pref.sync_drives,
            "sync_deadlines": pref.sync_deadlines,
            "sync_rounds": pref.sync_rounds,
            "sync_study_tasks": pref.sync_study_tasks,
            "sync_window_days": pref.sync_window_days,
            "timezone": pref.timezone,
        }

    # --- Section 1: Google Calendar OAuth Connection ---
    st.subheader("1. Google Calendar OAuth 2.0 Connection")
    if token_view:
        st.success(f"Connected Google Calendar: **{token_view['connected_email']}**")
        st.caption(
            f"Scopes: `{token_view['scopes']}` | Refresh token stored: "
            f"`{token_view['has_refresh_token']}` | Last updated: `{format_dt(token_view['updated_at'])}` "
            "| Your Gmail connection (`provider='google'`) remains completely separate."
        )
        with st.expander("Disconnect Google Calendar", expanded=False):
            del_remote = st.checkbox(
                "Also delete synced Placement events from my Google Calendar",
                value=False,
                key="cal_disc_del_remote",
            )
            clr_local = st.checkbox(
                "Clear local event mappings (note: clearing mappings means reconnecting later may create new events)",
                value=False,
                key="cal_disc_clr_local",
            )
            confirm_disc = st.checkbox(
                "I confirm disconnecting Google Calendar"
                + (" and removing selected events/mappings." if (del_remote or clr_local) else "."),
                value=False,
                key="cal_disc_confirm",
            )
            if st.button(
                "Disconnect Google Calendar",
                disabled=(del_remote or clr_local) and not confirm_disc,
                key="cal_disc_btn",
            ):
                try:
                    cipher = TokenCipher(settings.token_encryption_key)
                    with session_scope(factory) as session:
                        client = (
                            GoogleCalendarClient(
                                session,
                                student_id=student.id,
                                settings=settings,
                                cipher=cipher,
                            )
                            if del_remote
                            else None
                        )
                        res = CalendarService.disconnect_calendar(
                            session,
                            student_id=student.id,
                            client=client,
                            delete_remote_events=del_remote,
                            clear_local_mappings=clr_local,
                            confirm_destructive=confirm_disc,
                        )
                    st.session_state.pop("calendar_oauth_pending", None)
                    msg = "Disconnected Google Calendar (Gmail remains intact)."
                    if res.deleted:
                        msg += f" Removed {res.deleted} event(s)."
                    if res.auth_error:
                        _set_flash("warning", f"{msg} Remote cleanup skipped: {res.auth_error}")
                    else:
                        _set_flash("success", msg)
                    st.rerun()
                except (CalendarError, CryptoError) as exc:
                    st.error(str(exc))

    if settings.is_gmail_configured:
        btn_text = (
            "Reconnect / Refresh Google Calendar Permissions"
            if token_view
            else "Connect Google Calendar (OAuth 2.0)"
        )
        if settings.token_encryption_key.strip():
            try:
                cached = st.session_state.get("calendar_oauth_pending")
                if cached and cached.get("student_id") == student.id:
                    cal_auth_url = cached["auth_url"]
                else:
                    cipher = TokenCipher(settings.token_encryption_key)
                    with session_scope(factory) as session:
                        cal_auth_url = start_calendar_oauth_authorization(
                            session,
                            student_id=student.id,
                            settings=settings,
                            cipher=cipher,
                            state_secret_key=settings.token_encryption_key,
                        )
                    st.session_state["calendar_oauth_pending"] = {
                        "student_id": student.id,
                        "auth_url": cal_auth_url,
                    }
                st.link_button(btn_text, cal_auth_url, type="primary")
            except (CryptoError, CalendarError) as exc:
                st.error(f"Could not build Google Calendar authorization URL: {exc}")
        else:
            st.warning("Set `TOKEN_ENCRYPTION_KEY` in `.env` before connecting Google Calendar.")
    else:
        st.info(
            "Configure `GOOGLE_CLIENT_ID`, `GOOGLE_CLIENT_SECRET`, and enable **Google Calendar API** "
            "in Google Cloud Console (`http://localhost:8501/`) to connect Google Calendar."
        )

    st.divider()

    # --- Section 2: Legacy Timestamp & Date-Only Confirmation ---
    if legacy_items:
        st.subheader("2. Confirm Legacy Dates & Timezones Before Sync")
        st.warning(
            f"{len(legacy_items)} existing field(s) have unconfirmed legacy timezone or "
            "all-day semantics (`legacy_ambiguous`) and are skipped from automatic Calendar sync "
            "until confirmed."
        )
        for item in legacy_items:
            tag = f"{item.record_kind}_{item.record_id}_{item.field_name}"
            amb_state_key = f"cal_amb_{tag}"
            with st.container(border=True):
                st.markdown(f"**{item.label}** — Stored value: `{item.raw_display}`")
                can_all_day = item.record_kind == "drive"
                modes = ["Timed Event in Timezone", "Date-Only (All-Day)"] if can_all_day else [
                    "Timed Event in Timezone"
                ]
                chosen_mode = st.radio(
                    "Interpret As",
                    modes,
                    horizontal=True,
                    key=f"cal_mode_{tag}",
                )
                conf_tz = st.text_input(
                    "Original IANA Timezone",
                    value=pref_view["timezone"],
                    key=f"cal_tz_{tag}",
                    disabled=(chosen_mode != "Timed Event in Timezone"),
                )
                edited_wall_str = st.text_input(
                    "Wall Date & Time (YYYY-MM-DD HH:MM)",
                    value=item.raw_display,
                    key=f"cal_wall_{tag}",
                    disabled=(chosen_mode != "Timed Event in Timezone"),
                )

                amb_options = st.session_state.get(amb_state_key)
                selected_fold: int | None = None
                if amb_options:
                    labels = [opt["local_display"] for opt in amb_options]
                    picked = st.radio(
                        "DST Fall-Back Ambiguity — Select Intended Occurrence",
                        labels,
                        key=f"cal_fold_{tag}",
                    )
                    selected_fold = amb_options[labels.index(picked)]["fold"]

                b1, b2 = st.columns(2)
                if b1.button("Confirm & Save", key=f"cal_conf_btn_{tag}", type="primary"):
                    try:
                        if chosen_mode == "Date-Only (All-Day)":
                            with session_scope(factory) as session:
                                CalendarService.confirm_legacy_schedule_field(
                                    session,
                                    student_id=student.id,
                                    record_kind=item.record_kind,
                                    record_id=item.record_id,
                                    field_name=item.field_name,
                                    mode="date_only",
                                )
                        else:
                            try:
                                wall_dt = datetime.strptime(
                                    edited_wall_str.strip(), "%Y-%m-%d %H:%M"
                                )
                            except ValueError as parse_exc:
                                raise CalendarDateError(
                                    "Enter wall date/time cleanly as YYYY-MM-DD HH:MM."
                                ) from parse_exc
                            with session_scope(factory) as session:
                                CalendarService.confirm_legacy_schedule_field(
                                    session,
                                    student_id=student.id,
                                    record_kind=item.record_kind,
                                    record_id=item.record_id,
                                    field_name=item.field_name,
                                    mode="timed",
                                    timezone_name=conf_tz,
                                    selected_fold=selected_fold,
                                    override_wall_dt=wall_dt,
                                )
                        st.session_state.pop(amb_state_key, None)
                        _set_flash("success", f"Confirmed schedule semantics for {item.label}.")
                        st.rerun()
                    except AmbiguousLocalTimeError as exc:
                        st.session_state[amb_state_key] = [
                            o.model_dump() for o in exc.options
                        ]
                        st.warning(str(exc))
                        st.rerun()
                    except CalendarError as exc:
                        st.error(str(exc))

                if amb_options and b2.button("Cancel Ambiguous Selection", key=f"cal_cancel_{tag}"):
                    st.session_state.pop(amb_state_key, None)
                    st.info("Cancelled; legacy timestamp preserved unchanged.")
                    st.rerun()

        st.divider()

    # --- Section 3: Sync Preferences & Controls ---
    st.subheader("3. Synchronization Controls & Timezone")
    with st.form("cal_prefs_form"):
        p1, p2 = st.columns(2)
        s_drv = p1.checkbox(
            "Sync Placement Drive Dates", value=pref_view["sync_drives"], key="cal_p_drv"
        )
        s_dl = p1.checkbox(
            "Sync Registration Deadlines", value=pref_view["sync_deadlines"], key="cal_p_dl"
        )
        s_rnd = p2.checkbox(
            "Sync Scheduled Interview / Selection Rounds",
            value=pref_view["sync_rounds"],
            key="cal_p_rnd",
        )
        s_tsk = p2.checkbox(
            "Sync Active Pending Study Tasks (All-Day)",
            value=pref_view["sync_study_tasks"],
            key="cal_p_tsk",
        )
        p3, p4 = st.columns(2)
        win_days = p3.number_input(
            "Study Task Sync Window (days ahead)",
            min_value=MIN_SYNC_WINDOW_DAYS,
            max_value=MAX_SYNC_WINDOW_DAYS,
            value=int(pref_view["sync_window_days"]),
            key="cal_p_win",
        )
        tz_choices = (
            _COMMON_TIMEZONES
            if pref_view["timezone"] in _COMMON_TIMEZONES
            else [pref_view["timezone"], *_COMMON_TIMEZONES]
        )
        chosen_tz = p4.selectbox("IANA Timezone", tz_choices, key="cal_p_tz_sel")
        custom_tz = st.text_input(
            "Or enter custom IANA timezone (optional)",
            value=pref_view["timezone"],
            key="cal_p_tz_txt",
        )
        save_cal_prefs = st.form_submit_button("Save Calendar Preferences")

    if save_cal_prefs:
        target_tz = custom_tz.strip() or chosen_tz
        try:
            with session_scope(factory) as session:
                CalendarService.update_preferences(
                    session,
                    student_id=student.id,
                    sync_drives=s_drv,
                    sync_deadlines=s_dl,
                    sync_rounds=s_rnd,
                    sync_study_tasks=s_tsk,
                    sync_window_days=int(win_days),
                    timezone_name=target_tz,
                )
            _set_flash("success", f"Saved Calendar settings (Timezone: {target_tz}).")
            st.rerun()
        except CalendarError as exc:
            st.error(str(exc))

    st.divider()

    # --- Section 4: Selective Sync & Cleanup ---
    st.subheader("4. Sync to Google Calendar")
    if sync_warnings:
        with st.expander(
            f"Skipped / Unconfirmed Schedule Warnings ({len(sync_warnings)})", expanded=False
        ):
            for warn in sync_warnings:
                st.write(f"- {warn}")

    if not candidates:
        st.info("No eligible upcoming drives, rounds, deadlines, or study tasks to sync right now.")
    else:
        cand_map = {
            f"[{c.entity_type}] {c.title} ({c.when_label})"
            + (" [Synced]" if c.is_synced else " [New]"): (c.entity_type, c.entity_id)
            for c in candidates
        }
        selected_labels = st.multiselect(
            "Select items to sync (leave all selected or filter selectively)",
            options=list(cand_map.keys()),
            default=list(cand_map.keys()),
            key="cal_sync_select",
        )
        sb1, sb2 = st.columns(2)
        run_selected = sb1.button(
            "Sync Selected to Google Calendar",
            type="primary",
            disabled=token_view is None or not selected_labels,
            key="cal_run_selected_btn",
        )
        run_all = sb2.button(
            "Sync All Eligible Items",
            disabled=token_view is None,
            key="cal_run_all_btn",
        )

        if run_selected or run_all:
            sel_keys = {cand_map[lbl] for lbl in selected_labels} if run_selected else None
            try:
                cipher = TokenCipher(settings.token_encryption_key)
                with session_scope(factory) as session:
                    client = GoogleCalendarClient(
                        session, student_id=student.id, settings=settings, cipher=cipher
                    )
                    res = CalendarService.sync_student_calendar(
                        session,
                        student_id=student.id,
                        client=client,
                        selected_keys=sel_keys,
                        default_timezone=settings.default_timezone,
                    )
                if res.auth_error:
                    _set_flash("error", res.auth_error)
                elif res.quota_exhausted:
                    _set_flash(
                        "warning",
                        f"Google Calendar rate/quota limit reached after {res.created} created, "
                        f"{res.updated} updated. Remaining items kept safely.",
                    )
                else:
                    _set_flash(
                        "success" if res.failed == 0 else "warning",
                        f"Calendar sync done: created {res.created}, updated {res.updated}, "
                        f"unchanged {res.unchanged_skipped}, orphans removed {res.orphans_removed}, "
                        f"ambiguous skipped {res.ambiguous_skipped}, failed {res.failed}.",
                    )
                st.rerun()
            except (CalendarAuthError, CalendarError, CryptoError) as exc:
                st.error(str(exc))

    # --- Section 5: Mapped Events & Confirmed Bulk Cleanup ---
    st.subheader("5. Synced Calendar Events")
    if not mappings:
        st.info("No Google Calendar events are currently mapped.")
    else:
        for m in mappings:
            with st.container(border=True):
                c1, c2 = st.columns([4, 1])
                c1.markdown(f"**{m.label}** — `{m.entity_type}` | Event ID: `{m.google_event_id}`")
                c1.caption(f"Last synced: {format_dt(m.updated_at)}")
                if c2.button("Remove", key=f"cal_rm_{m.id}"):
                    try:
                        with session_scope(factory) as session:
                            client = (
                                GoogleCalendarClient(
                                    session,
                                    student_id=student.id,
                                    settings=settings,
                                    cipher=TokenCipher(settings.token_encryption_key),
                                )
                                if token_view
                                else None
                            )
                            CalendarService.remove_single_mapping(
                                session,
                                student_id=student.id,
                                mapping_id=m.id,
                                client=client,
                                force_local_on_remote_error=(client is None),
                            )
                        _set_flash("success", f"Removed Calendar event mapping for {m.label}.")
                        st.rerun()
                    except (CalendarError, CryptoError) as exc:
                        st.error(str(exc))

        with st.expander("Bulk Cleanup Synced Events", expanded=False):
            clean_scope = st.radio(
                "Cleanup Scope",
                ["disabled_categories", "all_synced"],
                format_func=lambda s: (
                    "Only Disabled Categories"
                    if s == "disabled_categories"
                    else "All Synced Calendar Events"
                ),
                key="cal_bulk_scope",
            )
            confirm_bulk = st.checkbox(
                "Confirm deleting these events from Google Calendar and clearing local mappings",
                value=False,
                key="cal_bulk_confirm",
            )
            if st.button(
                "Run Bulk Cleanup",
                disabled=not confirm_bulk,
                key="cal_bulk_btn",
            ):
                try:
                    with session_scope(factory) as session:
                        client = (
                            GoogleCalendarClient(
                                session,
                                student_id=student.id,
                                settings=settings,
                                cipher=TokenCipher(settings.token_encryption_key),
                            )
                            if token_view
                            else None
                        )
                        res = CalendarService.bulk_cleanup_events(
                            session,
                            student_id=student.id,
                            client=client,
                            scope=clean_scope,
                            confirm_bulk_action=confirm_bulk,
                            delete_remote=(client is not None),
                        )
                    _set_flash(
                        "success" if not res.auth_error else "warning",
                        f"Bulk cleanup removed {res.deleted} event(s)."
                        + (f" Auth warning: {res.auth_error}" if res.auth_error else ""),
                    )
                    st.rerun()
                except (CalendarError, CryptoError) as exc:
                    st.error(str(exc))
