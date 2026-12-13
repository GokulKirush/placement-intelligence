"""ORM models for Phase 1 & Phase 2 Placement Intelligence Platform."""

from datetime import UTC, date, datetime
from typing import Any

from sqlalchemy import (
    JSON,
    Boolean,
    Date,
    DateTime,
    Float,
    ForeignKey,
    Integer,
    String,
    Text,
    TypeDecorator,
    UniqueConstraint,
    false,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from src.db.base import Base, utc_now


class UTCDateTime(TypeDecorator):
    """Stores aware datetimes normalized to UTC; rejects ambiguous naive writes.

    `process_result_value` stays strictly independent of sibling ORM columns and does not
    blindly attach UTC to naive SQLite reads.
    """

    impl = DateTime(timezone=True)
    cache_ok = True

    def process_bind_param(self, value: datetime | None, dialect: Any) -> datetime | None:
        if value is None:
            return None
        if not isinstance(value, datetime):
            raise TypeError(f"Expected datetime, got {type(value).__name__}")
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError(
                "Naive datetime values without timezone information cannot be persisted."
            )
        return value.astimezone(UTC)

    def process_result_value(self, value: Any, dialect: Any) -> Any:
        return value

# Allowed status constants (validated at service/schema layer)
SENDER_ROLES = ("hod", "placement_cell", "coordinator")
CLASSIFICATION_STATUSES = ("pending", "placement", "ignored", "error")
REVIEW_STATUSES = ("needs_review", "verified", "dismissed")
REGISTRATION_STATUSES = ("not_registered", "registered", "opted_out")
ATTENDANCE_STATUSES = ("pending", "attended", "not_attended")
FINAL_OUTCOMES = ("ongoing", "selected", "rejected", "not_attended", "withdrawn")
ROUND_RESULT_STATUSES = ("pending", "cleared", "failed", "not_attended")
ROUND_TYPES = ("aptitude", "coding", "technical", "hr", "gd", "other")
CHANGE_TYPES = ("schedule_update", "duplicate_merged", "manual_edit")

# Phase 2 status/category constants
PLAN_SCOPES = ("daily", "weekly")
PLAN_GENERATION_SOURCES = ("ai", "manual")
PREP_CATEGORIES = ("aptitude", "coding", "technical", "interview", "other")
TASK_STATUSES = ("pending", "completed", "skipped")
TOPIC_STATUSES = ("not_started", "in_progress", "completed")
NOTIFICATION_TYPES = ("new_drive", "schedule_update", "study_reminder")
NOTIFICATION_STATUSES = ("pending", "sent", "partial", "failed", "skipped")
DELIVERY_STATUSES = ("pending", "sent", "failed", "invalid_token")
CALENDAR_ENTITY_TYPES = ("drive", "drive_deadline", "drive_round", "study_task")
SCHEDULE_KINDS = ("unset", "date_only", "timed_utc", "timed_offset", "legacy_ambiguous")


class Student(Base):
    """Registered student account."""

    __tablename__ = "students"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    email: Mapped[str] = mapped_column(String(255), unique=True, index=True, nullable=False)
    full_name: Mapped[str] = mapped_column(String(150), nullable=False)
    college_roll_no: Mapped[str | None] = mapped_column(String(64), nullable=True)
    department: Mapped[str | None] = mapped_column(String(100), nullable=True)
    graduation_year: Mapped[int | None] = mapped_column(Integer, nullable=True)
    password_hash: Mapped[str] = mapped_column(String(255), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utc_now, nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utc_now, onupdate=utc_now, nullable=False
    )

    oauth_tokens: Mapped[list["OAuthToken"]] = relationship(
        back_populates="student", cascade="all, delete-orphan"
    )
    oauth_pending_flows: Mapped[list["OAuthPendingFlow"]] = relationship(
        back_populates="student", cascade="all, delete-orphan"
    )
    trusted_senders: Mapped[list["TrustedSender"]] = relationship(
        back_populates="student", cascade="all, delete-orphan"
    )
    ingested_emails: Mapped[list["IngestedEmail"]] = relationship(
        back_populates="student", cascade="all, delete-orphan"
    )
    placement_drives: Mapped[list["PlacementDrive"]] = relationship(
        back_populates="student", cascade="all, delete-orphan"
    )
    ai_recommendations: Mapped[list["AIRecommendation"]] = relationship(
        back_populates="student", cascade="all, delete-orphan"
    )
    study_plans: Mapped[list["StudyPlan"]] = relationship(
        back_populates="student", cascade="all, delete-orphan"
    )
    prep_topics: Mapped[list["PrepTopic"]] = relationship(
        back_populates="student", cascade="all, delete-orphan"
    )
    mock_tests: Mapped[list["MockTest"]] = relationship(
        back_populates="student", cascade="all, delete-orphan"
    )
    devices: Mapped[list["StudentDevice"]] = relationship(
        back_populates="student", cascade="all, delete-orphan"
    )
    notification_preference: Mapped["NotificationPreference | None"] = relationship(
        back_populates="student", cascade="all, delete-orphan", uselist=False
    )
    notification_logs: Mapped[list["NotificationLog"]] = relationship(
        back_populates="student", cascade="all, delete-orphan"
    )
    calendar_events: Mapped[list["CalendarEvent"]] = relationship(
        back_populates="student", cascade="all, delete-orphan"
    )
    calendar_preference: Mapped["CalendarPreference | None"] = relationship(
        back_populates="student", cascade="all, delete-orphan", uselist=False
    )


class OAuthToken(Base):
    """Encrypted OAuth 2.0 tokens for a student's connected external account."""

    __tablename__ = "oauth_tokens"
    __table_args__ = (
        UniqueConstraint("student_id", "provider", name="uq_oauth_tokens_student_provider"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    student_id: Mapped[int] = mapped_column(
        ForeignKey("students.id", ondelete="CASCADE"), index=True, nullable=False
    )
    provider: Mapped[str] = mapped_column(String(32), default="google", nullable=False)
    connected_email: Mapped[str | None] = mapped_column(String(255), nullable=True)
    encrypted_access_token: Mapped[str] = mapped_column(Text, nullable=False)
    encrypted_refresh_token: Mapped[str | None] = mapped_column(Text, nullable=True)
    token_expiry: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    scopes: Mapped[str] = mapped_column(Text, nullable=False)
    last_history_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    last_synced_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utc_now, nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utc_now, onupdate=utc_now, nullable=False
    )

    student: Mapped["Student"] = relationship(back_populates="oauth_tokens")


class OAuthPendingFlow(Base):
    """Server-side single-use PKCE state and encrypted code_verifier store."""

    __tablename__ = "oauth_pending_flows"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    student_id: Mapped[int] = mapped_column(
        ForeignKey("students.id", ondelete="CASCADE"), index=True, nullable=False
    )
    provider: Mapped[str] = mapped_column(String(32), default="google", nullable=False)
    state_hash: Mapped[str] = mapped_column(String(64), unique=True, index=True, nullable=False)
    encrypted_code_verifier: Mapped[str] = mapped_column(Text, nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    consumed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utc_now, nullable=False
    )

    student: Mapped["Student"] = relationship(back_populates="oauth_pending_flows")


class TrustedSender(Base):
    """Student-configured HOD or placement-cell email sender to prioritise."""

    __tablename__ = "trusted_senders"
    __table_args__ = (
        UniqueConstraint("student_id", "sender_email", name="uq_trusted_senders_student_email"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    student_id: Mapped[int] = mapped_column(
        ForeignKey("students.id", ondelete="CASCADE"), index=True, nullable=False
    )
    sender_email: Mapped[str] = mapped_column(String(255), nullable=False)
    sender_name: Mapped[str | None] = mapped_column(String(150), nullable=True)
    role_type: Mapped[str] = mapped_column(String(32), default="placement_cell", nullable=False)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utc_now, nullable=False
    )

    student: Mapped["Student"] = relationship(back_populates="trusted_senders")


class IngestedEmail(Base):
    """Email fetched from Gmail or mock fixtures for a student."""

    __tablename__ = "ingested_emails"
    __table_args__ = (
        UniqueConstraint(
            "student_id", "gmail_message_id", name="uq_ingested_emails_student_msg"
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    student_id: Mapped[int] = mapped_column(
        ForeignKey("students.id", ondelete="CASCADE"), index=True, nullable=False
    )
    gmail_message_id: Mapped[str] = mapped_column(String(128), nullable=False)
    gmail_thread_id: Mapped[str | None] = mapped_column(String(128), index=True, nullable=True)
    sender_email: Mapped[str] = mapped_column(String(255), nullable=False)
    subject: Mapped[str] = mapped_column(String(500), nullable=False)
    received_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    cleaned_body: Mapped[str] = mapped_column(Text, nullable=False)
    is_trusted_sender: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    source: Mapped[str] = mapped_column(String(16), default="gmail", nullable=False)
    classification_status: Mapped[str] = mapped_column(
        String(32), default="pending", nullable=False
    )
    classification_confidence: Mapped[float | None] = mapped_column(Float, nullable=True)
    retry_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    last_error: Mapped[str | None] = mapped_column(String(300), nullable=True)
    processed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    student: Mapped["Student"] = relationship(back_populates="ingested_emails")
    drives: Mapped[list["PlacementDrive"]] = relationship(back_populates="source_email")


class PlacementDrive(Base):
    """Tracked placement drive extracted from emails and verified/updated by student."""

    __tablename__ = "placement_drives"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    student_id: Mapped[int] = mapped_column(
        ForeignKey("students.id", ondelete="CASCADE"), index=True, nullable=False
    )
    source_email_id: Mapped[int | None] = mapped_column(
        ForeignKey("ingested_emails.id", ondelete="SET NULL"), nullable=True
    )
    company_name: Mapped[str] = mapped_column(String(200), nullable=False)
    normalized_company: Mapped[str] = mapped_column(String(200), index=True, nullable=False)
    job_role: Mapped[str] = mapped_column(String(200), nullable=False)
    normalized_role: Mapped[str] = mapped_column(String(200), index=True, nullable=False)
    package_details: Mapped[str | None] = mapped_column(String(200), nullable=True)
    eligibility_criteria: Mapped[str | None] = mapped_column(Text, nullable=True)
    drive_date: Mapped[datetime | None] = mapped_column(
        UTCDateTime(), index=True, nullable=True
    )
    drive_date_kind: Mapped[str] = mapped_column(
        String(24), default="unset", server_default="unset", nullable=False
    )
    drive_date_offset_minutes: Mapped[int | None] = mapped_column(Integer, nullable=True)
    registration_deadline: Mapped[datetime | None] = mapped_column(
        UTCDateTime(), index=True, nullable=True
    )
    deadline_kind: Mapped[str] = mapped_column(
        String(24), default="unset", server_default="unset", nullable=False
    )
    deadline_offset_minutes: Mapped[int | None] = mapped_column(Integer, nullable=True)
    job_description: Mapped[str | None] = mapped_column(Text, nullable=True)
    extraction_confidence: Mapped[float | None] = mapped_column(Float, nullable=True)

    review_status: Mapped[str] = mapped_column(
        String(32), default="needs_review", nullable=False
    )
    registration_status: Mapped[str] = mapped_column(
        String(32), default="not_registered", nullable=False
    )
    attendance_status: Mapped[str] = mapped_column(
        String(32), default="pending", nullable=False
    )
    final_outcome: Mapped[str] = mapped_column(String(32), default="ongoing", nullable=False)
    student_notes: Mapped[str | None] = mapped_column(Text, nullable=True)
    is_archived: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utc_now, nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utc_now, onupdate=utc_now, nullable=False
    )

    student: Mapped["Student"] = relationship(back_populates="placement_drives")
    source_email: Mapped["IngestedEmail | None"] = relationship(back_populates="drives")
    rounds: Mapped[list["DriveRound"]] = relationship(
        back_populates="drive",
        cascade="all, delete-orphan",
        order_by="DriveRound.round_order",
    )
    change_logs: Mapped[list["DriveChangeLog"]] = relationship(
        back_populates="drive",
        cascade="all, delete-orphan",
        order_by="DriveChangeLog.created_at.desc()",
    )


class DriveRound(Base):
    """Individual selection round belonging to a placement drive."""

    __tablename__ = "drive_rounds"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    drive_id: Mapped[int] = mapped_column(
        ForeignKey("placement_drives.id", ondelete="CASCADE"), index=True, nullable=False
    )
    student_id: Mapped[int] = mapped_column(
        ForeignKey("students.id", ondelete="CASCADE"), index=True, nullable=False
    )
    round_order: Mapped[int] = mapped_column(Integer, nullable=False)
    round_name: Mapped[str] = mapped_column(String(150), nullable=False)
    round_type: Mapped[str] = mapped_column(String(64), default="other", nullable=False)
    scheduled_at: Mapped[datetime | None] = mapped_column(UTCDateTime(), nullable=True)
    scheduled_at_kind: Mapped[str] = mapped_column(
        String(24), default="unset", server_default="unset", nullable=False
    )
    scheduled_at_offset_minutes: Mapped[int | None] = mapped_column(Integer, nullable=True)
    result_status: Mapped[str] = mapped_column(String(32), default="pending", nullable=False)
    remarks: Mapped[str | None] = mapped_column(Text, nullable=True)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utc_now, onupdate=utc_now, nullable=False
    )

    drive: Mapped["PlacementDrive"] = relationship(back_populates="rounds")


class DriveChangeLog(Base):
    """Audit trail of schedule changes, merged duplicates, and manual student edits."""

    __tablename__ = "drive_change_logs"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    drive_id: Mapped[int] = mapped_column(
        ForeignKey("placement_drives.id", ondelete="CASCADE"), index=True, nullable=False
    )
    student_id: Mapped[int] = mapped_column(
        ForeignKey("students.id", ondelete="CASCADE"), index=True, nullable=False
    )
    source_email_id: Mapped[int | None] = mapped_column(
        ForeignKey("ingested_emails.id", ondelete="SET NULL"), nullable=True
    )
    change_type: Mapped[str] = mapped_column(String(32), nullable=False)
    field_diffs: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False)
    is_acknowledged: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utc_now, nullable=False
    )

    drive: Mapped["PlacementDrive"] = relationship(back_populates="change_logs")


class AIRecommendation(Base):
    """Cached Gemini-generated preparation recommendations per student."""

    __tablename__ = "ai_recommendations"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    student_id: Mapped[int] = mapped_column(
        ForeignKey("students.id", ondelete="CASCADE"), index=True, nullable=False
    )
    input_snapshot_hash: Mapped[str] = mapped_column(String(64), index=True, nullable=False)
    payload_json: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False)
    model_used: Mapped[str] = mapped_column(String(100), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utc_now, nullable=False
    )

    student: Mapped["Student"] = relationship(back_populates="ai_recommendations")


class StudyPlan(Base):
    """Daily or weekly preparation study plan owned by a student."""

    __tablename__ = "study_plans"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    student_id: Mapped[int] = mapped_column(
        ForeignKey("students.id", ondelete="CASCADE"), index=True, nullable=False
    )
    title: Mapped[str] = mapped_column(String(200), nullable=False)
    plan_scope: Mapped[str] = mapped_column(String(32), default="weekly", nullable=False)
    start_date: Mapped[date] = mapped_column(Date, nullable=False)
    end_date: Mapped[date] = mapped_column(Date, nullable=False)
    target_focus: Mapped[str | None] = mapped_column(Text, nullable=True)
    generation_source: Mapped[str] = mapped_column(
        String(32), default="ai", server_default="ai", nullable=False
    )
    is_customized: Mapped[bool] = mapped_column(
        Boolean, default=False, server_default=false(), nullable=False
    )
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utc_now, nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utc_now, onupdate=utc_now, nullable=False
    )

    student: Mapped["Student"] = relationship(back_populates="study_plans")
    tasks: Mapped[list["StudyTask"]] = relationship(
        back_populates="plan",
        cascade="all, delete-orphan",
        order_by="StudyTask.scheduled_date, StudyTask.id",
    )


class StudyTask(Base):
    """Individual study-plan activity trackable and editable by the student."""

    __tablename__ = "study_tasks"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    plan_id: Mapped[int] = mapped_column(
        ForeignKey("study_plans.id", ondelete="CASCADE"), index=True, nullable=False
    )
    student_id: Mapped[int] = mapped_column(
        ForeignKey("students.id", ondelete="CASCADE"), index=True, nullable=False
    )
    drive_id: Mapped[int | None] = mapped_column(
        ForeignKey("placement_drives.id", ondelete="SET NULL"), index=True, nullable=True
    )
    title: Mapped[str] = mapped_column(String(250), nullable=False)
    category: Mapped[str] = mapped_column(String(32), default="technical", nullable=False)
    scheduled_date: Mapped[date] = mapped_column(Date, index=True, nullable=False)
    estimated_minutes: Mapped[int] = mapped_column(Integer, default=45, nullable=False)
    status: Mapped[str] = mapped_column(String(32), default="pending", nullable=False)
    is_custom_edited: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    notes: Mapped[str | None] = mapped_column(Text, nullable=True)
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utc_now, onupdate=utc_now, nullable=False
    )

    plan: Mapped["StudyPlan"] = relationship(back_populates="tasks")


class PrepTopic(Base):
    """Topic-level preparation progress tracked privately per student."""

    __tablename__ = "prep_topics"
    __table_args__ = (
        UniqueConstraint(
            "student_id", "topic_name", "category", name="uq_prep_topics_student_topic_cat"
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    student_id: Mapped[int] = mapped_column(
        ForeignKey("students.id", ondelete="CASCADE"), index=True, nullable=False
    )
    topic_name: Mapped[str] = mapped_column(String(200), nullable=False)
    category: Mapped[str] = mapped_column(String(32), default="technical", nullable=False)
    status: Mapped[str] = mapped_column(String(32), default="not_started", nullable=False)
    confidence_rating: Mapped[int | None] = mapped_column(Integer, nullable=True)
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utc_now, onupdate=utc_now, nullable=False
    )

    student: Mapped["Student"] = relationship(back_populates="prep_topics")


class MockTest(Base):
    """Student-recorded mock test score for tracking improvement over time."""

    __tablename__ = "mock_tests"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    student_id: Mapped[int] = mapped_column(
        ForeignKey("students.id", ondelete="CASCADE"), index=True, nullable=False
    )
    test_name: Mapped[str] = mapped_column(String(200), nullable=False)
    category: Mapped[str] = mapped_column(String(32), default="aptitude", nullable=False)
    score: Mapped[float] = mapped_column(Float, nullable=False)
    max_score: Mapped[float] = mapped_column(Float, nullable=False)
    percentage: Mapped[float] = mapped_column(Float, nullable=False)
    taken_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utc_now, index=True, nullable=False
    )
    notes: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utc_now, nullable=False
    )

    student: Mapped["Student"] = relationship(back_populates="mock_tests")


class StudentDevice(Base):
    """Encrypted FCM push registration token bound to a student's browser/device."""

    __tablename__ = "student_devices"
    __table_args__ = (
        UniqueConstraint("student_id", "token_hash", name="uq_student_devices_student_token_hash"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    student_id: Mapped[int] = mapped_column(
        ForeignKey("students.id", ondelete="CASCADE"), index=True, nullable=False
    )
    encrypted_fcm_token: Mapped[str] = mapped_column(Text, nullable=False)
    token_hash: Mapped[str] = mapped_column(String(64), index=True, nullable=False)
    device_label: Mapped[str] = mapped_column(String(150), default="Browser", nullable=False)
    notifications_enabled: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    last_seen_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utc_now, nullable=False
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utc_now, nullable=False
    )

    student: Mapped["Student"] = relationship(back_populates="devices")


class NotificationPreference(Base):
    """Per-student notification opt-in preferences and eligibility profile fields."""

    __tablename__ = "notification_preferences"
    __table_args__ = (
        UniqueConstraint("student_id", name="uq_notification_preferences_student_id"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    student_id: Mapped[int] = mapped_column(
        ForeignKey("students.id", ondelete="CASCADE"), index=True, nullable=False
    )
    push_enabled: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    notify_new_drives: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    notify_schedule_updates: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    notify_study_reminders: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    student_cgpa: Mapped[float | None] = mapped_column(Float, nullable=True)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utc_now, onupdate=utc_now, nullable=False
    )

    student: Mapped["Student"] = relationship(back_populates="notification_preference")


class NotificationLog(Base):
    """Durable transactional outbox and idempotent dispatch log for push notifications."""

    __tablename__ = "notification_logs"
    __table_args__ = (
        UniqueConstraint("student_id", "dedup_key", name="uq_notification_logs_student_dedup"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    student_id: Mapped[int] = mapped_column(
        ForeignKey("students.id", ondelete="CASCADE"), index=True, nullable=False
    )
    drive_id: Mapped[int | None] = mapped_column(
        ForeignKey("placement_drives.id", ondelete="SET NULL"), nullable=True
    )
    change_log_id: Mapped[int | None] = mapped_column(
        ForeignKey("drive_change_logs.id", ondelete="SET NULL"), nullable=True
    )
    notification_type: Mapped[str] = mapped_column(String(32), nullable=False)
    dedup_key: Mapped[str] = mapped_column(String(128), nullable=False)
    target_path: Mapped[str] = mapped_column(
        String(120), default="/dashboard", server_default="/dashboard", nullable=False
    )
    title: Mapped[str] = mapped_column(String(200), nullable=False)
    body: Mapped[str] = mapped_column(String(500), nullable=False)
    sent_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    attempt_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    status: Mapped[str] = mapped_column(String(32), default="pending", nullable=False)
    last_error: Mapped[str | None] = mapped_column(String(300), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utc_now, nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utc_now, onupdate=utc_now, nullable=False
    )

    student: Mapped["Student"] = relationship(back_populates="notification_logs")
    deliveries: Mapped[list["NotificationDelivery"]] = relationship(
        back_populates="notification_log", cascade="all, delete-orphan"
    )


class NotificationDelivery(Base):
    """Per-device delivery status tracking for crash-safe partial retries."""

    __tablename__ = "notification_deliveries"
    __table_args__ = (
        UniqueConstraint(
            "notification_log_id", "device_id", name="uq_notification_deliveries_log_device"
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    notification_log_id: Mapped[int] = mapped_column(
        ForeignKey("notification_logs.id", ondelete="CASCADE"), index=True, nullable=False
    )
    student_id: Mapped[int] = mapped_column(
        ForeignKey("students.id", ondelete="CASCADE"), index=True, nullable=False
    )
    device_id: Mapped[int] = mapped_column(
        ForeignKey("student_devices.id", ondelete="CASCADE"), index=True, nullable=False
    )
    status: Mapped[str] = mapped_column(String(32), default="pending", nullable=False)
    provider_message_id: Mapped[str | None] = mapped_column(String(200), nullable=True)
    attempt_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    last_error: Mapped[str | None] = mapped_column(String(300), nullable=True)
    sent_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utc_now, onupdate=utc_now, nullable=False
    )

    notification_log: Mapped["NotificationLog"] = relationship(back_populates="deliveries")
    device: Mapped["StudentDevice"] = relationship()


class CalendarEvent(Base):
    """Maps a student's drive or study task to a synced Google Calendar event ID."""

    __tablename__ = "calendar_events"
    __table_args__ = (
        UniqueConstraint(
            "student_id", "entity_type", "entity_id", name="uq_calendar_events_student_entity"
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    student_id: Mapped[int] = mapped_column(
        ForeignKey("students.id", ondelete="CASCADE"), index=True, nullable=False
    )
    entity_type: Mapped[str] = mapped_column(String(32), nullable=False)
    entity_id: Mapped[int] = mapped_column(Integer, nullable=False)
    google_event_id: Mapped[str] = mapped_column(String(255), nullable=False)
    last_synced_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utc_now, onupdate=utc_now, nullable=False
    )

    student: Mapped["Student"] = relationship(back_populates="calendar_events")


class CalendarPreference(Base):
    """Per-student Google Calendar synchronization settings and timezone."""

    __tablename__ = "calendar_preferences"
    __table_args__ = (
        UniqueConstraint("student_id", name="uq_calendar_preferences_student_id"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    student_id: Mapped[int] = mapped_column(
        ForeignKey("students.id", ondelete="CASCADE"), index=True, nullable=False
    )
    sync_drives: Mapped[bool] = mapped_column(
        Boolean, default=True, server_default="1", nullable=False
    )
    sync_deadlines: Mapped[bool] = mapped_column(
        Boolean, default=True, server_default="1", nullable=False
    )
    sync_rounds: Mapped[bool] = mapped_column(
        Boolean, default=True, server_default="1", nullable=False
    )
    sync_study_tasks: Mapped[bool] = mapped_column(
        Boolean, default=True, server_default="1", nullable=False
    )
    sync_window_days: Mapped[int] = mapped_column(
        Integer, default=14, server_default="14", nullable=False
    )
    timezone: Mapped[str] = mapped_column(
        String(64), default="Asia/Kolkata", server_default="Asia/Kolkata", nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utc_now, onupdate=utc_now, nullable=False
    )

    student: Mapped["Student"] = relationship(back_populates="calendar_preference")
