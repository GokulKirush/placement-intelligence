"""ORM models for Phase 1 Core Placement Management System."""

from datetime import datetime
from typing import Any

from sqlalchemy import (
    JSON,
    Boolean,
    DateTime,
    Float,
    ForeignKey,
    Integer,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from src.db.base import Base, utc_now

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
        DateTime(timezone=True), index=True, nullable=True
    )
    registration_deadline: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), index=True, nullable=True
    )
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
    scheduled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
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
