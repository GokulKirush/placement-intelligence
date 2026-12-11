"""Service for managing student-configured HOD and placement-cell senders."""

from email.utils import parseaddr

from email_validator import EmailNotValidError, validate_email
from sqlalchemy.orm import Session

from src.db.models import SENDER_ROLES, TrustedSender
from src.db.repositories import TrustedSenderRepository


class SenderValidationError(Exception):
    """Raised when trusted sender input is invalid or duplicated."""


def extract_email_address(raw_sender: str) -> str:
    """Extract and lowercase the email address from a raw From header or string."""
    _, addr = parseaddr(raw_sender or "")
    candidate = addr or (raw_sender or "")
    return candidate.strip().lower()


class SenderService:
    """Student-scoped management and matching for trusted placement senders."""

    @staticmethod
    def list_senders(
        session: Session, student_id: int, *, active_only: bool = False
    ) -> list[TrustedSender]:
        return TrustedSenderRepository.list_for_student(
            session, student_id, active_only=active_only
        )

    @staticmethod
    def add_sender(
        session: Session,
        *,
        student_id: int,
        sender_email: str,
        sender_name: str | None = None,
        role_type: str = "placement_cell",
    ) -> TrustedSender:
        if role_type not in SENDER_ROLES:
            raise SenderValidationError(
                f"Invalid role type '{role_type}'. Choose from: {', '.join(SENDER_ROLES)}."
            )

        extracted = extract_email_address(sender_email)
        try:
            normalized = validate_email(extracted, check_deliverability=False).normalized.lower()
        except EmailNotValidError as exc:
            raise SenderValidationError(f"Invalid sender email address: {exc}") from exc

        if TrustedSenderRepository.get_by_email_for_student(session, student_id, normalized):
            raise SenderValidationError(
                f"'{normalized}' is already in your trusted sender list."
            )

        return TrustedSenderRepository.create(
            session,
            student_id=student_id,
            sender_email=normalized,
            sender_name=sender_name,
            role_type=role_type,
        )

    @staticmethod
    def set_sender_active(
        session: Session, *, student_id: int, sender_id: int, is_active: bool
    ) -> TrustedSender:
        sender = TrustedSenderRepository.get_for_student(session, student_id, sender_id)
        if not sender:
            raise SenderValidationError("Trusted sender not found.")
        sender.is_active = is_active
        session.flush()
        return sender

    @staticmethod
    def remove_sender(session: Session, *, student_id: int, sender_id: int) -> bool:
        deleted = TrustedSenderRepository.delete_for_student(session, student_id, sender_id)
        if not deleted:
            raise SenderValidationError("Trusted sender not found.")
        return True

    @staticmethod
    def is_trusted_sender(session: Session, *, student_id: int, raw_sender: str) -> bool:
        """Return True if raw_sender matches an active trusted sender for this student."""
        sender_addr = extract_email_address(raw_sender)
        if not sender_addr:
            return False
        active_senders = TrustedSenderRepository.list_for_student(
            session, student_id, active_only=True
        )
        return any(s.sender_email == sender_addr for s in active_senders)
