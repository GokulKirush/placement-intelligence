"""Gmail OAuth 2.0 integration and read-only email fetching provider."""

from datetime import UTC, datetime, timedelta
from typing import Any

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
from src.schemas.email import EmailFetchResult, EmailMessageDTO
from src.services.email_provider import (
    EmailProvider,
    EmailProviderError,
    extract_body_from_gmail_payload,
    parse_email_datetime,
)

logger = get_logger(__name__)

GMAIL_SCOPES = [
    "https://www.googleapis.com/auth/gmail.readonly",
    "openid",
    "https://www.googleapis.com/auth/userinfo.email",
]


def _client_config_from_settings(settings: Settings) -> dict[str, Any]:
    if not settings.is_gmail_configured:
        raise EmailProviderError(
            "Gmail OAuth credentials are not configured. Set GOOGLE_CLIENT_ID and "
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


def create_oauth_flow(
    settings: Settings,
    state: str | None = None,
    code_verifier: str | None = None,
) -> Flow:
    """Create a configured Google OAuth 2.0 web Flow with minimal read-only scopes."""
    flow = Flow.from_client_config(
        _client_config_from_settings(settings),
        scopes=GMAIL_SCOPES,
        state=state,
        code_verifier=code_verifier,
    )
    flow.redirect_uri = settings.google_redirect_uri
    return flow


def build_authorization_url(
    settings: Settings, *, state: str | None = None
) -> tuple[str, str]:
    """Generate the Google consent URL and its CSRF state token."""
    flow = create_oauth_flow(settings, state=state)
    auth_url, generated_state = flow.authorization_url(
        access_type="offline",
        include_granted_scopes="true",
        prompt="consent",
    )
    return auth_url, generated_state


def start_oauth_authorization(
    session: Session,
    *,
    student_id: int,
    settings: Settings,
    cipher: TokenCipher,
    state_secret_key: str,
    ttl_seconds: int = 600,
) -> str:
    """Create a signed OAuth state, generate PKCE auth URL, and persist encrypted verifier."""
    OAuthPendingFlowRepository.prune_stale_for_student(
        session, student_id=student_id, provider="google"
    )
    signed_state = sign_oauth_state(student_id, state_secret_key)
    flow = create_oauth_flow(settings, state=signed_state)
    auth_url, generated_state = flow.authorization_url(
        access_type="offline",
        include_granted_scopes="true",
        prompt="consent",
    )
    if not flow.code_verifier:
        raise EmailProviderError("PKCE code_verifier was not generated for OAuth flow.")

    OAuthPendingFlowRepository.create(
        session,
        student_id=student_id,
        provider="google",
        state_hash=hash_oauth_state(generated_state),
        encrypted_code_verifier=cipher.encrypt(flow.code_verifier),
        expires_at=utc_now() + timedelta(seconds=ttl_seconds),
    )
    return auth_url


def complete_oauth_callback(
    session: Session,
    *,
    student_id: int,
    code: str,
    state: str,
    expected_state: str,
    settings: Settings,
    cipher: TokenCipher,
) -> str:
    """Validate state + atomically claim single-use PKCE verifier, then exchange code for tokens."""
    if not code or not code.strip():
        raise EmailProviderError("Missing OAuth authorization code.")
    if not state or not expected_state or state != expected_state:
        raise EmailProviderError("Invalid OAuth state parameter (possible CSRF mismatch).")

    pending, claim_status = OAuthPendingFlowRepository.claim_for_student(
        session,
        student_id=student_id,
        state_hash=hash_oauth_state(state),
        expected_provider="google",
        commit_claim=True,
    )
    if claim_status == "already_consumed":
        raise EmailProviderError(
            "OAuth state has already been used (replay attempt rejected)."
        )
    if claim_status == "missing" or not pending:
        raise EmailProviderError(
            "OAuth PKCE session not found or does not match the authenticated student."
        )
    expires_at = pending.expires_at
    if expires_at.tzinfo is None:
        expires_at = expires_at.replace(tzinfo=UTC)
    if expires_at < utc_now():
        raise EmailProviderError("OAuth session expired. Please restart Gmail connection.")

    try:
        code_verifier = cipher.decrypt(pending.encrypted_code_verifier)
    except CryptoError as exc:
        raise EmailProviderError("Missing or corrupted PKCE code verifier.") from exc
    if not code_verifier or not code_verifier.strip():
        raise EmailProviderError("Missing PKCE code verifier.")

    flow = create_oauth_flow(settings, state=expected_state, code_verifier=code_verifier)
    try:
        flow.fetch_token(code=code, code_verifier=code_verifier)
    except Exception as exc:
        raise EmailProviderError(f"Failed to exchange OAuth authorization code: {exc}") from exc

    creds = flow.credentials
    service = build("gmail", "v1", credentials=creds, cache_discovery=False)
    profile = service.users().getProfile(userId="me").execute()
    connected_email = profile.get("emailAddress")

    expiry = creds.expiry
    if expiry and expiry.tzinfo is None:
        expiry = expiry.replace(tzinfo=UTC)

    OAuthTokenRepository.upsert(
        session,
        student_id=student_id,
        provider="google",
        connected_email=connected_email,
        encrypted_access_token=cipher.encrypt(creds.token),
        encrypted_refresh_token=cipher.encrypt(creds.refresh_token)
        if creds.refresh_token
        else None,
        token_expiry=expiry,
        scopes=" ".join(creds.scopes or GMAIL_SCOPES),
    )
    session.flush()
    return connected_email or "connected"


class GmailProvider(EmailProvider):
    """Fetches read-only emails from a student's connected Gmail account."""

    source_name = "gmail"

    def __init__(
        self,
        session: Session,
        *,
        student_id: int,
        settings: Settings,
        cipher: TokenCipher,
    ) -> None:
        self._session = session
        self._student_id = student_id
        self._settings = settings
        self._cipher = cipher

    def _load_credentials(self) -> tuple[Credentials, str | None]:
        record = OAuthTokenRepository.get_for_student(
            self._session, self._student_id, provider="google"
        )
        if not record:
            raise EmailProviderError("No Gmail account connected for this student.")

        access_token = self._cipher.decrypt(record.encrypted_access_token)
        refresh_token = (
            self._cipher.decrypt(record.encrypted_refresh_token)
            if record.encrypted_refresh_token
            else None
        )
        expiry = record.token_expiry
        if expiry and expiry.tzinfo is not None:
            # google.oauth2.credentials.Credentials expects naive UTC expiry internally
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

        if creds.expired:
            if not creds.refresh_token:
                raise EmailProviderError(
                    "Gmail session expired and no refresh token is available. "
                    "Please reconnect your Gmail account."
                )
            try:
                creds.refresh(Request())
            except RefreshError as exc:
                raise EmailProviderError(
                    "Gmail authorization was revoked or expired. Please reconnect Gmail."
                ) from exc

            new_expiry = creds.expiry
            if new_expiry and new_expiry.tzinfo is None:
                new_expiry = new_expiry.replace(tzinfo=UTC)
            record.encrypted_access_token = self._cipher.encrypt(creds.token)
            record.token_expiry = new_expiry
            self._session.flush()

        return creds, record.last_history_id

    def fetch_recent_messages(
        self,
        *,
        lookback_days: int = 30,
        max_results: int = 50,
        history_id: str | None = None,
    ) -> EmailFetchResult:
        creds, stored_history_id = self._load_credentials()
        effective_history_id = history_id or stored_history_id

        try:
            service = build("gmail", "v1", credentials=creds, cache_discovery=False)
            profile = service.users().getProfile(userId="me").execute()
            latest_history_id = str(profile.get("historyId") or "") or None

            message_ids: list[str] = []
            if effective_history_id:
                try:
                    message_ids = self._fetch_ids_since_history(
                        service, effective_history_id, max_results=max_results
                    )
                except HttpError as exc:
                    if exc.resp is not None and exc.resp.status == 404:
                        logger.info("Gmail historyId expired; falling back to date query.")
                        effective_history_id = None
                    else:
                        raise

            if not effective_history_id:
                message_ids = self._fetch_ids_by_lookback(
                    service, lookback_days=lookback_days, max_results=max_results
                )

            messages: list[EmailMessageDTO] = []
            for msg_id in message_ids[:max_results]:
                raw = (
                    service.users()
                    .messages()
                    .get(userId="me", id=msg_id, format="full")
                    .execute()
                )
                messages.append(self._parse_gmail_message(raw))

            messages.sort(key=lambda m: m.received_at)
            return EmailFetchResult(messages=messages, new_history_id=latest_history_id)
        except EmailProviderError:
            raise
        except HttpError as exc:
            raise EmailProviderError(f"Gmail API error: {exc}") from exc
        except Exception as exc:
            raise EmailProviderError(f"Unexpected Gmail sync error: {exc}") from exc

    @staticmethod
    def _fetch_ids_since_history(
        service: Any, start_history_id: str, *, max_results: int
    ) -> list[str]:
        ids: list[str] = []
        seen: set[str] = set()
        page_token: str | None = None
        while len(ids) < max_results:
            resp = (
                service.users()
                .history()
                .list(
                    userId="me",
                    startHistoryId=start_history_id,
                    historyTypes=["messageAdded"],
                    pageToken=page_token,
                )
                .execute()
            )
            for item in resp.get("history", []):
                for added in item.get("messagesAdded", []):
                    msg = added.get("message") or {}
                    msg_id = msg.get("id")
                    if msg_id and msg_id not in seen:
                        seen.add(msg_id)
                        ids.append(msg_id)
            page_token = resp.get("nextPageToken")
            if not page_token:
                break
        return ids

    @staticmethod
    def _fetch_ids_by_lookback(
        service: Any, *, lookback_days: int, max_results: int
    ) -> list[str]:
        after_epoch = int(
            (datetime.now(UTC) - timedelta(days=lookback_days)).timestamp()
        )
        resp = (
            service.users()
            .messages()
            .list(userId="me", q=f"after:{after_epoch}", maxResults=max_results)
            .execute()
        )
        return [m["id"] for m in resp.get("messages", []) if "id" in m]

    @staticmethod
    def _parse_gmail_message(raw: dict[str, Any]) -> EmailMessageDTO:
        payload = raw.get("payload") or {}
        headers = {
            (h.get("name") or "").lower(): h.get("value") or ""
            for h in payload.get("headers", [])
        }
        body_text, has_attachments = extract_body_from_gmail_payload(payload)
        if not body_text:
            body_text = raw.get("snippet") or ""

        return EmailMessageDTO(
            message_id=raw["id"],
            thread_id=raw.get("threadId"),
            sender=headers.get("from", "unknown@unknown"),
            subject=headers.get("subject", "(No Subject)"),
            received_at=parse_email_datetime(headers.get("date"), raw.get("internalDate")),
            body_text=body_text,
            source="gmail",
            has_attachments=has_attachments,
        )
