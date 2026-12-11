"""Tests for Milestone 2: Student Auth and Trusted Sender Management."""

import pytest
from sqlalchemy.orm import Session

from src.services.auth_service import AuthError, AuthService
from src.services.sender_service import SenderService, SenderValidationError


def test_register_and_authenticate_student(db_session: Session) -> None:
    created = AuthService.register_student(
        db_session,
        email="Priya.Sharma@college.edu",
        full_name="Priya Sharma",
        password="Password123",
        college_roll_no="CS2023001",
        department="CSE",
        graduation_year=2027,
    )
    db_session.commit()

    assert created.email == "priya.sharma@college.edu"
    assert created.full_name == "Priya Sharma"

    logged_in = AuthService.authenticate(
        db_session, email="PRIYA.SHARMA@college.edu", password="Password123"
    )
    assert logged_in.id == created.id

    with pytest.raises(AuthError):
        AuthService.authenticate(
            db_session, email="priya.sharma@college.edu", password="WrongPassword1"
        )


def test_registration_validation_and_duplicate_rejection(db_session: Session) -> None:
    with pytest.raises(AuthError):
        AuthService.register_student(
            db_session, email="bad-email", full_name="Test", password="Password123"
        )

    with pytest.raises(AuthError):
        AuthService.register_student(
            db_session, email="a@college.edu", full_name="Test", password="short"
        )

    AuthService.register_student(
        db_session, email="a@college.edu", full_name="Alice", password="Password123"
    )
    db_session.commit()

    with pytest.raises(AuthError):
        AuthService.register_student(
            db_session, email="a@college.edu", full_name="Alice Two", password="Password123"
        )


def test_trusted_sender_crud_matching_and_isolation(db_session: Session) -> None:
    s1 = AuthService.register_student(
        db_session, email="s1@college.edu", full_name="Student 1", password="Password123"
    )
    s2 = AuthService.register_student(
        db_session, email="s2@college.edu", full_name="Student 2", password="Password123"
    )
    db_session.commit()

    hod = SenderService.add_sender(
        db_session,
        student_id=s1.id,
        sender_email="HOD CSE <HOD.CSE@college.edu>",
        sender_name="Dr. Rao",
        role_type="hod",
    )
    tpo = SenderService.add_sender(
        db_session,
        student_id=s1.id,
        sender_email="placements@college.edu",
        sender_name="Placement Cell",
        role_type="placement_cell",
    )
    db_session.commit()

    assert hod.sender_email == "hod.cse@college.edu"
    assert SenderService.is_trusted_sender(
        db_session, student_id=s1.id, raw_sender='"Placement Cell" <placements@college.edu>'
    )
    # Isolated for student 2
    assert not SenderService.is_trusted_sender(
        db_session, student_id=s2.id, raw_sender="placements@college.edu"
    )

    with pytest.raises(SenderValidationError):
        SenderService.remove_sender(db_session, student_id=s2.id, sender_id=tpo.id)

    SenderService.set_sender_active(
        db_session, student_id=s1.id, sender_id=tpo.id, is_active=False
    )
    db_session.commit()
    assert not SenderService.is_trusted_sender(
        db_session, student_id=s1.id, raw_sender="placements@college.edu"
    )

    assert SenderService.remove_sender(db_session, student_id=s1.id, sender_id=hod.id) is True
