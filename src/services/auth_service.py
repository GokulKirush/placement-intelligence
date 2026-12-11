"""Student registration, login, and password security services."""

from dataclasses import dataclass

from argon2 import PasswordHasher
from argon2.exceptions import VerifyMismatchError
from email_validator import EmailNotValidError, validate_email
from sqlalchemy.orm import Session

from src.db.models import Student
from src.db.repositories import StudentRepository


class AuthError(Exception):
    """Raised when registration or login fails."""


@dataclass(frozen=True)
class AuthenticatedStudent:
    """Safe student profile representation stored in session state."""

    id: int
    email: str
    full_name: str
    college_roll_no: str | None
    department: str | None
    graduation_year: int | None


_password_hasher = PasswordHasher()


def _normalize_email(email: str) -> str:
    try:
        info = validate_email(email.strip(), check_deliverability=False)
        return info.normalized.lower()
    except EmailNotValidError as exc:
        raise AuthError(f"Invalid email address: {exc}") from exc


def _validate_password(password: str) -> None:
    if not password or len(password) < 8:
        raise AuthError("Password must be at least 8 characters long.")
    if not any(ch.isalpha() for ch in password) or not any(ch.isdigit() for ch in password):
        raise AuthError("Password must include at least one letter and one number.")


def _to_authenticated(student: Student) -> AuthenticatedStudent:
    return AuthenticatedStudent(
        id=student.id,
        email=student.email,
        full_name=student.full_name,
        college_roll_no=student.college_roll_no,
        department=student.department,
        graduation_year=student.graduation_year,
    )


class AuthService:
    """Handles student registration, credential verification, and profile lookup."""

    @staticmethod
    def register_student(
        session: Session,
        *,
        email: str,
        full_name: str,
        password: str,
        college_roll_no: str | None = None,
        department: str | None = None,
        graduation_year: int | None = None,
    ) -> AuthenticatedStudent:
        normalized_email = _normalize_email(email)
        clean_name = full_name.strip()
        if len(clean_name) < 2:
            raise AuthError("Full name must be at least 2 characters.")
        _validate_password(password)

        if graduation_year is not None and (graduation_year < 2000 or graduation_year > 2100):
            raise AuthError("Graduation year must be between 2000 and 2100.")

        if StudentRepository.get_by_email(session, normalized_email):
            raise AuthError("An account with this email already exists.")

        password_hash = _password_hasher.hash(password)
        student = StudentRepository.create(
            session,
            email=normalized_email,
            full_name=clean_name,
            password_hash=password_hash,
            college_roll_no=college_roll_no,
            department=department,
            graduation_year=graduation_year,
        )
        return _to_authenticated(student)

    @staticmethod
    def authenticate(session: Session, *, email: str, password: str) -> AuthenticatedStudent:
        if not email or not password:
            raise AuthError("Email and password are required.")
        normalized_email = email.strip().lower()
        student = StudentRepository.get_by_email(session, normalized_email)
        if not student:
            raise AuthError("Invalid email or password.")

        try:
            _password_hasher.verify(student.password_hash, password)
        except VerifyMismatchError as exc:
            raise AuthError("Invalid email or password.") from exc

        if _password_hasher.check_needs_rehash(student.password_hash):
            student.password_hash = _password_hasher.hash(password)
            session.flush()

        return _to_authenticated(student)

    @staticmethod
    def get_profile(session: Session, student_id: int) -> AuthenticatedStudent | None:
        student = StudentRepository.get_by_id(session, student_id)
        return _to_authenticated(student) if student else None
