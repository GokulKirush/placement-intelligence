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
        job_description: str | None = None,
        student_notes: str | None = None,
        review_status: str = "verified",
    ) -> PlacementDrive:
        if review_status not in REVIEW_STATUSES:
            raise DriveServiceError(f"Invalid review status: {review_status}")
        if not company_name.strip() or not job_role.strip():
            raise DriveServiceError("Company name and job role are required.")

        drive = DriveService.get_drive(session, student_id=student_id, drive_id=drive_id)

        updates: dict[str, Any] = {
            "company_name": company_name.strip(),
            "job_role": job_role.strip(),
            "package_details": package_details.strip() if package_details else None,
            "eligibility_criteria": eligibility_criteria.strip() if eligibility_criteria else None,
            "drive_date": drive_date,
            "registration_deadline": registration_deadline,
            "job_description": job_description.strip() if job_description else None,
            "student_notes": student_notes.strip() if student_notes else None,
            "review_status": review_status,
        }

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

            round_id = spec.get("id")
            if round_id and round_id in existing_by_id:
                r = existing_by_id[round_id]
                r.round_order = idx
                r.round_name = round_name
                r.round_type = round_type
                r.scheduled_at = spec.get("scheduled_at")
                kept_ids.add(round_id)
            else:
                new_round = DriveRound(
                    drive_id=drive.id,
                    student_id=student_id,
                    round_order=idx,
                    round_name=round_name,
                    round_type=round_type,
                    scheduled_at=spec.get("scheduled_at"),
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
        job_description: str | None = None,
    ) -> PlacementDrive:
        if not company_name.strip() or not job_role.strip():
            raise DriveServiceError("Company name and job role are required.")

        drive = PlacementDrive(
            student_id=student_id,
            source_email_id=None,
            company_name=company_name.strip(),
            normalized_company=normalize_identifier(company_name),
            job_role=job_role.strip(),
            normalized_role=normalize_identifier(job_role),
            package_details=package_details.strip() if package_details else None,
            eligibility_criteria=eligibility_criteria.strip() if eligibility_criteria else None,
            drive_date=drive_date,
            registration_deadline=registration_deadline,
            job_description=job_description.strip() if job_description else None,
            extraction_confidence=1.0,
            review_status="verified",
        )
        session.add(drive)
        session.flush()
        return drive
