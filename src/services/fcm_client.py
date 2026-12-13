"""Firebase Admin SDK FCM transport adapter and protocol."""

import threading
from pathlib import Path
from typing import Protocol

from firebase_admin import App, credentials, delete_app, get_app, initialize_app, messaging
from firebase_admin import exceptions as fb_exceptions

from src.core.logging import get_logger
from src.schemas.notifications import FCMMessagePayload, FCMSendResult
from src.services.sync_orchestrator import sanitize_error_message

logger = get_logger(__name__)
_FIREBASE_APP_PREFIX = "placement_fcm_"
_APP_LOCK = threading.Lock()


class FCMConfigurationError(Exception):
    """Raised when Firebase Admin SDK service account configuration is missing or invalid."""


class FCMClientProtocol(Protocol):
    """Abstraction allowing deterministic unit tests without calling live FCM."""

    def send_to_token(self, token: str, payload: FCMMessagePayload) -> FCMSendResult: ...


def _get_or_init_firebase_app(service_account_path: str) -> App:
    resolved = str(Path(service_account_path.strip()).resolve())
    path_obj = Path(resolved)
    if not service_account_path.strip() or not path_obj.is_file():
        raise FCMConfigurationError(
            "Firebase Admin service account JSON file is not configured or missing."
        )

    app_name = f"{_FIREBASE_APP_PREFIX}{abs(hash(resolved))}"
    with _APP_LOCK:
        try:
            return get_app(app_name)
        except ValueError:
            pass
        try:
            cred = credentials.Certificate(resolved)
            return initialize_app(cred, name=app_name)
        except Exception as exc:
            try:
                stale = get_app(app_name)
                delete_app(stale)
            except ValueError:
                pass
            raise FCMConfigurationError(
                f"Failed to load Firebase service account: {sanitize_error_message(exc)}"
            ) from exc


class FirebaseAdminClient:
    """Zero-cost Firebase Admin HTTP v1 transport (Spark plan compatible)."""

    def __init__(self, service_account_path: str) -> None:
        self._service_account_path = service_account_path.strip()

    def send_to_token(self, token: str, payload: FCMMessagePayload) -> FCMSendResult:
        """Send one WebPush FCM message cleanly, normalizing invalid tokens vs transient failures."""
        app = _get_or_init_firebase_app(self._service_account_path)

        fcm_options = (
            messaging.WebpushFCMOptions(link=payload.click_url)
            if payload.click_url.startswith("https://")
            else None
        )
        msg = messaging.Message(
            token=token,
            data={
                "title": payload.title,
                "body": payload.body,
                "tag": payload.tag,
                "target_path": payload.target_path,
                "click_url": payload.click_url,
                "notification_type": payload.notification_type,
            },
            webpush=messaging.WebpushConfig(
                headers={
                    "Urgency": "high",
                    "Topic": payload.collapse_topic,
                },
                notification=messaging.WebpushNotification(
                    title=payload.title,
                    body=payload.body,
                    tag=payload.tag,
                ),
                fcm_options=fcm_options,
            ),
        )
        try:
            message_id = messaging.send(msg, app=app)
            return FCMSendResult(outcome="sent", provider_message_id=str(message_id))
        except (messaging.UnregisteredError, messaging.SenderIdMismatchError) as exc:
            return FCMSendResult(
                outcome="invalid_token",
                error=sanitize_error_message(exc),
            )
        except fb_exceptions.InvalidArgumentError as exc:
            msg_lower = str(exc).lower()
            if "registration" in msg_lower or "token" in msg_lower:
                return FCMSendResult(outcome="invalid_token", error=sanitize_error_message(exc))
            return FCMSendResult(outcome="failed", error=sanitize_error_message(exc))
        except (
            messaging.QuotaExceededError,
            fb_exceptions.UnavailableError,
            fb_exceptions.DeadlineExceededError,
            fb_exceptions.ResourceExhaustedError,
            fb_exceptions.FirebaseError,
            OSError,
            TimeoutError,
        ) as exc:
            logger.warning("FCM transient send failure: %s", sanitize_error_message(exc))
            return FCMSendResult(outcome="failed", error=sanitize_error_message(exc))
        except Exception as exc:  # noqa: BLE001 - isolate unexpected SDK errors safely
            return FCMSendResult(outcome="failed", error=sanitize_error_message(exc))
