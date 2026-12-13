"""Duplicate placement drive and schedule-change detection service."""

import re
from datetime import UTC, datetime
from difflib import SequenceMatcher
from typing import Any

from sqlalchemy.orm import Session

from src.db.models import DriveChangeLog, DriveRound, IngestedEmail, PlacementDrive
from src.db.repositories import PlacementDriveRepository
from src.schemas.extraction import ExtractedPlacementDrive

_LEGAL_SUFFIXES = re.compile(
    r"\b(pvt|private|ltd|limited|inc|incorporated|corp|corporation|llc|llp)\b",
    flags=re.IGNORECASE,
)


def normalize_identifier(value: str) -> str:
    """Normalize company or job role strings for reliable duplicate matching."""
    cleaned = _LEGAL_SUFFIXES.sub("", value or "")
    cleaned = re.sub(r"[^a-zA-Z0-9\s]", " ", cleaned.lower())
    return " ".join(cleaned.split())


def _similarity(a: str, b: str) -> float:
    if not a or not b:
        return 0.0
    if a == b:
        return 1.0
    return SequenceMatcher(None, a, b).ratio()


def _roles_match(existing_role: str, incoming_role: str) -> float:
    """Return role match confidence, recognizing abbreviated role titles."""
    sim = _similarity(existing_role, incoming_role)
    if sim >= 0.78:
        return sim
    tokens_a = set(existing_role.split())
    tokens_b = set(incoming_role.split())
    shorter, longer = (
        (tokens_a, tokens_b) if len(tokens_a) <= len(tokens_b) else (tokens_b, tokens_a)
    )
    if len(shorter) >= 2 and shorter.issubset(longer):
        return 0.88
    return sim


def _format_dt(dt: datetime | None) -> str | None:
    if dt is None:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC).isoformat()


def _dates_differ(a: datetime | None, b: datetime | None) -> bool:
    return _format_dt(a) != _format_dt(b)


class DedupService:
    """Matches incoming extractions against existing student drives and records diffs."""

    @staticmethod
    def find_matching_drive(
        existing_drives: list[PlacementDrive],
        *,
        extracted: ExtractedPlacementDrive,
        thread_id: str | None,
    ) -> PlacementDrive | None:
        norm_company = normalize_identifier(extracted.company_name)
        norm_role = normalize_identifier(extracted.job_role)

        # 1. Strongest signal: email belongs to an existing drive's Gmail thread
        if thread_id:
            for drive in existing_drives:
                if drive.source_email and drive.source_email.gmail_thread_id == thread_id:
                    return drive

        # 2. Company + Role similarity match
        best_match: PlacementDrive | None = None
        best_score = 0.0
        for drive in existing_drives:
            company_sim = _similarity(drive.normalized_company, norm_company)
            if company_sim < 0.85:
                continue
            role_sim = _roles_match(drive.normalized_role, norm_role)
            # Schedule-update emails sometimes omit/generalize role; allow threadless match if flagged
            if role_sim >= 0.78 or (extracted.is_schedule_update and company_sim >= 0.92):
                combined = (company_sim + role_sim) / 2.0
                if combined > best_score:
                    best_score = combined
                    best_match = drive
        return best_match

    @staticmethod
    def upsert_drive_from_extraction(
        session: Session,
        *,
        student_id: int,
        email_record: IngestedEmail,
        extracted: ExtractedPlacementDrive,
    ) -> tuple[PlacementDrive, str]:
        """Create a new drive or merge updates into an existing drive.

        Returns `(drive, action)` where action is `'created'` or `'updated'`.
        """
        drive, action, _ = DedupService.upsert_drive_with_change_info(
            session,
            student_id=student_id,
            email_record=email_record,
            extracted=extracted,
        )
        return drive, action

    @staticmethod
    def upsert_drive_with_change_info(
        session: Session,
        *,
        student_id: int,
        email_record: IngestedEmail,
        extracted: ExtractedPlacementDrive,
    ) -> tuple[PlacementDrive, str, DriveChangeLog | None]:
        """Create or merge a drive and also return any created DriveChangeLog."""
        existing_drives = PlacementDriveRepository.list_active_for_dedup(session, student_id)
        match = DedupService.find_matching_drive(
            existing_drives,
            extracted=extracted,
            thread_id=email_record.gmail_thread_id,
        )

        if not match:
            drive = PlacementDrive(
                student_id=student_id,
                source_email_id=email_record.id,
                company_name=extracted.company_name.strip(),
                normalized_company=normalize_identifier(extracted.company_name),
                job_role=extracted.job_role.strip(),
                normalized_role=normalize_identifier(extracted.job_role),
                package_details=extracted.package_details,
                eligibility_criteria=extracted.eligibility_criteria,
                drive_date=extracted.drive_date,
                drive_date_kind=(
                    ("date_only" if extracted.drive_date_is_date_only else "timed_utc")
                    if extracted.drive_date
                    else "unset"
                ),
                drive_date_offset_minutes=(
                    None
                    if not extracted.drive_date or extracted.drive_date_is_date_only
                    else 0
                ),
                registration_deadline=extracted.registration_deadline,
                deadline_kind=(
                    ("date_only" if extracted.deadline_is_date_only else "timed_utc")
                    if extracted.registration_deadline
                    else "unset"
                ),
                deadline_offset_minutes=(
                    None
                    if not extracted.registration_deadline or extracted.deadline_is_date_only
                    else 0
                ),
                job_description=extracted.job_description,
                extraction_confidence=extracted.confidence,
                review_status="needs_review",
            )
            session.add(drive)
            session.flush()

            for r in extracted.selection_rounds:
                session.add(
                    DriveRound(
                        drive_id=drive.id,
                        student_id=student_id,
                        round_order=r.round_order,
                        round_name=r.round_name,
                        round_type=r.round_type,
                        scheduled_at=r.scheduled_at,
                        scheduled_at_kind="timed_utc" if r.scheduled_at else "unset",
                        scheduled_at_offset_minutes=0 if r.scheduled_at else None,
                        result_status="pending",
                    )
                )
            session.flush()
            return drive, "created", None

        # Merge / detect schedule or detail changes on existing drive
        diffs: dict[str, Any] = {}
        schedule_changed = False

        if extracted.drive_date and _dates_differ(match.drive_date, extracted.drive_date):
            diffs["drive_date"] = {
                "old": _format_dt(match.drive_date),
                "new": _format_dt(extracted.drive_date),
            }
            match.drive_date = extracted.drive_date
            match.drive_date_kind = (
                "date_only" if extracted.drive_date_is_date_only else "timed_utc"
            )
            match.drive_date_offset_minutes = (
                None if extracted.drive_date_is_date_only else 0
            )
            schedule_changed = True

        if extracted.registration_deadline and _dates_differ(
            match.registration_deadline, extracted.registration_deadline
        ):
            diffs["registration_deadline"] = {
                "old": _format_dt(match.registration_deadline),
                "new": _format_dt(extracted.registration_deadline),
            }
            match.registration_deadline = extracted.registration_deadline
            match.deadline_kind = (
                "date_only" if extracted.deadline_is_date_only else "timed_utc"
            )
            match.deadline_offset_minutes = (
                None if extracted.deadline_is_date_only else 0
            )
            schedule_changed = True

        for attr in ("package_details", "eligibility_criteria", "job_description"):
            new_val = getattr(extracted, attr)
            old_val = getattr(match, attr)
            if new_val and not old_val:
                diffs[attr] = {"old": old_val, "new": new_val}
                setattr(match, attr, new_val)

        if extracted.selection_rounds and not match.rounds:
            for r in extracted.selection_rounds:
                session.add(
                    DriveRound(
                        drive_id=match.id,
                        student_id=student_id,
                        round_order=r.round_order,
                        round_name=r.round_name,
                        round_type=r.round_type,
                        scheduled_at=r.scheduled_at,
                        scheduled_at_kind="timed_utc" if r.scheduled_at else "unset",
                        scheduled_at_offset_minutes=0 if r.scheduled_at else None,
                        result_status="pending",
                    )
                )
            diffs["selection_rounds"] = {"old": 0, "new": len(extracted.selection_rounds)}

        if schedule_changed:
            match.review_status = "needs_review"

        change_type = "schedule_update" if schedule_changed else "duplicate_merged"
        if not diffs:
            diffs = {"notice": {"old": None, "new": f"Duplicate email merged ({email_record.subject})"}}

        change_log = PlacementDriveRepository.add_change_log(
            session,
            drive_id=match.id,
            student_id=student_id,
            source_email_id=email_record.id,
            change_type=change_type,
            field_diffs=diffs,
            is_acknowledged=not schedule_changed,
        )
        session.flush()
        return match, "updated", change_log
