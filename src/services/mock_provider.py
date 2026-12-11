"""Mock email provider used when Gmail OAuth credentials are not configured."""

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

from src.schemas.email import EmailFetchResult, EmailMessageDTO
from src.services.email_provider import EmailProvider, EmailProviderError

DEFAULT_MOCK_FILE = Path("data/mock_emails/sample_inbox.json")


class MockEmailProvider(EmailProvider):
    """Loads realistic placement and non-placement email fixtures from JSON."""

    source_name = "mock"

    def __init__(self, fixture_path: Path | None = None) -> None:
        self._fixture_path = fixture_path or DEFAULT_MOCK_FILE

    def fetch_recent_messages(
        self,
        *,
        lookback_days: int = 30,
        max_results: int = 50,
        history_id: str | None = None,
    ) -> EmailFetchResult:
        if not self._fixture_path.exists():
            raise EmailProviderError(f"Mock email fixture file not found: {self._fixture_path}")

        try:
            raw_items = json.loads(self._fixture_path.read_text(encoding="utf-8"))
        except Exception as exc:
            raise EmailProviderError(f"Failed to parse mock email fixture: {exc}") from exc

        cutoff = datetime.now(UTC) - timedelta(days=lookback_days)
        messages: list[EmailMessageDTO] = []
        for item in raw_items:
            dto = EmailMessageDTO(
                message_id=item["message_id"],
                thread_id=item.get("thread_id"),
                sender=item["sender"],
                subject=item["subject"],
                received_at=item["received_at"],
                body_text=item["body_text"],
                source="mock",
                has_attachments=bool(item.get("has_attachments", False)),
            )
            if dto.received_at >= cutoff:
                messages.append(dto)

        messages.sort(key=lambda m: m.received_at)
        return EmailFetchResult(
            messages=messages[:max_results],
            new_history_id=history_id or "mock-history-1",
        )
