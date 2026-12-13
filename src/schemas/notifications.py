"""Pydantic DTOs for Milestone 2.5 FCM push notifications and outbox tracking."""

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, Field


class FCMMessagePayload(BaseModel):
    """Notification payload sent to a single FCM WebPush registration token."""

    title: str = Field(min_length=1, max_length=200)
    body: str = Field(min_length=1, max_length=500)
    tag: str = Field(min_length=1, max_length=128)
    collapse_topic: str = Field(min_length=1, max_length=32)
    target_path: str = "/dashboard"
    click_url: str = "http://localhost:8501/dashboard"
    notification_type: str = "new_drive"


class FCMSendResult(BaseModel):
    """Normalized outcome of sending a message to one FCM device token."""

    outcome: Literal["sent", "invalid_token", "failed"]
    provider_message_id: str | None = None
    error: str | None = None


class DeviceViewDTO(BaseModel):
    """Detached-safe device view (never exposes encrypted or plaintext FCM tokens)."""

    id: int
    device_label: str
    masked_token_id: str
    notifications_enabled: bool
    is_active: bool
    last_seen_at: datetime
    created_at: datetime


class NotificationDeliveryDTO(BaseModel):
    """Per-device delivery tracking summary."""

    device_id: int
    status: str
    attempt_count: int
    last_error: str | None = None
    sent_at: datetime | None = None


class NotificationLogDTO(BaseModel):
    """Detached-safe notification outbox entry."""

    id: int
    notification_type: str
    dedup_key: str
    target_path: str
    title: str
    body: str
    status: str
    sent_count: int
    attempt_count: int
    last_error: str | None = None
    created_at: datetime
    updated_at: datetime
    deliveries: list[NotificationDeliveryDTO] = Field(default_factory=list)


class OutboxFlushSummary(BaseModel):
    """Aggregate outcome from flushing pending/retryable outbox notifications."""

    processed_logs: int = 0
    sent_logs: int = 0
    partial_logs: int = 0
    failed_logs: int = 0
    skipped_logs: int = 0
    pending_unconfigured: int = 0
    deactivated_devices: int = 0
