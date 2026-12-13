"""Page: Notifications — FCM browser push registration, preferences, and outbox history."""

from urllib.parse import urlparse

import streamlit as st

from src.core.config import Settings, get_settings
from src.core.crypto import CryptoError, sign_push_token
from src.db.session import session_scope
from src.services.fcm_client import FirebaseAdminClient
from src.services.notification_service import NotificationError, NotificationService
from src.ui.state import format_dt, get_current_student, get_session_factory

_FLASH_KEY = "notifications_flash"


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


def _is_localhost_url(url: str) -> bool:
    host = (urlparse(url.strip()).hostname or "").lower()
    return host in ("localhost", "127.0.0.1", "")


def _build_fcm_client(settings: Settings) -> FirebaseAdminClient | None:
    if not settings.is_firebase_admin_configured:
        return None
    return FirebaseAdminClient(settings.firebase_service_account_path)


def render() -> None:
    """Render FCM Push Notification configuration, devices, preferences, and outbox logs."""
    student = get_current_student()
    if not student:
        return

    settings = get_settings()
    factory = get_session_factory()
    fcm_client = _build_fcm_client(settings)

    st.title("Notifications")
    st.caption(
        "Receive free Spark-plan Firebase Cloud Messaging (FCM) alerts on Android Chrome and "
        "desktop browsers for new placement drives, schedule changes, and due study reminders."
    )
    _render_flash()

    # Wireless URL mismatch guard (phone localhost vs tunnel URL)
    if not _is_localhost_url(settings.fcm_push_app_url) and _is_localhost_url(
        settings.app_public_url
    ):
        st.warning(
            "`FCM_PUSH_APP_URL` points to a remote/tunnel URL while `APP_PUBLIC_URL` is still "
            "`localhost`. For wireless Android testing, set `APP_PUBLIC_URL` to your Streamlit "
            "HTTPS tunnel URL in `.env` so tapping a notification opens the dashboard on your phone."
        )

    with session_scope(factory) as session:
        # Automatically recover any queued pending events if Firebase Admin is configured
        if fcm_client is not None:
            NotificationService.flush_pending_outbox(
                session,
                student_id=student.id,
                fcm_client=fcm_client,
                encryption_key=settings.token_encryption_key,
                app_public_url=settings.app_public_url,
                include_retryable=False,
            )

        pref = NotificationService.get_preferences(session, student_id=student.id)
        pref_view = {
            "push_enabled": pref.push_enabled,
            "notify_new_drives": pref.notify_new_drives,
            "notify_schedule_updates": pref.notify_schedule_updates,
            "notify_study_reminders": pref.notify_study_reminders,
            "student_cgpa": pref.student_cgpa,
        }
        devices = NotificationService.list_devices(session, student_id=student.id)
        logs = NotificationService.list_logs(session, student_id=student.id, limit=30)

    # --- Section 1: Setup Readiness & Companion Server Registration ---
    st.subheader("1. Firebase & Device Registration")
    r1, r2, r3 = st.columns(3)
    r1.metric(
        "Firebase Admin SDK",
        "Ready" if settings.is_firebase_admin_configured else "Not Configured",
    )
    r2.metric(
        "Firebase Web / VAPID",
        "Ready" if settings.is_firebase_web_configured else "Not Configured",
    )
    r3.metric(
        "Active Devices",
        sum(1 for d in devices if d.is_active and d.notifications_enabled),
    )

    if not settings.is_firebase_admin_configured or not settings.is_firebase_web_configured:
        st.info(
            "Firebase is currently not fully configured in `.env`. Placement syncs still enqueue "
            "notifications safely in the durable outbox (`pending`) until `FIREBASE_SERVICE_ACCOUNT_PATH` "
            "(stored outside the repository) and `FIREBASE_*` Web/VAPID keys are set."
        )

    push_base = settings.fcm_push_app_url.strip().rstrip("/") or "http://localhost:8502"
    try:
        reg_token = sign_push_token(student.id, settings.token_encryption_key)
        reg_url = f"{push_base}/register?token={reg_token}"
        st.markdown("**Register Current Browser or Android Chrome Device:**")
        st.caption(
            "Ensure the companion push registration server is running locally: "
            "`uvicorn src.push.companion_app:app --host 127.0.0.1 --port 8502`"
        )
        st.link_button(
            "Open Device Registration Page (10-min signed link)",
            reg_url,
            type="primary",
        )
    except CryptoError as exc:
        st.error(f"Cannot mint registration link: {exc}")

    with st.expander("Android Chrome Testing Instructions (Zero Cost)", expanded=False):
        st.markdown(
            "**Option A — USB `adb reverse` (Recommended):**\n"
            "1. Enable USB Debugging on your Android device and connect via USB.\n"
            "2. Run:\n"
            "   - `adb reverse tcp:8501 tcp:8501`\n"
            "   - `adb reverse tcp:8502 tcp:8502`\n"
            "3. Keep `APP_PUBLIC_URL=http://localhost:8501` and `FCM_PUSH_APP_URL=http://localhost:8502`.\n"
            "4. Open `http://localhost:8501` in Android Chrome, sign in, open **Notifications**, "
            "and tap **Open Device Registration Page**.\n\n"
            "**Option B — Wireless HTTPS Quick Tunnels (`cloudflared`, ₹0):**\n"
            "1. Run `cloudflared tunnel --url http://localhost:8501` → set `APP_PUBLIC_URL` in `.env`.\n"
            "2. Run `cloudflared tunnel --url http://localhost:8502` → set `FCM_PUSH_APP_URL` in `.env`.\n"
            "3. Restart Streamlit & companion Uvicorn so registration AND notification click navigation "
            "both resolve over HTTPS on your phone."
        )

    # Quick dispatch actions
    a1, a2, a3 = st.columns(3)
    if a1.button(
        "Send Test Push Notification",
        disabled=not settings.is_firebase_admin_configured,
        key="notif_test_push_btn",
    ):
        try:
            with session_scope(factory) as session:
                dto = NotificationService.send_test_notification(
                    session,
                    student_id=student.id,
                    fcm_client=fcm_client,
                    encryption_key=settings.token_encryption_key,
                    app_public_url=settings.app_public_url,
                )
            if dto.status == "sent":
                _set_flash("success", f"Test notification sent to {dto.sent_count} device(s).")
            elif dto.status == "partial":
                _set_flash(
                    "warning",
                    f"Partial test delivery ({dto.sent_count} succeeded): {dto.last_error}",
                )
            elif dto.status == "skipped":
                _set_flash("warning", dto.last_error or "Test notification skipped.")
            else:
                _set_flash("error", dto.last_error or "Test notification failed.")
            st.rerun()
        except NotificationError as exc:
            st.error(str(exc))

    if a2.button("Check & Send Due Study Reminder", key="notif_study_rem_btn"):
        with session_scope(factory) as session:
            log = NotificationService.enqueue_due_study_reminder(session, student_id=student.id)
            if log is None:
                _set_flash("warning", "No due or overdue pending tasks found in active plans.")
            else:
                res = NotificationService.flush_pending_outbox(
                    session,
                    student_id=student.id,
                    fcm_client=fcm_client,
                    encryption_key=settings.token_encryption_key,
                    app_public_url=settings.app_public_url,
                    include_retryable=False,
                )
                if res.pending_unconfigured > 0:
                    _set_flash(
                        "warning",
                        "Study reminder queued in outbox (pending Firebase Admin setup).",
                    )
                else:
                    _set_flash(
                        "success",
                        f"Study reminder processed (sent: {res.sent_logs}, skipped: {res.skipped_logs}, failed: {res.failed_logs}).",
                    )
        st.rerun()

    if a3.button("Flush / Retry Outbox Now", key="notif_flush_btn"):
        with session_scope(factory) as session:
            res = NotificationService.flush_pending_outbox(
                session,
                student_id=student.id,
                fcm_client=fcm_client,
                encryption_key=settings.token_encryption_key,
                app_public_url=settings.app_public_url,
                include_retryable=True,
            )
        _set_flash(
            "success" if res.failed_logs == 0 and res.pending_unconfigured == 0 else "warning",
            f"Outbox processed: {res.processed_logs} | Sent: {res.sent_logs} | "
            f"Partial: {res.partial_logs} | Failed: {res.failed_logs} | "
            f"Skipped: {res.skipped_logs} | Pending (unconfigured): {res.pending_unconfigured}.",
        )
        st.rerun()

    st.divider()

    # --- Section 2: Preferences & Student CGPA ---
    st.subheader("2. Preferences & Eligibility Targeting")
    with st.form("notif_prefs_form"):
        c1, c2 = st.columns(2)
        p_enabled = c1.checkbox(
            "Enable Push Notifications Globally",
            value=pref_view["push_enabled"],
            key="notif_pref_push",
        )
        p_new = c1.checkbox(
            "Notify for New Placement Drives",
            value=pref_view["notify_new_drives"],
            key="notif_pref_new",
        )
        p_sched = c2.checkbox(
            "Notify for Meaningful Schedule Changes",
            value=pref_view["notify_schedule_updates"],
            key="notif_pref_sched",
        )
        p_study = c2.checkbox(
            "Notify for Due / Overdue Study Reminders",
            value=pref_view["notify_study_reminders"],
            key="notif_pref_study",
        )
        use_cgpa = st.checkbox(
            "Filter alerts using my current CGPA",
            value=pref_view["student_cgpa"] is not None,
            key="notif_pref_use_cgpa",
        )
        cgpa_val = st.number_input(
            "Student CGPA (0.0 – 10.0)",
            min_value=0.0,
            max_value=10.0,
            value=float(pref_view["student_cgpa"])
            if pref_view["student_cgpa"] is not None
            else 7.5,
            step=0.1,
            key="notif_pref_cgpa",
            disabled=not use_cgpa,
        )
        save_prefs = st.form_submit_button("Save Preferences")

    if save_prefs:
        try:
            with session_scope(factory) as session:
                NotificationService.update_preferences(
                    session,
                    student_id=student.id,
                    push_enabled=p_enabled,
                    notify_new_drives=p_new,
                    notify_schedule_updates=p_sched,
                    notify_study_reminders=p_study,
                    student_cgpa=float(cgpa_val) if use_cgpa else None,
                )
            _set_flash("success", "Notification preferences updated.")
            st.rerun()
        except NotificationError as exc:
            st.error(str(exc))

    st.divider()

    # --- Section 3: Registered Devices (Never Prints Raw Tokens) ---
    st.subheader("3. Registered Devices")
    if not devices:
        st.info("No push devices registered yet.")
    else:
        for dev in devices:
            state_str = (
                "Active"
                if (dev.is_active and dev.notifications_enabled)
                else ("Inactive / Expired Token" if not dev.is_active else "Paused by Student")
            )
            with st.container(border=True):
                d1, d2, d3 = st.columns([3, 1, 1])
                d1.markdown(
                    f"**{dev.device_label}** (`{dev.masked_token_id}`) — `{state_str}`"
                )
                d1.caption(f"Last seen: {format_dt(dev.last_seen_at)}")
                toggle_lbl = "Disable" if dev.notifications_enabled else "Enable"
                if d2.button(
                    toggle_lbl,
                    key=f"notif_dev_toggle_{dev.id}",
                    disabled=not dev.is_active,
                ):
                    with session_scope(factory) as session:
                        NotificationService.set_device_enabled(
                            session,
                            student_id=student.id,
                            device_id=dev.id,
                            enabled=not dev.notifications_enabled,
                        )
                    _set_flash("success", f"Updated device '{dev.device_label}'.")
                    st.rerun()
                if d3.button("Remove", key=f"notif_dev_del_{dev.id}"):
                    with session_scope(factory) as session:
                        NotificationService.delete_device(
                            session, student_id=student.id, device_id=dev.id
                        )
                    _set_flash("success", f"Removed device '{dev.device_label}'.")
                    st.rerun()

    st.divider()

    # --- Section 4: Outbox & Per-Device Delivery History ---
    st.subheader("4. Notification Outbox & Delivery History")
    st.caption(
        "Delivery uses at-least-once outbox semantics with per-device tracking and stable collapse "
        "tags. Retries only target unsent or failed devices."
    )
    if not logs:
        st.info("No notification events logged yet.")
    else:
        for log in logs:
            with st.container(border=True):
                l1, l2 = st.columns([4, 1])
                l1.markdown(
                    f"**{log.title}** — `{log.notification_type}` | "
                    f"Status: `{log.status.upper()}` | Sent Devices: `{log.sent_count}` | "
                    f"Attempts: `{log.attempt_count}`"
                )
                l1.write(log.body)
                if log.last_error:
                    l1.caption(f"Note: {log.last_error}")
                l1.caption(f"Dedup Key: `{log.dedup_key}` | Created: {format_dt(log.created_at)}")
                if log.deliveries:
                    summary_parts = [
                        f"Device #{d.device_id}: `{d.status}` ({d.attempt_count}x)"
                        for d in log.deliveries
                    ]
                    l1.caption("Per-Device Status: " + " | ".join(summary_parts))

                if log.status in ("pending", "partial", "failed") and l2.button(
                    "Retry Failed", key=f"notif_retry_log_{log.id}"
                ):
                        with session_scope(factory) as session:
                            new_status = NotificationService.dispatch_log(
                                session,
                                student_id=student.id,
                                log_id=log.id,
                                fcm_client=fcm_client,
                                encryption_key=settings.token_encryption_key,
                                app_public_url=settings.app_public_url,
                            )
                        _set_flash(
                            "success" if new_status == "sent" else "warning",
                            f"Retry outcome for '{log.title}': {new_status}",
                        )
                        st.rerun()
