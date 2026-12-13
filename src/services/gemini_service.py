"""Gemini API classification and structured placement extraction service."""

import re
import time
from collections.abc import Callable
from datetime import UTC, datetime
from typing import TypeVar

from google import genai
from google.genai import types
from pydantic import BaseModel, ValidationError

from src.core.logging import get_logger
from src.schemas.email import EmailMessageDTO
from src.schemas.extraction import (
    EmailClassificationResult,
    ExtractedPlacementDrive,
    ExtractedRound,
)

logger = get_logger(__name__)

T = TypeVar("T", bound=BaseModel)


class AIExtractionError(Exception):
    """Raised when Gemini API calls or structured parsing fail."""


class QuotaExhaustedError(AIExtractionError):
    """Raised when Gemini returns HTTP 429 RESOURCE_EXHAUSTED."""

    def __init__(self, message: str, *, retry_after_seconds: float | None = None) -> None:
        super().__init__(message)
        self.retry_after_seconds = retry_after_seconds


def _is_rate_limit_error(exc: Exception) -> bool:
    code = getattr(exc, "code", None) or getattr(exc, "status_code", None)
    if code == 429:
        return True
    text = str(exc).upper()
    return "429" in text and ("RESOURCE_EXHAUSTED" in text or "RATE" in text or "QUOTA" in text)


def _is_non_retryable_client_error(exc: Exception) -> bool:
    code = getattr(exc, "code", None) or getattr(exc, "status_code", None)
    if code in (400, 401, 403, 404):
        return True
    text = str(exc).upper()
    return any(
        marker in text
        for marker in (
            "400 INVALID_ARGUMENT",
            "401 UNAUTHENTICATED",
            "403 PERMISSION_DENIED",
            "404 NOT_FOUND",
            "API_KEY_INVALID",
        )
    )


def extract_retry_after_seconds(exc: Exception) -> float | None:
    """Extract Retry-After or Google retryDelay seconds from an exception if present."""
    response = getattr(exc, "response", None)
    headers = getattr(response, "headers", None) if response is not None else None
    if headers:
        raw_header = headers.get("Retry-After") or headers.get("retry-after")
        if raw_header is not None:
            try:
                val = float(str(raw_header).strip())
                if val >= 0:
                    return val
            except ValueError:
                pass

    text = str(exc)
    patterns = (
        r"retryDelay['\"]?\s*:\s*['\"]?(\d+(?:\.\d+)?)s",
        r"retry in\s+(\d+(?:\.\d+)?)\s*s",
        r"Retry-After\s*:\s*(\d+(?:\.\d+)?)",
    )
    for pat in patterns:
        match = re.search(pat, text, flags=re.IGNORECASE)
        if match:
            return float(match.group(1))
    return None


class GeminiPlacementService:
    """Classifies non-trusted emails and extracts structured drive details using Gemini."""

    def __init__(
        self,
        *,
        api_key: str,
        model: str = "gemini-3.5-flash-lite",
        max_retries: int = 2,
        request_delay_seconds: float = 1.5,
        base_backoff_seconds: float = 2.0,
        max_backoff_seconds: float = 30.0,
        client: genai.Client | None = None,
        sleep_fn: Callable[[float], None] = time.sleep,
        clock_fn: Callable[[], float] = time.monotonic,
    ) -> None:
        if not client and (not api_key or not api_key.strip()):
            raise AIExtractionError("GEMINI_API_KEY is not configured.")
        self._client = client or genai.Client(api_key=api_key.strip())
        self._model = model
        self._max_retries = max_retries
        self._request_delay_seconds = max(0.0, request_delay_seconds)
        self._base_backoff_seconds = max(0.1, base_backoff_seconds)
        self._max_backoff_seconds = max(1.0, max_backoff_seconds)
        self._sleep = sleep_fn
        self._clock = clock_fn
        self._last_request_at: float | None = None

    @property
    def model_name(self) -> str:
        """Return configured Gemini model identifier."""
        return self._model

    def classify_email(self, email: EmailMessageDTO) -> EmailClassificationResult:
        """Determine whether an email from a non-trusted sender is a placement announcement."""
        prompt = (
            "You are classifying an email received by a college student.\n"
            "Determine if it is a placement drive announcement, off-campus/campus hiring notice, "
            "recruitment assessment invite, or schedule update for a job/internship drive.\n"
            "Ignore commercial bootcamps, course discounts, generic newsletters, or spam.\n\n"
            f"From: {email.sender}\n"
            f"Subject: {email.subject}\n"
            f"Received At (UTC): {email.received_at.isoformat()}\n"
            f"Body:\n{email.body_text[:6000]}"
        )
        return self.generate_structured(prompt, EmailClassificationResult)

    def extract_drive(self, email: EmailMessageDTO) -> ExtractedPlacementDrive:
        """Extract structured placement drive fields and selection rounds from an email."""
        prompt = (
            "Extract structured placement drive details from the email below.\n"
            "Rules:\n"
            "- Resolve any relative dates against the email's Received At (UTC) timestamp.\n"
            "- Use ISO 8601 UTC datetimes for drive_date, registration_deadline, and round "
            "scheduled_at when dates are present; otherwise null.\n"
            "- Set drive_date_is_date_only=true or deadline_is_date_only=true if the email gives "
            "only a calendar date without an explicit clock time.\n"
            "- Do not invent package or eligibility details not stated in the email.\n"
            "- Infer round_type from each round name: aptitude, coding, technical, hr, gd, other.\n"
            "- Set is_schedule_update=true if the email modifies dates/deadlines of a previous notice.\n\n"
            f"From: {email.sender}\n"
            f"Subject: {email.subject}\n"
            f"Received At (UTC): {email.received_at.isoformat()}\n"
            f"Body:\n{email.body_text[:10000]}"
        )
        return self.generate_structured(prompt, ExtractedPlacementDrive)

    def _respect_request_delay(self) -> None:
        if self._request_delay_seconds <= 0 or self._last_request_at is None:
            return
        elapsed = self._clock() - self._last_request_at
        remaining = self._request_delay_seconds - elapsed
        if remaining > 0:
            self._sleep(remaining)

    def generate_structured(self, prompt: str, schema_cls: type[T]) -> T:
        """Send a prompt to Gemini and validate the JSON response against schema_cls."""
        return self._generate_structured(prompt, schema_cls)

    def _generate_structured(self, prompt: str, schema_cls: type[T]) -> T:
        last_error: Exception | None = None
        for attempt in range(self._max_retries + 1):
            self._respect_request_delay()
            self._last_request_at = self._clock()
            try:
                response = self._client.models.generate_content(
                    model=self._model,
                    contents=prompt,
                    config=types.GenerateContentConfig(
                        temperature=0.1,
                        response_mime_type="application/json",
                        response_schema=schema_cls,
                    ),
                )
                raw_text = response.text or ""
                if not raw_text.strip():
                    raise AIExtractionError("Gemini returned an empty response.")
                return schema_cls.model_validate_json(raw_text)
            except (ValidationError, AIExtractionError) as exc:
                raise AIExtractionError(
                    f"Malformed structured output from Gemini: {exc}"
                ) from exc
            except Exception as exc:
                last_error = exc
                if _is_non_retryable_client_error(exc):
                    raise AIExtractionError(f"Gemini API request failed: {exc}") from exc

                if _is_rate_limit_error(exc):
                    retry_after = extract_retry_after_seconds(exc)
                    if retry_after is not None and retry_after > self._max_backoff_seconds:
                        raise QuotaExhaustedError(
                            f"Gemini rate/quota limit (429 RESOURCE_EXHAUSTED); "
                            f"retry after {retry_after:.0f}s.",
                            retry_after_seconds=retry_after,
                        ) from exc
                    if attempt < self._max_retries:
                        backoff = min(
                            self._max_backoff_seconds,
                            self._base_backoff_seconds * (2**attempt),
                        )
                        wait_time = max(backoff, retry_after or 0.0)
                        self._sleep(wait_time)
                        continue
                    raise QuotaExhaustedError(
                        f"Gemini API quota/rate limit reached (429 RESOURCE_EXHAUSTED): {exc}",
                        retry_after_seconds=retry_after,
                    ) from exc

                if attempt < self._max_retries:
                    backoff = min(
                        self._max_backoff_seconds,
                        self._base_backoff_seconds * (2**attempt),
                    )
                    self._sleep(backoff)
                    continue
                break
        raise AIExtractionError(f"Gemini API request failed: {last_error}") from last_error


class OfflineRuleExtractor:
    """Explicit offline heuristic extractor used ONLY in mock/demo mode without a Gemini key."""

    _PLACEMENT_KEYWORDS = (
        "campus drive",
        "placement",
        "recruitment",
        "hiring",
        "ctc",
        "lpa",
        "eligibility",
        "cgpa",
        "registration deadline",
        "selection rounds",
    )

    def classify_email(self, email: EmailMessageDTO) -> EmailClassificationResult:
        haystack = f"{email.subject}\n{email.body_text}".lower()
        if "off annual subscription" in haystack or "bootcamp" in haystack and "ctc" not in haystack:
            return EmailClassificationResult(
                is_placement=False,
                confidence=0.85,
                reason="Offline heuristic detected commercial promotional email.",
            )
        hits = sum(1 for kw in self._PLACEMENT_KEYWORDS if kw in haystack)
        is_placement = hits >= 2
        return EmailClassificationResult(
            is_placement=is_placement,
            confidence=0.75 if is_placement else 0.8,
            reason=f"Offline keyword heuristic matched {hits} placement terms.",
        )

    def extract_drive(self, email: EmailMessageDTO) -> ExtractedPlacementDrive:
        body = email.body_text
        subject = email.subject

        company = self._guess_company(subject, body)
        role = self._guess_role(subject, body)
        package = self._match_line(body, r"(?:Package\s*/\s*CTC|CTC|Compensation)\s*:\s*(.+)")
        eligibility = self._match_line(body, r"(?:Eligibility)\s*:\s*(.+)")
        deadline = self._parse_date_after(
            body, r"(?:Registration Deadline|Last Date to Apply|Apply by)\s*[:a-z ]*\s*(.+)"
        )
        drive_date = self._parse_date_after(
            body, r"(?:Campus Drive Date|Drive Schedule|Drive Date|Assessment Date|rescheduled to)\s*[:a-z ]*\s*(.+)"
        )
        if not deadline:
            deadline = self._parse_date_after(body, r"extended to\s+([^\n.]+)")
        if not drive_date:
            drive_date = self._parse_date_after(body, r"rescheduled to\s+([^\n.]+)")

        rounds = self._extract_rounds(body)
        is_update = "update" in subject.lower() or "rescheduled" in body.lower() or "extended" in body.lower()

        return ExtractedPlacementDrive(
            company_name=company,
            job_role=role,
            package_details=package,
            eligibility_criteria=eligibility,
            drive_date=drive_date,
            registration_deadline=deadline,
            job_description=self._match_jd(body),
            selection_rounds=rounds,
            is_schedule_update=is_update,
            confidence=0.65,
        )

    @staticmethod
    def _match_line(text: str, pattern: str) -> str | None:
        m = re.search(pattern, text, flags=re.IGNORECASE)
        return m.group(1).strip().rstrip(".") if m else None

    @staticmethod
    def _guess_company(subject: str, body: str) -> str:
        patterns = [
            r"Drive:\s*([A-Za-z0-9 &.\-]+?)\s*(?:-|–|$)",
            r"Schedule Change for\s+([A-Za-z0-9 &.\-]+?)\s*(?:Drive|$)",
            r"Reminder:\s*([A-Za-z0-9 &.\-]+?)\s+Software",
            r"Notice:\s*([A-Za-z0-9 &.\-]+?)\s+(?:Analyst|Campus|Drive)",
            r"Invitation:\s*([A-Za-z0-9 &.\-]+?)\s+Early",
            r"^([A-Za-z0-9 &.\-]+?)\s+is (?:visiting|hiring|excited)",
        ]
        for target in (subject, body):
            for pat in patterns:
                m = re.search(pat, target, flags=re.MULTILINE)
                if m:
                    return m.group(1).strip()
        return "Unknown Company"

    @staticmethod
    def _guess_role(subject: str, body: str) -> str:
        patterns = [
            r"recruiting\s+([A-Za-z0-9 &/()\-]+?)\.",
            r"role of\s+([A-Za-z0-9 &/()\-]+?)\.",
            r"for our\s+([A-Za-z0-9 &/()\-]+?)\s+role",
            r"for the\s+([A-Za-z0-9 &/()\-]+?)\s*\(([^)]+)\)",
            r"-\s*([A-Za-z0-9 &/]+?)(?:\s*\(|$)",
        ]
        for target in (body, subject):
            for pat in patterns:
                m = re.search(pat, target, flags=re.IGNORECASE)
                if m:
                    return m.group(1).strip()
        if "Software Engineer" in body or "Software Engineer" in subject:
            return "Software Engineer"
        return "Graduate Trainee / Engineer"

    @staticmethod
    def _parse_date_after(text: str, pattern: str) -> datetime | None:
        m = re.search(pattern, text, flags=re.IGNORECASE)
        if not m:
            return None
        snippet = m.group(1).strip()
        iso_match = re.search(r"(\d{4}-\d{2}-\d{2})(?:\s+(\d{2}:\d{2}))?", snippet)
        if iso_match:
            date_str = iso_match.group(1)
            time_str = iso_match.group(2) or "09:00"
            return datetime.strptime(f"{date_str} {time_str}", "%Y-%m-%d %H:%M").replace(
                tzinfo=UTC
            )
        month_match = re.search(
            r"([A-Za-z]+\s+\d{1,2},\s+\d{4})(?:\s+at\s+(\d{1,2}:\d{2}\s*[AP]M))?",
            snippet,
            flags=re.IGNORECASE,
        )
        if month_match:
            date_part = month_match.group(1)
            time_part = month_match.group(2)
            if time_part:
                return datetime.strptime(
                    f"{date_part} {time_part.upper()}", "%B %d, %Y %I:%M %p"
                ).replace(tzinfo=UTC)
            return datetime.strptime(date_part, "%B %d, %Y").replace(tzinfo=UTC)
        return None

    @staticmethod
    def _match_jd(body: str) -> str | None:
        m = re.search(
            r"(?:Job Description|Role Summary)\s*:\s*(.+?)(?:\n\s*\n|Selection|Rounds|$)",
            body,
            flags=re.IGNORECASE | re.DOTALL,
        )
        return " ".join(m.group(1).split()) if m else None

    @staticmethod
    def _extract_rounds(body: str) -> list[ExtractedRound]:
        rounds: list[ExtractedRound] = []
        for idx, match in enumerate(
            re.finditer(r"^\s*(?:\d+\.|-|Round\s*\d+:)\s*(.+)$", body, flags=re.MULTILINE),
            start=1,
        ):
            name = match.group(1).strip()
            if any(k in name.lower() for k in ("deadline", "drive date", "extended", "rescheduled")):
                continue
            low = name.lower()
            if "aptitude" in low or "quant" in low:
                rtype = "aptitude"
            elif "coding" in low or "dsa" in low:
                rtype = "coding"
            elif "hr" in low:
                rtype = "hr"
            elif "gd" in low or "group discussion" in low:
                rtype = "gd"
            elif "technical" in low or "case study" in low or "system" in low:
                rtype = "technical"
            else:
                rtype = "other"
            rounds.append(ExtractedRound(round_order=len(rounds) + 1, round_name=name[:150], round_type=rtype))
        return rounds
