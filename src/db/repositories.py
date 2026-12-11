"""Student-scoped repository helpers enforcing strict tenant isolation."""

from datetime import datetime
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session, selectinload

from src.db.base import utc_now
from src.db.models import (
    DriveChangeLog,
    DriveRound,
    IngestedEmail,
    OAuthPendingFlow,
    OAuthToken,
    PlacementDrive,
    Student,
    TrustedSender,
)


class StudentRepository:
    """Data access operations for Student accounts."""

    @staticmethod
    def get_by_id(session: Session, student_id: int) -> Student | None:
        return session.get(Student, student_id)

    @staticmethod
    def get_by_email(session: Session, email: str) -> Student | None:
        normalized = email.strip().lower()
        return session.scalar(select(Student).where(Student.email == normalized))

    @staticmethod
    def create(
        session: Session,
        *,
        email: str,
        full_name: str,
        password_hash: str,
        college_roll_no: str | None = None,
        department: str | None = None,
        graduation_year: int | None = None,
    ) -> Student:
        student = Student(
            email=email.strip().lower(),
            full_name=full_name.strip(),
            password_hash=password_hash,
            college_roll_no=college_roll_no.strip() if college_roll_no else None,
            department=department.strip() if department else None,
            graduation_year=graduation_year,
        )
        session.add(student)
        session.flush()
        return student


class OAuthTokenRepository:
    """Student-scoped data access for encrypted OAuth tokens."""

    @staticmethod
    def get_for_student(
        session: Session, student_id: int, provider: str = "google"
    ) -> OAuthToken | None:
        return session.scalar(
            select(OAuthToken).where(
                OAuthToken.student_id == student_id,
                OAuthToken.provider == provider,
            )
        )

    @staticmethod
    def upsert(
        session: Session,
        *,
        student_id: int,
        provider: str,
        connected_email: str | None,
        encrypted_access_token: str,
        encrypted_refresh_token: str | None,
        token_expiry: datetime | None,
        scopes: str,
    ) -> OAuthToken:
        existing = OAuthTokenRepository.get_for_student(session, student_id, provider)
        if existing:
            existing.connected_email = connected_email
            existing.encrypted_access_token = encrypted_access_token
            if encrypted_refresh_token:
                existing.encrypted_refresh_token = encrypted_refresh_token
            existing.token_expiry = token_expiry
            existing.scopes = scopes
            session.flush()
            return existing

        token = OAuthToken(
            student_id=student_id,
            provider=provider,
            connected_email=connected_email,
            encrypted_access_token=encrypted_access_token,
            encrypted_refresh_token=encrypted_refresh_token,
            token_expiry=token_expiry,
            scopes=scopes,
        )
        session.add(token)
        session.flush()
        return token

    @staticmethod
    def delete_for_student(session: Session, student_id: int, provider: str = "google") -> bool:
        existing = OAuthTokenRepository.get_for_student(session, student_id, provider)
        if not existing:
            return False
        session.delete(existing)
        session.flush()
        return True


class OAuthPendingFlowRepository:
    """Student-scoped data access for pending PKCE OAuth authorization transactions."""

    @staticmethod
    def create(
        session: Session,
        *,
        student_id: int,
        provider: str,
        state_hash: str,
        encrypted_code_verifier: str,
        expires_at: datetime,
    ) -> OAuthPendingFlow:
        pending = OAuthPendingFlow(
            student_id=student_id,
            provider=provider,
            state_hash=state_hash,
            encrypted_code_verifier=encrypted_code_verifier,
            expires_at=expires_at,
        )
        session.add(pending)
        session.flush()
        return pending

    @staticmethod
    def get_by_state_hash_for_student(
        session: Session,
        *,
        student_id: int,
        state_hash: str,
        provider: str = "google",
    ) -> OAuthPendingFlow | None:
        return session.scalar(
            select(OAuthPendingFlow).where(
                OAuthPendingFlow.student_id == student_id,
                OAuthPendingFlow.provider == provider,
                OAuthPendingFlow.state_hash == state_hash,
            )
        )

    @staticmethod
    def prune_stale_for_student(
        session: Session, *, student_id: int, provider: str = "google"
    ) -> int:
        now = utc_now()
        rows = list(
            session.scalars(
                select(OAuthPendingFlow).where(
                    OAuthPendingFlow.student_id == student_id,
                    OAuthPendingFlow.provider == provider,
                )
            ).all()
        )
        deleted = 0
        for row in rows:
            exp = row.expires_at
            if exp.tzinfo is None:
                from datetime import UTC

                exp = exp.replace(tzinfo=UTC)
            if row.consumed_at is not None or exp < now:
                session.delete(row)
                deleted += 1
        session.flush()
        return deleted


class TrustedSenderRepository:
    """Student-scoped data access for HOD and placement-cell sender rules."""

    @staticmethod
    def list_for_student(
        session: Session, student_id: int, active_only: bool = False
    ) -> list[TrustedSender]:
        stmt = select(TrustedSender).where(TrustedSender.student_id == student_id)
        if active_only:
            stmt = stmt.where(TrustedSender.is_active.is_(True))
        stmt = stmt.order_by(TrustedSender.role_type, TrustedSender.sender_email)
        return list(session.scalars(stmt).all())

    @staticmethod
    def get_for_student(
        session: Session, student_id: int, sender_id: int
    ) -> TrustedSender | None:
        return session.scalar(
            select(TrustedSender).where(
                TrustedSender.id == sender_id,
                TrustedSender.student_id == student_id,
            )
        )

    @staticmethod
    def get_by_email_for_student(
        session: Session, student_id: int, sender_email: str
    ) -> TrustedSender | None:
        return session.scalar(
            select(TrustedSender).where(
                TrustedSender.student_id == student_id,
                TrustedSender.sender_email == sender_email.strip().lower(),
            )
        )

    @staticmethod
    def create(
        session: Session,
        *,
        student_id: int,
        sender_email: str,
        sender_name: str | None,
        role_type: str,
    ) -> TrustedSender:
        sender = TrustedSender(
            student_id=student_id,
            sender_email=sender_email.strip().lower(),
            sender_name=sender_name.strip() if sender_name else None,
            role_type=role_type,
            is_active=True,
        )
        session.add(sender)
        session.flush()
        return sender

    @staticmethod
    def delete_for_student(session: Session, student_id: int, sender_id: int) -> bool:
        sender = TrustedSenderRepository.get_for_student(session, student_id, sender_id)
        if not sender:
            return False
        session.delete(sender)
        session.flush()
        return True


class IngestedEmailRepository:
    """Student-scoped data access for ingested emails."""

    @staticmethod
    def get_by_message_id(
        session: Session, student_id: int, gmail_message_id: str
    ) -> IngestedEmail | None:
        return session.scalar(
            select(IngestedEmail).where(
                IngestedEmail.student_id == student_id,
                IngestedEmail.gmail_message_id == gmail_message_id,
            )
        )

    @staticmethod
    def list_for_student(
        session: Session, student_id: int, limit: int = 100
    ) -> list[IngestedEmail]:
        return list(
            session.scalars(
                select(IngestedEmail)
                .where(IngestedEmail.student_id == student_id)
                .order_by(IngestedEmail.received_at.desc())
                .limit(limit)
            ).all()
        )

    @staticmethod
    def list_pending_for_student(
        session: Session,
        student_id: int,
        *,
        limit: int = 50,
    ) -> list[IngestedEmail]:
        return list(
            session.scalars(
                select(IngestedEmail)
                .where(
                    IngestedEmail.student_id == student_id,
                    IngestedEmail.classification_status == "pending",
                )
                .order_by(
                    IngestedEmail.is_trusted_sender.desc(),
                    IngestedEmail.received_at.asc(),
                )
                .limit(limit)
            ).all()
        )

    @staticmethod
    def list_retryable_by_ids_for_student(
        session: Session,
        student_id: int,
        email_ids: list[int],
        *,
        max_retries: int = 3,
    ) -> list[IngestedEmail]:
        if not email_ids:
            return []
        return list(
            session.scalars(
                select(IngestedEmail)
                .where(
                    IngestedEmail.student_id == student_id,
                    IngestedEmail.id.in_(email_ids),
                    IngestedEmail.classification_status == "error",
                    IngestedEmail.retry_count < max_retries,
                )
                .order_by(IngestedEmail.received_at.desc())
            ).all()
        )

    @staticmethod
    def list_retryable_errors_for_student(
        session: Session,
        student_id: int,
        *,
        max_retries: int = 3,
        limit: int = 50,
    ) -> list[IngestedEmail]:
        return list(
            session.scalars(
                select(IngestedEmail)
                .where(
                    IngestedEmail.student_id == student_id,
                    IngestedEmail.classification_status == "error",
                    IngestedEmail.retry_count < max_retries,
                )
                .order_by(IngestedEmail.received_at.desc())
                .limit(limit)
            ).all()
        )

    @staticmethod
    def count_retryable_errors_for_student(
        session: Session, student_id: int, *, max_retries: int = 3
    ) -> int:
        count = session.scalar(
            select(func.count())
            .select_from(IngestedEmail)
            .where(
                IngestedEmail.student_id == student_id,
                IngestedEmail.classification_status == "error",
                IngestedEmail.retry_count < max_retries,
            )
        )
        return int(count or 0)

    @staticmethod
    def create(
        session: Session,
        *,
        student_id: int,
        gmail_message_id: str,
        gmail_thread_id: str | None,
        sender_email: str,
        subject: str,
        received_at: datetime,
        cleaned_body: str,
        is_trusted_sender: bool,
        source: str,
        classification_status: str = "pending",
        classification_confidence: float | None = None,
        processed_at: datetime | None = None,
    ) -> IngestedEmail:
        record = IngestedEmail(
            student_id=student_id,
            gmail_message_id=gmail_message_id,
            gmail_thread_id=gmail_thread_id,
            sender_email=sender_email.strip().lower(),
            subject=subject[:500],
            received_at=received_at,
            cleaned_body=cleaned_body,
            is_trusted_sender=is_trusted_sender,
            source=source,
            classification_status=classification_status,
            classification_confidence=classification_confidence,
            processed_at=processed_at,
        )
        session.add(record)
        session.flush()
        return record


class PlacementDriveRepository:
    """Student-scoped data access for placement drives, rounds, and change logs."""

    @staticmethod
    def get_for_student(
        session: Session, student_id: int, drive_id: int
    ) -> PlacementDrive | None:
        return session.scalar(
            select(PlacementDrive)
            .options(
                selectinload(PlacementDrive.rounds),
                selectinload(PlacementDrive.change_logs),
                selectinload(PlacementDrive.source_email),
            )
            .where(
                PlacementDrive.id == drive_id,
                PlacementDrive.student_id == student_id,
            )
        )

    @staticmethod
    def list_for_student(
        session: Session,
        student_id: int,
        *,
        include_archived: bool = False,
        include_dismissed: bool = False,
    ) -> list[PlacementDrive]:
        stmt = (
            select(PlacementDrive)
            .options(
                selectinload(PlacementDrive.rounds),
                selectinload(PlacementDrive.change_logs),
                selectinload(PlacementDrive.source_email),
            )
            .where(PlacementDrive.student_id == student_id)
        )
        if not include_archived:
            stmt = stmt.where(PlacementDrive.is_archived.is_(False))
        if not include_dismissed:
            stmt = stmt.where(PlacementDrive.review_status != "dismissed")
        stmt = stmt.order_by(
            PlacementDrive.registration_deadline.asc().nullslast(),
            PlacementDrive.drive_date.asc().nullslast(),
            PlacementDrive.created_at.desc(),
        )
        return list(session.scalars(stmt).all())

    @staticmethod
    def list_active_for_dedup(session: Session, student_id: int) -> list[PlacementDrive]:
        return list(
            session.scalars(
                select(PlacementDrive)
                .options(
                    selectinload(PlacementDrive.rounds),
                    selectinload(PlacementDrive.source_email),
                )
                .where(
                    PlacementDrive.student_id == student_id,
                    PlacementDrive.review_status != "dismissed",
                )
            ).all()
        )

    @staticmethod
    def get_round_for_student(
        session: Session, student_id: int, round_id: int
    ) -> DriveRound | None:
        return session.scalar(
            select(DriveRound).where(
                DriveRound.id == round_id,
                DriveRound.student_id == student_id,
            )
        )

    @staticmethod
    def add_change_log(
        session: Session,
        *,
        drive_id: int,
        student_id: int,
        source_email_id: int | None,
        change_type: str,
        field_diffs: dict[str, Any],
        is_acknowledged: bool = False,
    ) -> DriveChangeLog:
        log = DriveChangeLog(
            drive_id=drive_id,
            student_id=student_id,
            source_email_id=source_email_id,
            change_type=change_type,
            field_diffs=field_diffs,
            is_acknowledged=is_acknowledged,
        )
        session.add(log)
        session.flush()
        return log
