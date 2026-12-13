"""Pydantic schemas for Milestone 2.2 Student Performance Analytics."""

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, Field


class DriveParticipationStats(BaseModel):
    """Measured application, attendance, and final outcome counts."""

    total_drives: int = 0
    verified_drives: int = 0
    needs_review_drives: int = 0
    registered_count: int = 0
    opted_out_count: int = 0
    not_registered_count: int = 0
    attended_count: int = 0
    not_attended_count: int = 0
    pending_attendance_count: int = 0
    selected_count: int = 0
    rejected_count: int = 0
    ongoing_count: int = 0
    withdrawn_count: int = 0


class RoundTypeStat(BaseModel):
    """Measured round-wise selection and rejection counts per round category."""

    round_type: str
    total_rounds: int
    cleared: int
    failed: int
    pending: int
    not_attended: int
    decided_count: int
    pass_rate_pct: float | None = None


class RoundTrendPoint(BaseModel):
    """Chronological decided round point for cumulative success trend."""

    timestamp: datetime
    company_name: str
    round_name: str
    round_type: str
    result_status: str
    cumulative_pass_rate_pct: float


class MockCategoryStat(BaseModel):
    """Measured mock-test aggregates per category."""

    category: str
    test_count: int
    avg_percentage: float
    best_percentage: float
    latest_percentage: float


class MockTestTrendPoint(BaseModel):
    """Individual mock-test score point over time."""

    taken_at: datetime
    test_name: str
    category: str
    score: float
    max_score: float
    percentage: float


class StrengthWeaknessFinding(BaseModel):
    """Rule-based deterministic strength/weakness classification from actual records."""

    category: str
    source: Literal["rounds", "mock_tests"]
    status: Literal["strength", "weakness", "neutral", "insufficient_data"]
    evidence: str


class StudentPerformanceReport(BaseModel):
    """Complete measured performance analytics snapshot for a single student."""

    has_any_drives: bool
    has_decided_rounds: bool
    has_mock_tests: bool
    participation: DriveParticipationStats
    overall_round_counts: dict[str, int]
    overall_round_pass_rate_pct: float | None = None
    round_type_stats: list[RoundTypeStat] = Field(default_factory=list)
    round_trends: list[RoundTrendPoint] = Field(default_factory=list)
    mock_test_count: int = 0
    mock_avg_percentage: float | None = None
    mock_category_stats: list[MockCategoryStat] = Field(default_factory=list)
    mock_trends: list[MockTestTrendPoint] = Field(default_factory=list)
    findings: list[StrengthWeaknessFinding] = Field(default_factory=list)
    snapshot_hash: str


class PerformanceAIInterpretation(BaseModel):
    """Optional AI-generated interpretation derived strictly from measured analytics."""

    summary: str = Field(
        description="Concise factual summary of observed strengths, weaknesses, and trends."
    )
    observed_patterns: list[str] = Field(
        default_factory=list,
        description="Patterns directly visible in the provided round and mock-test numbers.",
    )
    data_gaps: list[str] = Field(
        default_factory=list,
        description="Areas where recorded data is missing or still pending.",
    )
    caution_note: str = Field(
        description="Reminder noting sample size or pending data limitations."
    )
