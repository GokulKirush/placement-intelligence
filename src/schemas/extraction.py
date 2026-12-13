"""Pydantic schemas for Gemini email classification and structured drive extraction."""

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, Field


class EmailClassificationResult(BaseModel):
    """Structured result from Stage 1 Gemini placement email classification."""

    is_placement: bool = Field(
        description="True if the email is a campus/off-campus placement drive, hiring announcement, "
        "shortlist, or schedule update relevant to a college student."
    )
    confidence: float = Field(ge=0.0, le=1.0, description="Confidence score between 0 and 1.")
    reason: str = Field(description="Brief one-sentence justification.")


class ExtractedRound(BaseModel):
    """Structured selection round extracted from a placement announcement."""

    round_order: int = Field(ge=1, description="1-based sequence order of the round.")
    round_name: str = Field(min_length=1, max_length=150)
    round_type: Literal["aptitude", "coding", "technical", "hr", "gd", "other"] = "other"
    scheduled_at: datetime | None = None


class ExtractedPlacementDrive(BaseModel):
    """Structured placement drive data extracted from an email."""

    company_name: str = Field(min_length=1, max_length=200)
    job_role: str = Field(min_length=1, max_length=200)
    package_details: str | None = Field(default=None, max_length=200)
    eligibility_criteria: str | None = None
    drive_date: datetime | None = None
    drive_date_is_date_only: bool = False
    registration_deadline: datetime | None = None
    deadline_is_date_only: bool = False
    job_description: str | None = None
    selection_rounds: list[ExtractedRound] = Field(default_factory=list)
    is_schedule_update: bool = Field(
        default=False,
        description="True if this email announces a reschedule, deadline extension, or update "
        "to an existing drive.",
    )
    confidence: float = Field(default=0.8, ge=0.0, le=1.0)
