"""Tests for Milestone 2.4: Preparation Progress Tracking, Validation & Isolation."""

import math
from datetime import UTC, date, datetime, timedelta

import pytest
from sqlalchemy.orm import Session

from src.services.analytics_service import AnalyticsService
from src.services.auth_service import AuthService
from src.services.prep_progress_service import PrepProgressError, PrepProgressService
from src.services.recommendation_service import RecommendationService
from src.services.study_plan_service import StudyPlanService


def test_prep_progress_empty_state_never_fabricates_metrics(db_session: Session) -> None:
    student = AuthService.register_student(
        db_session, email="emptypp@college.edu", full_name="Empty PP", password="Password123"
    )
    db_session.commit()

    data = PrepProgressService.compute_progress_summary(db_session, student_id=student.id)
    assert data.study_progress.total_tasks == 0
    assert data.study_progress.completion_pct is None
    assert data.topic_progress.total_topics == 0
    assert data.topic_progress.completion_pct is None
    assert data.topic_progress.avg_confidence is None
    assert data.mock_progress.total_tests == 0
    assert data.mock_progress.overall_avg_pct is None
    assert data.mock_progress.improvement_delta_pct is None
    assert data.topics == []


def test_topic_crud_validation_duplicates_and_completed_timestamps(db_session: Session) -> None:
    s1 = AuthService.register_student(
        db_session, email="top1@college.edu", full_name="Topic One", password="Password123"
    )
    s2 = AuthService.register_student(
        db_session, email="top2@college.edu", full_name="Topic Two", password="Password123"
    )
    db_session.commit()

    # Invalid inputs rejected
    with pytest.raises(PrepProgressError, match="between 2 and 200"):
        PrepProgressService.add_topic(
            db_session, student_id=s1.id, topic_name=" ", category="coding"
        )
    with pytest.raises(PrepProgressError, match="Invalid category"):
        PrepProgressService.add_topic(
            db_session, student_id=s1.id, topic_name="Trees", category="sports"
        )
    with pytest.raises(PrepProgressError, match="Invalid topic status"):
        PrepProgressService.add_topic(
            db_session, student_id=s1.id, topic_name="Trees", category="coding", status="done"
        )
    for bad_conf in (0, 6):
        with pytest.raises(PrepProgressError, match="Confidence rating"):
            PrepProgressService.add_topic(
                db_session,
                student_id=s1.id,
                topic_name="Trees",
                category="coding",
                confidence_rating=bad_conf,
            )

    t1 = PrepProgressService.add_topic(
        db_session,
        student_id=s1.id,
        topic_name="Binary Trees",
        category="coding",
        status="in_progress",
        confidence_rating=3,
    )
    assert t1.completed_at is None

    # Duplicate check (case-insensitive) for same student & category
    with pytest.raises(PrepProgressError, match="already exists"):
        PrepProgressService.add_topic(
            db_session, student_id=s1.id, topic_name="binary trees", category="coding"
        )

    # Same topic name in a different category OR different student is permitted
    t_other_cat = PrepProgressService.add_topic(
        db_session, student_id=s1.id, topic_name="Binary Trees", category="technical"
    )
    PrepProgressService.add_topic(
        db_session, student_id=s2.id, topic_name="Binary Trees", category="coding"
    )
    db_session.commit()

    # Completing sets completed_at; reverting clears it
    PrepProgressService.update_topic(
        db_session, student_id=s1.id, topic_id=t1.id, status="completed", confidence_rating=5
    )
    db_session.commit()
    db_session.refresh(t1)
    assert t1.completed_at is not None

    PrepProgressService.update_topic(
        db_session, student_id=s1.id, topic_id=t1.id, status="in_progress", confidence_rating=4
    )
    db_session.commit()
    db_session.refresh(t1)
    assert t1.completed_at is None

    # Renaming to collide with existing topic raises PrepProgressError
    with pytest.raises(PrepProgressError, match="already exists"):
        PrepProgressService.update_topic(
            db_session,
            student_id=s1.id,
            topic_id=t_other_cat.id,
            status="not_started",
            category="coding",
        )

    assert PrepProgressService.delete_topic(db_session, student_id=s1.id, topic_id=t_other_cat.id)
    assert len(PrepProgressService.list_topics(db_session, student_id=s1.id)) == 1


def test_mock_test_validation_progression_study_summary_and_cross_module_sync(
    db_session: Session,
) -> None:
    student = AuthService.register_student(
        db_session, email="mockpp@college.edu", full_name="Mock Student", password="Password123"
    )
    db_session.commit()

    # Invalid mock inputs rejected
    with pytest.raises(PrepProgressError, match="between 2 and 200"):
        PrepProgressService.record_mock_test(
            db_session, student_id=student.id, test_name="X", category="coding", score=10, max_score=20
        )
    with pytest.raises(PrepProgressError, match="greater than 0"):
        PrepProgressService.record_mock_test(
            db_session, student_id=student.id, test_name="Zero Max", category="coding", score=0, max_score=0
        )
    with pytest.raises(PrepProgressError, match="between 0 and maximum score"):
        PrepProgressService.record_mock_test(
            db_session, student_id=student.id, test_name="Over Score", category="coding", score=25, max_score=20
        )
    with pytest.raises(PrepProgressError, match="between 0 and maximum score"):
        PrepProgressService.record_mock_test(
            db_session, student_id=student.id, test_name="Negative Score", category="coding", score=-1, max_score=20
        )
    with pytest.raises(PrepProgressError, match="finite"):
        PrepProgressService.record_mock_test(
            db_session,
            student_id=student.id,
            test_name="NaN Score",
            category="coding",
            score=math.nan,
            max_score=20,
        )

    # First mock test -> delta stays None until 2+ tests
    d1 = date(2026, 12, 1)
    m1 = PrepProgressService.record_mock_test(
        db_session,
        student_id=student.id,
        test_name="Aptitude Baseline",
        category="aptitude",
        score=12.0,
        max_score=20.0,
        taken_at=d1,
    )
    assert m1.percentage == 60.0
    db_session.commit()

    summary1 = PrepProgressService.compute_progress_summary(
        db_session, student_id=student.id, reference_date=date(2026, 12, 10)
    )
    assert summary1.mock_progress.overall_avg_pct == 60.0
    assert summary1.mock_progress.improvement_delta_pct is None

    _, _, _, rec_hash_before = RecommendationService.build_context_and_hash(
        db_session, student_id=student.id
    )

    # Second mock test improves score -> delta computed chronologically
    d2 = date(2026, 12, 8)
    m2 = PrepProgressService.record_mock_test(
        db_session,
        student_id=student.id,
        test_name="Coding Sprint #2",
        category="coding",
        score=45.0,
        max_score=50.0,
        taken_at=d2,
        notes="Much faster DP solution",
    )
    assert m2.percentage == 90.0

    # Add study plan with 1 completed, 1 skipped, 1 overdue pending, 1 upcoming pending
    ref_today = date(2026, 12, 10)
    plan = StudyPlanService.create_manual_study_plan(
        db_session,
        student_id=student.id,
        title="Progress Plan",
        plan_scope="weekly",
        start_date=ref_today - timedelta(days=2),
        end_date=ref_today + timedelta(days=4),
    )
    t_done = StudyPlanService.add_task(
        db_session,
        student_id=student.id,
        plan_id=plan.id,
        title="Done Task",
        category="coding",
        scheduled_date=ref_today - timedelta(days=1),
        estimated_minutes=60,
    )
    StudyPlanService.set_task_status(
        db_session, student_id=student.id, task_id=t_done.id, status="completed"
    )
    t_skip = StudyPlanService.add_task(
        db_session,
        student_id=student.id,
        plan_id=plan.id,
        title="Skipped Task",
        category="aptitude",
        scheduled_date=ref_today - timedelta(days=1),
        estimated_minutes=30,
    )
    StudyPlanService.set_task_status(
        db_session, student_id=student.id, task_id=t_skip.id, status="skipped"
    )
    StudyPlanService.add_task(
        db_session,
        student_id=student.id,
        plan_id=plan.id,
        title="Overdue Task",
        category="coding",
        scheduled_date=ref_today - timedelta(days=1),
        estimated_minutes=45,
    )
    StudyPlanService.add_task(
        db_session,
        student_id=student.id,
        plan_id=plan.id,
        title="Today Task",
        category="technical",
        scheduled_date=ref_today,
        estimated_minutes=45,
    )
    PrepProgressService.add_topic(
        db_session,
        student_id=student.id,
        topic_name="SQL Joins",
        category="technical",
        status="completed",
        confidence_rating=5,
    )
    db_session.commit()

    summary2 = PrepProgressService.compute_progress_summary(
        db_session, student_id=student.id, reference_date=ref_today
    )
    assert summary2.study_progress.total_tasks == 4
    assert summary2.study_progress.completed_tasks == 1
    assert summary2.study_progress.skipped_tasks == 1
    assert summary2.study_progress.pending_tasks == 2
    assert summary2.study_progress.overdue_tasks == 1
    assert summary2.study_progress.completion_pct == 25.0
    assert summary2.study_progress.completed_minutes == 60
    assert summary2.study_progress.total_minutes == 180
    assert summary2.study_progress.pending_tasks_preview[0].is_overdue is True
    assert summary2.topic_progress.completed_topics == 1
    assert summary2.topic_progress.avg_confidence == 5.0
    assert summary2.mock_progress.total_tests == 2
    assert summary2.mock_progress.overall_avg_pct == 75.0
    assert summary2.mock_progress.best_pct == 90.0
    assert summary2.mock_progress.latest_pct == 90.0
    assert summary2.mock_progress.improvement_delta_pct == 30.0

    # Verify integration with AnalyticsService (My Performance) & RecommendationService cache hash
    perf = AnalyticsService.compute_performance_report(db_session, student_id=student.id)
    assert perf.has_mock_tests is True
    assert perf.mock_avg_percentage == 75.0
    _, _, _, rec_hash_after = RecommendationService.build_context_and_hash(
        db_session, student_id=student.id
    )
    assert rec_hash_after != rec_hash_before

    # Edit & delete mock test
    PrepProgressService.edit_mock_test(
        db_session,
        student_id=student.id,
        mock_test_id=m2.id,
        test_name="Coding Sprint #2 Revised",
        category="coding",
        score=40.0,
        max_score=50.0,
        taken_at=datetime(2026, 12, 8, 15, 0, tzinfo=UTC),
    )
    assert m2.percentage == 80.0
    assert PrepProgressService.delete_mock_test(
        db_session, student_id=student.id, mock_test_id=m1.id
    )
    assert len(PrepProgressService.list_mock_tests(db_session, student_id=student.id)) == 1


def test_prep_progress_cross_student_isolation_and_attacks(db_session: Session) -> None:
    victim = AuthService.register_student(
        db_session, email="pp_victim@college.edu", full_name="Victim", password="Password123"
    )
    attacker = AuthService.register_student(
        db_session, email="pp_attacker@college.edu", full_name="Attacker", password="Password123"
    )
    topic = PrepProgressService.add_topic(
        db_session,
        student_id=victim.id,
        topic_name="Dynamic Programming",
        category="coding",
        status="in_progress",
    )
    mock = PrepProgressService.record_mock_test(
        db_session,
        student_id=victim.id,
        test_name="Victim Mock",
        category="coding",
        score=18.0,
        max_score=20.0,
    )
    db_session.commit()

    assert PrepProgressService.list_topics(db_session, student_id=attacker.id) == []
    assert PrepProgressService.list_mock_tests(db_session, student_id=attacker.id) == []
    attacker_summary = PrepProgressService.compute_progress_summary(
        db_session, student_id=attacker.id
    )
    assert attacker_summary.topic_progress.total_topics == 0
    assert attacker_summary.mock_progress.total_tests == 0

    with pytest.raises(PrepProgressError, match="access denied"):
        PrepProgressService.update_topic(
            db_session, student_id=attacker.id, topic_id=topic.id, status="completed"
        )
    with pytest.raises(PrepProgressError, match="access denied"):
        PrepProgressService.delete_topic(db_session, student_id=attacker.id, topic_id=topic.id)

    with pytest.raises(PrepProgressError, match="access denied"):
        PrepProgressService.edit_mock_test(
            db_session,
            student_id=attacker.id,
            mock_test_id=mock.id,
            test_name="Hijack",
            category="coding",
            score=1.0,
            max_score=20.0,
        )
    with pytest.raises(PrepProgressError, match="access denied"):
        PrepProgressService.delete_mock_test(
            db_session, student_id=attacker.id, mock_test_id=mock.id
        )
