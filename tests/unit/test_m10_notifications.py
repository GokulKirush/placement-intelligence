"""Tests for Milestone 2.5: FCM Outbox, Per-Device Partial Retries, SW, and Isolation."""

import sqlite3
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from unittest.mock import MagicMock

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, inspect, text
from sqlalchemy.orm import Session, sessionmaker
from starlette.testclient import TestClient

from src.core.config import Settings
from src.core.crypto import (
    CryptoError,
    sign_oauth_state,
    sign_push_token,
    verify_oauth_state,
    verify_push_token,
)
from src.db.models import NotificationLog, PlacementDrive
from src.db.repositories import NotificationRepository
from src.push.companion_app import create_companion_app
from src.schemas.email import EmailFetchResult, EmailMessageDTO
from src.schemas.extraction import EmailClassificationResult, ExtractedPlacementDrive
from src.schemas.notifications import FCMMessagePayload, FCMSendResult
from src.services.auth_service import AuthService
from src.services.drive_service import DriveService
from src.services.email_provider import EmailProvider
from src.services.notification_service import (
    NotificationError,
    NotificationService,
    evaluate_drive_eligibility,
)
from src.services.sender_service import SenderService
from src.services.study_plan_service import StudyPlanService
from src.services.sync_orchestrator import SyncOrchestrator


class _StubProvider(EmailProvider):
    source_name = "mock"

    def __init__(self, messages: list[EmailMessageDTO]) -> None:
        self._messages = messages

    def fetch_recent_messages(
        self, *, lookback_days: int = 30, max_results: int = 50
    ) -> EmailFetchResult:
        return EmailFetchResult(messages=self._messages)


class _StubExtractor:
    def __init__(self, extractions: dict[str, ExtractedPlacementDrive]) -> None:
        self._extractions = extractions

    def classify_email(self, email: EmailMessageDTO) -> EmailClassificationResult:
        return EmailClassificationResult(
            is_placement=True, confidence=0.95, reason="Placement mail"
        )

    def extract_drive(self, email: EmailMessageDTO) -> ExtractedPlacementDrive:
        return self._extractions[email.message_id]


def test_push_token_purpose_separation_expiry_and_tampering(encryption_key: str) -> None:
    push_tok = sign_push_token(student_id=42, secret_key=encryption_key)
    assert verify_push_token(push_tok, encryption_key) == 42

    # Tampered token rejected
    with pytest.raises(CryptoError):
        verify_push_token(push_tok + "tamper", encryption_key)

    # Expired token rejected
    with pytest.raises(CryptoError, match="expired"):
        verify_push_token(push_tok, encryption_key, max_age_seconds=-1)

    # Purpose separation: Gmail OAuth state cannot verify as push token, and vice versa
    oauth_state = sign_oauth_state(42, encryption_key)
    with pytest.raises(CryptoError):
        verify_push_token(oauth_state, encryption_key)
    with pytest.raises(CryptoError):
        verify_oauth_state(push_tok, encryption_key)


def test_companion_asgi_service_worker_register_and_encryption(
    db_session_factory: sessionmaker[Session], encryption_key: str
) -> None:
    with db_session_factory() as session:
        student = AuthService.register_student(
            session, email="pwa@college.edu", full_name="PWA Student", password="Password123"
        )
        session.commit()
        student_id = student.id

    test_settings = Settings(
        _env_file=None,
        token_encryption_key=encryption_key,
        gemini_api_key="SECRET_GEMINI_SHOULD_NOT_LEAK",
        firebase_service_account_path="/secret/path/sa.json",
        firebase_api_key="PUBLIC_WEB_API_KEY",
        firebase_auth_domain="demo.firebaseapp.com",
        firebase_project_id="demo-proj",
        firebase_storage_bucket="demo.appspot.com",
        firebase_messaging_sender_id="123456789",
        firebase_app_id="1:123:web:abc",
        firebase_vapid_key="PUBLIC_VAPID_KEY",
        app_public_url="https://streamlit-tunnel.trycloudflare.com",
        fcm_push_app_url="https://push-tunnel.trycloudflare.com",
    )
    asgi_app = create_companion_app(
        session_factory=db_session_factory,
        settings_getter=lambda: test_settings,
    )
    client = TestClient(asgi_app)

    # Health & PWA manifest
    assert client.get("/health").json()["web_configured"] is True
    manifest_resp = client.get("/manifest.webmanifest")
    assert manifest_resp.status_code == 200
    assert manifest_resp.json()["start_url"] == "/register"

    # Service worker headers, public config, APP_PUBLIC_URL click handling, zero secret leakage
    sw_resp = client.get("/firebase-messaging-sw.js")
    assert sw_resp.status_code == 200
    assert "javascript" in sw_resp.headers["content-type"]
    assert sw_resp.headers["service-worker-allowed"] == "/"
    assert "PUBLIC_WEB_API_KEY" in sw_resp.text
    assert "https://streamlit-tunnel.trycloudflare.com" in sw_resp.text
    assert "SECRET_GEMINI_SHOULD_NOT_LEAK" not in sw_resp.text
    assert encryption_key not in sw_resp.text
    assert "/secret/path/sa.json" not in sw_resp.text

    # Invalid/missing registration link rejected
    assert client.get("/register").status_code == 400
    assert client.get("/register?token=bad:token").status_code == 400

    # Valid signed token renders page and registers encrypted FCM token cleanly
    reg_tok = sign_push_token(student_id, encryption_key)
    reg_page = client.get(f"/register?token={reg_tok}")
    assert reg_page.status_code == 200
    assert "PUBLIC_VAPID_KEY" in reg_page.text

    raw_fcm_token = "fcm_live_token_example_value_1234567890"
    api_bad = client.post(
        "/api/devices/register",
        json={"reg_token": "tampered", "fcm_token": raw_fcm_token, "device_label": "Pixel"},
    )
    assert api_bad.status_code == 401

    api_ok = client.post(
        "/api/devices/register",
        json={"reg_token": reg_tok, "fcm_token": raw_fcm_token, "device_label": "Pixel Chrome"},
    )
    assert api_ok.status_code == 200
    body = api_ok.json()
    assert body["ok"] is True
    assert raw_fcm_token not in str(body)

    with db_session_factory() as session:
        devices = NotificationRepository.list_devices_for_student(session, student_id)
        assert len(devices) == 1
        assert devices[0].device_label == "Pixel Chrome"
        assert devices[0].encrypted_fcm_token != raw_fcm_token
        assert len(devices[0].token_hash) == 64


def test_transactional_outbox_sync_and_duplicate_merge_suppression(
    db_session: Session,
) -> None:
    student = AuthService.register_student(
        db_session, email="outbox@college.edu", full_name="Outbox Student", password="Password123"
    )
    SenderService.add_sender(db_session, student_id=student.id, sender_email="tpo@college.edu")
    db_session.commit()

    now = datetime(2026, 12, 12, 10, 0, tzinfo=UTC)
    m1 = EmailMessageDTO(
        message_id="msg-1",
        thread_id="thr-1",
        sender="tpo@college.edu",
        subject="Acme Corp SWE Drive",
        received_at=now,
        body_text="Acme Corp hiring SWE. Deadline Dec 20.",
    )
    m2_dup = EmailMessageDTO(
        message_id="msg-2",
        thread_id="thr-1",
        sender="tpo@college.edu",
        subject="Fwd: Acme Corp SWE Drive",
        received_at=now + timedelta(hours=1),
        body_text="Reminder same deadline Dec 20.",
    )
    m3_sched = EmailMessageDTO(
        message_id="msg-3",
        thread_id="thr-1",
        sender="tpo@college.edu",
        subject="Updated Schedule: Acme Corp SWE Drive",
        received_at=now + timedelta(hours=2),
        body_text="Drive postponed to Dec 28.",
    )

    d_orig = datetime(2026, 12, 20, 9, 0, tzinfo=UTC)
    d_new = datetime(2026, 12, 28, 9, 0, tzinfo=UTC)
    extractor = _StubExtractor(
        {
            "msg-1": ExtractedPlacementDrive(
                company_name="Acme Corp",
                job_role="SWE",
                drive_date=d_orig,
            ),
            "msg-2": ExtractedPlacementDrive(
                company_name="Acme Corp",
                job_role="SWE",
                drive_date=d_orig,
            ),
            "msg-3": ExtractedPlacementDrive(
                company_name="Acme Corp",
                job_role="SWE",
                drive_date=d_new,
                is_schedule_update=True,
            ),
        }
    )

    orchestrator = SyncOrchestrator(
        provider=_StubProvider([m1, m2_dup, m3_sched]),
        extractor=extractor,
    )
    summary = orchestrator.sync_student_inbox(
        db_session, student_id=student.id, batch_size=5
    )
    db_session.commit()

    assert summary.drives_created == 1
    assert summary.drives_updated == 2
    assert summary.outbox_queued_count == 2

    logs = NotificationRepository.list_logs_for_student(db_session, student.id)
    assert len(logs) == 2
    assert all(log.status == "pending" for log in logs)
    assert {log.notification_type for log in logs} == {"new_drive", "schedule_update"}


def test_outbox_unconfigured_retryable_partial_retry_and_invalid_token_cleanup(
    db_session: Session, encryption_key: str
) -> None:
    student = AuthService.register_student(
        db_session, email="retry@college.edu", full_name="Retry Student", password="Password123"
    )
    d_ok = NotificationService.register_device(
        db_session,
        student_id=student.id,
        fcm_token="token_device_A_1234567890",
        encryption_key=encryption_key,
        device_label="Phone A",
    )
    d_flaky = NotificationService.register_device(
        db_session,
        student_id=student.id,
        fcm_token="token_device_B_1234567890",
        encryption_key=encryption_key,
        device_label="Phone B",
    )
    d_dead = NotificationService.register_device(
        db_session,
        student_id=student.id,
        fcm_token="token_device_C_dead_12345",
        encryption_key=encryption_key,
        device_label="Dead Phone C",
    )
    drive = DriveService.create_manual_drive(
        db_session, student_id=student.id, company_name="Omega", job_role="SDE"
    )
    log, _ = NotificationService.enqueue_new_drive(
        db_session, student_id=student.id, drive=drive
    )
    db_session.commit()

    # 1. Firebase Admin unconfigured -> keeps outbox event 'pending' (NEVER 'skipped')
    unconf_res = NotificationService.flush_pending_outbox(
        db_session,
        student_id=student.id,
        fcm_client=None,
        encryption_key=encryption_key,
    )
    assert unconf_res.pending_unconfigured == 1
    assert unconf_res.skipped_logs == 0
    refreshed = NotificationRepository.get_log_for_student(db_session, student.id, log.id)
    assert refreshed is not None and refreshed.status == "pending"
    assert refreshed.attempt_count == 0

    # 2. Simulate partial delivery: A succeeds, B fails transiently, C returns invalid_token
    def _first_pass(token: str, payload: FCMMessagePayload) -> FCMSendResult:
        assert payload.tag == log.dedup_key
        assert payload.click_url == "https://app.example.com/review"
        assert len(payload.collapse_topic) <= 32
        if "device_A" in token:
            return FCMSendResult(outcome="sent", provider_message_id="msg-a-1")
        if "device_B" in token:
            return FCMSendResult(outcome="failed", error="UnavailableError: 503")
        return FCMSendResult(outcome="invalid_token", error="UnregisteredError: expired")

    mock_fcm = MagicMock()
    mock_fcm.send_to_token.side_effect = _first_pass

    res1 = NotificationService.flush_pending_outbox(
        db_session,
        student_id=student.id,
        fcm_client=mock_fcm,
        encryption_key=encryption_key,
        app_public_url="https://app.example.com",
    )
    assert res1.partial_logs == 1
    refreshed = NotificationRepository.get_log_for_student(db_session, student.id, log.id)
    assert refreshed is not None
    assert refreshed.status == "partial"
    assert refreshed.sent_count == 1

    # Verify Phone C was auto-deactivated due to permanent invalid_token
    c_dev = NotificationRepository.get_device_for_student(db_session, student.id, d_dead.id)
    b_dev = NotificationRepository.get_device_for_student(db_session, student.id, d_flaky.id)
    assert c_dev is not None and c_dev.is_active is False
    assert b_dev is not None and b_dev.is_active is True

    by_dev = {d.device_id: d.status for d in refreshed.deliveries}
    assert by_dev[d_ok.id] == "sent"
    assert by_dev[d_flaky.id] == "failed"
    assert by_dev[d_dead.id] == "invalid_token"

    # 3. Retry pass: ONLY Phone B should receive a send call; Phone A must NEVER be resent!
    sent_tokens_on_retry: list[str] = []

    def _retry_pass(token: str, payload: FCMMessagePayload) -> FCMSendResult:
        sent_tokens_on_retry.append(token)
        return FCMSendResult(outcome="sent", provider_message_id="msg-b-2")

    mock_fcm.send_to_token.reset_mock()
    mock_fcm.send_to_token.side_effect = _retry_pass

    res2 = NotificationService.flush_pending_outbox(
        db_session,
        student_id=student.id,
        fcm_client=mock_fcm,
        encryption_key=encryption_key,
        app_public_url="https://app.example.com",
        include_retryable=True,
    )
    assert res2.sent_logs == 1
    assert sent_tokens_on_retry == ["token_device_B_1234567890"]

    final_log = NotificationRepository.get_log_for_student(db_session, student.id, log.id)
    assert final_log is not None
    assert final_log.status == "sent"
    assert final_log.sent_count == 2

    # 4. Subsequent flush is completely idempotent (0 sends)
    mock_fcm.send_to_token.reset_mock()
    res3 = NotificationService.flush_pending_outbox(
        db_session,
        student_id=student.id,
        fcm_client=mock_fcm,
        encryption_key=encryption_key,
        include_retryable=True,
    )
    assert res3.processed_logs == 0
    mock_fcm.send_to_token.assert_not_called()


def test_all_failed_never_marked_sent_and_cgpa_targeting_rules(
    db_session: Session, encryption_key: str
) -> None:
    # Conservative CGPA evaluator checks
    assert evaluate_drive_eligibility(None, "Minimum CGPA 8.5")[0] is True
    assert evaluate_drive_eligibility(6.2, "B.Tech CSE, no active backlogs")[0] is True
    assert evaluate_drive_eligibility(6.8, "CGPA >= 7.5 required")[0] is False
    assert evaluate_drive_eligibility(7.5, "7.5+ CGPA")[0] is True
    assert evaluate_drive_eligibility(6.2, "60% in 10th/12th, 2026 batch")[0] is True

    student = AuthService.register_student(
        db_session, email="cgpa@college.edu", full_name="CGPA Student", password="Password123"
    )
    NotificationService.register_device(
        db_session,
        student_id=student.id,
        fcm_token="token_cgpa_device_1234567",
        encryption_key=encryption_key,
    )
    NotificationService.update_preferences(
        db_session,
        student_id=student.id,
        push_enabled=True,
        notify_new_drives=True,
        notify_schedule_updates=True,
        notify_study_reminders=True,
        student_cgpa=6.9,
    )

    # Low CGPA drive -> skipped (genuine domain skip, never sends FCM)
    d_inelig = DriveService.create_manual_drive(
        db_session,
        student_id=student.id,
        company_name="HighCutoffCo",
        job_role="SWE",
        eligibility_criteria="Min CGPA 7.5 across semesters",
    )
    log_inelig, _ = NotificationService.enqueue_new_drive(
        db_session, student_id=student.id, drive=d_inelig
    )

    # Unparseable criteria drive -> conservative eligible, simulate all-fail FCM error
    d_elig = DriveService.create_manual_drive(
        db_session,
        student_id=student.id,
        company_name="AllBranchCo",
        job_role="Analyst",
        eligibility_criteria="Strong problem solving, zero backlogs",
    )
    log_elig, _ = NotificationService.enqueue_new_drive(
        db_session, student_id=student.id, drive=d_elig
    )
    db_session.commit()

    mock_fcm = MagicMock()
    mock_fcm.send_to_token.return_value = FCMSendResult(
        outcome="failed", error="QuotaExceededError: temp"
    )
    res = NotificationService.flush_pending_outbox(
        db_session,
        student_id=student.id,
        fcm_client=mock_fcm,
        encryption_key=encryption_key,
    )
    assert res.skipped_logs == 1
    assert res.failed_logs == 1
    assert mock_fcm.send_to_token.call_count == 1

    db_session.refresh(log_inelig)
    db_session.refresh(log_elig)
    assert log_inelig.status == "skipped"
    assert log_elig.status == "failed"
    assert log_elig.sent_count == 0

    # Study reminder daily idempotency
    plan = StudyPlanService.create_manual_study_plan(
        db_session, student_id=student.id, title="Daily Plan", plan_scope="daily"
    )
    today = date.today()
    StudyPlanService.add_task(
        db_session,
        student_id=student.id,
        plan_id=plan.id,
        title="Revise OS",
        category="technical",
        scheduled_date=today,
    )
    rem1 = NotificationService.enqueue_due_study_reminder(
        db_session, student_id=student.id, reference_date=today
    )
    rem2 = NotificationService.enqueue_due_study_reminder(
        db_session, student_id=student.id, reference_date=today
    )
    assert rem1 is not None and rem2 is not None
    assert rem1.id == rem2.id


def test_notifications_cross_student_isolation_and_schedule_targeting(
    db_session: Session, encryption_key: str
) -> None:
    s1 = AuthService.register_student(
        db_session, email="n_victim@college.edu", full_name="Victim", password="Password123"
    )
    s2 = AuthService.register_student(
        db_session, email="n_attacker@college.edu", full_name="Attacker", password="Password123"
    )
    dev1 = NotificationService.register_device(
        db_session,
        student_id=s1.id,
        fcm_token="victim_fcm_token_abcdef1234",
        encryption_key=encryption_key,
    )
    drive = DriveService.create_manual_drive(
        db_session, student_id=s1.id, company_name="PrivateCo", job_role="SDE"
    )
    log, _ = NotificationService.enqueue_new_drive(
        db_session, student_id=s1.id, drive=drive
    )
    db_session.commit()

    # Cross-student access blocked
    assert NotificationService.list_devices(db_session, student_id=s2.id) == []
    assert NotificationService.list_logs(db_session, student_id=s2.id) == []
    with pytest.raises(NotificationError, match="access denied"):
        NotificationService.set_device_enabled(
            db_session, student_id=s2.id, device_id=dev1.id, enabled=False
        )
    with pytest.raises(NotificationError, match="access denied"):
        NotificationService.delete_device(
            db_session, student_id=s2.id, device_id=dev1.id
        )
    with pytest.raises(NotificationError, match="access denied"):
        NotificationService.dispatch_log(
            db_session,
            student_id=s2.id,
            log_id=log.id,
            fcm_client=MagicMock(),
            encryption_key=encryption_key,
        )

    # Schedule update skipped if prior new_drive was NOT sent/partial and drive not registered
    log.status = "skipped"
    drive_row = db_session.get(PlacementDrive, drive.id)
    assert drive_row is not None
    from src.db.models import DriveChangeLog

    chg = DriveChangeLog(
        drive_id=drive.id,
        student_id=s1.id,
        change_type="schedule_update",
        field_diffs={"drive_date": {"old": "2026-12-20", "new": "2026-12-22"}},
    )
    db_session.add(chg)
    db_session.flush()
    sched_log, _ = NotificationService.enqueue_schedule_update(
        db_session, student_id=s1.id, drive=drive_row, change_log=chg
    )
    db_session.commit()

    mock_fcm = MagicMock()
    status = NotificationService.dispatch_log(
        db_session,
        student_id=s1.id,
        log_id=sched_log.id,
        fcm_client=mock_fcm,
        encryption_key=encryption_key,
    )
    assert status == "skipped"
    mock_fcm.send_to_token.assert_not_called()


def test_m25_migration_preserves_cgpa_and_logs_on_upgrade_downgrade(tmp_path: Path) -> None:
    db_path = tmp_path / "mig_m25.db"
    cfg = Config("alembic.ini")
    cfg.set_main_option("sqlalchemy.url", f"sqlite:///{db_path.as_posix()}")

    # Start at pre-M2.5 revision 56430055ce2e and seed existing preference + log
    command.upgrade(cfg, "56430055ce2e")
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            "INSERT INTO students (email, full_name, password_hash, created_at, updated_at) "
            "VALUES ('mig@college.edu', 'Mig Student', 'hash', "
            "'2026-12-12T00:00:00Z', '2026-12-12T00:00:00Z')"
        )
        sid = conn.execute("SELECT id FROM students").fetchone()[0]
        conn.execute(
            "INSERT INTO notification_preferences "
            "(student_id, push_enabled, notify_new_drives, notify_schedule_updates, "
            "notify_study_reminders, min_cgpa, updated_at) "
            "VALUES (?, 1, 1, 1, 1, 8.25, '2026-12-12T00:00:00Z')",
            (sid,),
        )
        conn.execute(
            "INSERT INTO notification_logs "
            "(student_id, notification_type, dedup_key, title, body, sent_count, "
            "attempt_count, status, created_at, updated_at) "
            "VALUES (?, 'new_drive', 'kept_1', 'Kept Drive', 'Kept body', 1, 1, 'sent', "
            "'2026-12-12T00:00:00Z', '2026-12-12T00:00:00Z')",
            (sid,),
        )
        conn.commit()

    # Upgrade to head (70acff6e33cc)
    command.upgrade(cfg, "head")
    command.check(cfg)
    eng = create_engine(f"sqlite:///{db_path.as_posix()}")
    insp = inspect(eng)
    pref_cols = {c["name"] for c in insp.get_columns("notification_preferences")}
    assert "student_cgpa" in pref_cols and "min_cgpa" not in pref_cols
    assert "notification_deliveries" in set(insp.get_table_names())
    with eng.connect() as c:
        cgpa_val = c.execute(text("SELECT student_cgpa FROM notification_preferences")).scalar()
        log_row = c.execute(
            text("SELECT title, target_path, status FROM notification_logs WHERE dedup_key='kept_1'")
        ).fetchone()
    eng.dispose()
    assert cgpa_val == pytest.approx(8.25)
    assert log_row == ("Kept Drive", "/dashboard", "sent")

    # Downgrade to 56430055ce2e restores min_cgpa & data cleanly
    command.downgrade(cfg, "56430055ce2e")
    eng = create_engine(f"sqlite:///{db_path.as_posix()}")
    with eng.connect() as c:
        cgpa_restored = c.execute(text("SELECT min_cgpa FROM notification_preferences")).scalar()
        assert isinstance(NotificationLog.__tablename__, str)
    eng.dispose()
    assert cgpa_restored == pytest.approx(8.25)

    # Re-upgrade cleanly
    command.upgrade(cfg, "head")
    command.check(cfg)
