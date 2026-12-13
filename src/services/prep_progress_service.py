"""Service for Milestone 2.4 Preparation Progress Tracking (topics, mock tests, and tasks)."""

import math
from collections import defaultdict
from datetime import UTC, date, datetime

from sqlalchemy.orm import Session

from src.db.base import utc_now
from src.db.models import PREP_CATEGORIES, TOPIC_STATUSES, MockTest, PrepTopic
from src.db.repositories import PrepProgressRepository, StudyPlanRepository
from src.schemas.prep_progress import (
    MockCategoryProgress,
    MockProgressMetrics,
    MockTrendItem,
    PrepProgressDashboardData,
    PrepTopicItem,
    StudyCategoryProgress,
    StudyProgressMetrics,
    StudyTaskOverviewItem,
    TopicCategorySummary,
    TopicProgressMetrics,
)

MIN_CONFIDENCE_RATING = 1
MAX_CONFIDENCE_RATING = 5


class PrepProgressError(Exception):
    """Raised when topic or mock-test validation or ownership checks fail."""


def _utc_dt(dt: datetime | None) -> datetime | None:
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


def _normalize_taken_at(value: datetime | date | None) -> datetime:
    if value is None:
        return utc_now()
    if isinstance(value, datetime):
        return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)
    return datetime(value.year, value.month, value.day, 12, 0, tzinfo=UTC)


def _validate_topic_inputs(
    *,
    topic_name: str,
    category: str,
    status: str,
    confidence_rating: int | None,
) -> str:
    clean_name = topic_name.strip()
    if len(clean_name) < 2 or len(clean_name) > 200:
        raise PrepProgressError("Topic name must be between 2 and 200 characters.")
    if category not in PREP_CATEGORIES:
        raise PrepProgressError(f"Invalid category: {category}")
    if status not in TOPIC_STATUSES:
        raise PrepProgressError(f"Invalid topic status: {status}")
    if confidence_rating is not None and not (
        MIN_CONFIDENCE_RATING <= confidence_rating <= MAX_CONFIDENCE_RATING
    ):
        raise PrepProgressError(
            f"Confidence rating must be between {MIN_CONFIDENCE_RATING} and "
            f"{MAX_CONFIDENCE_RATING}."
        )
    return clean_name


def _validate_mock_test_inputs(
    *,
    test_name: str,
    category: str,
    score: float,
    max_score: float,
) -> tuple[str, float, float, float]:
    clean_name = test_name.strip()
    if len(clean_name) < 2 or len(clean_name) > 200:
        raise PrepProgressError("Mock test name must be between 2 and 200 characters.")
    if category not in PREP_CATEGORIES:
        raise PrepProgressError(f"Invalid category: {category}")
    if not (math.isfinite(score) and math.isfinite(max_score)):
        raise PrepProgressError("Mock test scores must be finite numbers.")
    if max_score <= 0:
        raise PrepProgressError("Maximum score must be greater than 0.")
    if score < 0 or score > max_score:
        raise PrepProgressError("Score must be between 0 and maximum score.")
    pct = round(100.0 * score / max_score, 2)
    return clean_name, float(score), float(max_score), pct


class PrepProgressService:
    """Manages private student preparation topics, mock tests, and overall progress summaries."""

    @staticmethod
    def list_topics(session: Session, *, student_id: int) -> list[PrepTopic]:
        return PrepProgressRepository.list_topics_for_student(session, student_id)

    @staticmethod
    def list_mock_tests(session: Session, *, student_id: int) -> list[MockTest]:
        return PrepProgressRepository.list_mock_tests_for_student(session, student_id)

    @staticmethod
    def add_topic(
        session: Session,
        *,
        student_id: int,
        topic_name: str,
        category: str,
        status: str = "not_started",
        confidence_rating: int | None = None,
    ) -> PrepTopic:
        clean_name = _validate_topic_inputs(
            topic_name=topic_name,
            category=category,
            status=status,
            confidence_rating=confidence_rating,
        )
        existing = PrepProgressRepository.get_topic_by_name_category(
            session, student_id, topic_name=clean_name, category=category
        )
        if existing is not None:
            raise PrepProgressError(
                f"Topic '{clean_name}' in category '{category}' already exists."
            )

        completed_at = utc_now() if status == "completed" else None
        return PrepProgressRepository.create_topic(
            session,
            student_id=student_id,
            topic_name=clean_name,
            category=category,
            status=status,
            confidence_rating=confidence_rating,
            completed_at=completed_at,
        )

    @staticmethod
    def update_topic(
        session: Session,
        *,
        student_id: int,
        topic_id: int,
        status: str,
        confidence_rating: int | None = None,
        topic_name: str | None = None,
        category: str | None = None,
    ) -> PrepTopic:
        topic = PrepProgressRepository.get_topic_for_student(session, student_id, topic_id)
        if not topic:
            raise PrepProgressError("Preparation topic not found or access denied.")

        target_name = topic.topic_name if topic_name is None else topic_name
        target_category = topic.category if category is None else category
        clean_name = _validate_topic_inputs(
            topic_name=target_name,
            category=target_category,
            status=status,
            confidence_rating=confidence_rating,
        )

        duplicate = PrepProgressRepository.get_topic_by_name_category(
            session, student_id, topic_name=clean_name, category=target_category
        )
        if duplicate is not None and duplicate.id != topic.id:
            raise PrepProgressError(
                f"Topic '{clean_name}' in category '{target_category}' already exists."
            )

        topic.topic_name = clean_name
        topic.category = target_category
        topic.status = status
        topic.confidence_rating = confidence_rating
        if status == "completed":
            if topic.completed_at is None:
                topic.completed_at = utc_now()
        else:
            topic.completed_at = None

        session.flush()
        return topic

    @staticmethod
    def delete_topic(session: Session, *, student_id: int, topic_id: int) -> bool:
        topic = PrepProgressRepository.get_topic_for_student(session, student_id, topic_id)
        if not topic:
            raise PrepProgressError("Preparation topic not found or access denied.")
        PrepProgressRepository.delete_topic(session, topic)
        return True

    @staticmethod
    def record_mock_test(
        session: Session,
        *,
        student_id: int,
        test_name: str,
        category: str,
        score: float,
        max_score: float,
        taken_at: datetime | date | None = None,
        notes: str | None = None,
    ) -> MockTest:
        clean_name, num_score, num_max, pct = _validate_mock_test_inputs(
            test_name=test_name,
            category=category,
            score=score,
            max_score=max_score,
        )
        dt = _normalize_taken_at(taken_at)
        return PrepProgressRepository.create_mock_test(
            session,
            student_id=student_id,
            test_name=clean_name,
            category=category,
            score=num_score,
            max_score=num_max,
            percentage=pct,
            taken_at=dt,
            notes=notes,
        )

    @staticmethod
    def edit_mock_test(
        session: Session,
        *,
        student_id: int,
        mock_test_id: int,
        test_name: str,
        category: str,
        score: float,
        max_score: float,
        taken_at: datetime | date | None = None,
        notes: str | None = None,
    ) -> MockTest:
        mock_test = PrepProgressRepository.get_mock_test_for_student(
            session, student_id, mock_test_id
        )
        if not mock_test:
            raise PrepProgressError("Mock test record not found or access denied.")

        clean_name, num_score, num_max, pct = _validate_mock_test_inputs(
            test_name=test_name,
            category=category,
            score=score,
            max_score=max_score,
        )
        mock_test.test_name = clean_name
        mock_test.category = category
        mock_test.score = num_score
        mock_test.max_score = num_max
        mock_test.percentage = pct
        if taken_at is not None:
            mock_test.taken_at = _normalize_taken_at(taken_at)
        mock_test.notes = notes.strip() if notes else None
        session.flush()
        return mock_test

    @staticmethod
    def delete_mock_test(
        session: Session, *, student_id: int, mock_test_id: int
    ) -> bool:
        mock_test = PrepProgressRepository.get_mock_test_for_student(
            session, student_id, mock_test_id
        )
        if not mock_test:
            raise PrepProgressError("Mock test record not found or access denied.")
        PrepProgressRepository.delete_mock_test(session, mock_test)
        return True

    @staticmethod
    def compute_progress_summary(
        session: Session,
        *,
        student_id: int,
        reference_date: date | None = None,
    ) -> PrepProgressDashboardData:
        """Compute detached-safe study-plan, topic mastery, and mock-test trend summaries."""
        today = reference_date or datetime.now(UTC).date()
        plans = StudyPlanRepository.list_plans_for_student(
            session, student_id, active_only=False
        )
        topics = PrepProgressRepository.list_topics_for_student(session, student_id)
        mock_tests = PrepProgressRepository.list_mock_tests_for_student(session, student_id)

        study_progress = PrepProgressService._build_study_progress(plans, today=today)
        topic_progress, topic_items = PrepProgressService._build_topic_progress(topics)
        mock_progress = PrepProgressService._build_mock_progress(mock_tests)

        return PrepProgressDashboardData(
            reference_date=today,
            study_progress=study_progress,
            topic_progress=topic_progress,
            mock_progress=mock_progress,
            topics=topic_items,
        )

    @staticmethod
    def _build_study_progress(plans, *, today: date) -> StudyProgressMetrics:
        total_plans = len(plans)
        active_plans = sum(1 for p in plans if p.is_active)

        all_tasks = []
        cat_counts: dict[str, dict[str, int]] = defaultdict(
            lambda: {
                "total": 0,
                "completed": 0,
                "pending": 0,
                "skipped": 0,
                "overdue": 0,
            }
        )
        pending_preview: list[StudyTaskOverviewItem] = []

        for plan in plans:
            for task in plan.tasks:
                all_tasks.append(task)
                bucket = cat_counts[task.category]
                bucket["total"] += 1
                is_overdue = task.status == "pending" and task.scheduled_date < today
                if task.status == "completed":
                    bucket["completed"] += 1
                elif task.status == "pending":
                    bucket["pending"] += 1
                    if is_overdue:
                        bucket["overdue"] += 1
                    if plan.is_active:
                        pending_preview.append(
                            StudyTaskOverviewItem(
                                task_id=task.id,
                                plan_id=plan.id,
                                plan_title=plan.title,
                                title=task.title,
                                category=task.category,
                                scheduled_date=task.scheduled_date,
                                estimated_minutes=task.estimated_minutes,
                                status=task.status,
                                is_overdue=is_overdue,
                            )
                        )
                elif task.status == "skipped":
                    bucket["skipped"] += 1

        total_tasks = len(all_tasks)
        completed_tasks = sum(1 for t in all_tasks if t.status == "completed")
        pending_tasks = sum(1 for t in all_tasks if t.status == "pending")
        skipped_tasks = sum(1 for t in all_tasks if t.status == "skipped")
        overdue_tasks = sum(
            1 for t in all_tasks if t.status == "pending" and t.scheduled_date < today
        )
        completion_pct = (
            round(100.0 * completed_tasks / total_tasks, 1) if total_tasks > 0 else None
        )
        total_minutes = sum(t.estimated_minutes for t in all_tasks)
        completed_minutes = sum(
            t.estimated_minutes for t in all_tasks if t.status == "completed"
        )

        cat_breakdown = [
            StudyCategoryProgress(
                category=cat,
                total_tasks=vals["total"],
                completed_tasks=vals["completed"],
                pending_tasks=vals["pending"],
                skipped_tasks=vals["skipped"],
                overdue_tasks=vals["overdue"],
                completion_pct=round(100.0 * vals["completed"] / vals["total"], 1),
            )
            for cat, vals in sorted(cat_counts.items())
            if vals["total"] > 0
        ]
        pending_preview.sort(key=lambda item: (not item.is_overdue, item.scheduled_date, item.task_id))

        return StudyProgressMetrics(
            total_plans=total_plans,
            active_plans=active_plans,
            total_tasks=total_tasks,
            completed_tasks=completed_tasks,
            pending_tasks=pending_tasks,
            skipped_tasks=skipped_tasks,
            overdue_tasks=overdue_tasks,
            completion_pct=completion_pct,
            total_minutes=total_minutes,
            completed_minutes=completed_minutes,
            category_breakdown=cat_breakdown,
            pending_tasks_preview=pending_preview[:15],
        )

    @staticmethod
    def _build_topic_progress(
        topics: list[PrepTopic],
    ) -> tuple[TopicProgressMetrics, list[PrepTopicItem]]:
        items: list[PrepTopicItem] = []
        cat_counts: dict[str, dict[str, int]] = defaultdict(
            lambda: {"total": 0, "completed": 0, "in_progress": 0, "not_started": 0}
        )
        ratings: list[int] = []

        for topic in topics:
            items.append(
                PrepTopicItem(
                    id=topic.id,
                    topic_name=topic.topic_name,
                    category=topic.category,
                    status=topic.status,
                    confidence_rating=topic.confidence_rating,
                    completed_at=_utc_dt(topic.completed_at),
                    updated_at=_utc_dt(topic.updated_at) or utc_now(),
                )
            )
            bucket = cat_counts[topic.category]
            bucket["total"] += 1
            if topic.status in ("completed", "in_progress", "not_started"):
                bucket[topic.status] += 1
            if topic.confidence_rating is not None:
                ratings.append(topic.confidence_rating)

        total_topics = len(items)
        completed_topics = sum(1 for t in items if t.status == "completed")
        in_progress_topics = sum(1 for t in items if t.status == "in_progress")
        not_started_topics = sum(1 for t in items if t.status == "not_started")
        completion_pct = (
            round(100.0 * completed_topics / total_topics, 1) if total_topics > 0 else None
        )
        avg_confidence = round(sum(ratings) / len(ratings), 2) if ratings else None

        cat_breakdown = [
            TopicCategorySummary(
                category=cat,
                total_topics=vals["total"],
                completed_topics=vals["completed"],
                in_progress_topics=vals["in_progress"],
                not_started_topics=vals["not_started"],
                completion_pct=round(100.0 * vals["completed"] / vals["total"], 1),
            )
            for cat, vals in sorted(cat_counts.items())
            if vals["total"] > 0
        ]

        return (
            TopicProgressMetrics(
                total_topics=total_topics,
                completed_topics=completed_topics,
                in_progress_topics=in_progress_topics,
                not_started_topics=not_started_topics,
                completion_pct=completion_pct,
                avg_confidence=avg_confidence,
                category_breakdown=cat_breakdown,
            ),
            items,
        )

    @staticmethod
    def _build_mock_progress(mock_tests: list[MockTest]) -> MockProgressMetrics:
        points: list[MockTrendItem] = []
        by_cat: dict[str, list[float]] = defaultdict(list)

        for mt in mock_tests:
            pct = round(float(mt.percentage), 1)
            by_cat[mt.category].append(pct)
            points.append(
                MockTrendItem(
                    id=mt.id,
                    test_name=mt.test_name,
                    category=mt.category,
                    score=float(mt.score),
                    max_score=float(mt.max_score),
                    percentage=pct,
                    taken_at=_utc_dt(mt.taken_at) or utc_now(),
                    notes=mt.notes,
                )
            )

        total = len(points)
        if total == 0:
            return MockProgressMetrics(
                total_tests=0,
                overall_avg_pct=None,
                best_pct=None,
                latest_pct=None,
                improvement_delta_pct=None,
                category_breakdown=[],
                chronological_points=[],
            )

        overall_avg = round(sum(p.percentage for p in points) / total, 1)
        best_pct = max(p.percentage for p in points)
        latest_pct = points[-1].percentage
        improvement_delta = (
            round(points[-1].percentage - points[0].percentage, 1) if total >= 2 else None
        )

        cat_breakdown = [
            MockCategoryProgress(
                category=cat,
                test_count=len(scores),
                avg_percentage=round(sum(scores) / len(scores), 1),
                best_percentage=max(scores),
                latest_percentage=scores[-1],
            )
            for cat, scores in sorted(by_cat.items())
        ]

        return MockProgressMetrics(
            total_tests=total,
            overall_avg_pct=overall_avg,
            best_pct=best_pct,
            latest_pct=latest_pct,
            improvement_delta_pct=improvement_delta,
            category_breakdown=cat_breakdown,
            chronological_points=points,
        )
