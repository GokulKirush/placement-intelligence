"""Service for drive review, edits, registration/attendance, round tracking, and history."""

from datetime import UTC, datetime
from typing import Any

from sqlalchemy.orm import Session

from src.db.models import (
    ATTENDANCE_STATUSES,
    FINAL_OUTCOMES,
    REGISTRATION_STATUSES,
    REVIEW_STATUSES,
    ROUND_RESULT_STATUSES,
    ROUND_TYPES,
    DriveRound,
    PlacementDrive,
)
from src.db.repositories import PlacementDriveRepository
from src.services.dedup_service import normalize_identifier


class DriveServiceError(Exception):
    """Raised when a drive or round operation is invalid or unauthorized."""


def _require_aware_dt(value: datetime | None, field_label: str) -> datetime | None:
    if value is None:
        return None
    if value.tzinfo is None or value.utcoffset() is None:
        raise DriveServiceError(
            f"{field_label} must include explicit timezone information (naive datetime rejected)."
        )
    return value.astimezone(UTC)


def _normalize_dt(value: Any) -> Any:
    if isinstance(value, datetime):
        if value.tzinfo is None:
            return value.replace(tzinfo=UTC)
        return value.astimezone(UTC)
    return value


class DriveService:
    """Student-scoped business operations on placement drives and selection rounds."""

    @staticmethod
    def get_drive(session: Session, *, student_id: int, drive_id: int) -> PlacementDrive:
        drive = PlacementDriveRepository.get_for_student(session, student_id, drive_id)
        if not drive:
            raise DriveServiceError("Placement drive not found.")
        return drive

    @staticmethod
    def list_dashboard_drives(
        session: Session, *, student_id: int
    ) -> list[PlacementDrive]:
        """Return active, non-dismissed, ongoing drives for the upcoming dashboard."""
        drives = PlacementDriveRepository.list_for_student(
            session, student_id, include_archived=False, include_dismissed=False
        )
        return [d for d in drives if d.final_outcome == "ongoing"]

    @staticmethod
    def list_review_queue(session: Session, *, student_id: int) -> list[PlacementDrive]:
        drives = PlacementDriveRepository.list_for_student(
            session, student_id, include_archived=False, include_dismissed=False
        )
        return [d for d in drives if d.review_status == "needs_review"]

    @staticmethod
    def list_history_drives(session: Session, *, student_id: int) -> list[PlacementDrive]:
        drives = PlacementDriveRepository.list_for_student(
            session, student_id, include_archived=True, include_dismissed=False
        )
        return [d for d in drives if d.is_archived or d.final_outcome != "ongoing"]

    @staticmethod
    def update_drive_details(
        session: Session,
        *,
        student_id: int,
        drive_id: int,
        company_name: str,
        job_role: str,
        package_details: str | None = None,
        eligibility_criteria: str | None = None,
        drive_date: datetime | None = None,
        registration_deadline: datetime | None = None,
        drive_date_is_date_only: bool = False,
        deadline_is_date_only: bool = False,
        confirm_legacy_drive_date: bool = False,
        confirm_legacy_deadline: bool = False,
        job_description: str | None = None,
        student_notes: str | None = None,
        review_status: str = "verified",
    ) -> PlacementDrive:
        if review_status not in REVIEW_STATUSES:
            raise DriveServiceError(f"Invalid review status: {review_status}")
        if not company_name.strip() or not job_role.strip():
            raise DriveServiceError("Company name and job role are required.")
        drive = DriveService.get_drive(session, student_id=student_id, drive_id=drive_id)

        def _resolve_update_dt(
            incoming: datetime | None,
            *,
            existing_val: datetime | None,
            existing_kind: str,
            existing_offset: int | None,
            is_date_only: bool,
            confirm_legacy: bool,
            label: str,
        ) -> tuple[datetime | None, str, int | None, bool]:
            """Resolve date/time update and return `(value, kind, offset, preserved_legacy)`."""
            if existing_kind == "legacy_ambiguous":
                if not confirm_legacy:
                    # Preserve unchanged raw legacy timestamp when confirmation is absent.
                    if (
                        existing_val is not None
                        and incoming is not None
                        and (incoming.tzinfo is None or incoming.utcoffset() is None)
                        and incoming == existing_val
                        and not is_date_only
                    ):
                        return existing_val, "legacy_ambiguous", None, True
                    raise DriveServiceError(
                        f"{label} has an unconfirmed legacy timestamp (legacy_ambiguous). "
                        "Explicitly confirm its timezone or date-only interpretation before "
                        "modifying or converting it."
                    )

                if incoming is None:
                    return None, "unset", None, False
                if incoming.tzinfo is None or incoming.utcoffset() is None:
                    raise DriveServiceError(
                        f"{label} must include explicit timezone information when confirming "
                        "a legacy timestamp."
                    )
                norm = incoming.astimezone(UTC)
                return (
                    norm,
                    ("date_only" if is_date_only else "timed_utc"),
                    (None if is_date_only else 0),
                    False,
                )

            if incoming is None:
                return None, "unset", None, False
            if incoming.tzinfo is not None and incoming.utcoffset() is not None:
                norm = incoming.astimezone(UTC)
                return (
                    norm,
                    ("date_only" if is_date_only else "timed_utc"),
                    (None if is_date_only else 0),
                    False,
                )
            # Only allow an unchanged naive datetime returned from SQLite when existing
            # provenance is explicitly verified; never silently promote naive inputs.
            if existing_val is not None and incoming == existing_val:
                if existing_kind == "timed_utc":
                    return (
                        existing_val.replace(tzinfo=UTC),
                        ("date_only" if is_date_only else "timed_utc"),
                        (None if is_date_only else 0),
                        False,
                    )
                if existing_kind == "date_only":
                    return existing_val.replace(tzinfo=UTC), "date_only", None, False
                if existing_kind == "timed_offset" and existing_offset is not None:
                    return existing_val, "timed_offset", existing_offset, False
            raise DriveServiceError(
                f"{label} must include explicit timezone information (naive datetime rejected)."
            )

        norm_drv, new_drv_kind, new_drv_off, preserved_legacy_drv = _resolve_update_dt(
            drive_date,
            existing_val=drive.drive_date,
            existing_kind=drive.drive_date_kind,
            existing_offset=drive.drive_date_offset_minutes,
            is_date_only=drive_date_is_date_only,
            confirm_legacy=confirm_legacy_drive_date,
            label="Drive date",
        )
        norm_dl, new_dl_kind, new_dl_off, preserved_legacy_dl = _resolve_update_dt(
            registration_deadline,
            existing_val=drive.registration_deadline,
            existing_kind=drive.deadline_kind,
            existing_offset=drive.deadline_offset_minutes,
            is_date_only=deadline_is_date_only,
            confirm_legacy=confirm_legacy_deadline,
            label="Registration deadline",
        )

        old_drv_kind = drive.drive_date_kind
        old_dl_kind = drive.deadline_kind

        updates: dict[str, Any] = {
            "company_name": company_name.strip(),
            "job_role": job_role.strip(),
            "package_details": package_details.strip() if package_details else None,
            "eligibility_criteria": eligibility_criteria.strip() if eligibility_criteria else None,
            "job_description": job_description.strip() if job_description else None,
            "student_notes": student_notes.strip() if student_notes else None,
            "review_status": review_status,
        }
        if not preserved_legacy_drv:
            updates["drive_date"] = norm_drv
        if not preserved_legacy_dl:
            updates["registration_deadline"] = norm_dl

        diffs: dict[str, Any] = {}
        for field, new_val in updates.items():
            old_val = getattr(drive, field)
            norm_old = _normalize_dt(old_val)
            norm_new = _normalize_dt(new_val)
            if norm_old != norm_new:
                diffs[field] = {
                    "old": norm_old.isoformat() if isinstance(norm_old, datetime) else norm_old,
                    "new": norm_new.isoformat() if isinstance(norm_new, datetime) else norm_new,
                }
                setattr(drive, field, norm_new)

        if old_drv_kind != new_drv_kind:
            diffs.setdefault(
                "drive_date_kind", {"old": old_drv_kind, "new": new_drv_kind}
            )
        if old_dl_kind != new_dl_kind:
            diffs.setdefault(
                "deadline_kind", {"old": old_dl_kind, "new": new_dl_kind}
            )

        drive.drive_date_kind = new_drv_kind
        drive.drive_date_offset_minutes = new_drv_off
        drive.deadline_kind = new_dl_kind
        drive.deadline_offset_minutes = new_dl_off

        drive.normalized_company = normalize_identifier(drive.company_name)
        drive.normalized_role = normalize_identifier(drive.job_role)

        if diffs:
            PlacementDriveRepository.add_change_log(
                session,
                drive_id=drive.id,
                student_id=student_id,
                source_email_id=None,
                change_type="manual_edit",
                field_diffs=diffs,
                is_acknowledged=True,
            )

        session.flush()
        session.refresh(drive)
        return drive

    @staticmethod
    def sync_rounds(
        session: Session,
        *,
        student_id: int,
        drive_id: int,
        rounds_spec: list[dict[str, Any]],
    ) -> list[DriveRound]:
        """Update or replace selection rounds while preserving existing round results by order."""
        drive = DriveService.get_drive(session, student_id=student_id, drive_id=drive_id)
        existing_by_id = {r.id: r for r in drive.rounds}
        kept_ids: set[int] = set()

        for idx, spec in enumerate(rounds_spec, start=1):
            round_name = (spec.get("round_name") or "").strip()
            if not round_name:
                raise DriveServiceError(f"Round #{idx} must have a name.")
            round_type = spec.get("round_type") or "other"
            if round_type not in ROUND_TYPES:
                raise DriveServiceError(f"Invalid round type: {round_type}")

            sched_at = _require_aware_dt(spec.get("scheduled_at"), f"Round #{idx} scheduled_at")
            sched_kind = "timed_utc" if sched_at else "unset"
            sched_off = 0 if sched_at else None

            round_id = spec.get("id")
            if round_id and round_id in existing_by_id:
                r = existing_by_id[round_id]
                r.round_order = idx
                r.round_name = round_name
                r.round_type = round_type
                if "scheduled_at" in spec:
                    r.scheduled_at = sched_at
                    r.scheduled_at_kind = sched_kind
                    r.scheduled_at_offset_minutes = sched_off
                kept_ids.add(round_id)
            else:
                new_round = DriveRound(
                    drive_id=drive.id,
                    student_id=student_id,
                    round_order=idx,
                    round_name=round_name,
                    round_type=round_type,
                    scheduled_at=sched_at,
                    scheduled_at_kind=sched_kind,
                    scheduled_at_offset_minutes=sched_off,
                    result_status="pending",
                )
                session.add(new_round)

        for rid, existing in existing_by_id.items():
            if rid not in kept_ids:
                session.delete(existing)

        session.flush()
        session.refresh(drive)
        return list(drive.rounds)

    @staticmethod
    def update_participation(
        session: Session,
        *,
        student_id: int,
        drive_id: int,
        registration_status: str,
        attendance_status: str,
        final_outcome: str,
        is_archived: bool | None = None,
    ) -> PlacementDrive:
        if registration_status not in REGISTRATION_STATUSES:
            raise DriveServiceError(f"Invalid registration status: {registration_status}")
        if attendance_status not in ATTENDANCE_STATUSES:
            raise DriveServiceError(f"Invalid attendance status: {attendance_status}")
        if final_outcome not in FINAL_OUTCOMES:
            raise DriveServiceError(f"Invalid final outcome: {final_outcome}")

        drive = DriveService.get_drive(session, student_id=student_id, drive_id=drive_id)
        drive.registration_status = registration_status
        drive.attendance_status = attendance_status
        drive.final_outcome = final_outcome
        if is_archived is not None:
            drive.is_archived = is_archived
        elif final_outcome != "ongoing":
            drive.is_archived = True
        else:
            drive.is_archived = False

        session.flush()
        return drive

    @staticmethod
    def update_round_result(
        session: Session,
        *,
        student_id: int,
        round_id: int,
        result_status: str,
        remarks: str | None = None,
    ) -> DriveRound:
        if result_status not in ROUND_RESULT_STATUSES:
            raise DriveServiceError(f"Invalid round result status: {result_status}")

        round_obj = PlacementDriveRepository.get_round_for_student(
            session, student_id, round_id
        )
        if not round_obj:
            raise DriveServiceError("Selection round not found.")

        round_obj.result_status = result_status
        round_obj.remarks = remarks.strip() if remarks else None
        session.flush()
        return round_obj

    @staticmethod
    def acknowledge_alerts(session: Session, *, student_id: int, drive_id: int) -> int:
        drive = DriveService.get_drive(session, student_id=student_id, drive_id=drive_id)
        count = 0
        for log in drive.change_logs:
            if not log.is_acknowledged:
                log.is_acknowledged = True
                count += 1
        session.flush()
        return count

    @staticmethod
    def create_manual_drive(
        session: Session,
        *,
        student_id: int,
        company_name: str,
        job_role: str,
        package_details: str | None = None,
        eligibility_criteria: str | None = None,
        drive_date: datetime | None = None,
        registration_deadline: datetime | None = None,
        drive_date_is_date_only: bool = False,
        deadline_is_date_only: bool = False,
        job_description: str | None = None,
    ) -> PlacementDrive:
        if not company_name.strip() or not job_role.strip():
            raise DriveServiceError("Company name and job role are required.")
        norm_drv = _require_aware_dt(drive_date, "Drive date")
        norm_dl = _require_aware_dt(registration_deadline, "Registration deadline")

        drive = PlacementDrive(
            student_id=student_id,
            source_email_id=None,
            company_name=company_name.strip(),
            normalized_company=normalize_identifier(company_name),
            job_role=job_role.strip(),
            normalized_role=normalize_identifier(job_role),
            package_details=package_details.strip() if package_details else None,
            eligibility_criteria=eligibility_criteria.strip() if eligibility_criteria else None,
            drive_date=norm_drv,
            drive_date_kind=(
                ("date_only" if drive_date_is_date_only else "timed_utc") if norm_drv else "unset"
            ),
            drive_date_offset_minutes=(
                None if not norm_drv or drive_date_is_date_only else 0
            ),
            registration_deadline=norm_dl,
            deadline_kind=(
                ("date_only" if deadline_is_date_only else "timed_utc") if norm_dl else "unset"
            ),
            deadline_offset_minutes=(
                None if not norm_dl or deadline_is_date_only else 0
            ),
            job_description=job_description.strip() if job_description else None,
            extraction_confidence=1.0,
            review_status="verified",
        )
        session.add(drive)
        session.flush()
        return drive
