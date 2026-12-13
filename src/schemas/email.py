"""Data transfer objects for email fetching and sync orchestration."""

from datetime import datetime

from pydantic import BaseModel, Field


class EmailMessageDTO(BaseModel):
    """Normalized email representation produced by GmailProvider or MockEmailProvider."""

    message_id: str
    thread_id: str | None = None
    sender: str
    subject: str
    received_at: datetime
    body_text: str
    source: str = "gmail"
    has_attachments: bool = False


class EmailFetchResult(BaseModel):
    """Result returned by an EmailProvider fetch call."""

    messages: list[EmailMessageDTO] = Field(default_factory=list)
    new_history_id: str | None = None


class SyncSummaryDTO(BaseModel):
    """Summary metrics produced after running an inbox sync for a student."""

    source: str
    fetched_count: int = 0
    skipped_existing: int = 0
    deferred_pending: int = 0
    rule_filtered_ignored: int = 0
    retried_count: int = 0
    retried_succeeded: int = 0
    trusted_sender_count: int = 0
    classified_placement: int = 0
    classified_ignored: int = 0
    drives_created: int = 0
    drives_updated: int = 0
    outbox_queued_count: int = 0
    errors: list[str] = Field(default_factory=list)
