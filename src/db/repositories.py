"""Student-scoped repository helpers enforcing strict tenant isolation."""

from datetime import date, datetime
from typing import Any

from sqlalchemy import func, select, update
from sqlalchemy.orm import Session, selectinload

from src.db.base import utc_now
from src.db.models import (
    AIRecommendation,
    CalendarEvent,
    CalendarPreference,
    DriveChangeLog,
    DriveRound,
    IngestedEmail,
    MockTest,
    NotificationDelivery,
    NotificationLog,
    NotificationPreference,
    OAuthPendingFlow,
    OAuthToken,
    PlacementDrive,
    PrepTopic,
    Student,
    StudentDevice,
    StudyPlan,
    StudyTask,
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
    def get_by_state_hash_any_provider(
        session: Session,
        *,
        student_id: int,
        state_hash: str,
    ) -> OAuthPendingFlow | None:
        return session.scalar(
            select(OAuthPendingFlow).where(
                OAuthPendingFlow.student_id == student_id,
                OAuthPendingFlow.state_hash == state_hash,
            )
        )

    @staticmethod
    def claim_for_student(
        session: Session,
        *,
        student_id: int,
        state_hash: str,
        expected_provider: str | None = None,
        commit_claim: bool = True,
    ) -> tuple[OAuthPendingFlow | None, str]:
        """Atomically claim a single-use OAuth pending flow before code exchange.

        Returns `(flow, failure_reason)` where `flow` is populated iff claimed cleanly.
        Never un-consumes a claimed row.
        """
        now = utc_now()
        where_clauses = [
            OAuthPendingFlow.student_id == student_id,
            OAuthPendingFlow.state_hash == state_hash,
            OAuthPendingFlow.consumed_at.is_(None),
        ]
        if expected_provider is not None:
            where_clauses.append(OAuthPendingFlow.provider == expected_provider)

        stmt = (
            update(OAuthPendingFlow)
            .where(*where_clauses)
            .values(consumed_at=now)
            .execution_options(synchronize_session="fetch")
        )
        res = session.execute(stmt)
        if res.rowcount != 1:
            existing = (
                OAuthPendingFlowRepository.get_by_state_hash_for_student(
                    session,
                    student_id=student_id,
                    state_hash=state_hash,
                    provider=expected_provider,
                )
                if expected_provider is not None
                else OAuthPendingFlowRepository.get_by_state_hash_any_provider(
                    session, student_id=student_id, state_hash=state_hash
                )
            )
            if not existing:
                return None, "missing"
            return None, "already_consumed"

        if commit_claim:
            session.commit()
        else:
            session.flush()

        claimed = OAuthPendingFlowRepository.get_by_state_hash_any_provider(
            session, student_id=student_id, state_hash=state_hash
        )
        return claimed, "ok"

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


class AIRecommendationRepository:
    """Student-scoped cache storage for AI-generated preparation recommendations."""

    @staticmethod
    def get_latest_for_student(
        session: Session, student_id: int, *, snapshot_hash: str | None = None
    ) -> AIRecommendation | None:
        stmt = select(AIRecommendation).where(AIRecommendation.student_id == student_id)
        if snapshot_hash:
            stmt = stmt.where(AIRecommendation.input_snapshot_hash == snapshot_hash)
        stmt = stmt.order_by(AIRecommendation.created_at.desc()).limit(1)
        return session.scalar(stmt)

    @staticmethod
    def create(
        session: Session,
        *,
        student_id: int,
        input_snapshot_hash: str,
        payload_json: dict[str, Any],
        model_used: str,
    ) -> AIRecommendation:
        rec = AIRecommendation(
            student_id=student_id,
            input_snapshot_hash=input_snapshot_hash,
            payload_json=payload_json,
            model_used=model_used,
        )
        session.add(rec)
        session.flush()
        return rec


class StudyPlanRepository:
    """Student-scoped data access for study plans and tasks."""

    @staticmethod
    def list_plans_for_student(
        session: Session, student_id: int, *, active_only: bool = False
    ) -> list[StudyPlan]:
        stmt = (
            select(StudyPlan)
            .options(selectinload(StudyPlan.tasks))
            .where(StudyPlan.student_id == student_id)
        )
        if active_only:
            stmt = stmt.where(StudyPlan.is_active.is_(True))
        stmt = stmt.order_by(StudyPlan.created_at.desc()).execution_options(
            populate_existing=True
        )
        return list(session.scalars(stmt).all())

    @staticmethod
    def get_plan_for_student(
        session: Session, student_id: int, plan_id: int
    ) -> StudyPlan | None:
        return session.scalar(
            select(StudyPlan)
            .options(selectinload(StudyPlan.tasks))
            .where(StudyPlan.id == plan_id, StudyPlan.student_id == student_id)
            .execution_options(populate_existing=True)
        )

    @staticmethod
    def get_task_for_student(
        session: Session, student_id: int, task_id: int
    ) -> StudyTask | None:
        return session.scalar(
            select(StudyTask).where(
                StudyTask.id == task_id,
                StudyTask.student_id == student_id,
            )
        )

    @staticmethod
    def create_plan(
        session: Session,
        *,
        student_id: int,
        title: str,
        plan_scope: str,
        start_date: date,
        end_date: date,
        target_focus: str | None,
        generation_source: str,
        is_customized: bool,
    ) -> StudyPlan:
        plan = StudyPlan(
            student_id=student_id,
            title=title.strip(),
            plan_scope=plan_scope,
            start_date=start_date,
            end_date=end_date,
            target_focus=target_focus.strip() if target_focus else None,
            generation_source=generation_source,
            is_customized=is_customized,
            is_active=True,
        )
        session.add(plan)
        session.flush()
        return plan

    @staticmethod
    def add_task(
        session: Session,
        *,
        plan_id: int,
        student_id: int,
        drive_id: int | None,
        title: str,
        category: str,
        scheduled_date: date,
        estimated_minutes: int,
        is_custom_edited: bool,
        notes: str | None = None,
    ) -> StudyTask:
        task = StudyTask(
            plan_id=plan_id,
            student_id=student_id,
            drive_id=drive_id,
            title=title.strip(),
            category=category,
            scheduled_date=scheduled_date,
            estimated_minutes=estimated_minutes,
            status="pending",
            is_custom_edited=is_custom_edited,
            notes=notes.strip() if notes else None,
        )
        session.add(task)
        session.flush()
        return task

    @staticmethod
    def list_due_pending_tasks_for_student(
        session: Session, student_id: int, *, on_or_before: date
    ) -> list[StudyTask]:
        return list(
            session.scalars(
                select(StudyTask)
                .where(
                    StudyTask.student_id == student_id,
                    StudyTask.status == "pending",
                    StudyTask.scheduled_date <= on_or_before,
                )
                .order_by(StudyTask.scheduled_date.asc(), StudyTask.id.asc())
            ).all()
        )


class PrepProgressRepository:
    """Student-scoped data access for preparation topics and mock tests."""

    @staticmethod
    def list_topics_for_student(session: Session, student_id: int) -> list[PrepTopic]:
        return list(
            session.scalars(
                select(PrepTopic)
                .where(PrepTopic.student_id == student_id)
                .order_by(PrepTopic.category, PrepTopic.topic_name)
            ).all()
        )

    @staticmethod
    def get_topic_for_student(
        session: Session, student_id: int, topic_id: int
    ) -> PrepTopic | None:
        return session.scalar(
            select(PrepTopic).where(
                PrepTopic.id == topic_id,
                PrepTopic.student_id == student_id,
            )
        )

    @staticmethod
    def get_topic_by_name_category(
        session: Session,
        student_id: int,
        *,
        topic_name: str,
        category: str,
    ) -> PrepTopic | None:
        return session.scalar(
            select(PrepTopic).where(
                PrepTopic.student_id == student_id,
                PrepTopic.category == category,
                func.lower(PrepTopic.topic_name) == topic_name.strip().lower(),
            )
        )

    @staticmethod
    def create_topic(
        session: Session,
        *,
        student_id: int,
        topic_name: str,
        category: str,
        status: str,
        confidence_rating: int | None,
        completed_at: datetime | None,
    ) -> PrepTopic:
        topic = PrepTopic(
            student_id=student_id,
            topic_name=topic_name.strip(),
            category=category,
            status=status,
            confidence_rating=confidence_rating,
            completed_at=completed_at,
        )
        session.add(topic)
        session.flush()
        return topic

    @staticmethod
    def delete_topic(session: Session, topic: PrepTopic) -> None:
        session.delete(topic)
        session.flush()

    @staticmethod
    def list_mock_tests_for_student(session: Session, student_id: int) -> list[MockTest]:
        return list(
            session.scalars(
                select(MockTest)
                .where(MockTest.student_id == student_id)
                .order_by(MockTest.taken_at.asc(), MockTest.id.asc())
            ).all()
        )

    @staticmethod
    def get_mock_test_for_student(
        session: Session, student_id: int, mock_test_id: int
    ) -> MockTest | None:
        return session.scalar(
            select(MockTest).where(
                MockTest.id == mock_test_id,
                MockTest.student_id == student_id,
            )
        )

    @staticmethod
    def create_mock_test(
        session: Session,
        *,
        student_id: int,
        test_name: str,
        category: str,
        score: float,
        max_score: float,
        percentage: float,
        taken_at: datetime,
        notes: str | None = None,
    ) -> MockTest:
        mock_test = MockTest(
            student_id=student_id,
            test_name=test_name.strip(),
            category=category,
            score=score,
            max_score=max_score,
            percentage=percentage,
            taken_at=taken_at,
            notes=notes.strip() if notes else None,
        )
        session.add(mock_test)
        session.flush()
        return mock_test

    @staticmethod
    def delete_mock_test(session: Session, mock_test: MockTest) -> None:
        session.delete(mock_test)
        session.flush()


class NotificationRepository:
    """Student-scoped data access for FCM devices, preferences, and notification logs."""

    @staticmethod
    def get_or_create_preferences(
        session: Session, student_id: int
    ) -> NotificationPreference:
        pref = session.scalar(
            select(NotificationPreference).where(
                NotificationPreference.student_id == student_id
            )
        )
        if pref:
            return pref
        pref = NotificationPreference(student_id=student_id)
        session.add(pref)
        session.flush()
        return pref

    @staticmethod
    def list_devices_for_student(
        session: Session, student_id: int, *, active_only: bool = False
    ) -> list[StudentDevice]:
        stmt = select(StudentDevice).where(StudentDevice.student_id == student_id)
        if active_only:
            stmt = stmt.where(
                StudentDevice.is_active.is_(True),
                StudentDevice.notifications_enabled.is_(True),
            )
        stmt = stmt.order_by(StudentDevice.last_seen_at.desc())
        return list(session.scalars(stmt).all())

    @staticmethod
    def get_device_by_hash(
        session: Session, student_id: int, token_hash: str
    ) -> StudentDevice | None:
        return session.scalar(
            select(StudentDevice).where(
                StudentDevice.student_id == student_id,
                StudentDevice.token_hash == token_hash,
            )
        )

    @staticmethod
    def get_device_for_student(
        session: Session, student_id: int, device_id: int
    ) -> StudentDevice | None:
        return session.scalar(
            select(StudentDevice).where(
                StudentDevice.id == device_id,
                StudentDevice.student_id == student_id,
            )
        )

    @staticmethod
    def get_log_by_dedup_key(
        session: Session, student_id: int, dedup_key: str
    ) -> NotificationLog | None:
        return session.scalar(
            select(NotificationLog).where(
                NotificationLog.student_id == student_id,
                NotificationLog.dedup_key == dedup_key,
            )
        )

    @staticmethod
    def upsert_device(
        session: Session,
        *,
        student_id: int,
        token_hash: str,
        encrypted_fcm_token: str,
        device_label: str,
        seen_at: datetime,
    ) -> StudentDevice:
        existing = NotificationRepository.get_device_by_hash(session, student_id, token_hash)
        if existing:
            existing.encrypted_fcm_token = encrypted_fcm_token
            existing.device_label = device_label.strip() or existing.device_label
            existing.is_active = True
            existing.notifications_enabled = True
            existing.last_seen_at = seen_at
            session.flush()
            return existing
        device = StudentDevice(
            student_id=student_id,
            token_hash=token_hash,
            encrypted_fcm_token=encrypted_fcm_token,
            device_label=device_label.strip() or "Browser",
            notifications_enabled=True,
            is_active=True,
            last_seen_at=seen_at,
        )
        session.add(device)
        session.flush()
        return device

    @staticmethod
    def delete_device(session: Session, device: StudentDevice) -> None:
        session.delete(device)
        session.flush()

    @staticmethod
    def enqueue_log(
        session: Session,
        *,
        student_id: int,
        notification_type: str,
        dedup_key: str,
        title: str,
        body: str,
        target_path: str = "/dashboard",
        drive_id: int | None = None,
        change_log_id: int | None = None,
    ) -> tuple[NotificationLog, bool]:
        existing = NotificationRepository.get_log_by_dedup_key(session, student_id, dedup_key)
        if existing:
            return existing, False
        log = NotificationLog(
            student_id=student_id,
            notification_type=notification_type,
            dedup_key=dedup_key,
            title=title[:200],
            body=body[:500],
            target_path=target_path[:120],
            drive_id=drive_id,
            change_log_id=change_log_id,
            sent_count=0,
            attempt_count=0,
            status="pending",
        )
        session.add(log)
        session.flush()
        return log, True

    @staticmethod
    def get_log_for_student(
        session: Session, student_id: int, log_id: int
    ) -> NotificationLog | None:
        return session.scalar(
            select(NotificationLog)
            .options(selectinload(NotificationLog.deliveries))
            .where(
                NotificationLog.id == log_id,
                NotificationLog.student_id == student_id,
            )
            .execution_options(populate_existing=True)
        )

    @staticmethod
    def list_pending_outbox_logs(
        session: Session,
        student_id: int,
        *,
        include_retryable: bool = False,
        max_attempts: int = 5,
    ) -> list[NotificationLog]:
        allowed = ("pending", "partial", "failed") if include_retryable else ("pending",)
        stmt = (
            select(NotificationLog)
            .options(selectinload(NotificationLog.deliveries))
            .where(
                NotificationLog.student_id == student_id,
                NotificationLog.status.in_(allowed),
                NotificationLog.attempt_count < max_attempts,
            )
            .order_by(NotificationLog.created_at.asc(), NotificationLog.id.asc())
            .execution_options(populate_existing=True)
        )
        return list(session.scalars(stmt).all())

    @staticmethod
    def list_logs_for_student(
        session: Session, student_id: int, *, limit: int = 50
    ) -> list[NotificationLog]:
        return list(
            session.scalars(
                select(NotificationLog)
                .options(selectinload(NotificationLog.deliveries))
                .where(NotificationLog.student_id == student_id)
                .order_by(NotificationLog.created_at.desc(), NotificationLog.id.desc())
                .limit(limit)
                .execution_options(populate_existing=True)
            ).all()
        )

    @staticmethod
    def get_or_create_delivery(
        session: Session,
        *,
        notification_log_id: int,
        student_id: int,
        device_id: int,
    ) -> NotificationDelivery:
        existing = session.scalar(
            select(NotificationDelivery).where(
                NotificationDelivery.notification_log_id == notification_log_id,
                NotificationDelivery.device_id == device_id,
            )
        )
        if existing:
            return existing
        delivery = NotificationDelivery(
            notification_log_id=notification_log_id,
            student_id=student_id,
            device_id=device_id,
            status="pending",
            attempt_count=0,
        )
        session.add(delivery)
        session.flush()
        return delivery

    @staticmethod
    def list_deliveries_for_log(
        session: Session, notification_log_id: int
    ) -> list[NotificationDelivery]:
        return list(
            session.scalars(
                select(NotificationDelivery)
                .where(NotificationDelivery.notification_log_id == notification_log_id)
                .order_by(NotificationDelivery.id.asc())
                .execution_options(populate_existing=True)
            ).all()
        )


class CalendarEventRepository:
    """Student-scoped mapping between placement entities and Google Calendar events."""

    @staticmethod
    def get_mapping(
        session: Session,
        *,
        student_id: int,
        entity_type: str,
        entity_id: int,
    ) -> CalendarEvent | None:
        return session.scalar(
            select(CalendarEvent).where(
                CalendarEvent.student_id == student_id,
                CalendarEvent.entity_type == entity_type,
                CalendarEvent.entity_id == entity_id,
            )
        )

    @staticmethod
    def list_for_student(session: Session, student_id: int) -> list[CalendarEvent]:
        return list(
            session.scalars(
                select(CalendarEvent)
                .where(CalendarEvent.student_id == student_id)
                .order_by(CalendarEvent.entity_type, CalendarEvent.entity_id)
            ).all()
        )

    @staticmethod
    def get_by_id_for_student(
        session: Session, *, student_id: int, mapping_id: int
    ) -> CalendarEvent | None:
        return session.scalar(
            select(CalendarEvent).where(
                CalendarEvent.id == mapping_id,
                CalendarEvent.student_id == student_id,
            )
        )

    @staticmethod
    def upsert_mapping(
        session: Session,
        *,
        student_id: int,
        entity_type: str,
        entity_id: int,
        google_event_id: str,
        last_synced_hash: str,
    ) -> CalendarEvent:
        existing = CalendarEventRepository.get_mapping(
            session,
            student_id=student_id,
            entity_type=entity_type,
            entity_id=entity_id,
        )
        if existing:
            existing.google_event_id = google_event_id
            existing.last_synced_hash = last_synced_hash
            session.flush()
            return existing
        mapping = CalendarEvent(
            student_id=student_id,
            entity_type=entity_type,
            entity_id=entity_id,
            google_event_id=google_event_id,
            last_synced_hash=last_synced_hash,
        )
        session.add(mapping)
        session.flush()
        return mapping

    @staticmethod
    def delete_mapping(session: Session, mapping: CalendarEvent) -> None:
        session.delete(mapping)
        session.flush()


class CalendarPreferenceRepository:
    """Student-scoped persistence for Google Calendar synchronization settings."""

    @staticmethod
    def get_or_create_for_student(
        session: Session, student_id: int, *, default_timezone: str = "Asia/Kolkata"
    ) -> CalendarPreference:
        pref = session.scalar(
            select(CalendarPreference).where(CalendarPreference.student_id == student_id)
        )
        if pref:
            return pref
        pref = CalendarPreference(student_id=student_id, timezone=default_timezone)
        session.add(pref)
        session.flush()
        return pref
