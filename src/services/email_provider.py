"""Abstract email provider interface and MIME/HTML parsing helpers."""

import base64
import re
from abc import ABC, abstractmethod
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from typing import Any

from bs4 import BeautifulSoup

from src.schemas.email import EmailFetchResult

MAX_CLEAN_BODY_CHARS = 15000


class EmailProviderError(Exception):
    """Raised when fetching emails or authenticating with a provider fails."""


def html_to_clean_text(html_content: str) -> str:
    """Strip scripts/styles and convert HTML email bodies into clean readable text."""
    if not html_content:
        return ""
    soup = BeautifulSoup(html_content, "html.parser")
    for tag in soup(["script", "style", "noscript", "head"]):
        tag.decompose()
    text = soup.get_text(separator="\n")
    lines = [line.strip() for line in text.splitlines()]
    collapsed = "\n".join(line for line in lines if line)
    return collapsed[:MAX_CLEAN_BODY_CHARS]


def parse_email_datetime(raw_date: str | None, internal_ms: str | int | None = None) -> datetime:
    """Parse RFC 2822 Date header or Gmail internalDate into UTC datetime."""
    if raw_date:
        try:
            dt = parsedate_to_datetime(raw_date)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=UTC)
            return dt.astimezone(UTC)
        except (TypeError, ValueError):
            pass

    if internal_ms is not None:
        try:
            ts_seconds = int(internal_ms) / 1000.0
            return datetime.fromtimestamp(ts_seconds, tz=UTC)
        except (TypeError, ValueError):
            pass

    return datetime.now(UTC)


def _decode_base64_url(data: str | None) -> str:
    if not data:
        return ""
    padding = "=" * (-len(data) % 4)
    raw = base64.urlsafe_b64decode(data + padding)
    return raw.decode("utf-8", errors="replace")


def extract_body_from_gmail_payload(payload: dict[str, Any]) -> tuple[str, bool]:
    """Recursively extract clean text and attachment flag from a Gmail message payload."""
    plain_parts: list[str] = []
    html_parts: list[str] = []
    has_attachments = False

    def _walk(part: dict[str, Any]) -> None:
        nonlocal has_attachments
        mime_type = (part.get("mimeType") or "").lower()
        filename = part.get("filename") or ""
        body = part.get("body") or {}

        if filename and body.get("attachmentId"):
            has_attachments = True

        data = body.get("data")
        if data:
            decoded = _decode_base64_url(data)
            if mime_type == "text/plain":
                plain_parts.append(decoded)
            elif mime_type == "text/html":
                html_parts.append(decoded)

        for sub in part.get("parts") or []:
            _walk(sub)

    _walk(payload)

    if plain_parts:
        combined = "\n".join(plain_parts)
        cleaned = re.sub(r"\n{3,}", "\n\n", combined).strip()
        return cleaned[:MAX_CLEAN_BODY_CHARS], has_attachments

    if html_parts:
        return html_to_clean_text("\n".join(html_parts)), has_attachments

    return "", has_attachments


class EmailProvider(ABC):
    """Contract implemented by GmailProvider and MockEmailProvider."""

    source_name: str = "unknown"

    @abstractmethod
    def fetch_recent_messages(
        self,
        *,
        lookback_days: int = 30,
        max_results: int = 50,
        history_id: str | None = None,
    ) -> EmailFetchResult:
        """Fetch recent or incremental emails for ingestion."""
