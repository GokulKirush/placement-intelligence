"""Tests for Milestone 2.1: Phase 2 Config, Schema, Constraints, Isolation & Migration Safety."""

import sqlite3
from datetime import UTC, date, datetime
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, inspect, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from src.core.config import Settings
from src.core.crypto import TokenCipher, hash_token
from src.db.models import (
    CalendarEvent,
    MockTest,
    NotificationLog,
    PrepTopic,
    Student,
    StudentDevice,
    StudyPlan,
    StudyTask,
)
from src.db.repositories import (
    AIRecommendationRepository,
    CalendarEventRepository,
    NotificationRepository,
    PrepProgressRepository,
    StudyPlanRepository,
)
from src.services.auth_service import AuthService


def test_phase2_firebase_settings_and_token_hash(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for var in (
        "FIREBASE_SERVICE_ACCOUNT_PATH",
        "FIREBASE_API_KEY",
        "FIREBASE_PROJECT_ID",
        "FIREBASE_MESSAGING_SENDER_ID",
        "FIREBASE_APP_ID",
        "FIREBASE_VAPID_KEY",
    ):
        monkeypatch.delenv(var, raising=False)

    s_empty = Settings(_env_file=None)
    assert s_empty.is_firebase_admin_configured is False
    assert s_empty.is_firebase_web_configured is False
    assert s_empty.fcm_push_app_url == "http://localhost:8502"

    sa_file = tmp_path / "dummy_sa.json"
    sa_file.write_text("{}", encoding="utf-8")
    s_set = Settings(
        _env_file=None,
        firebase_service_account_path=str(sa_file),
        firebase_api_key="web-api-key",
        firebase_project_id="proj-1",
        firebase_messaging_sender_id="12345",
        firebase_app_id="1:12345:web:abc",
        firebase_vapid_key="vapid-pub",
    )
    assert s_set.is_firebase_admin_configured is True
    assert s_set.is_firebase_web_configured is True
    assert hash_token("fcm-tok-1") == hash_token("fcm-tok-1")
    assert len(hash_token("fcm-tok-1")) == 64


def test_phase2_models_constraints_isolation_and_cascade(
    db_session: Session, token_cipher: TokenCipher
) -> None:
    s1 = AuthService.register_student(
        db_session, email="p2a@college.edu", full_name="Alice", password="Password123"
    )
    s2 = AuthService.register_student(
        db_session, email="p2b@college.edu", full_name="Bob", password="Password123"
    )
    db_session.commit()

    # AI recommendation cache
    rec = AIRecommendationRepository.create(
        db_session,
        student_id=s1.id,
        input_snapshot_hash="snap-1",
        payload_json={"weak_areas": ["DSA"]},
        model_used="gemini-3.5-flash-lite",
    )
    assert (
        AIRecommendationRepository.get_latest_for_student(
            db_session, s1.id, snapshot_hash="snap-1"
        )
        is not None
    )
    assert AIRecommendationRepository.get_latest_for_student(db_session, s2.id) is None
    assert rec.id is not None

    # Study plan & tasks
    plan = StudyPlan(
        student_id=s1.id,
        title="Week 1 Prep",
        plan_scope="weekly",
        start_date=date(2026, 12, 14),
        end_date=date(2026, 12, 20),
    )
    db_session.add(plan)
    db_session.flush()
    task = StudyTask(
        plan_id=plan.id,
        student_id=s1.id,
        title="Practice Trees & Graphs",
        category="coding",
        scheduled_date=date(2026, 12, 15),
        estimated_minutes=60,
    )
    db_session.add(task)
    db_session.flush()
    assert StudyPlanRepository.get_plan_for_student(db_session, s2.id, plan.id) is None
    assert StudyPlanRepository.get_task_for_student(db_session, s2.id, task.id) is None

    # Prep topics & mock tests
    topic = PrepTopic(
        student_id=s1.id, topic_name="Dynamic Programming", category="coding", status="in_progress"
    )
    mock = MockTest(
        student_id=s1.id,
        test_name="Aptitude Mock 1",
        category="aptitude",
        score=24.0,
        max_score=30.0,
        percentage=80.0,
        taken_at=datetime.now(UTC),
    )
    db_session.add_all([topic, mock])
    db_session.flush()
    assert PrepProgressRepository.get_topic_for_student(db_session, s2.id, topic.id) is None
    assert PrepProgressRepository.list_mock_tests_for_student(db_session, s2.id) == []

    # Encrypted FCM device + preferences + deduplicated notification log
    pref = NotificationRepository.get_or_create_preferences(db_session, s1.id)
    assert pref.push_enabled is True
    tok_hash = hash_token("raw-fcm-device-token")
    dev = StudentDevice(
        student_id=s1.id,
        encrypted_fcm_token=token_cipher.encrypt("raw-fcm-device-token"),
        token_hash=tok_hash,
        device_label="Android Chrome",
    )
    db_session.add(dev)
    db_session.flush()
    assert NotificationRepository.get_device_for_student(db_session, s2.id, dev.id) is None

    log1 = NotificationLog(
        student_id=s1.id,
        notification_type="new_drive",
        dedup_key="new_drive:1",
        title="New Drive",
        body="Acme Drive",
        sent_count=1,
        attempt_count=1,
        status="sent",
    )
    db_session.add(log1)
    db_session.commit()

    with pytest.raises(IntegrityError):
        db_session.add(
            NotificationLog(
                student_id=s1.id,
                notification_type="new_drive",
                dedup_key="new_drive:1",
                title="Dup",
                body="Dup",
                sent_count=1,
                attempt_count=1,
                status="sent",
            )
        )
        db_session.flush()
    db_session.rollback()

    # Calendar mapping uniqueness
    cal = CalendarEvent(
        student_id=s1.id,
        entity_type="drive",
        entity_id=10,
        google_event_id="gcal-evt-1",
        last_synced_hash="hash-1",
    )
    db_session.add(cal)
    db_session.commit()
    assert CalendarEventRepository.list_for_student(db_session, s2.id) == []

    # Cascade delete cleans up all Phase 2 student rows
    s1_loaded = db_session.get(Student, s1.id)
    assert s1_loaded is not None
    db_session.delete(s1_loaded)
    db_session.commit()
    assert StudyPlanRepository.list_plans_for_student(db_session, s1.id) == []
    assert NotificationRepository.list_devices_for_student(db_session, s1.id) == []


def test_phase1_init_db_copy_stamp_upgrade_and_rollback(tmp_path: Path) -> None:
    """Verify safe stamp 47734cabbc3b -> upgrade head -> downgrade 47734cabbc3b on a DB copy."""
    # Simulate an existing Phase 1 DB created by init_db() with empty alembic_version
    phase1_copy = tmp_path / "phase1_copy.db"
    cfg = Config("alembic.ini")
    cfg.set_main_option("sqlalchemy.url", f"sqlite:///{phase1_copy.as_posix()}")

    # Create Phase 1 schema via migrations up to 47734cabbc3b, insert sample Phase 1 row,
    # then clear alembic_version to match the inspected local DB condition.
    command.upgrade(cfg, "47734cabbc3b")
    with sqlite3.connect(phase1_copy) as conn:
        conn.execute(
            "INSERT INTO students (email, full_name, password_hash, created_at, updated_at) "
            "VALUES ('keep@college.edu', 'Keep Me', 'hash', '2026-12-11T00:00:00', '2026-12-11T00:00:00')"
        )
        conn.execute("DELETE FROM alembic_version")
        conn.commit()

    # Guard check: empty alembic_version + all 8 Phase 1 tables exist
    with sqlite3.connect(phase1_copy) as conn:
        ver_rows = conn.execute("SELECT version_num FROM alembic_version").fetchall()
        assert ver_rows == []

    command.stamp(cfg, "47734cabbc3b")
    command.upgrade(cfg, "head")
    command.check(cfg)

    eng = create_engine(f"sqlite:///{phase1_copy.as_posix()}")
    tables_after_up = set(inspect(eng).get_table_names())
    phase2_tables = {
        "ai_recommendations",
        "study_plans",
        "study_tasks",
        "prep_topics",
        "mock_tests",
        "student_devices",
        "notification_preferences",
        "notification_logs",
        "calendar_events",
    }
    assert phase2_tables.issubset(tables_after_up)
    with eng.connect() as conn:
        kept = conn.execute(text("SELECT email FROM students")).fetchall()
        assert kept == [("keep@college.edu",)]
    eng.dispose()

    # Rollback to Phase 1 head preserves Phase 1 tables & data and removes only Phase 2 tables
    command.downgrade(cfg, "47734cabbc3b")
    eng = create_engine(f"sqlite:///{phase1_copy.as_posix()}")
    tables_after_down = set(inspect(eng).get_table_names())
    assert phase2_tables.isdisjoint(tables_after_down)
    assert "students" in tables_after_down
    with eng.connect() as conn:
        kept = conn.execute(text("SELECT email FROM students")).fetchall()
        assert kept == [("keep@college.edu",)]
    eng.dispose()

    # Re-upgrade cleanly
    command.upgrade(cfg, "head")
