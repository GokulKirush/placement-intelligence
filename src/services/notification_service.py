"""Service for Milestone 2.5 FCM push notifications, durable outbox, and device security."""

import re
from datetime import UTC, date, datetime

from sqlalchemy.orm import Session

from src.core.crypto import CryptoError, TokenCipher, hash_token
from src.db.base import utc_now
from src.db.models import (
    DriveChangeLog,
    NotificationDelivery,
    NotificationLog,
    NotificationPreference,
    PlacementDrive,
    StudentDevice,
)
from src.db.repositories import (
    NotificationRepository,
    PlacementDriveRepository,
    StudyPlanRepository,
)
from src.schemas.notifications import (
    DeviceViewDTO,
    FCMMessagePayload,
    NotificationDeliveryDTO,
    NotificationLogDTO,
    OutboxFlushSummary,
)
from src.services.fcm_client import FCMClientProtocol, FCMConfigurationError
from src.services.sync_orchestrator import sanitize_error_message

MAX_OUTBOX_ATTEMPTS = 5
_CGPA_PATTERNS = (
    re.compile(
        r"cgpa\s*(?:>=|:|of|above|min(?:imum)?|at\s*least)?\s*(\d+(?:\.\d{1,2})?)",
        re.IGNORECASE,
    ),
    re.compile(r"(\d+(?:\.\d{1,2})?)\s*\+?\s*(?:and\s+above\s+)?cgpa\b", re.IGNORECASE),
)


class NotificationError(Exception):
    """Raised when push device registration, preference validation, or dispatch fails."""


def _utc_dt(dt: datetime | None) -> datetime | None:
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


def _collapse_topic(dedup_key: str) -> str:
    """Return a URL-safe <=32-char collapse topic derived from dedup_key for WebPush."""
    return f"p{hash_token(dedup_key)[:31]}"


def _build_click_url(app_public_url: str, target_path: str) -> str:
    base = (app_public_url or "http://localhost:8501").strip().rstrip("/")
    path = target_path if target_path.startswith("/") else f"/{target_path}"
    return f"{base}{path}"


def evaluate_drive_eligibility(
    student_cgpa: float | None, eligibility_criteria: str | None
) -> tuple[bool, str]:
    """Conservatively check whether student_cgpa satisfies explicit CGPA eligibility rules.

    Unparseable criteria or unset student CGPA default to eligible so valid drives are never dropped.
    """
    if student_cgpa is None:
        return True, "Eligible (student CGPA not configured)"
    if not eligibility_criteria or not eligibility_criteria.strip():
        return True, "Eligible (no explicit CGPA cutoff)"

    parsed_cutoffs: list[float] = []
    for pat in _CGPA_PATTERNS:
        for match in pat.finditer(eligibility_criteria):
            try:
                val = float(match.group(1))
            except ValueError:
                continue
            if 1.0 <= val <= 10.0:
                parsed_cutoffs.append(val)

    if not parsed_cutoffs:
        return True, "Eligible (unparseable or non-CGPA criteria)"

    required = max(parsed_cutoffs)
    if student_cgpa + 1e-9 < required:
        return False, f"Ineligible: student CGPA {student_cgpa:.2f} below required {required:.2f}"
    return True, f"Eligible (CGPA {student_cgpa:.2f} >= {required:.2f})"


def _device_to_dto(device: StudentDevice) -> DeviceViewDTO:
    return DeviceViewDTO(
        id=device.id,
        device_label=device.device_label,
        masked_token_id=f"fcm_{device.token_hash[:10]}",
        notifications_enabled=device.notifications_enabled,
        is_active=device.is_active,
        last_seen_at=_utc_dt(device.last_seen_at) or utc_now(),
        created_at=_utc_dt(device.created_at) or utc_now(),
    )


def _log_to_dto(log: NotificationLog) -> NotificationLogDTO:
    deliveries = [
        NotificationDeliveryDTO(
            device_id=d.device_id,
            status=d.status,
            attempt_count=d.attempt_count,
            last_error=d.last_error,
            sent_at=_utc_dt(d.sent_at),
        )
        for d in sorted(log.deliveries, key=lambda item: item.id)
    ]
    return NotificationLogDTO(
        id=log.id,
        notification_type=log.notification_type,
        dedup_key=log.dedup_key,
        target_path=log.target_path,
        title=log.title,
        body=log.body,
        status=log.status,
        sent_count=log.sent_count,
        attempt_count=log.attempt_count,
        last_error=log.last_error,
        created_at=_utc_dt(log.created_at) or utc_now(),
        updated_at=_utc_dt(log.updated_at) or utc_now(),
        deliveries=deliveries,
    )


class NotificationService:
    """Manages encrypted FCM devices, preferences, transactional outbox, and at-least-once push."""

    # --- Preferences ---
    @staticmethod
    def get_preferences(session: Session, *, student_id: int) -> NotificationPreference:
        return NotificationRepository.get_or_create_preferences(session, student_id)

    @staticmethod
    def update_preferences(
        session: Session,
        *,
        student_id: int,
        push_enabled: bool,
        notify_new_drives: bool,
        notify_schedule_updates: bool,
        notify_study_reminders: bool,
        student_cgpa: float | None,
    ) -> NotificationPreference:
        if student_cgpa is not None and not (0.0 <= student_cgpa <= 10.0):
            raise NotificationError("Student CGPA must be between 0.0 and 10.0.")
        pref = NotificationRepository.get_or_create_preferences(session, student_id)
        pref.push_enabled = bool(push_enabled)
        pref.notify_new_drives = bool(notify_new_drives)
        pref.notify_schedule_updates = bool(notify_schedule_updates)
        pref.notify_study_reminders = bool(notify_study_reminders)
        pref.student_cgpa = round(float(student_cgpa), 2) if student_cgpa is not None else None
        session.flush()
        return pref

    # --- Device Token Registration (Encrypted + Hashed) ---
    @staticmethod
    def register_device(
        session: Session,
        *,
        student_id: int,
        fcm_token: str,
        encryption_key: str,
        device_label: str = "Browser",
    ) -> DeviceViewDTO:
        raw_token = (fcm_token or "").strip()
        if len(raw_token) < 10 or len(raw_token) > 4096 or any(ch.isspace() for ch in raw_token):
            raise NotificationError("Invalid FCM registration token format.")

        clean_label = (device_label or "Browser").strip()[:150] or "Browser"
        try:
            cipher = TokenCipher(encryption_key)
            encrypted = cipher.encrypt(raw_token)
        except CryptoError as exc:
            raise NotificationError(str(exc)) from exc

        token_digest = hash_token(raw_token)
        device = NotificationRepository.upsert_device(
            session,
            student_id=student_id,
            token_hash=token_digest,
            encrypted_fcm_token=encrypted,
            device_label=clean_label,
            seen_at=utc_now(),
        )
        return _device_to_dto(device)

    @staticmethod
    def list_devices(session: Session, *, student_id: int) -> list[DeviceViewDTO]:
        devices = NotificationRepository.list_devices_for_student(session, student_id)
        return [_device_to_dto(d) for d in devices]

    @staticmethod
    def set_device_enabled(
        session: Session, *, student_id: int, device_id: int, enabled: bool
    ) -> DeviceViewDTO:
        device = NotificationRepository.get_device_for_student(session, student_id, device_id)
        if not device:
            raise NotificationError("Device not found or access denied.")
        device.notifications_enabled = bool(enabled)
        session.flush()
        return _device_to_dto(device)

    @staticmethod
    def rename_device(
        session: Session, *, student_id: int, device_id: int, device_label: str
    ) -> DeviceViewDTO:
        device = NotificationRepository.get_device_for_student(session, student_id, device_id)
        if not device:
            raise NotificationError("Device not found or access denied.")
        clean_label = (device_label or "").strip()
        if len(clean_label) < 2 or len(clean_label) > 150:
            raise NotificationError("Device label must be between 2 and 150 characters.")
        device.device_label = clean_label
        session.flush()
        return _device_to_dto(device)

    @staticmethod
    def delete_device(session: Session, *, student_id: int, device_id: int) -> bool:
        device = NotificationRepository.get_device_for_student(session, student_id, device_id)
        if not device:
            raise NotificationError("Device not found or access denied.")
        NotificationRepository.delete_device(session, device)
        return True

    # --- Transactional Outbox Enqueue Helpers ---
    @staticmethod
    def enqueue_new_drive(
        session: Session, *, student_id: int, drive: PlacementDrive
    ) -> tuple[NotificationLog, bool]:
        deadline_str = (
            f" | Apply by {drive.registration_deadline.strftime('%Y-%m-%d %H:%M')}"
            if drive.registration_deadline
            else ""
        )
        date_str = (
            f" | Drive {drive.drive_date.strftime('%Y-%m-%d')}" if drive.drive_date else ""
        )
        title = f"New Drive: {drive.company_name}"
        body = f"{drive.job_role}{date_str}{deadline_str}"
        return NotificationRepository.enqueue_log(
            session,
            student_id=student_id,
            notification_type="new_drive",
            dedup_key=f"new_drive:{drive.id}",
            title=title,
            body=body,
            target_path="/review",
            drive_id=drive.id,
        )

    @staticmethod
    def enqueue_schedule_update(
        session: Session,
        *,
        student_id: int,
        drive: PlacementDrive,
        change_log: DriveChangeLog,
    ) -> tuple[NotificationLog, bool]:
        changed_labels: list[str] = []
        diffs = change_log.field_diffs or {}
        if "drive_date" in diffs:
            changed_labels.append("drive date")
        if "registration_deadline" in diffs:
            changed_labels.append("registration deadline")
        summary = ", ".join(changed_labels) if changed_labels else "schedule"
        title = f"Schedule Update: {drive.company_name}"
        body = f"{drive.job_role} — updated {summary}. Review latest dates."
        return NotificationRepository.enqueue_log(
            session,
            student_id=student_id,
            notification_type="schedule_update",
            dedup_key=f"schedule_update:{drive.id}:{change_log.id}",
            title=title,
            body=body,
            target_path="/review",
            drive_id=drive.id,
            change_log_id=change_log.id,
        )

    @staticmethod
    def enqueue_due_study_reminder(
        session: Session,
        *,
        student_id: int,
        reference_date: date | None = None,
    ) -> NotificationLog | None:
        today = reference_date or datetime.now(UTC).date()
        plans = StudyPlanRepository.list_plans_for_student(
            session, student_id, active_only=True
        )
        due_tasks = [
            task
            for plan in plans
            for task in plan.tasks
            if task.status == "pending" and task.scheduled_date <= today
        ]
        if not due_tasks:
            return None
        overdue_count = sum(1 for t in due_tasks if t.scheduled_date < today)
        due_today_count = len(due_tasks) - overdue_count
        title = f"Study Reminder: {len(due_tasks)} task(s) need attention"
        body = f"{due_today_count} due today, {overdue_count} overdue in your active study plans."
        log, _ = NotificationRepository.enqueue_log(
            session,
            student_id=student_id,
            notification_type="study_reminder",
            dedup_key=f"study_reminder:{student_id}:{today.isoformat()}",
            title=title,
            body=body,
            target_path="/study-plan",
        )
        return log

    # --- Outbox Dispatch & Partial-Retry State Machine ---
    @staticmethod
    def flush_pending_outbox(
        session: Session,
        *,
        student_id: int,
        fcm_client: FCMClientProtocol | None,
        encryption_key: str,
        app_public_url: str = "http://localhost:8501",
        include_retryable: bool = False,
        commit_per_device: bool = True,
    ) -> OutboxFlushSummary:
        """Process queued outbox events with at-least-once delivery and per-device checkpoints."""
        summary = OutboxFlushSummary()
        logs = NotificationRepository.list_pending_outbox_logs(
            session,
            student_id,
            include_retryable=include_retryable,
            max_attempts=MAX_OUTBOX_ATTEMPTS,
        )
        for log in logs:
            if fcm_client is None:
                if log.status == "pending":
                    log.last_error = (
                        "Firebase Admin SDK is not configured; notification queued for later delivery."
                    )
                    summary.pending_unconfigured += 1
                    session.flush()
                continue

            outcome = NotificationService.dispatch_log(
                session,
                student_id=student_id,
                log_id=log.id,
                fcm_client=fcm_client,
                encryption_key=encryption_key,
                app_public_url=app_public_url,
                commit_per_device=commit_per_device,
            )
            summary.processed_logs += 1
            if outcome == "sent":
                summary.sent_logs += 1
            elif outcome == "partial":
                summary.partial_logs += 1
            elif outcome == "failed":
                summary.failed_logs += 1
            elif outcome == "skipped":
                summary.skipped_logs += 1

        return summary

    @staticmethod
    def _check_targeting_eligibility(
        session: Session, *, student_id: int, log: NotificationLog
    ) -> tuple[bool, str | None]:
        pref = NotificationRepository.get_or_create_preferences(session, student_id)
        if not pref.push_enabled:
            return False, "Skipped: push notifications disabled by student."
        if log.notification_type == "new_drive" and not pref.notify_new_drives:
            return False, "Skipped: new drive notifications disabled."
        if log.notification_type == "schedule_update" and not pref.notify_schedule_updates:
            return False, "Skipped: schedule update notifications disabled."
        if log.notification_type == "study_reminder" and not pref.notify_study_reminders:
            return False, "Skipped: study reminder notifications disabled."

        if log.drive_id is not None:
            drive = PlacementDriveRepository.get_for_student(session, student_id, log.drive_id)
            if drive is not None:
                eligible, reason = evaluate_drive_eligibility(
                    pref.student_cgpa, drive.eligibility_criteria
                )
                if not eligible:
                    return False, f"Skipped: {reason}"
                if log.notification_type == "schedule_update":
                    prior_new = NotificationRepository.get_log_by_dedup_key(
                        session, student_id, f"new_drive:{drive.id}"
                    )
                    prior_alerted = prior_new is not None and prior_new.status in ("sent", "partial")
                    has_interest = drive.registration_status == "registered" or (
                        drive.attendance_status == "attended"
                    )
                    if not prior_alerted and not has_interest:
                        return (
                            False,
                            "Skipped: schedule update has no prior new-drive alert or registered interest.",
                        )
        return True, None

    @staticmethod
    def dispatch_log(
        session: Session,
        *,
        student_id: int,
        log_id: int,
        fcm_client: FCMClientProtocol | None,
        encryption_key: str,
        app_public_url: str = "http://localhost:8501",
        commit_per_device: bool = True,
    ) -> str:
        """Dispatch or retry one outbox NotificationLog strictly targeting unsent devices."""
        log = NotificationRepository.get_log_for_student(session, student_id, log_id)
        if not log:
            raise NotificationError("Notification log not found or access denied.")

        if log.status in ("sent", "skipped"):
            return log.status

        if fcm_client is None:
            log.last_error = (
                "Firebase Admin SDK is not configured; notification queued for later delivery."
            )
            session.flush()
            return log.status

        # 1. Domain preference, eligibility & schedule-targeting checks (genuine skips only)
        should_send, skip_reason = NotificationService._check_targeting_eligibility(
            session, student_id=student_id, log=log
        )
        if not should_send:
            log.status = "skipped"
            log.last_error = (skip_reason or "Skipped by preferences")[:300]
            session.flush()
            if commit_per_device:
                session.commit()
            return log.status

        # 2. Active enabled devices check
        active_devices = NotificationRepository.list_devices_for_student(
            session, student_id, active_only=True
        )
        if not active_devices:
            # If a partial log already delivered to some device that was later removed, keep sent_count intact
            existing_sent = sum(1 for d in log.deliveries if d.status == "sent")
            if existing_sent > 0:
                log.sent_count = existing_sent
                log.status = "sent"
            else:
                log.status = "skipped"
                log.last_error = "Skipped: no active notification-enabled devices registered."
            session.flush()
            if commit_per_device:
                session.commit()
            return log.status

        # 3. Validate cipher before dispatching
        try:
            cipher = TokenCipher(encryption_key)
        except CryptoError as exc:
            log.attempt_count += 1
            log.status = "failed"
            log.last_error = sanitize_error_message(exc)
            session.flush()
            if commit_per_device:
                session.commit()
            return log.status

        # 4. Ensure per-device tracking records and select ONLY unsent active devices
        target_pairs: list[tuple[StudentDevice, NotificationDelivery]] = []
        for device in active_devices:
            delivery = NotificationRepository.get_or_create_delivery(
                session,
                notification_log_id=log.id,
                student_id=student_id,
                device_id=device.id,
            )
            # NEVER resend to devices that already have a committed 'sent' delivery
            if delivery.status == "sent":
                continue
            if delivery.status in ("pending", "failed"):
                target_pairs.append((device, delivery))

        payload = FCMMessagePayload(
            title=log.title,
            body=log.body,
            tag=log.dedup_key,
            collapse_topic=_collapse_topic(log.dedup_key),
            target_path=log.target_path,
            click_url=_build_click_url(app_public_url, log.target_path),
            notification_type=log.notification_type,
        )

        log.attempt_count += 1
        last_err: str | None = None

        for device, delivery in target_pairs:
            try:
                raw_token = cipher.decrypt(device.encrypted_fcm_token)
                result = fcm_client.send_to_token(raw_token, payload)
                delivery.attempt_count += 1
                if result.outcome == "sent":
                    delivery.status = "sent"
                    delivery.provider_message_id = result.provider_message_id
                    delivery.sent_at = utc_now()
                    delivery.last_error = None
                elif result.outcome == "invalid_token":
                    delivery.status = "invalid_token"
                    delivery.last_error = (result.error or "Invalid registration token")[:300]
                    device.is_active = False
                    last_err = delivery.last_error
                else:
                    delivery.status = "failed"
                    delivery.last_error = (result.error or "Transient FCM error")[:300]
                    last_err = delivery.last_error
            except (CryptoError, FCMConfigurationError) as exc:
                delivery.attempt_count += 1
                delivery.status = "failed"
                delivery.last_error = sanitize_error_message(exc)
                last_err = delivery.last_error

            session.flush()
            if commit_per_device:
                session.commit()

        # 5. Aggregate final status across all deliveries for this outbox event
        all_deliveries = NotificationRepository.list_deliveries_for_log(session, log.id)
        active_ids = {d.id for d in active_devices}
        sent_total = sum(1 for d in all_deliveries if d.status == "sent")
        recoverable_failed = sum(
            1 for d in all_deliveries if d.status == "failed" and d.device_id in active_ids
        )

        log.sent_count = sent_total
        if sent_total > 0 and recoverable_failed == 0:
            log.status = "sent"
            log.last_error = None
        elif sent_total > 0 and recoverable_failed > 0:
            log.status = "partial"
            log.last_error = last_err or "Partial delivery: some device(s) failed and can retry."
        else:
            log.status = "failed"
            log.last_error = last_err or "All device delivery attempts failed."

        session.flush()
        if commit_per_device:
            session.commit()
        return log.status

    @staticmethod
    def send_test_notification(
        session: Session,
        *,
        student_id: int,
        fcm_client: FCMClientProtocol | None,
        encryption_key: str,
        app_public_url: str = "http://localhost:8501",
    ) -> NotificationLogDTO:
        """Create and dispatch an explicit on-demand test notification."""
        if fcm_client is None:
            raise NotificationError(
                "Firebase Admin SDK is not configured. Set FIREBASE_SERVICE_ACCOUNT_PATH in .env."
            )
        ts = int(utc_now().timestamp() * 1000)
        log, _ = NotificationRepository.enqueue_log(
            session,
            student_id=student_id,
            notification_type="study_reminder",
            dedup_key=f"test_push:{student_id}:{ts}",
            title="Test Alert — Placement Intelligence",
            body="Push notifications are active for this device.",
            target_path="/notifications",
        )
        NotificationService.dispatch_log(
            session,
            student_id=student_id,
            log_id=log.id,
            fcm_client=fcm_client,
            encryption_key=encryption_key,
            app_public_url=app_public_url,
            commit_per_device=True,
        )
        refreshed = NotificationRepository.get_log_for_student(session, student_id, log.id)
        return _log_to_dto(refreshed or log)

    @staticmethod
    def list_logs(
        session: Session, *, student_id: int, limit: int = 50
    ) -> list[NotificationLogDTO]:
        logs = NotificationRepository.list_logs_for_student(session, student_id, limit=limit)
        return [_log_to_dto(log) for log in logs]
