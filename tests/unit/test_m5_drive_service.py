"""Tests for Milestone 5: Drive Review, Edits, Round Tracking, History & Isolation."""

from datetime import UTC, datetime

import pytest
from sqlalchemy.orm import Session, sessionmaker

from src.db.session import session_scope
from src.services.auth_service import AuthService
from src.services.drive_service import DriveService, DriveServiceError
from src.services.gemini_service import OfflineRuleExtractor
from src.services.mock_provider import MockEmailProvider
from src.services.sender_service import SenderService
from src.services.sync_orchestrator import SyncOrchestrator


def test_drive_review_rounds_participation_and_history(db_session: Session) -> None:
    s1 = AuthService.register_student(
        db_session, email="s1@college.edu", full_name="Student 1", password="Password123"
    )
    s2 = AuthService.register_student(
        db_session, email="s2@college.edu", full_name="Student 2", password="Password123"
    )
    SenderService.add_sender(
        db_session,
        student_id=s1.id,
        sender_email="placements@college.edu",
        role_type="placement_cell",
    )
    db_session.commit()

    SyncOrchestrator(
        provider=MockEmailProvider(), extractor=OfflineRuleExtractor()
    ).sync_student_inbox(db_session, student_id=s1.id, lookback_days=365)
    db_session.commit()

    review_items = DriveService.list_review_queue(db_session, student_id=s1.id)
    assert len(review_items) == 3

    target = review_items[0]
    # Student 2 cannot access or mutate Student 1's drive
    with pytest.raises(DriveServiceError):
        DriveService.get_drive(db_session, student_id=s2.id, drive_id=target.id)

    # Verify and correct drive details
    updated = DriveService.update_drive_details(
        db_session,
        student_id=s1.id,
        drive_id=target.id,
        company_name=target.company_name,
        job_role=target.job_role,
        package_details="15 LPA",
        eligibility_criteria=target.eligibility_criteria,
        drive_date=datetime(2026, 12, 24, 10, 0, tzinfo=UTC),
        registration_deadline=target.registration_deadline,
        job_description=target.job_description,
        student_notes="Focus on system design",
        review_status="verified",
    )
    assert updated.review_status == "verified"
    assert updated.package_details == "15 LPA"
    assert any(log.change_type == "manual_edit" for log in updated.change_logs)

    # Update rounds and mark round results
    rounds = DriveService.sync_rounds(
        db_session,
        student_id=s1.id,
        drive_id=target.id,
        rounds_spec=[
            {"round_name": "Online Assessment", "round_type": "coding"},
            {"round_name": "Technical Interview", "round_type": "technical"},
        ],
    )
    assert len(rounds) == 2

    DriveService.update_round_result(
        db_session,
        student_id=s1.id,
        round_id=rounds[0].id,
        result_status="cleared",
        remarks="Solved 2/2 problems",
    )
    DriveService.update_round_result(
        db_session,
        student_id=s1.id,
        round_id=rounds[1].id,
        result_status="failed",
        remarks="Need deeper concurrency prep",
    )

    with pytest.raises(DriveServiceError):
        DriveService.update_round_result(
            db_session, student_id=s2.id, round_id=rounds[0].id, result_status="cleared"
        )

    # Complete participation -> moves drive to placement history
    DriveService.update_participation(
        db_session,
        student_id=s1.id,
        drive_id=target.id,
        registration_status="registered",
        attendance_status="attended",
        final_outcome="rejected",
    )
    db_session.commit()

    dashboard = DriveService.list_dashboard_drives(db_session, student_id=s1.id)
    history = DriveService.list_history_drives(db_session, student_id=s1.id)
    assert all(d.id != target.id for d in dashboard)
    assert any(d.id == target.id for d in history)


def test_detached_drive_relationships_accessible_after_session_closes(
    db_session_factory: sessionmaker[Session],
) -> None:
    """Regression test for DetachedInstanceError when rendering UI pages after session close."""
    with session_scope(db_session_factory) as session:
        student = AuthService.register_student(
            session,
            email="detached@college.edu",
            full_name="Detached Check",
            password="Password123",
        )
        SenderService.add_sender(
            session,
            student_id=student.id,
            sender_email="placements@college.edu",
            role_type="placement_cell",
        )
        student_id = student.id

    with session_scope(db_session_factory) as session:
        SyncOrchestrator(
            provider=MockEmailProvider(), extractor=OfflineRuleExtractor()
        ).sync_student_inbox(session, student_id=student_id, lookback_days=365)

    # Fetch drives in a short-lived session_scope, then close session before reading relationships
    with session_scope(db_session_factory) as session:
        detached_drives = DriveService.list_dashboard_drives(session, student_id=student_id)

    assert len(detached_drives) >= 1
    for drive in detached_drives:
        # Must not raise DetachedInstanceError after session_scope exited
        assert drive.source_email is not None
        assert drive.source_email.sender_email
        assert drive.source_email.subject
        assert drive.source_email.cleaned_body
        _ = list(drive.rounds)
        _ = list(drive.change_logs)

    # Also verify history drives remain safely accessible after session close
    with session_scope(db_session_factory) as session:
        DriveService.update_participation(
            session,
            student_id=student_id,
            drive_id=detached_drives[0].id,
            registration_status="registered",
            attendance_status="attended",
            final_outcome="selected",
        )

    with session_scope(db_session_factory) as session:
        detached_history = DriveService.list_history_drives(session, student_id=student_id)

    assert len(detached_history) == 1
    assert detached_history[0].source_email is not None
    _ = list(detached_history[0].rounds)


def test_legacy_ambiguous_drive_update_requires_explicit_confirmation(
    db_session: Session,
) -> None:
    """Service layer never silently converts legacy_ambiguous timestamps into timed_utc."""
    from sqlalchemy import text

    student = AuthService.register_student(
        db_session,
        email="legacy@college.edu",
        full_name="Legacy Student",
        password="Password123",
    )
    drive = DriveService.create_manual_drive(
        db_session,
        student_id=student.id,
        company_name="LegacyCorp",
        job_role="Backend Engineer",
        drive_date=datetime(2026, 12, 15, 10, 0, tzinfo=UTC),
        registration_deadline=datetime(2026, 12, 10, 18, 0, tzinfo=UTC),
    )
    verified_drive = DriveService.create_manual_drive(
        db_session,
        student_id=student.id,
        company_name="VerifiedCorp",
        job_role="SRE",
        drive_date=datetime(2026, 12, 22, 9, 30, tzinfo=UTC),
        registration_deadline=datetime(2026, 12, 20, 0, 0, tzinfo=UTC),
        deadline_is_date_only=True,
    )
    db_session.commit()

    # Simulate legacy naive timestamps + legacy_ambiguous metadata left by pre-M2.6 data
    db_session.execute(
        text(
            "UPDATE placement_drives "
            "SET drive_date = '2026-12-15 10:00:00', drive_date_kind = 'legacy_ambiguous', "
            "drive_date_offset_minutes = NULL, "
            "registration_deadline = '2026-12-10 18:00:00', deadline_kind = 'legacy_ambiguous', "
            "deadline_offset_minutes = NULL "
            "WHERE id = :did"
        ),
        {"did": drive.id},
    )
    db_session.commit()
    db_session.expire_all()

    loaded = DriveService.get_drive(db_session, student_id=student.id, drive_id=drive.id)
    assert loaded.deadline_kind == "legacy_ambiguous"
    assert loaded.drive_date_kind == "legacy_ambiguous"

    # 1. Attempting to attach tzinfo=UTC without confirm_legacy_*=True is rejected
    with pytest.raises(DriveServiceError, match="legacy_ambiguous"):
        DriveService.update_drive_details(
            db_session,
            student_id=student.id,
            drive_id=drive.id,
            company_name=loaded.company_name,
            job_role=loaded.job_role,
            drive_date=datetime(2026, 12, 15, 10, 0, tzinfo=UTC),
            registration_deadline=datetime(2026, 12, 10, 18, 0, tzinfo=UTC),
            confirm_legacy_drive_date=False,
            confirm_legacy_deadline=False,
        )
    db_session.expire_all()
    unchanged = DriveService.get_drive(db_session, student_id=student.id, drive_id=drive.id)
    assert unchanged.deadline_kind == "legacy_ambiguous"
    assert unchanged.drive_date_kind == "legacy_ambiguous"
    assert unchanged.registration_deadline.replace(tzinfo=None) == datetime(2026, 12, 10, 18, 0)

    # 2. Saving other edits with confirmation absent preserves legacy timestamps & metadata
    preserved = DriveService.update_drive_details(
        db_session,
        student_id=student.id,
        drive_id=drive.id,
        company_name="LegacyCorp Updated",
        job_role=loaded.job_role,
        package_details="18 LPA",
        drive_date=unchanged.drive_date,
        registration_deadline=unchanged.registration_deadline,
        confirm_legacy_drive_date=False,
        confirm_legacy_deadline=False,
        review_status="verified",
    )
    assert preserved.company_name == "LegacyCorp Updated"
    assert preserved.package_details == "18 LPA"
    assert preserved.deadline_kind == "legacy_ambiguous"
    assert preserved.drive_date_kind == "legacy_ambiguous"
    assert preserved.deadline_offset_minutes is None
    assert preserved.drive_date_offset_minutes is None
    assert preserved.registration_deadline.replace(tzinfo=None) == datetime(2026, 12, 10, 18, 0)

    # 3. Explicitly confirming timezone converts accurately without touching already-verified drives
    confirmed = DriveService.update_drive_details(
        db_session,
        student_id=student.id,
        drive_id=drive.id,
        company_name=preserved.company_name,
        job_role=preserved.job_role,
        drive_date=preserved.drive_date,
        registration_deadline=datetime(2026, 12, 10, 12, 30, tzinfo=UTC),
        confirm_legacy_drive_date=False,
        confirm_legacy_deadline=True,
    )
    assert confirmed.deadline_kind == "timed_utc"
    assert confirmed.deadline_offset_minutes == 0
    assert confirmed.registration_deadline.replace(tzinfo=None) == datetime(2026, 12, 10, 12, 30)
    assert confirmed.drive_date_kind == "legacy_ambiguous"

    v_check = DriveService.get_drive(db_session, student_id=student.id, drive_id=verified_drive.id)
    assert v_check.drive_date_kind == "timed_utc"
    assert v_check.deadline_kind == "date_only"
