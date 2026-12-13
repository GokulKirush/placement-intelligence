"""Google Calendar OAuth 2.0 flow and v3 API transport with safe quota/error handling."""

import json
import time
from collections.abc import Callable
from datetime import UTC, timedelta
from typing import Any, Protocol

from google.auth.exceptions import RefreshError
from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import Flow
from googleapiclient.discovery import build
from googleapiclient.errors import HttpError
from sqlalchemy.orm import Session

from src.core.config import Settings
from src.core.crypto import CryptoError, TokenCipher, hash_oauth_state, sign_oauth_state
from src.core.logging import get_logger
from src.db.base import utc_now
from src.db.repositories import OAuthPendingFlowRepository, OAuthTokenRepository
from src.schemas.calendar import CalendarEventPayload
from src.services.sync_orchestrator import sanitize_error_message

logger = get_logger(__name__)

CALENDAR_PROVIDER = "google_calendar"
CALENDAR_SCOPES = [
    "https://www.googleapis.com/auth/calendar.events",
    "openid",
    "https://www.googleapis.com/auth/userinfo.email",
]
REQUIRED_CALENDAR_SCOPES = frozenset(CALENDAR_SCOPES)
_MAX_TRANSIENT_RETRIES = 2
_MAX_RETRY_WAIT_SECONDS = 5.0


class CalendarError(Exception):
    """Base error for Google Calendar OAuth, sync, date, and isolation failures."""


class CalendarAuthError(CalendarError):
    """Raised when Calendar OAuth credentials are missing, expired, or revoked."""


class CalendarQuotaError(CalendarError):
    """Raised when Google Calendar API rate limits or project quotas are exceeded."""


class CalendarNotFoundError(CalendarError):
    """Raised when a remote Google Calendar event returns HTTP 404 or 410."""


class CalendarClientProtocol(Protocol):
    """Transport abstraction for Google Calendar v3 event operations."""

    def find_event_by_entity_key(self, entity_key: str) -> str | None: ...

    def insert_event(self, payload: CalendarEventPayload) -> str: ...

    def update_event(self, google_event_id: str, payload: CalendarEventPayload) -> str: ...

    def delete_event(self, google_event_id: str) -> None: ...


def _client_config_from_settings(settings: Settings) -> dict[str, Any]:
    if not settings.is_gmail_configured:
        raise CalendarAuthError(
            "Google OAuth credentials are not configured. Set GOOGLE_CLIENT_ID and "
            "GOOGLE_CLIENT_SECRET in .env."
        )
    return {
        "web": {
            "client_id": settings.google_client_id,
            "client_secret": settings.google_client_secret,
            "auth_uri": "https://accounts.google.com/o/oauth2/auth",
            "token_uri": "https://oauth2.googleapis.com/token",
            "redirect_uris": [settings.google_redirect_uri],
        }
    }


def create_calendar_oauth_flow(
    settings: Settings,
    state: str | None = None,
    code_verifier: str | None = None,
) -> Flow:
    """Create a Google OAuth 2.0 Flow requesting minimal Calendar event scope."""
    flow = Flow.from_client_config(
        _client_config_from_settings(settings),
        scopes=CALENDAR_SCOPES,
        state=state,
        code_verifier=code_verifier,
    )
    flow.redirect_uri = settings.google_redirect_uri
    return flow


def start_calendar_oauth_authorization(
    session: Session,
    *,
    student_id: int,
    settings: Settings,
    cipher: TokenCipher,
    state_secret_key: str,
    ttl_seconds: int = 600,
) -> str:
    """Create a signed Calendar OAuth URL and persist an encrypted PKCE verifier."""
    OAuthPendingFlowRepository.prune_stale_for_student(
        session, student_id=student_id, provider=CALENDAR_PROVIDER
    )
    signed_state = sign_oauth_state(student_id, state_secret_key)
    flow = create_calendar_oauth_flow(settings, state=signed_state)
    auth_url, generated_state = flow.authorization_url(
        access_type="offline",
        prompt="consent",
    )
    if not flow.code_verifier:
        raise CalendarAuthError("PKCE code_verifier was not generated for Calendar OAuth.")

    OAuthPendingFlowRepository.create(
        session,
        student_id=student_id,
        provider=CALENDAR_PROVIDER,
        state_hash=hash_oauth_state(generated_state),
        encrypted_code_verifier=cipher.encrypt(flow.code_verifier),
        expires_at=utc_now() + timedelta(seconds=ttl_seconds),
    )
    return auth_url


def complete_calendar_oauth_callback(
    session: Session,
    *,
    student_id: int,
    code: str,
    state: str,
    expected_state: str,
    settings: Settings,
    cipher: TokenCipher,
) -> str:
    """Validate state + atomically claim single-use PKCE flow, then persist Calendar tokens."""
    if not code or not code.strip():
        raise CalendarAuthError("Missing Google Calendar authorization code.")
    if not state or not expected_state or state != expected_state:
        raise CalendarAuthError("Invalid OAuth state parameter (possible CSRF mismatch).")

    pending, claim_status = OAuthPendingFlowRepository.claim_for_student(
        session,
        student_id=student_id,
        state_hash=hash_oauth_state(state),
        expected_provider=CALENDAR_PROVIDER,
        commit_claim=True,
    )
    if claim_status == "already_consumed":
        raise CalendarAuthError(
            "OAuth state has already been used (replay attempt rejected)."
        )
    if claim_status == "missing" or not pending:
        raise CalendarAuthError(
            "Calendar OAuth session not found or does not match the authenticated student."
        )

    expires_at = pending.expires_at
    if expires_at.tzinfo is None:
        expires_at = expires_at.replace(tzinfo=UTC)
    if expires_at < utc_now():
        raise CalendarAuthError(
            "Calendar OAuth session expired. Please restart Google Calendar connection."
        )

    try:
        code_verifier = cipher.decrypt(pending.encrypted_code_verifier)
    except CryptoError as exc:
        raise CalendarAuthError("Missing or corrupted PKCE code verifier.") from exc
    if not code_verifier or not code_verifier.strip():
        raise CalendarAuthError("Missing PKCE code verifier.")

    flow = create_calendar_oauth_flow(settings, state=expected_state, code_verifier=code_verifier)
    returned_scopes: set[str] = set()
    try:
        flow.fetch_token(code=code, code_verifier=code_verifier)
    except Warning as scope_warn:
        returned_scopes = set(getattr(scope_warn, "new_scope", None) or ())
        token_data = getattr(scope_warn, "token", None)
        if not token_data or not REQUIRED_CALENDAR_SCOPES.issubset(returned_scopes):
            raise CalendarAuthError(
                "Google Calendar authorization did not grant all required Calendar scopes."
            ) from scope_warn
        # Preserve parsed OAuth token when Google returns superset scopes (e.g., prior Gmail grant)
        flow.oauth2session.token = token_data
    except Exception as exc:
        raise CalendarAuthError(
            f"Failed to exchange Calendar authorization code: {sanitize_error_message(exc)}"
        ) from exc

    creds = flow.credentials
    raw_scopes = (
        returned_scopes
        or getattr(creds, "granted_scopes", None)
        or creds.scopes
        or ()
    )
    if isinstance(raw_scopes, str):
        effective_scopes = set(raw_scopes.split())
    else:
        effective_scopes = set(raw_scopes)
    if not REQUIRED_CALENDAR_SCOPES.issubset(effective_scopes):
        raise CalendarAuthError(
            "Google Calendar authorization is missing required Calendar permissions."
        )
    connected_email: str | None = None
    try:
        oauth2_svc = build("oauth2", "v2", credentials=creds, cache_discovery=False)
        info = oauth2_svc.userinfo().get().execute()
        connected_email = info.get("email")
    except Exception:  # noqa: BLE001 - userinfo display email is optional if token succeeded
        connected_email = None

    expiry = creds.expiry
    if expiry and expiry.tzinfo is None:
        expiry = expiry.replace(tzinfo=UTC)

    OAuthTokenRepository.upsert(
        session,
        student_id=student_id,
        provider=CALENDAR_PROVIDER,
        connected_email=connected_email,
        encrypted_access_token=cipher.encrypt(creds.token),
        encrypted_refresh_token=cipher.encrypt(creds.refresh_token)
        if creds.refresh_token
        else None,
        token_expiry=expiry,
        scopes=" ".join(creds.scopes or CALENDAR_SCOPES),
    )
    session.flush()
    return connected_email or "connected"


def build_google_event_body(payload: CalendarEventPayload) -> dict[str, Any]:
    """Serialize a validated CalendarEventPayload into Google Calendar v3 event JSON."""
    if payload.is_all_day:
        if payload.all_day_date is None:
            raise CalendarError("All-day event requires all_day_date.")
        start_block: dict[str, str] = {"date": payload.all_day_date.isoformat()}
        end_block: dict[str, str] = {
            "date": (payload.all_day_date + timedelta(days=1)).isoformat()
        }
    else:
        if payload.start_dt is None or payload.end_dt is None:
            raise CalendarError("Timed event requires start_dt and end_dt.")
        start_block = {"dateTime": payload.start_dt.isoformat(), "timeZone": payload.timezone}
        end_block = {"dateTime": payload.end_dt.isoformat(), "timeZone": payload.timezone}

    return {
        "summary": payload.summary,
        "description": payload.description,
        "start": start_block,
        "end": end_block,
        "extendedProperties": {
            "private": {
                "app": "placement_intelligence",
                "entity_key": payload.entity_key,
            }
        },
    }


def _extract_http_error_info(exc: HttpError) -> tuple[int, str, float | None]:
    status = int(getattr(getattr(exc, "resp", None), "status", 0) or 0)
    reason = ""
    retry_after: float | None = None
    headers = getattr(exc, "resp", None)
    if headers is not None and hasattr(headers, "get"):
        raw_ra = headers.get("retry-after") or headers.get("Retry-After")
        if raw_ra is not None:
            try:
                retry_after = min(_MAX_RETRY_WAIT_SECONDS, max(0.2, float(raw_ra)))
            except ValueError:
                retry_after = None

    content = getattr(exc, "content", b"")
    if isinstance(content, bytes):
        try:
            parsed = json.loads(content.decode("utf-8"))
            err_obj = parsed.get("error", {})
            errors = err_obj.get("errors", [])
            if errors and isinstance(errors[0], dict):
                reason = str(errors[0].get("reason", ""))
            if not reason:
                reason = str(err_obj.get("status", ""))
        except (ValueError, UnicodeDecodeError):
            reason = ""
    return status, reason.lower(), retry_after


class GoogleCalendarClient:
    """Student-scoped Google Calendar API v3 client with automatic token refresh and retry."""

    def __init__(
        self,
        session: Session,
        *,
        student_id: int,
        settings: Settings,
        cipher: TokenCipher,
        sleep_fn: Callable[[float], None] = time.sleep,
    ) -> None:
        self._session = session
        self._student_id = student_id
        self._settings = settings
        self._cipher = cipher
        self._sleep = sleep_fn
        self._service: Any | None = None

    def _get_service(self) -> Any:
        if self._service is not None:
            return self._service

        record = OAuthTokenRepository.get_for_student(
            self._session, self._student_id, provider=CALENDAR_PROVIDER
        )
        if not record:
            raise CalendarAuthError("Google Calendar is not connected for this student.")

        access_token = self._cipher.decrypt(record.encrypted_access_token)
        refresh_token = (
            self._cipher.decrypt(record.encrypted_refresh_token)
            if record.encrypted_refresh_token
            else None
        )
        expiry = record.token_expiry
        if expiry and expiry.tzinfo is not None:
            expiry = expiry.astimezone(UTC).replace(tzinfo=None)

        creds = Credentials(
            token=access_token,
            refresh_token=refresh_token,
            token_uri="https://oauth2.googleapis.com/token",
            client_id=self._settings.google_client_id,
            client_secret=self._settings.google_client_secret,
            scopes=record.scopes.split(),
            expiry=expiry,
        )

        if not creds.valid:
            if not creds.refresh_token:
                raise CalendarAuthError(
                    "Calendar access token expired and no refresh token is stored. "
                    "Please reconnect Google Calendar."
                )
            try:
                creds.refresh(Request())
            except RefreshError as exc:
                raise CalendarAuthError(
                    "Google Calendar permission expired or was revoked. Please reconnect."
                ) from exc

            new_expiry = creds.expiry
            if new_expiry and new_expiry.tzinfo is None:
                new_expiry = new_expiry.replace(tzinfo=UTC)
            record.encrypted_access_token = self._cipher.encrypt(creds.token)
            record.token_expiry = new_expiry
            self._session.flush()

        self._service = build("calendar", "v3", credentials=creds, cache_discovery=False)
        return self._service

    def _execute_with_retry(self, fn: Callable[[Any], Any]) -> Any:
        svc = self._get_service()
        for attempt in range(_MAX_TRANSIENT_RETRIES + 1):
            try:
                return fn(svc)
            except RefreshError as exc:
                raise CalendarAuthError(
                    "Google Calendar access expired or was revoked. Please reconnect."
                ) from exc
            except HttpError as exc:
                status, reason, retry_after = _extract_http_error_info(exc)
                if status == 401 or (
                    status == 403
                    and reason
                    in ("insufficientpermissions", "accessnotconfigured", "forbidden")
                ):
                    raise CalendarAuthError(
                        "Google Calendar authorization rejected or API disabled in Google Cloud Console."
                    ) from exc
                if status in (404, 410):
                    raise CalendarNotFoundError("Google Calendar event not found or deleted.") from exc
                if status == 429 or (
                    status == 403 and ("rate" in reason or "quota" in reason)
                ):
                    if attempt < _MAX_TRANSIENT_RETRIES:
                        wait = (
                            retry_after
                            if retry_after is not None
                            else min(_MAX_RETRY_WAIT_SECONDS, 1.0 * (2**attempt))
                        )
                        self._sleep(wait)
                        continue
                    raise CalendarQuotaError(
                        f"Google Calendar API rate/quota limit reached ({status}): "
                        f"{sanitize_error_message(exc)}"
                    ) from exc
                if 500 <= status < 600:
                    if attempt < _MAX_TRANSIENT_RETRIES:
                        self._sleep(min(_MAX_RETRY_WAIT_SECONDS, 1.0 * (2**attempt)))
                        continue
                    raise CalendarError(
                        f"Google Calendar temporary server error ({status}): "
                        f"{sanitize_error_message(exc)}"
                    ) from exc
                raise CalendarError(
                    f"Google Calendar API error ({status}): {sanitize_error_message(exc)}"
                ) from exc
            except (OSError, TimeoutError) as exc:
                if attempt < _MAX_TRANSIENT_RETRIES:
                    self._sleep(min(_MAX_RETRY_WAIT_SECONDS, 1.0 * (2**attempt)))
                    continue
                raise CalendarError(
                    f"Network error contacting Google Calendar: {sanitize_error_message(exc)}"
                ) from exc
        raise CalendarError("Google Calendar operation failed after retries.")

    def find_event_by_entity_key(self, entity_key: str) -> str | None:
        resp = self._execute_with_retry(
            lambda svc: (
                svc.events()
                .list(
                    calendarId="primary",
                    privateExtendedProperty=f"entity_key={entity_key}",
                    maxResults=5,
                    singleEvents=False,
                )
                .execute()
            )
        )
        items = resp.get("items", []) if isinstance(resp, dict) else []
        for item in items:
            if item.get("status") != "cancelled" and item.get("id"):
                return str(item["id"])
        return None

    def insert_event(self, payload: CalendarEventPayload) -> str:
        body = build_google_event_body(payload)
        created = self._execute_with_retry(
            lambda svc: svc.events().insert(calendarId="primary", body=body).execute()
        )
        return str(created["id"])

    def update_event(self, google_event_id: str, payload: CalendarEventPayload) -> str:
        body = build_google_event_body(payload)
        updated = self._execute_with_retry(
            lambda svc: (
                svc.events()
                .patch(calendarId="primary", eventId=google_event_id, body=body)
                .execute()
            )
        )
        return str(updated["id"])

    def delete_event(self, google_event_id: str) -> None:
        try:
            self._execute_with_retry(
                lambda svc: (
                    svc.events().delete(calendarId="primary", eventId=google_event_id).execute()
                )
            )
        except CalendarNotFoundError:
            return
