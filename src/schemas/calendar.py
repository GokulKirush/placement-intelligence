"""Pydantic DTOs for Milestone 2.6 Google Calendar integration and temporal validation."""

from datetime import date, datetime
from typing import Literal

from pydantic import BaseModel, Field


class CalendarEventPayload(BaseModel):
    """Canonical event specification ready for Google Calendar serialization."""

    entity_type: Literal["drive", "drive_deadline", "drive_round", "study_task"]
    entity_id: int
    entity_key: str
    summary: str = Field(min_length=1, max_length=250)
    description: str = ""
    is_all_day: bool
    all_day_date: date | None = None
    start_dt: datetime | None = None
    end_dt: datetime | None = None
    timezone: str = "Asia/Kolkata"
    payload_hash: str = ""


class CalendarSyncResult(BaseModel):
    """Summary of a student-scoped Google Calendar sync or cleanup operation."""

    created: int = 0
    updated: int = 0
    unchanged_skipped: int = 0
    deleted: int = 0
    orphans_removed: int = 0
    ambiguous_skipped: int = 0
    failed: int = 0
    auth_error: str | None = None
    quota_exhausted: bool = False
    warnings: list[str] = Field(default_factory=list)
    errors: list[str] = Field(default_factory=list)


class CalendarMappingViewDTO(BaseModel):
    """Detached-safe summary of a mapped CalendarEvent row."""

    id: int
    entity_type: str
    entity_id: int
    label: str
    google_event_id: str
    last_synced_hash: str
    updated_at: datetime


class FallbackOccurrenceOption(BaseModel):
    """Candidate occurrence presented to the student for DST fall-back disambiguation."""

    fold: Literal[0, 1]
    utc_offset_label: str
    utc_iso: str
    local_display: str


class LegacyConfirmationItemDTO(BaseModel):
    """Detached-safe descriptor of a legacy_ambiguous timestamp requiring user confirmation."""

    record_kind: Literal["drive", "round"]
    record_id: int
    field_name: Literal["drive_date", "registration_deadline", "scheduled_at"]
    label: str
    raw_display: str
    current_kind: str


class SyncCandidateDTO(BaseModel):
    """Detached-safe preview of a schedulable item for selective UI selection."""

    entity_type: Literal["drive", "drive_deadline", "drive_round", "study_task"]
    entity_id: int
    title: str
    when_label: str
    is_synced: bool
