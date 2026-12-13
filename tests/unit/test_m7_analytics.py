"""Tests for Milestone 2.2: Performance Analytics, Edge Cases, AI Caching & Isolation."""

from datetime import UTC, datetime
from unittest.mock import MagicMock

import pytest
from sqlalchemy.orm import Session

from src.db.models import MockTest
from src.schemas.analytics import PerformanceAIInterpretation
from src.services.analytics_service import AnalyticsError, AnalyticsService
from src.services.auth_service import AuthService
from src.services.drive_service import DriveService
from src.services.gemini_service import GeminiPlacementService, QuotaExhaustedError


def test_analytics_empty_data_and_blocks_ai(db_session: Session) -> None:
    student = AuthService.register_student(
        db_session, email="empty@college.edu", full_name="Empty Student", password="Password123"
    )
    db_session.commit()

    report = AnalyticsService.compute_performance_report(db_session, student_id=student.id)
    assert report.has_any_drives is False
    assert report.has_decided_rounds is False
    assert report.has_mock_tests is False
    assert report.overall_round_pass_rate_pct is None
    assert report.mock_avg_percentage is None
    assert report.findings == []

    mock_gemini = MagicMock(spec=GeminiPlacementService)
    with pytest.raises(AnalyticsError, match="Insufficient measured performance data"):
        AnalyticsService.generate_ai_interpretation(
            db_session,
            student_id=student.id,
            report=report,
            gemini_service=mock_gemini,
        )
    mock_gemini.generate_structured.assert_not_called()


def test_analytics_pending_only_rounds_marked_insufficient_data(db_session: Session) -> None:
    student = AuthService.register_student(
        db_session, email="pend@college.edu", full_name="Pending", password="Password123"
    )
    drive = DriveService.create_manual_drive(
        db_session, student_id=student.id, company_name="Acme", job_role="SDE"
    )
    rounds = DriveService.sync_rounds(
        db_session,
        student_id=student.id,
        drive_id=drive.id,
        rounds_spec=[
            {"round_name": "Aptitude Test", "round_type": "aptitude"},
            {"round_name": "Coding Test", "round_type": "coding"},
        ],
    )
    DriveService.update_round_result(
        db_session, student_id=student.id, round_id=rounds[1].id, result_status="not_attended"
    )
    db_session.commit()

    report = AnalyticsService.compute_performance_report(db_session, student_id=student.id)
    assert report.has_any_drives is True
    assert report.has_decided_rounds is False
    assert report.overall_round_pass_rate_pct is None
    assert all(s.pass_rate_pct is None for s in report.round_type_stats)
    assert all(f.status == "insufficient_data" for f in report.findings)


def test_analytics_calculations_trends_ai_caching_and_isolation(db_session: Session) -> None:
    s1 = AuthService.register_student(
        db_session,
        email="alice.private@college.edu",
        full_name="Alice PrivateName",
        password="Password123",
        college_roll_no="SECRET_ROLL_99",
    )
    s2 = AuthService.register_student(
        db_session, email="bob@college.edu", full_name="Bob", password="Password123"
    )

    # Drive 1: Selected after clearing aptitude & coding
    d1 = DriveService.create_manual_drive(
        db_session,
        student_id=s1.id,
        company_name="AlphaCorp",
        job_role="Backend Engineer",
        drive_date=datetime(2026, 12, 1, 9, 0, tzinfo=UTC),
    )
    r1 = DriveService.sync_rounds(
        db_session,
        student_id=s1.id,
        drive_id=d1.id,
        rounds_spec=[
            {
                "round_name": "Aptitude",
                "round_type": "aptitude",
                "scheduled_at": datetime(2026, 12, 1, 10, 0, tzinfo=UTC),
            },
            {
                "round_name": "Coding",
                "round_type": "coding",
                "scheduled_at": datetime(2026, 12, 2, 10, 0, tzinfo=UTC),
            },
        ],
    )
    DriveService.update_round_result(
        db_session, student_id=s1.id, round_id=r1[0].id, result_status="cleared"
    )
    DriveService.update_round_result(
        db_session, student_id=s1.id, round_id=r1[1].id, result_status="cleared"
    )
    DriveService.update_participation(
        db_session,
        student_id=s1.id,
        drive_id=d1.id,
        registration_status="registered",
        attendance_status="attended",
        final_outcome="selected",
    )

    # Drive 2: Rejected in technical round
    d2 = DriveService.create_manual_drive(
        db_session,
        student_id=s1.id,
        company_name="BetaTech",
        job_role="Platform Engineer",
        drive_date=datetime(2026, 12, 5, 9, 0, tzinfo=UTC),
    )
    r2 = DriveService.sync_rounds(
        db_session,
        student_id=s1.id,
        drive_id=d2.id,
        rounds_spec=[
            {
                "round_name": "Coding OA",
                "round_type": "coding",
                "scheduled_at": datetime(2026, 12, 5, 10, 0, tzinfo=UTC),
            },
            {
                "round_name": "Tech Panel",
                "round_type": "technical",
                "scheduled_at": datetime(2026, 12, 6, 10, 0, tzinfo=UTC),
            },
        ],
    )
    DriveService.update_round_result(
        db_session, student_id=s1.id, round_id=r2[0].id, result_status="cleared"
    )
    DriveService.update_round_result(
        db_session, student_id=s1.id, round_id=r2[1].id, result_status="failed"
    )
    DriveService.update_participation(
        db_session,
        student_id=s1.id,
        drive_id=d2.id,
        registration_status="registered",
        attendance_status="attended",
        final_outcome="rejected",
    )

    # Dismissed drive must NOT be counted
    d3 = DriveService.create_manual_drive(
        db_session, student_id=s1.id, company_name="IgnoredCo", job_role="Sales"
    )
    DriveService.update_drive_details(
        db_session,
        student_id=s1.id,
        drive_id=d3.id,
        company_name="IgnoredCo",
        job_role="Sales",
        review_status="dismissed",
    )

    # Mock test scores for Student 1
    db_session.add_all(
        [
            MockTest(
                student_id=s1.id,
                test_name="Coding Mock 1",
                category="coding",
                score=40.0,
                max_score=50.0,
                percentage=80.0,
                taken_at=datetime(2026, 12, 3, 12, 0, tzinfo=UTC),
            ),
            MockTest(
                student_id=s1.id,
                test_name="Tech Mock 1",
                category="technical",
                score=10.0,
                max_score=20.0,
                percentage=50.0,
                taken_at=datetime(2026, 12, 7, 12, 0, tzinfo=UTC),
            ),
        ]
    )
    db_session.commit()

    report_s1 = AnalyticsService.compute_performance_report(db_session, student_id=s1.id)
    assert report_s1.participation.total_drives == 2
    assert report_s1.participation.selected_count == 1
    assert report_s1.participation.rejected_count == 1
    assert report_s1.overall_round_counts["cleared"] == 3
    assert report_s1.overall_round_counts["failed"] == 1
    assert report_s1.overall_round_pass_rate_pct == 75.0
    assert report_s1.mock_test_count == 2
    assert report_s1.mock_avg_percentage == 65.0

    # Trend points ordered chronologically: 100%, 100%, 100%, 75%
    assert [pt.cumulative_pass_rate_pct for pt in report_s1.round_trends] == [
        100.0,
        100.0,
        100.0,
        75.0,
    ]

    # Strengths & weaknesses derived from actual numbers
    finding_map = {(f.source, f.category): f.status for f in report_s1.findings}
    assert finding_map[("rounds", "coding")] == "strength"
    assert finding_map[("rounds", "technical")] == "weakness"
    assert finding_map[("mock_tests", "coding")] == "strength"
    assert finding_map[("mock_tests", "technical")] == "weakness"

    # Student 2 isolation
    report_s2 = AnalyticsService.compute_performance_report(db_session, student_id=s2.id)
    assert report_s2.has_any_drives is False
    assert report_s2.has_mock_tests is False

    # AI Interpretation: anonymized prompt + snapshot caching
    mock_client = MagicMock()
    ai_payload = PerformanceAIInterpretation(
        summary="Strong coding round pass rate (100%), technical round needs focus (0/1).",
        observed_patterns=["Cleared 2/2 coding rounds.", "Failed 1/1 technical round."],
        data_gaps=["Only 1 technical round and 2 mock tests recorded."],
        caution_note="Small sample size.",
    )
    mock_client.models.generate_content.return_value = MagicMock(text=ai_payload.model_dump_json())
    gemini_svc = GeminiPlacementService(
        api_key="test-key", client=mock_client, request_delay_seconds=0.0
    )

    interp1, model1, _, cached1 = AnalyticsService.generate_ai_interpretation(
        db_session, student_id=s1.id, report=report_s1, gemini_service=gemini_svc
    )
    db_session.commit()
    assert cached1 is False
    assert model1 == "gemini-3.5-flash-lite"
    assert "coding" in interp1.summary.lower()

    # Ensure zero PII was sent to Gemini
    sent_prompt = str(mock_client.models.generate_content.call_args.kwargs["contents"])
    assert "alice.private@college.edu" not in sent_prompt
    assert "Alice PrivateName" not in sent_prompt
    assert "SECRET_ROLL_99" not in sent_prompt

    # Second call serves from cache with 0 additional Gemini API requests
    interp2, _, _, cached2 = AnalyticsService.generate_ai_interpretation(
        db_session, student_id=s1.id, report=report_s1, gemini_service=gemini_svc
    )
    assert cached2 is True
    assert interp2.summary == interp1.summary
    assert mock_client.models.generate_content.call_count == 1

    # Student 2 cannot read Student 1's cached AI interpretation
    assert (
        AnalyticsService.get_cached_ai_interpretation(
            db_session, student_id=s2.id, snapshot_hash=report_s1.snapshot_hash
        )
        is None
    )

    # Quota error on force_refresh raises cleanly without corrupting cache
    gemini_quota = MagicMock(spec=GeminiPlacementService)
    gemini_quota.generate_structured.side_effect = QuotaExhaustedError("429 RESOURCE_EXHAUSTED")
    with pytest.raises(QuotaExhaustedError):
        AnalyticsService.generate_ai_interpretation(
            db_session,
            student_id=s1.id,
            report=report_s1,
            gemini_service=gemini_quota,
            force_refresh=True,
        )
