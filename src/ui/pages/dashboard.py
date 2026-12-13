"""Page 1: Upcoming placement drives, deadlines, schedule-change alerts, and inbox sync."""

import streamlit as st

from src.core.config import Settings, get_settings
from src.db.repositories import IngestedEmailRepository, OAuthTokenRepository
from src.db.session import session_scope
from src.services.drive_service import DriveService
from src.services.fcm_client import FirebaseAdminClient
from src.services.notification_service import NotificationService
from src.ui.state import (
    build_sync_orchestrator,
    days_until_label,
    format_dt,
    get_current_student,
    get_session_factory,
)


def _flush_outbox_best_effort(factory, *, student_id: int, settings: Settings) -> str | None:
    """Flush queued push notifications without letting FCM errors abort inbox sync."""
    fcm_client = (
        FirebaseAdminClient(settings.firebase_service_account_path)
        if settings.is_firebase_admin_configured
        else None
    )
    try:
        with session_scope(factory) as session:
            outbox_res = NotificationService.flush_pending_outbox(
                session,
                student_id=student_id,
                fcm_client=fcm_client,
                encryption_key=settings.token_encryption_key,
                app_public_url=settings.app_public_url,
                include_retryable=False,
            )
    except Exception as exc:  # noqa: BLE001 - isolate push dispatch errors from sync result
        return f"Push outbox error: {exc}"

    if outbox_res.sent_logs > 0 or outbox_res.partial_logs > 0:
        return (
            f"Push alerts sent: {outbox_res.sent_logs}"
            + (f", partial: {outbox_res.partial_logs}" if outbox_res.partial_logs else "")
        )
    if outbox_res.pending_unconfigured > 0:
        return (
            f"Push alerts queued in outbox ({outbox_res.pending_unconfigured} pending Firebase setup)."
        )
    if outbox_res.failed_logs > 0:
        return f"Push alerts failed ({outbox_res.failed_logs}); retryable in Notifications."
    return None


def render() -> None:
    student = get_current_student()
    if not student:
        st.warning("Please log in to view your dashboard.")
        return

    st.title("Placement Dashboard")
    st.caption(f"Welcome, {student.full_name} ({student.email})")

    sync_success = st.session_state.pop("dash_sync_success", None)
    sync_warning = st.session_state.pop("dash_sync_warning", None)
    sync_error = st.session_state.pop("dash_sync_error", None)
    if sync_success:
        st.success(sync_success)
    if sync_warning:
        st.warning(sync_warning)
    if sync_error:
        st.error(sync_error)

    settings = get_settings()
    factory = get_session_factory()

    with session_scope(factory) as session:
        if settings.is_firebase_admin_configured:
            NotificationService.flush_pending_outbox(
                session,
                student_id=student.id,
                fcm_client=FirebaseAdminClient(settings.firebase_service_account_path),
                encryption_key=settings.token_encryption_key,
                app_public_url=settings.app_public_url,
                include_retryable=False,
            )
        oauth_record = OAuthTokenRepository.get_for_student(session, student.id, "google")
        drives = DriveService.list_dashboard_drives(session, student_id=student.id)
        review_queue = DriveService.list_review_queue(session, student_id=student.id)
        retryable_error_emails = IngestedEmailRepository.list_retryable_errors_for_student(
            session, student.id, limit=50
        )
        pending_count = len(
            IngestedEmailRepository.list_pending_for_student(session, student.id, limit=1000)
        )

    has_gmail = oauth_record is not None and settings.is_gmail_configured

    col_sync1, col_sync2 = st.columns([2, 3])
    with col_sync1:
        use_mock = not has_gmail
        if has_gmail:
            use_mock = st.checkbox(
                "Use mock email fixtures instead of live Gmail",
                value=False,
                key="dash_use_mock",
            )
        else:
            st.info(
                "Gmail OAuth not connected/configured — sync will use **mock email fixtures**."
            )

    with col_sync2:
        st.caption(
            f"Batch size: **{settings.email_sync_batch_size}** emails/sync | "
            f"AI delay: **{settings.gemini_request_delay_seconds:.1f}s** | "
            f"Pending queue: **{pending_count}**"
        )
        if st.button("Sync Placement Inbox Now", type="primary", use_container_width=True):
            try:
                with session_scope(factory) as session:
                    orchestrator, mode_note = build_sync_orchestrator(
                        session,
                        student_id=student.id,
                        settings=settings,
                        use_mock=use_mock,
                    )
                    summary = orchestrator.sync_student_inbox(
                        session,
                        student_id=student.id,
                        lookback_days=settings.email_sync_lookback_days,
                        max_results=settings.email_sync_max_results,
                        batch_size=settings.email_sync_batch_size,
                        retry_failed=False,
                    )
                if summary.fetched_count == 0 and summary.deferred_pending == 0 and summary.errors and (
                    summary.drives_created == 0 and summary.drives_updated == 0
                ):
                    st.session_state["dash_sync_error"] = (
                        f"Sync failed ({mode_note}): " + "; ".join(summary.errors)
                    )
                else:
                    push_note = _flush_outbox_best_effort(
                        factory, student_id=student.id, settings=settings
                    )
                    st.session_state["dash_sync_success"] = (
                        f"Sync complete ({mode_note}): fetched {summary.fetched_count}, "
                        f"trusted {summary.trusted_sender_count}, "
                        f"AI placement {summary.classified_placement}, "
                        f"ignored {summary.classified_ignored} "
                        f"(rule-filtered {summary.rule_filtered_ignored}), "
                        f"deferred {summary.deferred_pending}, "
                        f"new drives {summary.drives_created}, "
                        f"updated {summary.drives_updated}."
                        + (f" {push_note}" if push_note else "")
                    )
                    if summary.errors:
                        st.session_state["dash_sync_warning"] = (
                            "Some emails had issues: " + "; ".join(summary.errors)
                        )
                st.rerun()
            except Exception as exc:  # noqa: BLE001 - surface sync error to Streamlit UI
                st.session_state["dash_sync_error"] = f"Sync failed: {exc}"
                st.rerun()

    if retryable_error_emails:
        with st.expander(
            f"Failed Emails — Manual Selective Retry ({len(retryable_error_emails)} retryable)",
            expanded=False,
        ):
            st.caption(
                f"Select up to {settings.email_sync_batch_size} failed emails to retry manually. "
                "Automatic bulk retry on sync is disabled to conserve API quota."
            )
            option_map = {
                f"[#{em.id}] {em.subject[:70]} — {em.sender_email} "
                f"(Retries: {em.retry_count}/3"
                + (f" | {em.last_error[:60]}" if em.last_error else "")
                + ")": em.id
                for em in retryable_error_emails
            }
            selected_labels = st.multiselect(
                "Select failed emails to retry",
                options=list(option_map.keys()),
                default=[],
                max_selections=settings.email_sync_batch_size,
                key="dash_retry_select",
            )
            if st.button(
                "Retry Selected Failed Emails",
                disabled=not selected_labels,
                key="dash_retry_selected_btn",
            ):
                selected_ids = [option_map[lbl] for lbl in selected_labels]
                try:
                    with session_scope(factory) as session:
                        orchestrator, mode_note = build_sync_orchestrator(
                            session,
                            student_id=student.id,
                            settings=settings,
                            use_mock=use_mock,
                        )
                        summary = orchestrator.retry_failed_emails(
                            session,
                            student_id=student.id,
                            email_ids=selected_ids,
                            batch_size=settings.email_sync_batch_size,
                        )
                    push_note = _flush_outbox_best_effort(
                        factory, student_id=student.id, settings=settings
                    )
                    st.session_state["dash_sync_success"] = (
                        f"Manual retry complete ({mode_note}): retried {summary.retried_count}, "
                        f"recovered {summary.retried_succeeded}, "
                        f"new drives {summary.drives_created}, updated {summary.drives_updated}."
                        + (f" {push_note}" if push_note else "")
                    )
                    if summary.errors:
                        st.session_state["dash_sync_warning"] = (
                            "Retry errors: " + "; ".join(summary.errors)
                        )
                    st.rerun()
                except Exception as exc:  # noqa: BLE001 - surface retry error to Streamlit UI
                    st.session_state["dash_sync_error"] = f"Retry failed: {exc}"
                    st.rerun()

    # KPI Summary
    unack_alerts = [
        (d, log)
        for d in drives
        for log in d.change_logs
        if not log.is_acknowledged and log.change_type == "schedule_update"
    ]
    registered_count = sum(1 for d in drives if d.registration_status == "registered")

    m1, m2, m3, m4 = st.columns(4)
    m1.metric("Active Drives", len(drives))
    m2.metric("Needs Review", len(review_queue))
    m3.metric("Registered", registered_count)
    m4.metric("Schedule Alerts", len(unack_alerts))

    if unack_alerts:
        st.subheader("Schedule Change Alerts")
        for drive, log in unack_alerts:
            with st.container(border=True):
                c1, c2 = st.columns([4, 1])
                with c1:
                    st.markdown(f"**{drive.company_name}** — {drive.job_role}")
                    for field, diff in log.field_diffs.items():
                        st.write(f"- `{field}` changed: `{diff.get('old')}` -> `{diff.get('new')}`")
                with c2:
                    if st.button("Acknowledge", key=f"ack_{drive.id}_{log.id}"):
                        with session_scope(factory) as session:
                            DriveService.acknowledge_alerts(
                                session, student_id=student.id, drive_id=drive.id
                            )
                        st.rerun()

    st.subheader("Upcoming Drives & Deadlines")
    if not drives:
        st.info(
            "No active drives yet. Configure trusted senders in Settings and click "
            "**Sync Placement Inbox Now**, or add a drive manually in the Review Queue."
        )
        return

    filter_col1, filter_col2 = st.columns(2)
    with filter_col1:
        review_filter = st.selectbox(
            "Filter by Review Status", ["All", "verified", "needs_review"], index=0
        )
    with filter_col2:
        reg_filter = st.selectbox(
            "Filter by Registration",
            ["All", "not_registered", "registered", "opted_out"],
            index=0,
        )

    filtered = [
        d
        for d in drives
        if (review_filter == "All" or d.review_status == review_filter)
        and (reg_filter == "All" or d.registration_status == reg_filter)
    ]

    for drive in filtered:
        with st.container(border=True):
            top1, top2, top3 = st.columns([3, 2, 2])
            with top1:
                st.markdown(f"### {drive.company_name}")
                st.write(f"**Role:** {drive.job_role}")
                st.write(f"**Package:** {drive.package_details or 'Not specified'}")
            with top2:
                st.write(
                    f"**Reg. Deadline:** {format_dt(drive.registration_deadline)} "
                    f"({days_until_label(drive.registration_deadline)})"
                )
                st.write(
                    f"**Drive Date:** {format_dt(drive.drive_date)} "
                    f"({days_until_label(drive.drive_date)})"
                )
            with top3:
                st.write(f"**Review:** `{drive.review_status}`")
                st.write(f"**Registration:** `{drive.registration_status}`")
                st.write(f"**Attendance:** `{drive.attendance_status}`")
            if drive.eligibility_criteria:
                st.caption(f"Eligibility: {drive.eligibility_criteria}")
