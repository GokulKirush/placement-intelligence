"""Google Calendar synchronization, strict DST/temporal resolution, and cleanup service."""

import hashlib
import json
from datetime import UTC, date, datetime, timedelta, timezone
from typing import Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError, available_timezones

from sqlalchemy.orm import Session

from src.db.base import utc_now
from src.db.models import (
    CalendarEvent,
    CalendarPreference,
)
from src.db.repositories import (
    CalendarEventRepository,
    CalendarPreferenceRepository,
    OAuthTokenRepository,
    PlacementDriveRepository,
    StudyPlanRepository,
)
from src.schemas.calendar import (
    CalendarEventPayload,
    CalendarMappingViewDTO,
    CalendarSyncResult,
    FallbackOccurrenceOption,
    LegacyConfirmationItemDTO,
    SyncCandidateDTO,
)
from src.services.google_calendar_client import (
    CALENDAR_PROVIDER,
    CalendarAuthError,
    CalendarClientProtocol,
    CalendarError,
    CalendarNotFoundError,
    CalendarQuotaError,
)
from src.services.sync_orchestrator import sanitize_error_message

DRIVE_DEFAULT_DURATION_MINUTES = 120
ROUND_DEFAULT_DURATION_MINUTES = 60
DEADLINE_DEFAULT_DURATION_MINUTES = 30
MIN_SYNC_WINDOW_DAYS = 1
MAX_SYNC_WINDOW_DAYS = 60


class CalendarDateError(CalendarError):
    """Raised when an invalid, naive, or DST-nonexistent timestamp is encountered."""


class AmbiguousLocalTimeError(CalendarDateError):
    """Raised on DST fall-back overlap until the student chooses fold=0 or fold=1."""

    def __init__(self, message: str, *, options: list[FallbackOccurrenceOption]) -> None:
        super().__init__(message)
        self.options = options


def validate_iana_timezone(tz_name: str) -> ZoneInfo:
    """Validate and return a ZoneInfo object; reject invalid or empty timezone names."""
    clean = (tz_name or "").strip()
    if not clean:
        raise CalendarDateError("Timezone cannot be empty.")
    try:
        tz = ZoneInfo(clean)
    except ZoneInfoNotFoundError as exc:
        raise CalendarDateError(f"Invalid IANA timezone: {clean}") from exc
    all_zones = available_timezones()
    if all_zones and clean not in all_zones and clean != "UTC":
        raise CalendarDateError(f"Unsupported timezone name: {clean}")
    return tz


def resolve_local_confirmation_datetime(
    local_wall_dt: datetime,
    *,
    timezone_name: str,
    selected_fold: int | None = None,
) -> datetime:
    """Validate naive local wall time against IANA DST transitions and return aware UTC.

    - Rejects nonexistent spring-forward times cleanly (`CalendarDateError`).
    - Rejects ambiguous fall-back times unless `selected_fold` is explicitly 0 or 1 (`AmbiguousLocalTimeError`).
    """
    tz = validate_iana_timezone(timezone_name)
    if local_wall_dt.tzinfo is not None and local_wall_dt.utcoffset() is not None:
        return local_wall_dt.astimezone(UTC)

    wall_naive = local_wall_dt.replace(tzinfo=None)
    dt0 = wall_naive.replace(tzinfo=tz, fold=0)
    dt1 = wall_naive.replace(tzinfo=tz, fold=1)

    utc0 = dt0.astimezone(UTC)
    utc1 = dt1.astimezone(UTC)
    rt0 = utc0.astimezone(tz)

    # Check DST spring-forward nonexistent gap
    if rt0.replace(tzinfo=None) != wall_naive:
        raise CalendarDateError(
            f"Local wall time {wall_naive.strftime('%Y-%m-%d %H:%M')} does not exist in "
            f"{timezone_name} due to a DST spring-forward transition."
        )

    # Check DST fall-back ambiguous overlap
    if utc0 != utc1:
        options = [
            FallbackOccurrenceOption(
                fold=0,
                utc_offset_label=dt0.strftime("%Z (UTC%z)"),
                utc_iso=utc0.isoformat(),
                local_display=f"{dt0.strftime('%Y-%m-%d %H:%M %Z (UTC%z)')} → {utc0.strftime('%H:%M UTC')}",
            ),
            FallbackOccurrenceOption(
                fold=1,
                utc_offset_label=dt1.strftime("%Z (UTC%z)"),
                utc_iso=utc1.isoformat(),
                local_display=f"{dt1.strftime('%Y-%m-%d %H:%M %Z (UTC%z)')} → {utc1.strftime('%H:%M UTC')}",
            ),
        ]
        if selected_fold not in (0, 1):
            raise AmbiguousLocalTimeError(
                f"Local wall time {wall_naive.strftime('%Y-%m-%d %H:%M')} occurs twice in "
                f"{timezone_name} (DST fall-back). Select which occurrence you intended.",
                options=options,
            )
        chosen = dt0 if selected_fold == 0 else dt1
        return chosen.astimezone(UTC)

    if selected_fold not in (None, 0, 1):
        raise CalendarDateError("Invalid fold selection; must be 0 or 1.")
    return utc0


def resolve_entity_temporal(
    value: datetime | date | None,
    *,
    kind: str | None = None,
    offset_minutes: int | None = None,
    is_date_only_type: bool = False,
) -> tuple[bool, date | None, datetime | None]:
    """Resolve an ORM field + sibling provenance metadata into `(is_all_day, date_val, utc_dt)`.

    Keeps UTC restoration strictly governed by explicit sibling `kind`/`offset_minutes` rather
    than guessing from midnight hours or raw naive SQLite reads.
    """
    if value is None:
        raise CalendarDateError("Schedule value is unset.")

    if is_date_only_type or (isinstance(value, date) and not isinstance(value, datetime)):
        if isinstance(value, datetime):
            raise CalendarDateError("Expected date-only value, received datetime.")
        return True, value, None

    if kind in (None, "unset", "legacy_ambiguous"):
        raise CalendarDateError(
            "Timestamp provenance is unconfirmed (legacy_ambiguous or unset); explicit "
            "confirmation is required before Calendar synchronization."
        )

    if kind == "date_only":
        return True, value.date(), None

    if kind == "timed_utc":
        if value.tzinfo is not None and value.utcoffset() is not None:
            return False, None, value.astimezone(UTC)
        # SQLite drops '+00:00' on reads; safe ONLY because sibling kind == 'timed_utc'.
        return False, None, value.replace(tzinfo=UTC)

    if kind == "timed_offset":
        if offset_minutes is None:
            raise CalendarDateError("Missing verified offset_minutes for timed_offset record.")
        if value.tzinfo is not None and value.utcoffset() is not None:
            return False, None, value.astimezone(UTC)
        fixed_tz = timezone(timedelta(minutes=int(offset_minutes)))
        return False, None, value.replace(tzinfo=fixed_tz).astimezone(UTC)

    raise CalendarDateError(f"Unknown schedule provenance kind: {kind}")


def convert_utc_to_timezone(
    utc_dt: datetime,
    *,
    timezone_name: str,
    duration_minutes: int,
) -> tuple[datetime, datetime]:
    """Convert a strictly aware datetime to target IANA timezone cleanly across DST transitions."""
    if utc_dt.tzinfo is None or utc_dt.utcoffset() is None:
        raise CalendarDateError(
            "Naive datetime passed to timezone converter without explicit timezone provenance."
        )
    tz = validate_iana_timezone(timezone_name)
    start_utc = utc_dt.astimezone(UTC)
    end_utc = start_utc + timedelta(minutes=duration_minutes)
    return start_utc.astimezone(tz), end_utc.astimezone(tz)


def _compute_payload_hash(payload: CalendarEventPayload) -> str:
    canonical = {
        "summary": payload.summary,
        "description": payload.description,
        "is_all_day": payload.is_all_day,
        "all_day_date": payload.all_day_date.isoformat() if payload.all_day_date else None,
        "start_dt": payload.start_dt.isoformat() if payload.start_dt else None,
        "end_dt": payload.end_dt.isoformat() if payload.end_dt else None,
        "timezone": payload.timezone,
    }
    return hashlib.sha256(
        json.dumps(canonical, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()


class CalendarService:
    """Student-scoped Google Calendar preferences, legacy confirmation, sync, and cleanup."""

    @staticmethod
    def get_preferences(
        session: Session, *, student_id: int, default_timezone: str = "Asia/Kolkata"
    ) -> CalendarPreference:
        return CalendarPreferenceRepository.get_or_create_for_student(
            session, student_id, default_timezone=default_timezone
        )

    @staticmethod
    def update_preferences(
        session: Session,
        *,
        student_id: int,
        sync_drives: bool,
        sync_deadlines: bool,
        sync_rounds: bool,
        sync_study_tasks: bool,
        sync_window_days: int,
        timezone_name: str,
    ) -> CalendarPreference:
        validate_iana_timezone(timezone_name)
        if not (MIN_SYNC_WINDOW_DAYS <= sync_window_days <= MAX_SYNC_WINDOW_DAYS):
            raise CalendarError(
                f"Sync window must be between {MIN_SYNC_WINDOW_DAYS} and "
                f"{MAX_SYNC_WINDOW_DAYS} days."
            )
        pref = CalendarPreferenceRepository.get_or_create_for_student(session, student_id)
        pref.sync_drives = bool(sync_drives)
        pref.sync_deadlines = bool(sync_deadlines)
        pref.sync_rounds = bool(sync_rounds)
        pref.sync_study_tasks = bool(sync_study_tasks)
        pref.sync_window_days = int(sync_window_days)
        pref.timezone = timezone_name.strip()
        session.flush()
        return pref

    @staticmethod
    def list_legacy_ambiguous_fields(
        session: Session, *, student_id: int
    ) -> list[LegacyConfirmationItemDTO]:
        drives = PlacementDriveRepository.list_for_student(
            session, student_id, include_archived=False, include_dismissed=False
        )
        items: list[LegacyConfirmationItemDTO] = []
        for drive in drives:
            if drive.drive_date is not None and drive.drive_date_kind == "legacy_ambiguous":
                items.append(
                    LegacyConfirmationItemDTO(
                        record_kind="drive",
                        record_id=drive.id,
                        field_name="drive_date",
                        label=f"{drive.company_name} ({drive.job_role}) — Drive Date",
                        raw_display=drive.drive_date.strftime("%Y-%m-%d %H:%M"),
                        current_kind=drive.drive_date_kind,
                    )
                )
            if (
                drive.registration_deadline is not None
                and drive.deadline_kind == "legacy_ambiguous"
            ):
                items.append(
                    LegacyConfirmationItemDTO(
                        record_kind="drive",
                        record_id=drive.id,
                        field_name="registration_deadline",
                        label=f"{drive.company_name} ({drive.job_role}) — Registration Deadline",
                        raw_display=drive.registration_deadline.strftime("%Y-%m-%d %H:%M"),
                        current_kind=drive.deadline_kind,
                    )
                )
            for rnd in drive.rounds:
                if rnd.scheduled_at is not None and rnd.scheduled_at_kind == "legacy_ambiguous":
                    items.append(
                        LegacyConfirmationItemDTO(
                            record_kind="round",
                            record_id=rnd.id,
                            field_name="scheduled_at",
                            label=f"{drive.company_name} — {rnd.round_name}",
                            raw_display=rnd.scheduled_at.strftime("%Y-%m-%d %H:%M"),
                            current_kind=rnd.scheduled_at_kind,
                        )
                    )
        return items

    @staticmethod
    def confirm_legacy_schedule_field(
        session: Session,
        *,
        student_id: int,
        record_kind: Literal["drive", "round"],
        record_id: int,
        field_name: Literal["drive_date", "registration_deadline", "scheduled_at"],
        mode: Literal["date_only", "timed"],
        timezone_name: str = "Asia/Kolkata",
        selected_fold: int | None = None,
        override_wall_dt: datetime | None = None,
    ) -> None:
        """Confirm a legacy_ambiguous field without modifying anything if validation fails."""
        if record_kind == "drive":
            drive = PlacementDriveRepository.get_for_student(session, student_id, record_id)
            if not drive:
                raise CalendarError("Placement drive not found or access denied.")
            if field_name not in ("drive_date", "registration_deadline"):
                raise CalendarDateError(f"Invalid drive field name: {field_name}")
            current_val = getattr(drive, field_name)
            if current_val is None and override_wall_dt is None:
                raise CalendarDateError("Cannot confirm an empty date/time field.")

            kind_col = "drive_date_kind" if field_name == "drive_date" else "deadline_kind"
            off_col = (
                "drive_date_offset_minutes"
                if field_name == "drive_date"
                else "deadline_offset_minutes"
            )

            if mode == "date_only":
                setattr(drive, kind_col, "date_only")
                setattr(drive, off_col, None)
                session.flush()
                return

            wall_dt = override_wall_dt if override_wall_dt is not None else current_val
            confirmed_utc = resolve_local_confirmation_datetime(
                wall_dt,
                timezone_name=timezone_name,
                selected_fold=selected_fold,
            )
            setattr(drive, field_name, confirmed_utc)
            setattr(drive, kind_col, "timed_utc")
            setattr(drive, off_col, 0)
            session.flush()
            return

        if record_kind == "round":
            if field_name != "scheduled_at":
                raise CalendarDateError("Selection rounds only support scheduled_at confirmation.")
            if mode != "timed":
                raise CalendarDateError("Selection round scheduled_at must be a timed event.")
            rnd = PlacementDriveRepository.get_round_for_student(session, student_id, record_id)
            if not rnd:
                raise CalendarError("Selection round not found or access denied.")
            if rnd.scheduled_at is None and override_wall_dt is None:
                raise CalendarDateError("Cannot confirm an empty round scheduled_at.")

            wall_dt = override_wall_dt if override_wall_dt is not None else rnd.scheduled_at
            confirmed_utc = resolve_local_confirmation_datetime(
                wall_dt,
                timezone_name=timezone_name,
                selected_fold=selected_fold,
            )
            rnd.scheduled_at = confirmed_utc
            rnd.scheduled_at_kind = "timed_utc"
            rnd.scheduled_at_offset_minutes = 0
            session.flush()
            return

        raise CalendarError(f"Unsupported record_kind: {record_kind}")

    @staticmethod
    def build_payload_from_fields(
        *,
        student_id: int,
        entity_type: Literal["drive", "drive_deadline", "drive_round", "study_task"],
        entity_id: int,
        summary: str,
        description: str,
        value: datetime | date | None,
        kind: str | None = None,
        offset_minutes: int | None = None,
        is_date_only_type: bool = False,
        timezone_name: str = "Asia/Kolkata",
        duration_minutes: int = 60,
    ) -> CalendarEventPayload:
        """Build a canonical, hash-stamped CalendarEventPayload enforcing temporal rules."""
        validate_iana_timezone(timezone_name)
        is_all_day, all_day_date, utc_dt = resolve_entity_temporal(
            value,
            kind=kind,
            offset_minutes=offset_minutes,
            is_date_only_type=is_date_only_type,
        )
        entity_key = f"{student_id}:{entity_type}:{entity_id}"
        if is_all_day:
            payload = CalendarEventPayload(
                entity_type=entity_type,
                entity_id=entity_id,
                entity_key=entity_key,
                summary=summary[:250],
                description=description,
                is_all_day=True,
                all_day_date=all_day_date,
                start_dt=None,
                end_dt=None,
                timezone=timezone_name,
            )
        else:
            assert utc_dt is not None
            start_local, end_local = convert_utc_to_timezone(
                utc_dt,
                timezone_name=timezone_name,
                duration_minutes=duration_minutes,
            )
            payload = CalendarEventPayload(
                entity_type=entity_type,
                entity_id=entity_id,
                entity_key=entity_key,
                summary=summary[:250],
                description=description,
                is_all_day=False,
                all_day_date=None,
                start_dt=start_local,
                end_dt=end_local,
                timezone=timezone_name,
            )
        payload.payload_hash = _compute_payload_hash(payload)
        return payload

    @staticmethod
    def _collect_eligible_entities(
        session: Session,
        *,
        student_id: int,
        pref: CalendarPreference,
        reference_date: date | None = None,
    ) -> tuple[list[CalendarEventPayload], dict[tuple[str, int], str], list[str]]:
        """Collect eligible active items for Calendar sync plus warning list for legacy items."""
        tz = validate_iana_timezone(pref.timezone)
        today_local = reference_date or utc_now().astimezone(tz).date()
        window_end = today_local + timedelta(days=pref.sync_window_days)

        payloads: list[CalendarEventPayload] = []
        valid_labels: dict[tuple[str, int], str] = {}
        warnings: list[str] = []

        drives = PlacementDriveRepository.list_for_student(
            session, student_id, include_archived=False, include_dismissed=False
        )
        active_drives = [d for d in drives if d.final_outcome == "ongoing"]

        for drive in active_drives:
            if pref.sync_drives and drive.drive_date is not None:
                lbl = f"Drive: {drive.company_name} — {drive.job_role}"
                try:
                    payload = CalendarService.build_payload_from_fields(
                        student_id=student_id,
                        entity_type="drive",
                        entity_id=drive.id,
                        summary=lbl,
                        description=(
                            f"Role: {drive.job_role}\n"
                            f"Package: {drive.package_details or 'Not specified'}\n"
                            f"Eligibility: {drive.eligibility_criteria or 'Not specified'}"
                        ),
                        value=drive.drive_date,
                        kind=drive.drive_date_kind,
                        offset_minutes=drive.drive_date_offset_minutes,
                        timezone_name=pref.timezone,
                        duration_minutes=DRIVE_DEFAULT_DURATION_MINUTES,
                    )
                    payloads.append(payload)
                    valid_labels[("drive", drive.id)] = lbl
                except CalendarDateError as exc:
                    warnings.append(f"{lbl}: {exc}")

            if pref.sync_deadlines and drive.registration_deadline is not None:
                lbl = f"Deadline: {drive.company_name} — {drive.job_role}"
                try:
                    payload = CalendarService.build_payload_from_fields(
                        student_id=student_id,
                        entity_type="drive_deadline",
                        entity_id=drive.id,
                        summary=lbl,
                        description=f"Registration deadline for {drive.company_name} ({drive.job_role}).",
                        value=drive.registration_deadline,
                        kind=drive.deadline_kind,
                        offset_minutes=drive.deadline_offset_minutes,
                        timezone_name=pref.timezone,
                        duration_minutes=DEADLINE_DEFAULT_DURATION_MINUTES,
                    )
                    payloads.append(payload)
                    valid_labels[("drive_deadline", drive.id)] = lbl
                except CalendarDateError as exc:
                    warnings.append(f"{lbl}: {exc}")

            if pref.sync_rounds:
                for rnd in drive.rounds:
                    if rnd.scheduled_at is None or rnd.result_status == "not_attended":
                        continue
                    lbl = f"{drive.company_name} — {rnd.round_name}"
                    try:
                        payload = CalendarService.build_payload_from_fields(
                            student_id=student_id,
                            entity_type="drive_round",
                            entity_id=rnd.id,
                            summary=lbl,
                            description=(
                                f"Round #{rnd.round_order} ({rnd.round_type.upper()}) for "
                                f"{drive.company_name} — {drive.job_role}"
                            ),
                            value=rnd.scheduled_at,
                            kind=rnd.scheduled_at_kind,
                            offset_minutes=rnd.scheduled_at_offset_minutes,
                            timezone_name=pref.timezone,
                            duration_minutes=ROUND_DEFAULT_DURATION_MINUTES,
                        )
                        payloads.append(payload)
                        valid_labels[("drive_round", rnd.id)] = lbl
                    except CalendarDateError as exc:
                        warnings.append(f"{lbl}: {exc}")

        if pref.sync_study_tasks:
            plans = StudyPlanRepository.list_plans_for_student(
                session, student_id, active_only=True
            )
            for plan in plans:
                for task in plan.tasks:
                    if task.status != "pending" or task.scheduled_date is None:
                        continue
                    # Only tasks scheduled within [today, today + window] qualify; never shift overdue
                    if not (today_local <= task.scheduled_date <= window_end):
                        continue
                    lbl = f"[Study · {task.estimated_minutes}m] {task.title}"
                    payload = CalendarService.build_payload_from_fields(
                        student_id=student_id,
                        entity_type="study_task",
                        entity_id=task.id,
                        summary=lbl,
                        description=(
                            f"Study Plan: {plan.title}\n"
                            f"Category: {task.category} | Estimated: {task.estimated_minutes} min\n"
                            + (f"Notes: {task.notes}" if task.notes else "")
                        ).strip(),
                        value=task.scheduled_date,
                        is_date_only_type=True,
                        timezone_name=pref.timezone,
                    )
                    payloads.append(payload)
                    valid_labels[("study_task", task.id)] = lbl

        return payloads, valid_labels, warnings

    @staticmethod
    def list_sync_candidates(
        session: Session,
        *,
        student_id: int,
        default_timezone: str = "Asia/Kolkata",
        reference_date: date | None = None,
    ) -> tuple[list[SyncCandidateDTO], list[str]]:
        pref = CalendarPreferenceRepository.get_or_create_for_student(
            session, student_id, default_timezone=default_timezone
        )
        payloads, _, warnings = CalendarService._collect_eligible_entities(
            session, student_id=student_id, pref=pref, reference_date=reference_date
        )
        existing = {
            (m.entity_type, m.entity_id)
            for m in CalendarEventRepository.list_for_student(session, student_id)
        }
        candidates = [
            SyncCandidateDTO(
                entity_type=p.entity_type,
                entity_id=p.entity_id,
                title=p.summary,
                when_label=(
                    p.all_day_date.isoformat()
                    if p.is_all_day and p.all_day_date
                    else (p.start_dt.strftime("%Y-%m-%d %H:%M %Z") if p.start_dt else "N/A")
                ),
                is_synced=(p.entity_type, p.entity_id) in existing,
            )
            for p in payloads
        ]
        return candidates, warnings

    @staticmethod
    def list_mappings(session: Session, *, student_id: int) -> list[CalendarMappingViewDTO]:
        mappings = CalendarEventRepository.list_for_student(session, student_id)
        out: list[CalendarMappingViewDTO] = []
        for m in mappings:
            label = f"{m.entity_type} #{m.entity_id}"
            if m.entity_type in ("drive", "drive_deadline"):
                drv = PlacementDriveRepository.get_for_student(session, student_id, m.entity_id)
                if drv:
                    prefix = "Drive" if m.entity_type == "drive" else "Deadline"
                    label = f"{prefix}: {drv.company_name} — {drv.job_role}"
            elif m.entity_type == "drive_round":
                rnd = PlacementDriveRepository.get_round_for_student(
                    session, student_id, m.entity_id
                )
                if rnd:
                    label = f"Round: {rnd.round_name}"
            elif m.entity_type == "study_task":
                task = StudyPlanRepository.get_task_for_student(session, student_id, m.entity_id)
                if task:
                    label = f"Task: {task.title}"
            out.append(
                CalendarMappingViewDTO(
                    id=m.id,
                    entity_type=m.entity_type,
                    entity_id=m.entity_id,
                    label=label,
                    google_event_id=m.google_event_id,
                    last_synced_hash=m.last_synced_hash,
                    updated_at=m.updated_at,
                )
            )
        return out

    @staticmethod
    def _is_source_active_for_mapping(
        session: Session, *, student_id: int, mapping: CalendarEvent
    ) -> bool:
        """Return False if source entity was deleted, dismissed, archived, completed, or skipped."""
        if mapping.entity_type in ("drive", "drive_deadline"):
            drv = PlacementDriveRepository.get_for_student(session, student_id, mapping.entity_id)
            if not drv or drv.review_status == "dismissed" or drv.is_archived or (
                drv.final_outcome != "ongoing"
            ):
                return False
            field = (
                drv.drive_date if mapping.entity_type == "drive" else drv.registration_deadline
            )
            return field is not None
        if mapping.entity_type == "drive_round":
            rnd = PlacementDriveRepository.get_round_for_student(
                session, student_id, mapping.entity_id
            )
            if not rnd or rnd.scheduled_at is None or rnd.result_status == "not_attended":
                return False
            drv = PlacementDriveRepository.get_for_student(session, student_id, rnd.drive_id)
            return bool(
                drv
                and drv.review_status != "dismissed"
                and not drv.is_archived
                and drv.final_outcome == "ongoing"
            )
        if mapping.entity_type == "study_task":
            task = StudyPlanRepository.get_task_for_student(
                session, student_id, mapping.entity_id
            )
            if not task or task.status != "pending":
                return False
            plan = StudyPlanRepository.get_plan_for_student(session, student_id, task.plan_id)
            return bool(plan and plan.is_active)
        return False

    @staticmethod
    def sync_student_calendar(
        session: Session,
        *,
        student_id: int,
        client: CalendarClientProtocol,
        selected_keys: set[tuple[str, int]] | None = None,
        default_timezone: str = "Asia/Kolkata",
        reference_date: date | None = None,
        cleanup_orphans: bool = True,
    ) -> CalendarSyncResult:
        """Synchronize eligible events to Google Calendar and clean up obsolete/orphaned events."""
        pref = CalendarPreferenceRepository.get_or_create_for_student(
            session, student_id, default_timezone=default_timezone
        )
        result = CalendarSyncResult()
        payloads, _, warnings = CalendarService._collect_eligible_entities(
            session, student_id=student_id, pref=pref, reference_date=reference_date
        )
        result.warnings.extend(warnings)
        result.ambiguous_skipped = len(warnings)

        # 1. Clean up orphaned or cancelled/dismissed/completed mappings
        if cleanup_orphans:
            existing_mappings = CalendarEventRepository.list_for_student(session, student_id)
            for mapping in existing_mappings:
                if not CalendarService._is_source_active_for_mapping(
                    session, student_id=student_id, mapping=mapping
                ):
                    try:
                        client.delete_event(mapping.google_event_id)
                        CalendarEventRepository.delete_mapping(session, mapping)
                        result.orphans_removed += 1
                    except CalendarAuthError as exc:
                        result.auth_error = str(exc)
                        return result
                    except CalendarQuotaError as exc:
                        result.quota_exhausted = True
                        result.errors.append(str(exc))
                        return result
                    except CalendarError as exc:
                        result.failed += 1
                        result.errors.append(sanitize_error_message(exc))

        # 2. Upsert selected (or all eligible) entities without duplicating
        for payload in payloads:
            key = (payload.entity_type, payload.entity_id)
            if selected_keys is not None and key not in selected_keys:
                continue

            existing = CalendarEventRepository.get_mapping(
                session,
                student_id=student_id,
                entity_type=payload.entity_type,
                entity_id=payload.entity_id,
            )
            if existing and existing.last_synced_hash == payload.payload_hash:
                result.unchanged_skipped += 1
                continue

            try:
                if existing:
                    try:
                        new_event_id = client.update_event(existing.google_event_id, payload)
                    except CalendarNotFoundError:
                        # Remote event manually deleted; adopt by entity_key or recreate cleanly
                        found_id = client.find_event_by_entity_key(payload.entity_key)
                        if found_id:
                            new_event_id = client.update_event(found_id, payload)
                        else:
                            new_event_id = client.insert_event(payload)
                    CalendarEventRepository.upsert_mapping(
                        session,
                        student_id=student_id,
                        entity_type=payload.entity_type,
                        entity_id=payload.entity_id,
                        google_event_id=new_event_id,
                        last_synced_hash=payload.payload_hash,
                    )
                    result.updated += 1
                else:
                    # Pre-insert check adopts any orphaned remote event after a prior crash
                    found_id = client.find_event_by_entity_key(payload.entity_key)
                    if found_id:
                        remote_id = client.update_event(found_id, payload)
                    else:
                        remote_id = client.insert_event(payload)
                    CalendarEventRepository.upsert_mapping(
                        session,
                        student_id=student_id,
                        entity_type=payload.entity_type,
                        entity_id=payload.entity_id,
                        google_event_id=remote_id,
                        last_synced_hash=payload.payload_hash,
                    )
                    result.created += 1
            except CalendarAuthError as exc:
                result.auth_error = str(exc)
                return result
            except CalendarQuotaError as exc:
                result.quota_exhausted = True
                result.errors.append(str(exc))
                return result
            except CalendarError as exc:
                result.failed += 1
                result.errors.append(sanitize_error_message(exc))

        return result

    @staticmethod
    def remove_single_mapping(
        session: Session,
        *,
        student_id: int,
        mapping_id: int,
        client: CalendarClientProtocol | None,
        force_local_on_remote_error: bool = False,
    ) -> bool:
        mapping = CalendarEventRepository.get_by_id_for_student(
            session, student_id=student_id, mapping_id=mapping_id
        )
        if not mapping:
            raise CalendarError("Calendar event mapping not found or access denied.")

        if client is not None:
            try:
                client.delete_event(mapping.google_event_id)
            except CalendarError:
                if not force_local_on_remote_error:
                    raise

        CalendarEventRepository.delete_mapping(session, mapping)
        return True

    @staticmethod
    def bulk_cleanup_events(
        session: Session,
        *,
        student_id: int,
        client: CalendarClientProtocol | None,
        scope: Literal["disabled_categories", "all_synced"],
        confirm_bulk_action: bool,
        delete_remote: bool = True,
    ) -> CalendarSyncResult:
        """Delete remote events and/or local mappings only when explicitly confirmed."""
        if not confirm_bulk_action:
            raise CalendarError(
                "Explicit confirmation (confirm_bulk_action=True) is required for bulk removal."
            )
        pref = CalendarPreferenceRepository.get_or_create_for_student(session, student_id)
        disabled_types: set[str] = set()
        if not pref.sync_drives:
            disabled_types.add("drive")
        if not pref.sync_deadlines:
            disabled_types.add("drive_deadline")
        if not pref.sync_rounds:
            disabled_types.add("drive_round")
        if not pref.sync_study_tasks:
            disabled_types.add("study_task")

        result = CalendarSyncResult()
        for mapping in CalendarEventRepository.list_for_student(session, student_id):
            if scope == "disabled_categories" and mapping.entity_type not in disabled_types:
                continue
            if delete_remote and client is not None:
                try:
                    client.delete_event(mapping.google_event_id)
                except CalendarAuthError as exc:
                    result.auth_error = str(exc)
                    return result
                except CalendarQuotaError as exc:
                    result.quota_exhausted = True
                    result.errors.append(str(exc))
                    return result
                except CalendarError as exc:
                    result.failed += 1
                    result.errors.append(sanitize_error_message(exc))
                    continue
            CalendarEventRepository.delete_mapping(session, mapping)
            result.deleted += 1
        return result

    @staticmethod
    def disconnect_calendar(
        session: Session,
        *,
        student_id: int,
        client: CalendarClientProtocol | None = None,
        delete_remote_events: bool = False,
        clear_local_mappings: bool = False,
        confirm_destructive: bool = False,
    ) -> CalendarSyncResult:
        """Disconnect only Google Calendar OAuth token while keeping Gmail OAuth untouched."""
        result = CalendarSyncResult()
        if (delete_remote_events or clear_local_mappings) and not confirm_destructive:
            raise CalendarError(
                "Confirmation is required before deleting synced Google Calendar events or mappings."
            )

        if delete_remote_events and client is not None:
            for mapping in CalendarEventRepository.list_for_student(session, student_id):
                try:
                    client.delete_event(mapping.google_event_id)
                    CalendarEventRepository.delete_mapping(session, mapping)
                    result.deleted += 1
                except CalendarAuthError as exc:
                    result.auth_error = str(exc)
                    break
                except CalendarError as exc:
                    result.failed += 1
                    result.errors.append(sanitize_error_message(exc))

        if clear_local_mappings:
            for mapping in CalendarEventRepository.list_for_student(session, student_id):
                CalendarEventRepository.delete_mapping(session, mapping)
                if not delete_remote_events:
                    result.deleted += 1

        OAuthTokenRepository.delete_for_student(session, student_id, provider=CALENDAR_PROVIDER)
        session.flush()
        return result
