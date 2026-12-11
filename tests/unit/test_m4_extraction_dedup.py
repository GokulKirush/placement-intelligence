"""Tests for Milestone 4: Gemini Service, Deduplication & Sync Orchestrator."""

from datetime import UTC, datetime
from unittest.mock import MagicMock

import pytest
from sqlalchemy.orm import Session

from src.db.repositories import IngestedEmailRepository, PlacementDriveRepository
from src.schemas.email import EmailFetchResult, EmailMessageDTO
from src.schemas.extraction import (
    EmailClassificationResult,
    ExtractedPlacementDrive,
    ExtractedRound,
)
from src.services.auth_service import AuthService
from src.services.gemini_service import (
    AIExtractionError,
    GeminiPlacementService,
    OfflineRuleExtractor,
    QuotaExhaustedError,
    extract_retry_after_seconds,
)
from src.services.mock_provider import MockEmailProvider
from src.services.sender_service import SenderService
from src.services.sync_orchestrator import SyncOrchestrator


def test_gemini_service_parses_structured_outputs() -> None:
    mock_client = MagicMock()
    classify_json = EmailClassificationResult(
        is_placement=True, confidence=0.94, reason="Contains hiring notice and CTC"
    ).model_dump_json()
    extract_json = ExtractedPlacementDrive(
        company_name="CloudNine Labs",
        job_role="Backend Engineer",
        package_details="16 LPA",
        eligibility_criteria="CGPA >= 7.0",
        drive_date=datetime(2026, 12, 22, 9, 0, tzinfo=UTC),
        registration_deadline=datetime(2026, 12, 18, 17, 0, tzinfo=UTC),
        job_description="Build distributed APIs.",
        selection_rounds=[
            ExtractedRound(round_order=1, round_name="Coding Assessment", round_type="coding"),
            ExtractedRound(round_order=2, round_name="Technical Interview", round_type="technical"),
        ],
        is_schedule_update=False,
        confidence=0.95,
    ).model_dump_json()

    mock_client.models.generate_content.side_effect = [
        MagicMock(text=classify_json),
        MagicMock(text=extract_json),
    ]

    service = GeminiPlacementService(api_key="test-key", client=mock_client)
    assert service._model == "gemini-3.5-flash-lite"
    msg = EmailMessageDTO(
        message_id="m1",
        sender="recruiter@cloudnine.io",
        subject="CloudNine Labs Hiring",
        received_at=datetime(2026, 12, 10, 10, 0, tzinfo=UTC),
        body_text="Hiring Backend Engineer 16 LPA",
    )

    cls_res = service.classify_email(msg)
    assert cls_res.is_placement is True

    ext_res = service.extract_drive(msg)
    assert ext_res.company_name == "CloudNine Labs"
    assert len(ext_res.selection_rounds) == 2


def test_gemini_service_handles_malformed_json() -> None:
    mock_client = MagicMock()
    mock_client.models.generate_content.return_value = MagicMock(text="{not-valid-json")
    service = GeminiPlacementService(api_key="test-key", client=mock_client, max_retries=0)
    msg = EmailMessageDTO(
        message_id="m2",
        sender="x@y.com",
        subject="Test",
        received_at=datetime.now(UTC),
        body_text="Body",
    )
    with pytest.raises(AIExtractionError):
        service.classify_email(msg)


def test_sync_orchestrator_prioritises_trusted_dedup_and_schedule_updates(
    db_session: Session,
) -> None:
    student = AuthService.register_student(
        db_session, email="student@college.edu", full_name="Student", password="Password123"
    )
    SenderService.add_sender(
        db_session,
        student_id=student.id,
        sender_email="placements@college.edu",
        sender_name="TPO",
        role_type="placement_cell",
    )
    SenderService.add_sender(
        db_session,
        student_id=student.id,
        sender_email="hod.cse@college.edu",
        sender_name="HOD CSE",
        role_type="hod",
    )
    db_session.commit()

    orchestrator = SyncOrchestrator(
        provider=MockEmailProvider(),
        extractor=OfflineRuleExtractor(),
    )
    summary = orchestrator.sync_student_inbox(
        db_session, student_id=student.id, lookback_days=365, max_results=20
    )
    db_session.commit()

    # 6 mock emails: 4 from trusted senders, 1 non-trusted placement, 1 non-trusted ignored
    # Acme Cloud Systems appears 3 times (initial + schedule update + reminder) -> 1 created, 2 updated
    assert summary.fetched_count == 6
    assert summary.trusted_sender_count == 4
    assert summary.classified_placement == 1
    assert summary.classified_ignored == 1
    assert summary.drives_created == 3
    assert summary.drives_updated == 2
    assert summary.errors == []

    drives = PlacementDriveRepository.list_for_student(db_session, student.id)
    assert len(drives) == 3

    acme = next(d for d in drives if "Acme" in d.company_name)
    # Schedule update moved drive_date from Dec 20 to Dec 23 and deadline from Dec 16 to Dec 18
    assert acme.drive_date is not None and acme.drive_date.day == 23
    assert acme.registration_deadline is not None and acme.registration_deadline.day == 18
    assert any(log.change_type == "schedule_update" and not log.is_acknowledged for log in acme.change_logs)

    # Re-running sync skips already ingested messages
    summary2 = orchestrator.sync_student_inbox(
        db_session, student_id=student.id, lookback_days=365, max_results=20
    )
    assert summary2.skipped_existing == 6
    assert summary2.drives_created == 0
    assert len(IngestedEmailRepository.list_for_student(db_session, student.id)) == 6


def test_failed_email_retry_recovery_dedup_sanitization_and_isolation(
    db_session: Session,
) -> None:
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
    SenderService.add_sender(
        db_session,
        student_id=s1.id,
        sender_email="hod.cse@college.edu",
        role_type="hod",
    )
    db_session.commit()

    failing_extractor = MagicMock()
    failing_extractor.classify_email.side_effect = AIExtractionError(
        "400 INVALID_ARGUMENT key=AIzaSyDummySecretValue1234567890"
    )
    failing_extractor.extract_drive.side_effect = AIExtractionError(
        "400 INVALID_ARGUMENT key=AIzaSyDummySecretValue1234567890"
    )

    # First sync fails -> consecutive failure pause trips after 3 AI errors
    summary_fail = SyncOrchestrator(
        provider=MockEmailProvider(), extractor=failing_extractor
    ).sync_student_inbox(
        db_session, student_id=s1.id, lookback_days=365, max_results=20, batch_size=5
    )
    db_session.commit()

    assert summary_fail.fetched_count == 6
    assert summary_fail.rule_filtered_ignored == 1
    assert summary_fail.drives_created == 0
    emails_s1 = IngestedEmailRepository.list_for_student(db_session, s1.id)
    assert len(emails_s1) == 6
    errored = [e for e in emails_s1 if e.classification_status == "error"]
    assert len(errored) == 3
    # Secret must never be stored in last_error
    for err_mail in errored:
        assert err_mail.last_error is not None
        assert "AIzaSyDummySecretValue" not in err_mail.last_error

    # Student 2 isolation: retrying for Student 2 finds and processes 0 of Student 1's errors
    summary_s2 = SyncOrchestrator(
        provider=MockEmailProvider(), extractor=OfflineRuleExtractor()
    ).retry_failed_emails(db_session, student_id=s2.id, email_ids=[e.id for e in errored])
    assert summary_s2.retried_count == 0
    assert PlacementDriveRepository.list_for_student(db_session, s2.id) == []

    # Normal sync does NOT automatically bulk-retry errored emails
    empty_provider = MagicMock()
    empty_provider.source_name = "gmail"
    empty_provider.fetch_recent_messages.return_value = EmailFetchResult(
        messages=[], new_history_id="hist-2"
    )
    # Mark remaining pending rows ignored temporarily to verify retry_failed=False skips errors
    for pending_row in IngestedEmailRepository.list_pending_for_student(db_session, s1.id, limit=10):
        pending_row.classification_status = "ignored"
    db_session.commit()

    sync_without_auto_retry = SyncOrchestrator(
        provider=empty_provider, extractor=OfflineRuleExtractor()
    ).sync_student_inbox(db_session, student_id=s1.id)
    assert sync_without_auto_retry.retried_count == 0
    assert sync_without_auto_retry.drives_created == 0

    # Manual selective retry: pick 2 of the 3 errored emails first
    error_ids = [e.id for e in errored]
    summary_partial = SyncOrchestrator(
        provider=empty_provider, extractor=OfflineRuleExtractor()
    ).retry_failed_emails(db_session, student_id=s1.id, email_ids=error_ids[:2], batch_size=5)
    db_session.commit()

    assert summary_partial.retried_count == 2
    assert summary_partial.retried_succeeded == 2
    assert (
        IngestedEmailRepository.count_retryable_errors_for_student(db_session, s1.id) == 1
    )

    # Retry the remaining 1 errored email -> all errors cleared, no duplicate emails/drives
    summary_rest = SyncOrchestrator(
        provider=empty_provider, extractor=OfflineRuleExtractor()
    ).retry_failed_emails(db_session, student_id=s1.id, email_ids=error_ids[2:], batch_size=5)
    db_session.commit()
    assert summary_rest.retried_count == 1
    assert summary_rest.retried_succeeded == 1

    emails_after = IngestedEmailRepository.list_for_student(db_session, s1.id)
    assert len(emails_after) == 6
    assert all(e.classification_status in ("placement", "ignored") for e in emails_after)
    assert all(e.last_error is None for e in emails_after)
    drives_count = len(PlacementDriveRepository.list_for_student(db_session, s1.id))
    assert drives_count >= 1

    # Successfully processed emails cannot be retried or re-classified
    summary_recheck = SyncOrchestrator(
        provider=empty_provider, extractor=OfflineRuleExtractor()
    ).retry_failed_emails(db_session, student_id=s1.id, email_ids=error_ids, batch_size=10)
    assert summary_recheck.retried_count == 0
    assert len(PlacementDriveRepository.list_for_student(db_session, s1.id)) == drives_count


def test_failed_email_retry_respects_max_retries_limit(db_session: Session) -> None:
    student = AuthService.register_student(
        db_session, email="cap@college.edu", full_name="Cap Student", password="Password123"
    )
    IngestedEmailRepository.create(
        db_session,
        student_id=student.id,
        gmail_message_id="err-msg-1",
        gmail_thread_id="th-err-1",
        sender_email="tpo@college.edu",
        subject="Campus Drive",
        received_at=datetime.now(UTC),
        cleaned_body="Drive details",
        is_trusted_sender=False,
        source="gmail",
        classification_status="error",
    )
    db_session.commit()

    always_fail = MagicMock()
    always_fail.classify_email.side_effect = AIExtractionError("API unavailable")
    orchestrator = SyncOrchestrator(provider=None, extractor=always_fail)

    for _ in range(3):
        res = orchestrator.retry_failed_emails(db_session, student_id=student.id, max_retries=3)
        db_session.commit()
        assert res.retried_count == 1
        assert res.retried_succeeded == 0

    # 4th attempt must skip because retry_count reached max_retries=3
    res4 = orchestrator.retry_failed_emails(db_session, student_id=student.id, max_retries=3)
    assert res4.retried_count == 0
    assert IngestedEmailRepository.count_retryable_errors_for_student(
        db_session, student.id, max_retries=3
    ) == 0


def test_batch_processing_rule_filtering_and_successful_email_skipping(
    db_session: Session,
) -> None:
    student = AuthService.register_student(
        db_session, email="batch@college.edu", full_name="Batch Student", password="Password123"
    )
    SenderService.add_sender(
        db_session,
        student_id=student.id,
        sender_email="tpo@college.edu",
        role_type="placement_cell",
    )
    db_session.commit()

    # 7 distinct placement emails + 2 obvious non-placement noise emails (OTP & UPI alert)
    companies = [
        "AlphaSystems",
        "BetaWorks",
        "GammaCloud",
        "DeltaFin",
        "EpsilonAI",
        "ZetaData",
        "EtaLabs",
    ]
    messages = [
        EmailMessageDTO(
            message_id=f"batch-msg-{i}",
            thread_id=f"th-{i}",
            sender="tpo@college.edu",
            subject=f"Campus Drive: {comp} - Software Engineer",
            received_at=datetime(2026, 12, 10, 9 + i, 0, tzinfo=UTC),
            body_text=f"{comp} is visiting campus. CTC: 12 LPA. Eligibility: CGPA >= 7.0.",
            source="gmail",
        )
        for i, comp in enumerate(companies)
    ] + [
        EmailMessageDTO(
            message_id="noise-otp",
            thread_id="th-otp",
            sender="noreply@bank.example.com",
            subject="Your One-Time Password (OTP) is 482910",
            received_at=datetime(2026, 12, 10, 8, 0, tzinfo=UTC),
            body_text="Do not share this OTP verification code with anyone.",
            source="gmail",
        ),
        EmailMessageDTO(
            message_id="noise-upi",
            thread_id="th-upi",
            sender="alerts@upi.example.com",
            subject="UPI Transaction Alert: Rs 250 debited",
            received_at=datetime(2026, 12, 10, 8, 5, tzinfo=UTC),
            body_text="Your bank account was debited by Rs 250 via UPI.",
            source="gmail",
        ),
    ]

    provider = MagicMock()
    provider.source_name = "gmail"
    provider.fetch_recent_messages.return_value = EmailFetchResult(
        messages=messages, new_history_id="hist-batch-1"
    )

    mock_extractor = MagicMock()
    mock_extractor.extract_drive.side_effect = [
        ExtractedPlacementDrive(
            company_name=comp,
            job_role="Software Engineer",
            confidence=0.9,
        )
        for comp in companies
    ]

    orchestrator = SyncOrchestrator(provider=provider, extractor=mock_extractor)
    # Batch 1 (default batch_size=5): rule-filters 2 noise emails (0 AI calls), processes 5, defers 2
    s1 = orchestrator.sync_student_inbox(db_session, student_id=student.id)
    db_session.commit()

    assert s1.fetched_count == 9
    assert s1.rule_filtered_ignored == 2
    assert s1.drives_created == 5
    assert s1.deferred_pending == 2
    assert mock_extractor.classify_email.call_count == 0
    assert mock_extractor.extract_drive.call_count == 5

    # Batch 2 (provider returns 0 new messages): processes remaining 2 pending, skips 7 already processed
    provider.fetch_recent_messages.return_value = EmailFetchResult(
        messages=[], new_history_id="hist-batch-2"
    )
    s2 = orchestrator.sync_student_inbox(db_session, student_id=student.id)
    db_session.commit()

    assert s2.drives_created == 2
    assert s2.deferred_pending == 0
    assert mock_extractor.extract_drive.call_count == 7
    assert len(PlacementDriveRepository.list_for_student(db_session, student.id)) == 7

    # Batch 3 (provider returns the exact same 9 messages): all 9 skipped, 0 AI calls
    provider.fetch_recent_messages.return_value = EmailFetchResult(
        messages=messages, new_history_id="hist-batch-3"
    )
    s3 = orchestrator.sync_student_inbox(db_session, student_id=student.id)
    assert s3.skipped_existing == 9
    assert s3.drives_created == 0
    assert mock_extractor.extract_drive.call_count == 7


def test_gemini_rate_limit_backoff_retry_after_and_quota_retryable_state(
    db_session: Session,
) -> None:
    slept: list[float] = []
    now_t = [100.0]

    def fake_sleep(sec: float) -> None:
        slept.append(sec)
        now_t[0] += sec

    def fake_clock() -> float:
        return now_t[0]

    class RateLimit429Error(Exception):
        code = 429

    # Verify Retry-After / retryDelay parsing and exponential backoff
    err = RateLimit429Error(
        "429 RESOURCE_EXHAUSTED. {'details': [{'retryDelay': '4.5s'}]}"
    )
    assert extract_retry_after_seconds(err) == 4.5

    mock_client = MagicMock()
    ok_json = EmailClassificationResult(
        is_placement=True, confidence=0.9, reason="Placement"
    ).model_dump_json()
    mock_client.models.generate_content.side_effect = [
        err,
        MagicMock(text=ok_json),
    ]

    service = GeminiPlacementService(
        api_key="test-key",
        request_delay_seconds=1.5,
        base_backoff_seconds=2.0,
        max_retries=1,
        client=mock_client,
        sleep_fn=fake_sleep,
        clock_fn=fake_clock,
    )
    msg = EmailMessageDTO(
        message_id="m-429",
        sender="hr@company.com",
        subject="Hiring",
        received_at=datetime.now(UTC),
        body_text="Software Engineer role",
    )
    res = service.classify_email(msg)
    assert res.is_placement is True
    # Respected 4.5s retryDelay (which exceeds base backoff 2.0s)
    assert slept[0] == 4.5

    # Next request respects configurable request_delay_seconds (1.5s)
    mock_client.models.generate_content.side_effect = [MagicMock(text=ok_json)]
    service.classify_email(msg)
    assert slept[1] == 1.5

    # When 429 exhausts retries inside SyncOrchestrator, email stays retryable (retry_count unchanged)
    student = AuthService.register_student(
        db_session, email="quota@college.edu", full_name="Quota Student", password="Password123"
    )
    em1 = IngestedEmailRepository.create(
        db_session,
        student_id=student.id,
        gmail_message_id="q-1",
        gmail_thread_id="tq-1",
        sender_email="hr@company.com",
        subject="Campus Hiring",
        received_at=datetime.now(UTC),
        cleaned_body="Campus hiring details",
        is_trusted_sender=False,
        source="gmail",
        classification_status="pending",
    )
    em2 = IngestedEmailRepository.create(
        db_session,
        student_id=student.id,
        gmail_message_id="q-2",
        gmail_thread_id="tq-2",
        sender_email="hr2@company.com",
        subject="Campus Hiring 2",
        received_at=datetime.now(UTC),
        cleaned_body="Campus hiring details 2",
        is_trusted_sender=False,
        source="gmail",
        classification_status="pending",
    )
    db_session.commit()

    quota_extractor = MagicMock()
    quota_extractor.classify_email.side_effect = QuotaExhaustedError(
        "429 RESOURCE_EXHAUSTED", retry_after_seconds=60.0
    )
    q_provider = MagicMock()
    q_provider.source_name = "gmail"
    q_provider.fetch_recent_messages.return_value = EmailFetchResult(messages=[])

    q_summary = SyncOrchestrator(
        provider=q_provider, extractor=quota_extractor
    ).sync_student_inbox(db_session, student_id=student.id, batch_size=5)
    db_session.commit()

    # Stopped immediately after 1st 429 without calling extractor on em2
    assert quota_extractor.classify_email.call_count == 1
    assert len(q_summary.errors) == 1
    db_session.refresh(em1)
    db_session.refresh(em2)
    assert em1.classification_status == "error"
    assert em1.retry_count == 0
    assert em2.classification_status == "pending"
    assert IngestedEmailRepository.count_retryable_errors_for_student(
        db_session, student.id
    ) == 1
