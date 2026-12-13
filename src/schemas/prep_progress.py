"""Pydantic schemas for Milestone 2.4 Preparation Progress Tracking."""

from datetime import date, datetime

from pydantic import BaseModel, Field


class StudyCategoryProgress(BaseModel):
    """Task completion counts for one preparation category across student study plans."""

    category: str
    total_tasks: int
    completed_tasks: int
    pending_tasks: int
    skipped_tasks: int
    overdue_tasks: int
    completion_pct: float


class StudyTaskOverviewItem(BaseModel):
    """Plain DTO summarizing a pending or overdue study task for the progress dashboard."""

    task_id: int
    plan_id: int
    plan_title: str
    title: str
    category: str
    scheduled_date: date
    estimated_minutes: int
    status: str
    is_overdue: bool


class StudyProgressMetrics(BaseModel):
    """Aggregate study-plan and task progress metrics for one student."""

    total_plans: int
    active_plans: int
    total_tasks: int
    completed_tasks: int
    pending_tasks: int
    skipped_tasks: int
    overdue_tasks: int
    completion_pct: float | None
    total_minutes: int
    completed_minutes: int
    category_breakdown: list[StudyCategoryProgress] = Field(default_factory=list)
    pending_tasks_preview: list[StudyTaskOverviewItem] = Field(default_factory=list)


class TopicCategorySummary(BaseModel):
    """Topic completion breakdown for one category."""

    category: str
    total_topics: int
    completed_topics: int
    in_progress_topics: int
    not_started_topics: int
    completion_pct: float


class PrepTopicItem(BaseModel):
    """Plain DTO representing a tracked preparation topic."""

    id: int
    topic_name: str
    category: str
    status: str
    confidence_rating: int | None
    completed_at: datetime | None
    updated_at: datetime


class TopicProgressMetrics(BaseModel):
    """Aggregate topic mastery progress metrics for one student."""

    total_topics: int
    completed_topics: int
    in_progress_topics: int
    not_started_topics: int
    completion_pct: float | None
    avg_confidence: float | None
    category_breakdown: list[TopicCategorySummary] = Field(default_factory=list)


class MockCategoryProgress(BaseModel):
    """Measured mock-test statistics per preparation category."""

    category: str
    test_count: int
    avg_percentage: float
    best_percentage: float
    latest_percentage: float


class MockTrendItem(BaseModel):
    """Plain DTO representing one chronological mock-test record."""

    id: int
    test_name: str
    category: str
    score: float
    max_score: float
    percentage: float
    taken_at: datetime
    notes: str | None = None


class MockProgressMetrics(BaseModel):
    """Aggregate mock-test performance and chronological improvement metrics."""

    total_tests: int
    overall_avg_pct: float | None
    best_pct: float | None
    latest_pct: float | None
    improvement_delta_pct: float | None
    category_breakdown: list[MockCategoryProgress] = Field(default_factory=list)
    chronological_points: list[MockTrendItem] = Field(default_factory=list)


class PrepProgressDashboardData(BaseModel):
    """Complete detached-safe view data for the Preparation Progress page."""

    reference_date: date
    study_progress: StudyProgressMetrics
    topic_progress: TopicProgressMetrics
    mock_progress: MockProgressMetrics
    topics: list[PrepTopicItem] = Field(default_factory=list)
