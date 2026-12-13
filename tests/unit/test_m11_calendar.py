"""Tests for Milestone 2.6: Google Calendar OAuth, Atomic Claim, DST, Migration & Sync."""

import json
import sqlite3
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch
from urllib.parse import parse_qs, urlparse

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import text
from sqlalchemy.exc import StatementError
from sqlalchemy.orm import Session, sessionmaker

from src.core.config import Settings
from src.core.crypto import TokenCipher, hash_oauth_state
from src.db.models import DriveRound, PlacementDrive
from src.db.repositories import (
    CalendarEventRepository,
    OAuthPendingFlowRepository,
    OAuthTokenRepository,
)
from src.schemas.calendar import CalendarEventPayload
from src.services.auth_service import AuthService
from src.services.calendar_service import (
    AmbiguousLocalTimeError,
    CalendarDateError,
    CalendarService,
    convert_utc_to_timezone,
)
from src.services.drive_service import DriveService, DriveServiceError
from src.services.email_provider import EmailProviderError
from src.services.gmail_provider import complete_oauth_callback, start_oauth_authorization
from src.services.google_calendar_client import (
    CALENDAR_PROVIDER,
    CALENDAR_SCOPES,
    CalendarAuthError,
    CalendarError,
    CalendarNotFoundError,
    CalendarQuotaError,
    build_google_event_body,
    complete_calendar_oauth_callback,
    start_calendar_oauth_authorization,
)
from src.services.study_plan_service import StudyPlanService
from src.ui.state import resolve_and_complete_oauth_callback


def test_atomic_oauth_claim_crash_recovery_routing_and_session_guard(
    db_session_factory: sessionmaker[Session],
    token_cipher: TokenCipher,
    encryption_key: str,
) -> None:
    settings = Settings(
        _env_file=None,
        google_client_id="cid",
        google_client_secret="csec",
        token_encryption_key=encryption_key,
    )
    with db_session_factory() as session:
        s1 = AuthService.register_student(
            session, email="cal1@college.edu", full_name="Cal One", password="Password123"
        )
        s2 = AuthService.register_student(
            session, email="cal2@college.edu", full_name="Cal Two", password="Password123"
        )
        session.commit()
        s1_id, s2_id = s1.id, s2.id

    with db_session_factory() as session:
        cal_url = start_calendar_oauth_authorization(
            session,
            student_id=s1_id,
            settings=settings,
            cipher=token_cipher,
            state_secret_key=encryption_key,
        )
        session.commit()
        cal_state = parse_qs(urlparse(cal_url).query)["state"][0]

    # 1. Missing authenticated session holds callback safely without consuming flow
    status, _ = resolve_and_complete_oauth_callback(
        db_session_factory,
        code="c-1",
        state=cal_state,
        current_student_id=None,
        settings=settings,
    )
    assert status == "needs_login"
    with db_session_factory() as session:
        pending = OAuthPendingFlowRepository.get_by_state_hash_any_provider(
            session, student_id=s1_id, state_hash=hash_oauth_state(cal_state)
        )
        assert pending is not None and pending.consumed_at is None

    # 2. Wrong student logged in rejected WITHOUT consuming victim's flow
    with pytest.raises(EmailProviderError, match="different student"):
        resolve_and_complete_oauth_callback(
            db_session_factory,
            code="c-1",
            state=cal_state,
            current_student_id=s2_id,
            settings=settings,
        )
    with db_session_factory() as session:
        pending_after = OAuthPendingFlowRepository.get_by_state_hash_any_provider(
            session, student_id=s1_id, state_hash=hash_oauth_state(cal_state)
        )
        assert pending_after is not None and pending_after.consumed_at is None

    # 3. Crash after atomic claim BEFORE token save -> consumed_at stays permanently set
    crash_flow = MagicMock()
    crash_flow.fetch_token.side_effect = RuntimeError("Simulated mid-exchange crash")
    with (
        patch("src.services.google_calendar_client.create_calendar_oauth_flow", return_value=crash_flow),
        pytest.raises(CalendarAuthError, match="Simulated mid-exchange crash"),
    ):
        resolve_and_complete_oauth_callback(
            db_session_factory,
            code="c-crash",
            state=cal_state,
            current_student_id=s1_id,
            settings=settings,
        )
    with db_session_factory() as session:
        claimed_row = OAuthPendingFlowRepository.get_by_state_hash_any_provider(
            session, student_id=s1_id, state_hash=hash_oauth_state(cal_state)
        )
        assert claimed_row is not None and claimed_row.consumed_at is not None
        assert (
            OAuthTokenRepository.get_for_student(session, s1_id, provider=CALENDAR_PROVIDER) is None
        )

    # Concurrent / replay attempt on claimed flow must be rejected before calling fetch_token
    with (
        patch("src.services.google_calendar_client.create_calendar_oauth_flow") as blocked_flow,
        pytest.raises(CalendarAuthError, match="already been used"),
    ):
        resolve_and_complete_oauth_callback(
            db_session_factory,
            code="c-crash",
            state=cal_state,
            current_student_id=s1_id,
            settings=settings,
        )
    blocked_flow.assert_not_called()

    # 4. Separate atomic claim concurrency test at repository level
    with db_session_factory() as session:
        u2 = start_oauth_authorization(
            session,
            student_id=s1_id,
            settings=settings,
            cipher=token_cipher,
            state_secret_key=encryption_key,
        )
        session.commit()
        gm_state = parse_qs(urlparse(u2).query)["state"][0]

    with db_session_factory() as sess_a, db_session_factory() as sess_b:
        claimed_a, st_a = OAuthPendingFlowRepository.claim_for_student(
            sess_a,
            student_id=s1_id,
            state_hash=hash_oauth_state(gm_state),
            expected_provider="google",
            commit_claim=True,
        )
        claimed_b, st_b = OAuthPendingFlowRepository.claim_for_student(
            sess_b,
            student_id=s1_id,
            state_hash=hash_oauth_state(gm_state),
            expected_provider="google",
            commit_claim=True,
        )
    assert claimed_a is not None and st_a == "ok"
    assert claimed_b is None and st_b == "already_consumed"


def test_google_refresh_token_preservation_gmail_and_calendar(
    db_session: Session, token_cipher: TokenCipher, encryption_key: str
) -> None:
    student = AuthService.register_student(
        db_session, email="rt@college.edu", full_name="Refresh Student", password="Password123"
    )
    db_session.commit()
    settings = Settings(_env_file=None, google_client_id="cid", google_client_secret="csec")

    def _run_calendar_cb(*, access: str, refresh: str | None) -> None:
        url = start_calendar_oauth_authorization(
            db_session,
            student_id=student.id,
            settings=settings,
            cipher=token_cipher,
            state_secret_key=encryption_key,
        )
        db_session.commit()
        state = parse_qs(urlparse(url).query)["state"][0]
        mock_flow = MagicMock()
        mock_flow.credentials = SimpleNamespace(
            token=access,
            refresh_token=refresh,
            expiry=datetime.now(UTC) + timedelta(hours=1),
            scopes=CALENDAR_SCOPES,
        )
        oauth2_svc = MagicMock()
        oauth2_svc.userinfo().get().execute.return_value = {"email": "cal@gmail.com"}
        with (
            patch(
                "src.services.google_calendar_client.create_calendar_oauth_flow",
                return_value=mock_flow,
            ),
            patch("src.services.google_calendar_client.build", return_value=oauth2_svc),
        ):
            complete_calendar_oauth_callback(
                db_session,
                student_id=student.id,
                code="code",
                state=state,
                expected_state=state,
                settings=settings,
                cipher=token_cipher,
            )
            db_session.commit()

    # Initial Calendar connect stores rt_1
    _run_calendar_cb(access="acc_1", refresh="cal_rt_1")
    row = OAuthTokenRepository.get_for_student(db_session, student.id, CALENDAR_PROVIDER)
    assert row is not None
    assert token_cipher.decrypt(row.encrypted_refresh_token or "") == "cal_rt_1"

    # Reconnect omitting refresh_token preserves cal_rt_1
    _run_calendar_cb(access="acc_2", refresh=None)
    db_session.refresh(row)
    assert token_cipher.decrypt(row.encrypted_access_token) == "acc_2"
    assert token_cipher.decrypt(row.encrypted_refresh_token or "") == "cal_rt_1"

    # Reconnect supplying cal_rt_2 replaces it
    _run_calendar_cb(access="acc_3", refresh="cal_rt_2")
    db_session.refresh(row)
    assert token_cipher.decrypt(row.encrypted_refresh_token or "") == "cal_rt_2"

    # Independent Gmail OAuth connect + reconnect with omitted refresh_token preserves gmail_rt_1
    for acc, rt in (("g_acc_1", "gmail_rt_1"), ("g_acc_2", "")):
        url = start_oauth_authorization(
            db_session,
            student_id=student.id,
            settings=settings,
            cipher=token_cipher,
            state_secret_key=encryption_key,
        )
        db_session.commit()
        state = parse_qs(urlparse(url).query)["state"][0]
        mock_flow = MagicMock()
        mock_flow.credentials = SimpleNamespace(
            token=acc,
            refresh_token=rt,
            expiry=datetime.now(UTC) + timedelta(hours=1),
            scopes=["https://www.googleapis.com/auth/gmail.readonly"],
        )
        gm_svc = MagicMock()
        gm_svc.users().getProfile().execute.return_value = {"emailAddress": "me@gmail.com"}
        with (
            patch("src.services.gmail_provider.create_oauth_flow", return_value=mock_flow),
            patch("src.services.gmail_provider.build", return_value=gm_svc),
        ):
            complete_oauth_callback(
                db_session,
                student_id=student.id,
                code="gcode",
                state=state,
                expected_state=state,
                settings=settings,
                cipher=token_cipher,
            )
            db_session.commit()

    gm_row = OAuthTokenRepository.get_for_student(db_session, student.id, "google")
    assert gm_row is not None
    assert token_cipher.decrypt(gm_row.encrypted_access_token) == "g_acc_2"
    assert token_cipher.decrypt(gm_row.encrypted_refresh_token or "") == "gmail_rt_1"


def test_orm_utcdatetime_date_only_midnight_dst_and_naive_rejection(
    db_session: Session,
) -> None:
    student = AuthService.register_student(
        db_session, email="tz@college.edu", full_name="TZ Student", password="Password123"
    )
    db_session.commit()

    # 1. Naive writes rejected strictly by DriveService and UTCDateTime TypeDecorator
    with pytest.raises(DriveServiceError, match="naive datetime rejected"):
        DriveService.create_manual_drive(
            db_session,
            student_id=student.id,
            company_name="NaiveCo",
            job_role="SWE",
            drive_date=datetime(2026, 12, 20, 9, 0),  # naive!
        )

    bad_drive = PlacementDrive(
        student_id=student.id,
        company_name="DirectNaive",
        normalized_company="directnaive",
        job_role="SWE",
        normalized_role="swe",
        drive_date=datetime(2026, 12, 20, 9, 0),
        drive_date_kind="timed_utc",
    )
    db_session.add(bad_drive)
    with pytest.raises(StatementError, match="Naive datetime values"):
        db_session.flush()
    db_session.rollback()

    # 2. Genuine midnight timestamp vs Date-Only deadline stored and read via real ORM
    from datetime import timedelta as td
    from datetime import timezone as tz_fixed

    ny_est = tz_fixed(td(hours=-5))
    # 2026-12-25 00:00:00+00:00 genuine midnight + 2026-12-20 10:00-05:00 (= 15:00 UTC!)
    drv_midnight = DriveService.create_manual_drive(
        db_session,
        student_id=student.id,
        company_name="MidnightCo",
        job_role="SWE",
        drive_date=datetime(2026, 12, 20, 10, 0, tzinfo=ny_est),
        registration_deadline=datetime(2026, 12, 25, 0, 0, tzinfo=UTC),
        deadline_is_date_only=False,
    )
    drv_date_only = DriveService.create_manual_drive(
        db_session,
        student_id=student.id,
        company_name="AllDayCo",
        job_role="Analyst",
        registration_deadline=datetime(2026, 12, 25, 0, 0, tzinfo=UTC),
        deadline_is_date_only=True,
    )
    db_session.commit()

    # Inspect actual ORM read (UTCDateTime leaves SQLite naive values naive in process_result_value)
    db_session.expire_all()
    loaded_mid = db_session.get(PlacementDrive, drv_midnight.id)
    loaded_all = db_session.get(PlacementDrive, drv_date_only.id)
    assert loaded_mid is not None and loaded_all is not None
    # Verify non-UTC -05:00 converted cleanly to 15:00 UTC before SQLite storage
    assert loaded_mid.drive_date is not None and loaded_mid.drive_date.hour == 15
    # Verify TypeDecorator process_result_value remained independent (did not blindly stamp UTC)
    assert loaded_mid.drive_date.tzinfo is None

    # Midnight timed_utc stays timed dateTime event in America/New_York
    p_mid = CalendarService.build_payload_from_fields(
        student_id=student.id,
        entity_type="drive_deadline",
        entity_id=loaded_mid.id,
        summary="Midnight Timed",
        description="",
        value=loaded_mid.registration_deadline,
        kind=loaded_mid.deadline_kind,
        offset_minutes=loaded_mid.deadline_offset_minutes,
        timezone_name="America/New_York",
        duration_minutes=30,
    )
    assert p_mid.is_all_day is False
    assert p_mid.start_dt is not None
    assert build_google_event_body(p_mid)["start"]["dateTime"].endswith("-05:00")

    # Date-only deadline produces All-Day event on exact 2026-12-25 in America/New_York (no Dec 24 shift!)
    p_all = CalendarService.build_payload_from_fields(
        student_id=student.id,
        entity_type="drive_deadline",
        entity_id=loaded_all.id,
        summary="AllDay Deadline",
        description="",
        value=loaded_all.registration_deadline,
        kind=loaded_all.deadline_kind,
        offset_minutes=loaded_all.deadline_offset_minutes,
        timezone_name="America/New_York",
    )
    assert p_all.is_all_day is True
    body_all = build_google_event_body(p_all)
    assert body_all["start"] == {"date": "2026-12-25"}
    assert body_all["end"] == {"date": "2026-12-26"}

    # Direct naive datetime conversion & invalid timezone rejected
    with pytest.raises(CalendarDateError, match="Naive datetime"):
        convert_utc_to_timezone(
            datetime(2026, 12, 20, 9, 0), timezone_name="Asia/Kolkata", duration_minutes=60
        )
    with pytest.raises(CalendarDateError, match="Invalid IANA timezone"):
        convert_utc_to_timezone(
            datetime(2026, 12, 20, 9, 0, tzinfo=UTC),
            timezone_name="Mars/Phobos",
            duration_minutes=60,
        )

    # DST transition preserves exact 60-minute duration across America/New_York spring-forward
    # 2026-03-08 06:30 UTC == 01:30 EST -> +60 min == 07:30 UTC == 03:30 EDT (-04:00)
    dst_start, dst_end = convert_utc_to_timezone(
        datetime(2026, 3, 8, 6, 30, tzinfo=UTC),
        timezone_name="America/New_York",
        duration_minutes=60,
    )
    assert dst_start.hour == 1 and dst_start.utcoffset() == td(hours=-5)
    assert dst_end.hour == 3 and dst_end.utcoffset() == td(hours=-4)


def test_legacy_confirmation_all_five_dst_scenarios(db_session: Session) -> None:
    student = AuthService.register_student(
        db_session, email="legacy@college.edu", full_name="Legacy", password="Password123"
    )
    drive = DriveService.create_manual_drive(
        db_session, student_id=student.id, company_name="LegCo", job_role="SDE"
    )
    db_session.commit()

    # Seed raw legacy_ambiguous values bypassing UTCDateTime naive guard via SQL
    db_session.execute(
        text(
            "UPDATE placement_drives SET "
            "drive_date = '2026-12-16 09:00:00.000000', drive_date_kind = 'legacy_ambiguous', "
            "registration_deadline = '2026-03-08 02:30:00.000000', deadline_kind = 'legacy_ambiguous' "
            "WHERE id = :did"
        ),
        {"did": drive.id},
    )
    db_session.execute(
        text(
            "INSERT INTO drive_rounds "
            "(drive_id, student_id, round_order, round_name, round_type, scheduled_at, "
            "scheduled_at_kind, result_status, updated_at) "
            "VALUES (:did, :sid, 1, 'Fall-Back Round', 'technical', "
            "'2026-11-01 01:30:00.000000', 'legacy_ambiguous', 'pending', '2026-12-12 00:00:00')"
        ),
        {"did": drive.id, "sid": student.id},
    )
    db_session.commit()
    db_session.expire_all()

    rnd = db_session.query(DriveRound).filter_by(drive_id=drive.id).one()

    # Verify legacy_ambiguous items are skipped from auto Calendar sync
    client = MagicMock()
    sync_res = CalendarService.sync_student_calendar(
        db_session, student_id=student.id, client=client
    )
    assert sync_res.ambiguous_skipped == 3
    client.insert_event.assert_not_called()

    # Scenario 1: Valid unambiguous local datetime (Asia/Kolkata 09:00 -> 03:30 UTC)
    CalendarService.confirm_legacy_schedule_field(
        db_session,
        student_id=student.id,
        record_kind="drive",
        record_id=drive.id,
        field_name="drive_date",
        mode="timed",
        timezone_name="Asia/Kolkata",
    )
    db_session.commit()
    db_session.refresh(drive)
    assert drive.drive_date_kind == "timed_utc"
    assert drive.drive_date is not None and drive.drive_date.hour == 3 and drive.drive_date.minute == 30

    # Scenario 2: Nonexistent America/New_York spring-forward time rejected cleanly & original kept
    with pytest.raises(CalendarDateError, match="does not exist"):
        CalendarService.confirm_legacy_schedule_field(
            db_session,
            student_id=student.id,
            record_kind="drive",
            record_id=drive.id,
            field_name="registration_deadline",
            mode="timed",
            timezone_name="America/New_York",
        )
    db_session.expire_all()
    raw_dl = db_session.execute(
        text("SELECT CAST(registration_deadline AS TEXT), deadline_kind FROM placement_drives WHERE id=:did"),
        {"did": drive.id},
    ).fetchone()
    assert raw_dl == ("2026-03-08 02:30:00.000000", "legacy_ambiguous")

    # Scenario 3: Ambiguous America/New_York fall-back time requires explicit selection (no silent fold)
    with pytest.raises(AmbiguousLocalTimeError) as amb_exc:
        CalendarService.confirm_legacy_schedule_field(
            db_session,
            student_id=student.id,
            record_kind="round",
            record_id=rnd.id,
            field_name="scheduled_at",
            mode="timed",
            timezone_name="America/New_York",
            selected_fold=None,
        )
    assert len(amb_exc.value.options) == 2
    assert {opt.fold for opt in amb_exc.value.options} == {0, 1}
    # Scenario 5: Rejection / cancellation keeps legacy timestamp & metadata unchanged
    raw_rnd = db_session.execute(
        text("SELECT CAST(scheduled_at AS TEXT), scheduled_at_kind FROM drive_rounds WHERE id=:rid"),
        {"rid": rnd.id},
    ).fetchone()
    assert raw_rnd == ("2026-11-01 01:30:00.000000", "legacy_ambiguous")

    # Scenario 4a: Explicit fold=0 (EDT -04:00 -> 05:30 UTC)
    CalendarService.confirm_legacy_schedule_field(
        db_session,
        student_id=student.id,
        record_kind="round",
        record_id=rnd.id,
        field_name="scheduled_at",
        mode="timed",
        timezone_name="America/New_York",
        selected_fold=0,
    )
    db_session.commit()
    db_session.refresh(rnd)
    assert rnd.scheduled_at_kind == "timed_utc"
    assert rnd.scheduled_at is not None and rnd.scheduled_at.hour == 5 and rnd.scheduled_at.minute == 30

    # Scenario 4b: Explicit fold=1 (EST -05:00 -> 06:30 UTC) on 2026-11-01 01:30
    CalendarService.confirm_legacy_schedule_field(
        db_session,
        student_id=student.id,
        record_kind="round",
        record_id=rnd.id,
        field_name="scheduled_at",
        mode="timed",
        timezone_name="America/New_York",
        selected_fold=1,
        override_wall_dt=datetime(2026, 11, 1, 1, 30),
    )
    db_session.commit()
    db_session.refresh(rnd)
    assert rnd.scheduled_at is not None and rnd.scheduled_at.hour == 6 and rnd.scheduled_at.minute == 30


def test_m26_migration_preserves_timestamps_metadata_and_rollback(tmp_path: Path) -> None:
    db_path = tmp_path / "mig_m26.db"
    cfg = Config("alembic.ini")
    cfg.set_main_option("sqlalchemy.url", f"sqlite:///{db_path.as_posix()}")
    command.upgrade(cfg, "70acff6e33cc")

    with sqlite3.connect(db_path) as conn:
        conn.execute(
            "INSERT INTO students (email, full_name, password_hash, created_at, updated_at) "
            "VALUES ('m26@college.edu', 'M26', 'h', '2026-12-12T00:00:00Z', '2026-12-12T00:00:00Z')"
        )
        sid = conn.execute("SELECT id FROM students").fetchone()[0]
        # Drive 1: Explicit non-UTC stored offset (+05:30) and metadata-established date_only deadline
        conn.execute(
            "INSERT INTO placement_drives "
            "(student_id, company_name, normalized_company, job_role, normalized_role, "
            "drive_date, registration_deadline, review_status, registration_status, "
            "attendance_status, final_outcome, is_archived, created_at, updated_at) "
            "VALUES (?, 'OffsetCo', 'offsetco', 'SWE', 'swe', "
            "'2026-12-18 18:00:00+05:30', '2026-12-15 00:00:00', "
            "'needs_review', 'not_registered', 'pending', 'ongoing', 0, "
            "'2026-12-12T00:00:00Z', '2026-12-12T00:00:00Z')",
            (sid,),
        )
        d1 = conn.execute("SELECT id FROM placement_drives WHERE company_name='OffsetCo'").fetchone()[0]
        conn.execute(
            "INSERT INTO drive_change_logs "
            "(drive_id, student_id, change_type, field_diffs, is_acknowledged, created_at) "
            "VALUES (?, ?, 'manual_edit', ?, 1, '2026-12-12T00:00:00Z')",
            (d1, sid, json.dumps({"registration_deadline": {"old": None, "new": "2026-12-15", "date_only": True}})),
        )
        # Drive 2: Verified timed midnight event + offset-stripped legacy naive row
        conn.execute(
            "INSERT INTO placement_drives "
            "(student_id, company_name, normalized_company, job_role, normalized_role, "
            "drive_date, registration_deadline, review_status, registration_status, "
            "attendance_status, final_outcome, is_archived, created_at, updated_at) "
            "VALUES (?, 'LegacyCo', 'legacyco', 'Analyst', 'analyst', "
            "'2026-12-20 00:00:00', '2026-12-22 00:00:00Z', "
            "'needs_review', 'not_registered', 'pending', 'ongoing', 0, "
            "'2026-12-12T00:00:00Z', '2026-12-12T00:00:00Z')",
            (sid,),
        )
        conn.commit()

    command.upgrade(cfg, "65b222b9d9d0")
    command.check(cfg)

    with sqlite3.connect(db_path) as conn:
        row1 = conn.execute(
            "SELECT CAST(drive_date AS TEXT), drive_date_kind, drive_date_offset_minutes, "
            "CAST(registration_deadline AS TEXT), deadline_kind "
            "FROM placement_drives WHERE company_name='OffsetCo'"
        ).fetchone()
        row2 = conn.execute(
            "SELECT CAST(drive_date AS TEXT), drive_date_kind, "
            "CAST(registration_deadline AS TEXT), deadline_kind "
            "FROM placement_drives WHERE company_name='LegacyCo'"
        ).fetchone()

    assert row1 == ("2026-12-18 18:00:00+05:30", "timed_offset", 330, "2026-12-15 00:00:00", "date_only")
    assert row2 == ("2026-12-20 00:00:00", "legacy_ambiguous", "2026-12-22 00:00:00Z", "timed_utc")

    # Downgrade -> re-upgrade preserves original timestamp strings untouched
    command.downgrade(cfg, "70acff6e33cc")
    command.upgrade(cfg, "65b222b9d9d0")
    command.check(cfg)
    with sqlite3.connect(db_path) as conn:
        after_reup = conn.execute(
            "SELECT CAST(drive_date AS TEXT), drive_date_kind FROM placement_drives WHERE company_name='OffsetCo'"
        ).fetchone()
    assert after_reup == ("2026-12-18 18:00:00+05:30", "timed_offset")


def test_study_task_window_lifecycle_cleanup_quotas_and_isolation(db_session: Session) -> None:
    s1 = AuthService.register_student(
        db_session, email="cal_s1@college.edu", full_name="Cal S1", password="Password123"
    )
    s2 = AuthService.register_student(
        db_session, email="cal_s2@college.edu", full_name="Cal S2", password="Password123"
    )
    drive = DriveService.create_manual_drive(
        db_session,
        student_id=s1.id,
        company_name="SyncCo",
        job_role="SWE",
        drive_date=datetime(2026, 12, 20, 9, 0, tzinfo=UTC),
        registration_deadline=datetime(2026, 12, 18, 0, 0, tzinfo=UTC),
        deadline_is_date_only=True,
    )
    rnds = DriveService.sync_rounds(
        db_session,
        student_id=s1.id,
        drive_id=drive.id,
        rounds_spec=[
            {
                "round_name": "Tech Interview",
                "round_type": "technical",
                "scheduled_at": datetime(2026, 12, 21, 10, 0, tzinfo=UTC),
            }
        ],
    )
    plan = StudyPlanService.create_manual_study_plan(
        db_session,
        student_id=s1.id,
        title="Calendar Plan",
        plan_scope="weekly",
        start_date=date(2026, 12, 10),
        end_date=date(2027, 1, 20),
    )
    ref_today = date(2026, 12, 12)
    # Qualifies (inside [12-12, 12-26])
    t_ok = StudyPlanService.add_task(
        db_session,
        student_id=s1.id,
        plan_id=plan.id,
        title="Revise Graphs",
        category="coding",
        scheduled_date=date(2026, 12, 14),
    )
    # Overdue + beyond window + completed excluded
    StudyPlanService.add_task(
        db_session,
        student_id=s1.id,
        plan_id=plan.id,
        title="Overdue Task",
        category="coding",
        scheduled_date=date(2026, 12, 11),
    )
    StudyPlanService.add_task(
        db_session,
        student_id=s1.id,
        plan_id=plan.id,
        title="Far Future Task",
        category="coding",
        scheduled_date=date(2027, 1, 10),
    )
    t_done = StudyPlanService.add_task(
        db_session,
        student_id=s1.id,
        plan_id=plan.id,
        title="Done Task",
        category="aptitude",
        scheduled_date=date(2026, 12, 13),
    )
    StudyPlanService.set_task_status(
        db_session, student_id=s1.id, task_id=t_done.id, status="completed"
    )
    db_session.commit()

    # Seed existing Google & Calendar OAuth tokens to verify isolation & disconnect safety
    cipher = TokenCipher("rS3uD4H5z9J5nF9B3G2m6n3B0qX3hW6mV8nJ7wG2yY8=")
    OAuthTokenRepository.upsert(
        db_session,
        student_id=s1.id,
        provider="google",
        connected_email="gmail@s1.com",
        encrypted_access_token=cipher.encrypt("g1"),
        encrypted_refresh_token=cipher.encrypt("gr1"),
        token_expiry=None,
        scopes="gmail.readonly",
    )
    OAuthTokenRepository.upsert(
        db_session,
        student_id=s1.id,
        provider=CALENDAR_PROVIDER,
        connected_email="cal@s1.com",
        encrypted_access_token=cipher.encrypt("c1"),
        encrypted_refresh_token=cipher.encrypt("cr1"),
        token_expiry=None,
        scopes="calendar.events",
    )
    db_session.commit()

    # In-memory fake Calendar API client
    remote: dict[str, CalendarEventPayload] = {}
    counter = [0]

    class _FakeCalClient:
        def find_event_by_entity_key(self, entity_key: str) -> str | None:
            for eid, p in remote.items():
                if p.entity_key == entity_key:
                    return eid
            return None

        def insert_event(self, payload: CalendarEventPayload) -> str:
            counter[0] += 1
            eid = f"gcal_{counter[0]}"
            remote[eid] = payload
            return eid

        def update_event(self, google_event_id: str, payload: CalendarEventPayload) -> str:
            if google_event_id not in remote:
                raise CalendarNotFoundError("gone")
            remote[google_event_id] = payload
            return google_event_id

        def delete_event(self, google_event_id: str) -> None:
            remote.pop(google_event_id, None)

    fake_client = _FakeCalClient()

    # 1. Sync creates 4 events (drive, deadline all-day, round, t_ok); unchanged second run does 0 writes
    r1 = CalendarService.sync_student_calendar(
        db_session, student_id=s1.id, client=fake_client, reference_date=ref_today
    )
    assert r1.created == 4 and len(remote) == 4
    r2 = CalendarService.sync_student_calendar(
        db_session, student_id=s1.id, client=fake_client, reference_date=ref_today
    )
    assert r2.created == 0 and r2.updated == 0 and r2.unchanged_skipped == 4

    # 2. Reschedule task updates existing event ID; completing task deletes it remotely
    StudyPlanService.postpone_task(
        db_session, student_id=s1.id, task_id=t_ok.id, new_date=date(2026, 12, 16)
    )
    r3 = CalendarService.sync_student_calendar(
        db_session, student_id=s1.id, client=fake_client, reference_date=ref_today
    )
    assert r3.updated == 1 and len(remote) == 4

    StudyPlanService.set_task_status(
        db_session, student_id=s1.id, task_id=t_ok.id, status="completed"
    )
    r4 = CalendarService.sync_student_calendar(
        db_session, student_id=s1.id, client=fake_client, reference_date=ref_today
    )
    assert r4.orphans_removed == 1 and len(remote) == 3

    # 3. 404 recovery recreates missing remote event cleanly; pre-insert orphan lookup avoids duplicates
    round_map = CalendarEventRepository.get_mapping(
        db_session, student_id=s1.id, entity_type="drive_round", entity_id=rnds[0].id
    )
    assert round_map is not None
    remote.pop(round_map.google_event_id)
    DriveService.sync_rounds(
        db_session,
        student_id=s1.id,
        drive_id=drive.id,
        rounds_spec=[
            {
                "id": rnds[0].id,
                "round_name": "Tech Interview Updated",
                "round_type": "technical",
                "scheduled_at": datetime(2026, 12, 21, 11, 0, tzinfo=UTC),
            }
        ],
    )
    r5 = CalendarService.sync_student_calendar(
        db_session, student_id=s1.id, client=fake_client, reference_date=ref_today
    )
    assert r5.updated == 1 and len(remote) == 3

    # 4. Cross-student isolation & bulk confirmation safeguards
    with pytest.raises(CalendarError, match="Explicit confirmation"):
        CalendarService.bulk_cleanup_events(
            db_session,
            student_id=s1.id,
            client=fake_client,
            scope="all_synced",
            confirm_bulk_action=False,
        )
    with pytest.raises(CalendarError, match="access denied"):
        CalendarService.remove_single_mapping(
            db_session, student_id=s2.id, mapping_id=round_map.id, client=fake_client
        )

    # 5. Quota / Auth errors leave remaining mappings untouched without corrupting state
    quota_client = MagicMock()
    quota_client.delete_event.return_value = None
    quota_client.find_event_by_entity_key.return_value = None
    quota_client.insert_event.side_effect = CalendarQuotaError("429 quota")
    quota_client.update_event.side_effect = CalendarAuthError("401 revoked")
    DriveService.update_drive_details(
        db_session,
        student_id=s1.id,
        drive_id=drive.id,
        company_name="SyncCo Updated",
        job_role="SWE",
        drive_date=datetime(2026, 12, 20, 9, 0, tzinfo=UTC),
        registration_deadline=datetime(2026, 12, 18, 0, 0, tzinfo=UTC),
        deadline_is_date_only=True,
    )
    r_auth = CalendarService.sync_student_calendar(
        db_session, student_id=s1.id, client=quota_client, reference_date=ref_today
    )
    assert r_auth.auth_error is not None
    assert len(CalendarEventRepository.list_for_student(db_session, s1.id)) == 3

    # 6. Disconnecting Calendar preserves Gmail token cleanly
    CalendarService.disconnect_calendar(
        db_session,
        student_id=s1.id,
        client=fake_client,
        delete_remote_events=True,
        clear_local_mappings=True,
        confirm_destructive=True,
    )
    assert len(remote) == 0
    assert OAuthTokenRepository.get_for_student(db_session, s1.id, CALENDAR_PROVIDER) is None
    assert OAuthTokenRepository.get_for_student(db_session, s1.id, "google") is not None


def test_calendar_oauth_accepts_superset_scopes_and_rejects_missing_calendar_scope(
    db_session: Session, token_cipher: TokenCipher, encryption_key: str
) -> None:
    student = AuthService.register_student(
        db_session, email="scopes@college.edu", full_name="Scope Student", password="Password123"
    )
    db_session.commit()
    settings = Settings(_env_file=None, google_client_id="cid", google_client_secret="csec")

    # 1. Superset scopes (Google includes previously granted Gmail scope) -> Warning handled safely
    url1 = start_calendar_oauth_authorization(
        db_session,
        student_id=student.id,
        settings=settings,
        cipher=token_cipher,
        state_secret_key=encryption_key,
    )
    db_session.commit()
    assert "include_granted_scopes" not in url1
    state1 = parse_qs(urlparse(url1).query)["state"][0]

    flow1 = MagicMock()
    flow1.oauth2session = MagicMock()
    flow1.credentials = SimpleNamespace(
        token="cal_superset_access",
        refresh_token="cal_superset_rt",
        expiry=datetime.now(UTC) + timedelta(hours=1),
        scopes=CALENDAR_SCOPES,
        granted_scopes=CALENDAR_SCOPES + ["https://www.googleapis.com/auth/gmail.readonly"],
    )
    warn_superset = Warning('Scope has changed from "calendar" to "calendar + gmail.readonly".')
    warn_superset.new_scope = list(CALENDAR_SCOPES) + [
        "https://www.googleapis.com/auth/gmail.readonly"
    ]
    warn_superset.token = {
        "access_token": "cal_superset_access",
        "refresh_token": "cal_superset_rt",
        "expires_at": (datetime.now(UTC) + timedelta(hours=1)).timestamp(),
    }
    flow1.fetch_token.side_effect = warn_superset

    oauth2_svc = MagicMock()
    oauth2_svc.userinfo().get().execute.return_value = {"email": "scopes@gmail.com"}

    with (
        patch(
            "src.services.google_calendar_client.create_calendar_oauth_flow", return_value=flow1
        ),
        patch("src.services.google_calendar_client.build", return_value=oauth2_svc),
    ):
        connected = complete_calendar_oauth_callback(
            db_session,
            student_id=student.id,
            code="code-superset",
            state=state1,
            expected_state=state1,
            settings=settings,
            cipher=token_cipher,
        )
        db_session.commit()

    assert connected == "scopes@gmail.com"
    assert flow1.oauth2session.token == warn_superset.token
    cal_tok = OAuthTokenRepository.get_for_student(db_session, student.id, CALENDAR_PROVIDER)
    assert cal_tok is not None
    assert token_cipher.decrypt(cal_tok.encrypted_access_token) == "cal_superset_access"

    # 2. Missing required calendar.events scope -> rejected strictly even with Warning payload
    url2 = start_calendar_oauth_authorization(
        db_session,
        student_id=student.id,
        settings=settings,
        cipher=token_cipher,
        state_secret_key=encryption_key,
    )
    db_session.commit()
    state2 = parse_qs(urlparse(url2).query)["state"][0]

    flow2 = MagicMock()
    warn_missing = Warning("Scope changed - calendar.events missing")
    warn_missing.new_scope = ["openid", "https://www.googleapis.com/auth/userinfo.email"]
    warn_missing.token = {"access_token": "bad_partial"}
    flow2.fetch_token.side_effect = warn_missing

    with (
        patch(
            "src.services.google_calendar_client.create_calendar_oauth_flow", return_value=flow2
        ),
        pytest.raises(CalendarAuthError, match="did not grant all required Calendar scopes"),
    ):
        complete_calendar_oauth_callback(
            db_session,
            student_id=student.id,
            code="code-missing",
            state=state2,
            expected_state=state2,
            settings=settings,
            cipher=token_cipher,
        )
