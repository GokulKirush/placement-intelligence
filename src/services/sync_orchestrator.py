"""Coordinates email fetching, rule pre-filtering, batched AI extraction, and selective retries."""

import re
from datetime import UTC, datetime
from typing import Protocol

from sqlalchemy.orm import Session

from src.core.logging import get_logger
from src.db.base import utc_now
from src.db.models import IngestedEmail
from src.db.repositories import IngestedEmailRepository, OAuthTokenRepository
from src.schemas.email import EmailMessageDTO, SyncSummaryDTO
from src.schemas.extraction import EmailClassificationResult, ExtractedPlacementDrive
from src.services.dedup_service import DedupService
from src.services.email_provider import EmailProvider, EmailProviderError
from src.services.gemini_service import QuotaExhaustedError
from src.services.sender_service import SenderService

logger = get_logger(__name__)

DEFAULT_BATCH_SIZE = 5
MAX_EMAIL_RETRIES = 3
MAX_CONSECUTIVE_AI_FAILURES = 3

_SECRET_PATTERNS = (
    re.compile(r"AIza[0-9A-Za-z\-_]{10,}"),
    re.compile(r"ya29\.[0-9A-Za-z\-_]{10,}"),
    re.compile(r"Bearer\s+[0-9A-Za-z\-_.]{10,}", flags=re.IGNORECASE),
    re.compile(r"(api[_-]?key|token|secret)\s*[=:]\s*['\"]?[^\s'\";,]+", flags=re.IGNORECASE),
)

_PLACEMENT_KEEP_KEYWORDS = (
    "placement",
    "campus drive",
    "off-campus",
    "off campus",
    "recruitment",
    "hiring",
    "ctc",
    "lpa",
    "stipend",
    "internship",
    "eligibility",
    "cgpa",
    "registration deadline",
    "selection rounds",
    "shortlist",
    "interview",
    "assessment",
    "job role",
    "software engineer",
    "careers",
)

_UNRELATED_PATTERNS = (
    re.compile(r"\b(one[- ]time password|otp|verification code|2fa|login alert)\b", re.IGNORECASE),
    re.compile(
        r"\b(upi|debited|credited|account statement|transaction alert|card ending)\b",
        re.IGNORECASE,
    ),
    re.compile(
        r"\b(order confirmed|shipped|out for delivery|delivery partner|invoice #)\b",
        re.IGNORECASE,
    ),
    re.compile(
        r"\b(unsubscribe|annual subscription|promo code|% off|flash sale|bootcamp)\b",
        re.IGNORECASE,
    ),
)


def _utc_dt(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        return dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


def sanitize_error_message(exc: Exception, *, max_length: int = 280) -> str:
    """Produce a concise, secret-free error summary safe for persistence and UI display."""
    raw = f"{type(exc).__name__}: {exc}"
    for pattern in _SECRET_PATTERNS:
        raw = pattern.sub("[REDACTED]", raw)
    collapsed = " ".join(raw.split())
    if len(collapsed) > max_length:
        return collapsed[: max_length - 3] + "..."
    return collapsed


def is_obviously_unrelated_email(subject: str, body_text: str) -> bool:
    """Return True when rule-based filtering confidently identifies non-placement noise."""
    haystack = f"{subject}\n{body_text[:2500]}".lower()
    if "no college placement affiliation" in haystack:
        return True
    if any(kw in haystack for kw in _PLACEMENT_KEEP_KEYWORDS):
        return False
    return any(pat.search(haystack) for pat in _UNRELATED_PATTERNS)


class PlacementExtractorProtocol(Protocol):
    """Contract implemented by GeminiPlacementService and OfflineRuleExtractor."""

    def classify_email(self, email: EmailMessageDTO) -> EmailClassificationResult: ...

    def extract_drive(self, email: EmailMessageDTO) -> ExtractedPlacementDrive: ...


class SyncOrchestrator:
    """Runs batched inbox syncs and selective manual retries for a single student."""

    def __init__(
        self,
        *,
        provider: EmailProvider | None,
        extractor: PlacementExtractorProtocol,
    ) -> None:
        self._provider = provider
        self._extractor = extractor

    def sync_student_inbox(
        self,
        session: Session,
        *,
        student_id: int,
        lookback_days: int = 30,
        max_results: int = 50,
        batch_size: int = DEFAULT_BATCH_SIZE,
        retry_failed: bool = False,
        max_retries: int = MAX_EMAIL_RETRIES,
    ) -> SyncSummaryDTO:
        if self._provider is None:
            raise EmailProviderError("No email provider configured for inbox sync.")

        summary = SyncSummaryDTO(source=self._provider.source_name)

        try:
            fetch_result = self._provider.fetch_recent_messages(
                lookback_days=lookback_days,
                max_results=max_results,
            )
        except EmailProviderError as exc:
            summary.errors.append(sanitize_error_message(exc))
            return summary

        summary.fetched_count = len(fetch_result.messages)

        # Ingest newly discovered emails as 'pending' (skipping already-ingested IDs)
        for msg in fetch_result.messages:
            if IngestedEmailRepository.get_by_message_id(session, student_id, msg.message_id):
                summary.skipped_existing += 1
                continue
            is_trusted = SenderService.is_trusted_sender(
                session, student_id=student_id, raw_sender=msg.sender
            )
            email_record = IngestedEmailRepository.create(
                session,
                student_id=student_id,
                gmail_message_id=msg.message_id,
                gmail_thread_id=msg.thread_id,
                sender_email=msg.sender,
                subject=msg.subject,
                received_at=_utc_dt(msg.received_at),
                cleaned_body=msg.body_text,
                is_trusted_sender=is_trusted,
                source=msg.source,
                classification_status="pending",
            )
            if not is_trusted and is_obviously_unrelated_email(msg.subject, msg.body_text):
                email_record.classification_status = "ignored"
                email_record.classification_confidence = 0.95
                email_record.last_error = None
                email_record.processed_at = utc_now()
                summary.rule_filtered_ignored += 1
                summary.classified_ignored += 1

        session.flush()

        # Process only up to `batch_size` pending emails per sync (trusted senders first)
        pending_batch = IngestedEmailRepository.list_pending_for_student(
            session, student_id, limit=max(1, batch_size)
        )
        all_pending_count = len(
            IngestedEmailRepository.list_pending_for_student(session, student_id, limit=1000)
        )
        summary.deferred_pending = max(0, all_pending_count - len(pending_batch))

        quota_hit, consecutive_failures = self._process_batch(
            session,
            student_id=student_id,
            records=pending_batch,
            summary=summary,
            is_retry=False,
        )

        # Automatic bulk retry is disabled by default; only runs if explicitly requested
        if retry_failed and not quota_hit and consecutive_failures < MAX_CONSECUTIVE_AI_FAILURES:
            self._retry_failed_records(
                session,
                student_id=student_id,
                summary=summary,
                email_ids=None,
                batch_size=batch_size,
                max_retries=max_retries,
            )

        if self._provider.source_name == "gmail":
            token_record = OAuthTokenRepository.get_for_student(
                session, student_id, provider="google"
            )
            if token_record:
                if fetch_result.new_history_id:
                    token_record.last_history_id = fetch_result.new_history_id
                token_record.last_synced_at = utc_now()

        session.flush()
        return summary

    def retry_failed_emails(
        self,
        session: Session,
        *,
        student_id: int,
        email_ids: list[int] | None = None,
        batch_size: int = DEFAULT_BATCH_SIZE,
        max_retries: int = MAX_EMAIL_RETRIES,
    ) -> SyncSummaryDTO:
        """Manually reprocess selected (or up to batch_size) errored emails for one student."""
        source = self._provider.source_name if self._provider else "retry"
        summary = SyncSummaryDTO(source=source)
        self._retry_failed_records(
            session,
            student_id=student_id,
            summary=summary,
            email_ids=email_ids,
            batch_size=batch_size,
            max_retries=max_retries,
        )
        session.flush()
        return summary

    def _retry_failed_records(
        self,
        session: Session,
        *,
        student_id: int,
        summary: SyncSummaryDTO,
        email_ids: list[int] | None,
        batch_size: int,
        max_retries: int,
    ) -> None:
        capped_limit = max(1, batch_size)
        if email_ids is not None:
            retry_records = IngestedEmailRepository.list_retryable_by_ids_for_student(
                session, student_id, email_ids, max_retries=max_retries
            )[:capped_limit]
        else:
            retry_records = IngestedEmailRepository.list_retryable_errors_for_student(
                session, student_id, max_retries=max_retries, limit=capped_limit
            )

        if not retry_records:
            return

        for rec in retry_records:
            rec.is_trusted_sender = SenderService.is_trusted_sender(
                session, student_id=student_id, raw_sender=rec.sender_email
            )

        retry_records.sort(
            key=lambda rec: (not rec.is_trusted_sender, _utc_dt(rec.received_at))
        )

        self._process_batch(
            session,
            student_id=student_id,
            records=retry_records,
            summary=summary,
            is_retry=True,
        )

    def _process_batch(
        self,
        session: Session,
        *,
        student_id: int,
        records: list[IngestedEmail],
        summary: SyncSummaryDTO,
        is_retry: bool,
    ) -> tuple[bool, int]:
        quota_hit = False
        consecutive_failures = 0

        for rec in records:
            if rec.classification_status in ("placement", "ignored"):
                continue

            if not rec.is_trusted_sender and is_obviously_unrelated_email(
                rec.subject, rec.cleaned_body
            ):
                rec.classification_status = "ignored"
                rec.classification_confidence = 0.95
                rec.last_error = None
                rec.processed_at = utc_now()
                summary.rule_filtered_ignored += 1
                summary.classified_ignored += 1
                if is_retry:
                    summary.retried_count += 1
                    summary.retried_succeeded += 1
                continue

            if consecutive_failures >= MAX_CONSECUTIVE_AI_FAILURES:
                summary.errors.append(
                    "Paused remaining AI processing after 3 consecutive failures."
                )
                break

            if is_retry:
                summary.retried_count += 1

            dto = EmailMessageDTO(
                message_id=rec.gmail_message_id,
                thread_id=rec.gmail_thread_id,
                sender=rec.sender_email,
                subject=rec.subject,
                received_at=_utc_dt(rec.received_at),
                body_text=rec.cleaned_body,
                source=rec.source,
                has_attachments=False,
            )

            outcome = self._process_email_record(
                session,
                student_id=student_id,
                email_record=rec,
                msg=dto,
                summary=summary,
                is_retry=is_retry,
            )
            if outcome == "ok":
                consecutive_failures = 0
                if is_retry:
                    summary.retried_succeeded += 1
            elif outcome == "quota":
                quota_hit = True
                break
            else:
                consecutive_failures += 1

        return quota_hit, consecutive_failures

    def _process_email_record(
        self,
        session: Session,
        *,
        student_id: int,
        email_record: IngestedEmail,
        msg: EmailMessageDTO,
        summary: SyncSummaryDTO,
        is_retry: bool,
    ) -> str:
        try:
            if email_record.is_trusted_sender:
                summary.trusted_sender_count += 1
                email_record.classification_status = "placement"
                email_record.classification_confidence = 1.0
            else:
                classification = self._extractor.classify_email(msg)
                email_record.classification_confidence = classification.confidence
                if not classification.is_placement:
                    email_record.classification_status = "ignored"
                    email_record.last_error = None
                    email_record.processed_at = utc_now()
                    summary.classified_ignored += 1
                    return "ok"
                email_record.classification_status = "placement"
                summary.classified_placement += 1

            extracted = self._extractor.extract_drive(msg)
            email_record.last_error = None
            email_record.processed_at = utc_now()

            from src.services.notification_service import NotificationService

            drive, action, change_log = DedupService.upsert_drive_with_change_info(
                session,
                student_id=student_id,
                email_record=email_record,
                extracted=extracted,
            )
            if action == "created":
                summary.drives_created += 1
                _, created_outbox = NotificationService.enqueue_new_drive(
                    session, student_id=student_id, drive=drive
                )
                if created_outbox:
                    summary.outbox_queued_count += 1
            else:
                summary.drives_updated += 1
                if change_log is not None and change_log.change_type == "schedule_update":
                    _, created_outbox = NotificationService.enqueue_schedule_update(
                        session,
                        student_id=student_id,
                        drive=drive,
                        change_log=change_log,
                    )
                    if created_outbox:
                        summary.outbox_queued_count += 1
            return "ok"
        except QuotaExhaustedError as exc:
            sanitized = sanitize_error_message(exc)
            logger.warning(
                "Quota limit while %s email id=%s: %s",
                "retrying" if is_retry else "processing",
                email_record.id,
                sanitized,
            )
            # Keep quota-limited email retryable without consuming retry_count
            email_record.classification_status = "error"
            email_record.last_error = sanitized
            email_record.processed_at = utc_now()
            if sanitized not in summary.errors:
                summary.errors.append(sanitized)
            return "quota"
        except Exception as exc:  # noqa: BLE001 - isolate per-email extraction failures
            sanitized = sanitize_error_message(exc)
            logger.warning(
                "Failed %s email id=%s: %s",
                "retrying" if is_retry else "processing",
                email_record.id,
                sanitized,
            )
            email_record.classification_status = "error"
            email_record.retry_count += 1
            email_record.last_error = sanitized
            email_record.processed_at = utc_now()
            if sanitized not in summary.errors:
                summary.errors.append(sanitized)
            return "error"
