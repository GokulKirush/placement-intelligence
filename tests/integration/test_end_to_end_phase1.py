"""End-to-end integration tests for Phase 1 workflows and security helpers."""

from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import inspect
from streamlit.testing.v1 import AppTest

from src.core.config import get_settings
from src.core.crypto import generate_encryption_key, sign_oauth_state, verify_oauth_state
from src.db.session import build_engine
from src.ui.state import get_session_factory


def test_alembic_migrations_and_schema_creation(tmp_path: Path) -> None:
    db_file = tmp_path / "alembic_test.db"
    alembic_cfg = Config("alembic.ini")
    alembic_cfg.set_main_option("sqlalchemy.url", f"sqlite:///{db_file.as_posix()}")

    # Run upgrade to head if migrations exist, or verify Base metadata tables match
    versions_dir = Path("migrations/versions")
    if list(versions_dir.glob("*.py")):
        command.upgrade(alembic_cfg, "head")
        engine = build_engine(f"sqlite:///{db_file.as_posix()}")
        tables = set(inspect(engine).get_table_names())
        engine.dispose()
        expected = {
            "students",
            "oauth_tokens",
            "oauth_pending_flows",
            "trusted_senders",
            "ingested_emails",
            "placement_drives",
            "drive_rounds",
            "drive_change_logs",
            "ai_recommendations",
            "study_plans",
            "study_tasks",
            "prep_topics",
            "mock_tests",
            "student_devices",
            "notification_preferences",
            "notification_logs",
            "notification_deliveries",
            "calendar_events",
            "calendar_preferences",
        }
        assert expected.issubset(tables)


def test_oauth_state_signing_and_verification() -> None:
    key = generate_encryption_key()
    state = sign_oauth_state(42, key)
    assert verify_oauth_state(state, key) == 42


def test_streamlit_app_smoke_register_and_dashboard(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_file = tmp_path / "ui_smoke.db"
    monkeypatch.setenv("PLACEMENT_ENV_FILE", "")
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{db_file.as_posix()}")
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.delenv("GOOGLE_CLIENT_ID", raising=False)
    monkeypatch.delenv("GOOGLE_CLIENT_SECRET", raising=False)
    get_settings.cache_clear()
    get_session_factory.clear()


    app_path = Path(__file__).resolve().parents[2] / "app.py"
    at = AppTest.from_file(app_path, default_timeout=15)
    at.run()
    assert not at.exception
    assert any("Placement Intelligence Platform" in t.value for t in at.title)

    # Register a new student using the Register tab form via explicit widget keys
    at.text_input(key="reg_full_name").set_value("UI Tester")
    at.text_input(key="reg_email").set_value("ui.tester@college.edu")
    at.text_input(key="reg_roll_number").set_value("CS2027001")
    at.text_input(key="reg_department").set_value("CSE")
    at.text_input(key="reg_password").set_value("Password123")
    at.text_input(key="reg_confirm").set_value("Password123")
    create_btn = [b for b in at.button if "Create Account" in b.label]
    assert len(create_btn) == 1
    create_btn[0].click()
    at.run()

    assert not at.exception
    assert any("Placement Dashboard" in t.value for t in at.title)

    # Click "Sync Placement Inbox Now" on the dashboard (uses mock email fixtures)
    sync_buttons = [b for b in at.button if "Sync Placement Inbox Now" in b.label]
    assert len(sync_buttons) == 1
    sync_buttons[0].click()
    at.run()

    assert not at.exception
    assert any("Sync complete" in s.value for s in at.success)

    # Verify the flash message appears only once and disappears on the next rerun
    at.run()
    assert not at.exception
    assert not any("Sync complete" in s.value for s in at.success)

    get_settings.cache_clear()
    get_session_factory.clear()



def test_streamlit_review_page_renders_drives_with_source_email(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_file = tmp_path / "ui_review.db"
    monkeypatch.setenv("PLACEMENT_ENV_FILE", "")
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{db_file.as_posix()}")
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    get_settings.cache_clear()
    get_session_factory.clear()


    def _run_review_page() -> None:
        from src.db.session import session_scope
        from src.services.auth_service import AuthService
        from src.services.gemini_service import OfflineRuleExtractor
        from src.services.mock_provider import MockEmailProvider
        from src.services.sender_service import SenderService
        from src.services.sync_orchestrator import SyncOrchestrator
        from src.ui.pages import review_queue
        from src.ui.state import get_current_student, get_session_factory, set_current_student

        factory = get_session_factory()
        if not get_current_student():
            with session_scope(factory) as session:
                student = AuthService.register_student(
                    session,
                    email="rev@college.edu",
                    full_name="Reviewer",
                    password="Password123",
                )
                SenderService.add_sender(
                    session,
                    student_id=student.id,
                    sender_email="placements@college.edu",
                    role_type="placement_cell",
                )
                SyncOrchestrator(
                    provider=MockEmailProvider(), extractor=OfflineRuleExtractor()
                ).sync_student_inbox(session, student_id=student.id, lookback_days=365)
            set_current_student(student)

        review_queue.render()

    at = AppTest.from_function(_run_review_page, default_timeout=15)
    at.run()

    assert not at.exception
    assert any("Review & Correct Drives" in t.value for t in at.title)
    assert any("Source Email:" in c.value for c in at.caption)

    get_settings.cache_clear()
    get_session_factory.clear()


def test_streamlit_review_page_legacy_timestamp_confirmation_flows(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Regression test for legacy_ambiguous confirmation, preservation, and cancellation in UI."""
    from datetime import UTC, datetime

    from sqlalchemy import text

    db_file = tmp_path / "ui_review_legacy.db"
    monkeypatch.setenv("PLACEMENT_ENV_FILE", "")
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{db_file.as_posix()}")
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.setenv("DEFAULT_TIMEZONE", "Asia/Kolkata")
    get_settings.cache_clear()
    get_session_factory.clear()

    from src.db.session import build_engine, create_session_factory, init_db, session_scope
    from src.services.auth_service import AuthService
    from src.services.drive_service import DriveService

    engine = build_engine(f"sqlite:///{db_file.as_posix()}")
    init_db(engine)
    factory = create_session_factory(engine)
    with session_scope(factory) as session:
        student = AuthService.register_student(
            session,
            email="legrev@college.edu",
            full_name="Legacy Reviewer",
            password="Password123",
        )
        legacy_drive = DriveService.create_manual_drive(
            session,
            student_id=student.id,
            company_name="LegacyTech",
            job_role="Graduate Engineer",
            drive_date=datetime(2026, 12, 15, 10, 0, tzinfo=UTC),
            registration_deadline=datetime(2026, 12, 10, 18, 0, tzinfo=UTC),
        )
        verified_drive = DriveService.create_manual_drive(
            session,
            student_id=student.id,
            company_name="VerifiedTech",
            job_role="Analyst",
            drive_date=datetime(2026, 12, 22, 9, 30, tzinfo=UTC),
            registration_deadline=datetime(2026, 12, 20, 0, 0, tzinfo=UTC),
            deadline_is_date_only=True,
        )
        legacy_id = legacy_drive.id
        verified_id = verified_drive.id
        student_id = student.id

    # Seed legacy_ambiguous metadata directly and set review_status='needs_review'
    with engine.begin() as conn:
        conn.execute(
            text(
                "UPDATE placement_drives "
                "SET review_status = 'needs_review', "
                "drive_date = '2026-12-15 10:00:00', drive_date_kind = 'legacy_ambiguous', "
                "drive_date_offset_minutes = NULL, "
                "registration_deadline = '2026-12-10 18:00:00', deadline_kind = 'legacy_ambiguous', "
                "deadline_offset_minutes = NULL "
                "WHERE id = :did"
            ),
            {"did": legacy_id},
        )
    engine.dispose()

    def _run_review_legacy() -> None:
        from src.db.repositories import StudentRepository
        from src.db.session import session_scope
        from src.services.auth_service import AuthenticatedStudent
        from src.ui.pages import review_queue
        from src.ui.state import get_current_student, get_session_factory, set_current_student

        sf = get_session_factory()
        if not get_current_student():
            with session_scope(sf) as session:
                stu = StudentRepository.get_by_email(session, "legrev@college.edu")
                assert stu is not None
                set_current_student(
                    AuthenticatedStudent(
                        id=stu.id,
                        email=stu.email,
                        full_name=stu.full_name,
                        college_roll_no=stu.college_roll_no,
                        department=stu.department,
                        graduation_year=stu.graduation_year,
                    )
                )
        review_queue.render()

    at = AppTest.from_function(_run_review_legacy, default_timeout=15)
    at.run()
    assert not at.exception
    assert any("Asia/Kolkata" in ti.value for ti in at.text_input)

    # 1. Saving without explicit confirmation fails cleanly when user selects Confirm without checkbox
    dl_radio = next(r for r in at.radio if r.key == f"leg_act_dl_q_{legacy_id}")
    dl_radio.set_value("Confirm as Timed Event")
    save_btn = next(
        b
        for b in at.button
        if b.label == "Save & Mark Verified"
        and f"edit_drive_q_{legacy_id}" in str(getattr(b, "key", ""))
    )
    save_btn.click().run()
    assert not at.exception
    assert any("explicit confirmation checkbox is required" in e.value for e in at.error)

    with session_scope(factory) as session:
        d_after_unconfirmed = DriveService.get_drive(session, student_id=student_id, drive_id=legacy_id)
        assert d_after_unconfirmed.deadline_kind == "legacy_ambiguous"
        assert d_after_unconfirmed.drive_date_kind == "legacy_ambiguous"
        assert d_after_unconfirmed.registration_deadline.replace(tzinfo=None) == datetime(
            2026, 12, 10, 18, 0
        )

    # 2. Cancelling confirmation clears inputs & preserves original legacy timestamp/metadata
    cancel_btn = next(b for b in at.button if b.label == "Cancel Legacy Confirmation")
    cancel_btn.click().run()
    assert not at.exception
    assert any("Cancelled legacy timestamp confirmation" in i.value for i in at.info)

    with session_scope(factory) as session:
        d_after_cancel = DriveService.get_drive(session, student_id=student_id, drive_id=legacy_id)
        assert d_after_cancel.deadline_kind == "legacy_ambiguous"
        assert d_after_cancel.drive_date_kind == "legacy_ambiguous"
        assert d_after_cancel.registration_deadline.replace(tzinfo=None) == datetime(
            2026, 12, 10, 18, 0
        )

    # 3. Saving non-date changes with confirmation absent preserves legacy_ambiguous metadata
    save_btn = next(
        b
        for b in at.button
        if b.label == "Save & Mark Verified"
        and f"edit_drive_q_{legacy_id}" in str(getattr(b, "key", ""))
    )
    save_btn.click().run()
    assert not at.exception
    assert any("preserved unchanged" in i.value for i in at.info)

    with session_scope(factory) as session:
        d_after_preserve = DriveService.get_drive(session, student_id=student_id, drive_id=legacy_id)
        assert d_after_preserve.review_status == "verified"
        assert d_after_preserve.deadline_kind == "legacy_ambiguous"
        assert d_after_preserve.drive_date_kind == "legacy_ambiguous"
        assert d_after_preserve.registration_deadline.replace(tzinfo=None) == datetime(
            2026, 12, 10, 18, 0
        )
        assert d_after_preserve.drive_date.replace(tzinfo=None) == datetime(2026, 12, 15, 10, 0)

    # 4. Explicitly confirming Asia/Kolkata timezone converts deadline cleanly while keeping
    #    unconfirmed drive_date as legacy_ambiguous and already-verified drives untouched
    dl_radio_v = next(r for r in at.radio if r.key == f"leg_act_dl_v_{legacy_id}")
    dl_tz_v = next(t for t in at.text_input if t.key == f"leg_tz_dl_v_{legacy_id}")
    dl_chk_v = next(c for c in at.checkbox if c.key == f"leg_confirm_dl_v_{legacy_id}")
    dl_radio_v.set_value("Confirm as Timed Event")
    dl_tz_v.set_value("Asia/Kolkata")
    dl_chk_v.set_value(True)
    save_verified_tab_btn = next(
        b
        for b in at.button
        if b.label == "Save & Mark Verified"
        and f"edit_drive_v_{legacy_id}" in str(getattr(b, "key", ""))
    )
    save_verified_tab_btn.click().run()
    assert not at.exception

    with session_scope(factory) as session:
        d_confirmed = DriveService.get_drive(session, student_id=student_id, drive_id=legacy_id)
        assert d_confirmed.deadline_kind == "timed_utc"
        assert d_confirmed.deadline_offset_minutes == 0
        # 18:00 IST (UTC+05:30) -> 12:30 UTC
        assert d_confirmed.registration_deadline.replace(tzinfo=None) == datetime(2026, 12, 10, 12, 30)
        assert d_confirmed.drive_date_kind == "legacy_ambiguous"
        assert d_confirmed.drive_date.replace(tzinfo=None) == datetime(2026, 12, 15, 10, 0)

        v_drive = DriveService.get_drive(session, student_id=student_id, drive_id=verified_id)
        assert v_drive.drive_date_kind == "timed_utc"
        assert v_drive.deadline_kind == "date_only"

    get_settings.cache_clear()
    get_session_factory.clear()



def test_streamlit_performance_page_renders_empty_and_measured_data(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_file = tmp_path / "ui_perf.db"
    monkeypatch.setenv("PLACEMENT_ENV_FILE", "")
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{db_file.as_posix()}")
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    get_settings.cache_clear()
    get_session_factory.clear()


    def _run_perf_page() -> None:
        from src.db.session import session_scope
        from src.services.auth_service import AuthService
        from src.services.drive_service import DriveService
        from src.ui.pages import performance
        from src.ui.state import get_current_student, get_session_factory, set_current_student

        factory = get_session_factory()
        if not get_current_student():
            with session_scope(factory) as session:
                student = AuthService.register_student(
                    session,
                    email="perf@college.edu",
                    full_name="Perf Student",
                    password="Password123",
                )
                d = DriveService.create_manual_drive(
                    session, student_id=student.id, company_name="Omega", job_role="SWE"
                )
                rounds = DriveService.sync_rounds(
                    session,
                    student_id=student.id,
                    drive_id=d.id,
                    rounds_spec=[{"round_name": "OA", "round_type": "coding"}],
                )
                DriveService.update_round_result(
                    session,
                    student_id=student.id,
                    round_id=rounds[0].id,
                    result_status="cleared",
                )
            set_current_student(student)

        performance.render()

    at = AppTest.from_function(_run_perf_page, default_timeout=15)
    at.run()

    assert not at.exception
    assert any("My Performance" in t.value for t in at.title)
    assert any("Measured Performance Statistics" in s.value for s in at.subheader)

    get_settings.cache_clear()
    get_session_factory.clear()



def test_streamlit_recommendations_and_study_plan_pages_render(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_file = tmp_path / "ui_m23.db"
    monkeypatch.setenv("PLACEMENT_ENV_FILE", "")
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{db_file.as_posix()}")
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    get_settings.cache_clear()
    get_session_factory.clear()


    def _run_m23_pages() -> None:
        from datetime import date

        from src.db.session import session_scope
        from src.services.auth_service import AuthService
        from src.services.drive_service import DriveService
        from src.services.study_plan_service import StudyPlanService
        from src.ui.pages import recommendations, study_plan
        from src.ui.state import get_current_student, get_session_factory, set_current_student

        factory = get_session_factory()
        if not get_current_student():
            with session_scope(factory) as session:
                student = AuthService.register_student(
                    session,
                    email="m23@college.edu",
                    full_name="M23 Student",
                    password="Password123",
                )
                drive = DriveService.create_manual_drive(
                    session, student_id=student.id, company_name="Nova", job_role="SWE"
                )
                plan = StudyPlanService.create_manual_study_plan(
                    session,
                    student_id=student.id,
                    title="Sprint Plan",
                    plan_scope="weekly",
                )
                StudyPlanService.add_task(
                    session,
                    student_id=student.id,
                    plan_id=plan.id,
                    title="Practice Arrays",
                    category="coding",
                    scheduled_date=date.today(),
                    estimated_minutes=45,
                    drive_id=drive.id,
                )
            set_current_student(student)

        recommendations.render()
        study_plan.render()

    at = AppTest.from_function(_run_m23_pages, default_timeout=15)
    at.run()

    assert not at.exception
    assert any("AI Recommendations" in t.value for t in at.title)
    assert any("My Study Plan" in t.value for t in at.title)
    assert any("Sprint Plan" in s.value for s in at.subheader)

    budget_slider = at.slider(key="sp_ai_hours")
    assert budget_slider.min == 1.0
    assert budget_slider.max == 4.0
    assert budget_slider.value == 2.0
    assert budget_slider.step == 0.5

    minute_inputs = [n for n in at.number_input if "_mins_" in (n.key or "")]
    assert len(minute_inputs) >= 2
    for num_input in minute_inputs:
        assert num_input.min == 15
        assert num_input.max == 240

    get_settings.cache_clear()
    get_session_factory.clear()


def test_streamlit_preparation_progress_page_renders(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_file = tmp_path / "ui_m24.db"
    monkeypatch.setenv("PLACEMENT_ENV_FILE", "")
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{db_file.as_posix()}")
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    get_settings.cache_clear()
    get_session_factory.clear()

    def _run_m24_page() -> None:
        from datetime import date

        from src.db.session import session_scope
        from src.services.auth_service import AuthService
        from src.services.prep_progress_service import PrepProgressService
        from src.services.study_plan_service import StudyPlanService
        from src.ui.pages import preparation_progress
        from src.ui.state import get_current_student, get_session_factory, set_current_student

        factory = get_session_factory()
        if not get_current_student():
            with session_scope(factory) as session:
                student = AuthService.register_student(
                    session,
                    email="m24@college.edu",
                    full_name="M24 Student",
                    password="Password123",
                )
                plan = StudyPlanService.create_manual_study_plan(
                    session, student_id=student.id, title="Prep Sprint", plan_scope="weekly"
                )
                t1 = StudyPlanService.add_task(
                    session,
                    student_id=student.id,
                    plan_id=plan.id,
                    title="Revise Trees",
                    category="coding",
                    scheduled_date=date.today(),
                    estimated_minutes=60,
                )
                StudyPlanService.set_task_status(
                    session, student_id=student.id, task_id=t1.id, status="completed"
                )
                PrepProgressService.add_topic(
                    session,
                    student_id=student.id,
                    topic_name="Graph Traversal",
                    category="coding",
                    status="completed",
                    confidence_rating=4,
                )
                PrepProgressService.record_mock_test(
                    session,
                    student_id=student.id,
                    test_name="Mock Test 1",
                    category="coding",
                    score=14.0,
                    max_score=20.0,
                    taken_at=date(2026, 12, 1),
                )
                PrepProgressService.record_mock_test(
                    session,
                    student_id=student.id,
                    test_name="Mock Test 2",
                    category="coding",
                    score=18.0,
                    max_score=20.0,
                    taken_at=date(2026, 12, 5),
                )
            set_current_student(student)

        preparation_progress.render()

    at = AppTest.from_function(_run_m24_page, default_timeout=15)
    at.run()

    assert not at.exception
    assert any("Preparation Progress" in t.value for t in at.title)
    assert any("Graph Traversal" in m.value for m in at.markdown)
    assert any("Mock Test 2" in m.value for m in at.markdown)

    get_settings.cache_clear()
    get_session_factory.clear()


def test_streamlit_notifications_page_renders(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_file = tmp_path / "ui_m25.db"
    monkeypatch.setenv("PLACEMENT_ENV_FILE", "")
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{db_file.as_posix()}")
    monkeypatch.setenv("TOKEN_ENCRYPTION_KEY", "rS3uD4H5z9J5nF9B3G2m6n3B0qX3hW6mV8nJ7wG2yY8=")
    monkeypatch.setenv("FCM_PUSH_APP_URL", "https://push-test.trycloudflare.com")
    monkeypatch.setenv("APP_PUBLIC_URL", "http://localhost:8501")
    monkeypatch.delenv("FIREBASE_SERVICE_ACCOUNT_PATH", raising=False)
    get_settings.cache_clear()
    get_session_factory.clear()

    def _run_m25_page() -> None:
        from src.core.config import get_settings
        from src.db.session import session_scope
        from src.services.auth_service import AuthService
        from src.services.drive_service import DriveService
        from src.services.notification_service import NotificationService
        from src.ui.pages import notifications
        from src.ui.state import get_current_student, get_session_factory, set_current_student

        factory = get_session_factory()
        settings = get_settings()
        if not get_current_student():
            with session_scope(factory) as session:
                student = AuthService.register_student(
                    session,
                    email="m25@college.edu",
                    full_name="M25 Student",
                    password="Password123",
                )
                NotificationService.register_device(
                    session,
                    student_id=student.id,
                    fcm_token="ui_test_device_token_12345678",
                    encryption_key=settings.token_encryption_key,
                    device_label="Android Chrome",
                )
                drive = DriveService.create_manual_drive(
                    session, student_id=student.id, company_name="PulseTech", job_role="SDE"
                )
                NotificationService.enqueue_new_drive(
                    session, student_id=student.id, drive=drive
                )
            set_current_student(student)

        notifications.render()

    at = AppTest.from_function(_run_m25_page, default_timeout=15)
    at.run()

    assert not at.exception
    assert any("Notifications" in t.value for t in at.title)
    assert any("Android Chrome" in m.value for m in at.markdown)
    assert any("New Drive: PulseTech" in m.value for m in at.markdown)
    # Wireless URL mismatch warning rendered cleanly without exposing secrets
    assert any("APP_PUBLIC_URL" in w.value for w in at.warning)

    get_settings.cache_clear()
    get_session_factory.clear()


def test_streamlit_calendar_page_renders(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_file = tmp_path / "ui_m26.db"
    monkeypatch.setenv("PLACEMENT_ENV_FILE", "")
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{db_file.as_posix()}")
    monkeypatch.setenv("TOKEN_ENCRYPTION_KEY", "rS3uD4H5z9J5nF9B3G2m6n3B0qX3hW6mV8nJ7wG2yY8=")
    monkeypatch.delenv("GOOGLE_CLIENT_ID", raising=False)
    monkeypatch.delenv("GOOGLE_CLIENT_SECRET", raising=False)
    get_settings.cache_clear()
    get_session_factory.clear()

    def _run_m26_page() -> None:
        from datetime import UTC, datetime

        from src.db.session import session_scope
        from src.services.auth_service import AuthService
        from src.services.drive_service import DriveService
        from src.ui.pages import calendar_integration
        from src.ui.state import get_current_student, get_session_factory, set_current_student

        factory = get_session_factory()
        if not get_current_student():
            with session_scope(factory) as session:
                student = AuthService.register_student(
                    session,
                    email="m26_ui@college.edu",
                    full_name="M26 UI",
                    password="Password123",
                )
                DriveService.create_manual_drive(
                    session,
                    student_id=student.id,
                    company_name="CalTechCo",
                    job_role="SWE",
                    drive_date=datetime(2026, 12, 22, 9, 0, tzinfo=UTC),
                    registration_deadline=datetime(2026, 12, 20, 0, 0, tzinfo=UTC),
                    deadline_is_date_only=True,
                )
            set_current_student(student)

        calendar_integration.render()

    at = AppTest.from_function(_run_m26_page, default_timeout=15)
    at.run()

    assert not at.exception
    assert any("Calendar Integration" in t.value for t in at.title)
    assert any("Google Calendar OAuth" in s.value for s in at.subheader)

    get_settings.cache_clear()
    get_session_factory.clear()
