"""Companion Starlette ASGI server on port 8502 for FCM PWA registration and SW hosting.

Run locally with:
    uvicorn src.push.companion_app:app --host 127.0.0.1 --port 8502
"""

import html
import json
from collections.abc import Callable

from sqlalchemy.orm import Session, sessionmaker
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse, Response
from starlette.routing import Route

from src.core.config import Settings, get_settings
from src.core.crypto import CryptoError, verify_push_token
from src.db.session import build_engine, create_session_factory, init_db, session_scope
from src.services.notification_service import NotificationError, NotificationService

_SW_FIREBASE_APP_CDN = "https://www.gstatic.com/firebasejs/10.14.1/firebase-app-compat.js"
_SW_FIREBASE_MSG_CDN = "https://www.gstatic.com/firebasejs/10.14.1/firebase-messaging-compat.js"


def _public_firebase_config(settings: Settings) -> dict[str, str]:
    """Return ONLY public Firebase Web SDK fields (never Admin SDK keys)."""
    return {
        "apiKey": settings.firebase_api_key.strip(),
        "authDomain": settings.firebase_auth_domain.strip(),
        "projectId": settings.firebase_project_id.strip(),
        "storageBucket": settings.firebase_storage_bucket.strip(),
        "messagingSenderId": settings.firebase_messaging_sender_id.strip(),
        "appId": settings.firebase_app_id.strip(),
    }


def _render_register_html(
    *,
    settings: Settings,
    reg_token: str,
    student_id: int | None,
    error_message: str | None,
) -> str:
    app_url = settings.app_public_url.strip().rstrip("/") or "http://localhost:8501"
    safe_app_url = html.escape(app_url, quote=True)
    if error_message:
        safe_err = html.escape(error_message)
        return f"""<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Push Registration Error</title>
<style>body{{font-family:system-ui,sans-serif;max-width:520px;margin:2rem auto;padding:1rem;color:#111}}
.box{{border:1px solid #ef4444;background:#fef2f2;padding:1rem;border-radius:8px}}</style></head>
<body><h2>Notification Registration</h2>
<div class="box"><strong>Error:</strong> {safe_err}</div>
<p><a href="{safe_app_url}">Return to Placement Intelligence Platform</a></p></body></html>"""

    if not settings.is_firebase_web_configured:
        return f"""<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Firebase Web SDK Not Configured</title></head>
<body style="font-family:system-ui,sans-serif;max-width:520px;margin:2rem auto;padding:1rem">
<h2>Firebase Web Push Not Configured</h2>
<p>Configure FIREBASE_API_KEY, FIREBASE_PROJECT_ID, FIREBASE_MESSAGING_SENDER_ID, FIREBASE_APP_ID, and FIREBASE_VAPID_KEY in <code>.env</code>.</p>
<p><a href="{safe_app_url}">Return to App</a></p></body></html>"""

    web_cfg_json = json.dumps(_public_firebase_config(settings))
    vapid_json = json.dumps(settings.firebase_vapid_key.strip())
    token_json = json.dumps(reg_token)
    student_note = f"Student #{student_id}" if student_id is not None else ""
    return f"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width,initial-scale=1">
  <meta name="theme-color" content="#2563eb">
  <link rel="manifest" href="/manifest.webmanifest">
  <title>Enable Push Notifications</title>
  <style>
    body {{ font-family: system-ui, -apple-system, sans-serif; max-width: 520px; margin: 2rem auto; padding: 1rem; color: #0f172a; }}
    .card {{ border: 1px solid #cbd5e1; border-radius: 12px; padding: 1.25rem; background: #f8fafc; }}
    input {{ width: 100%; box-sizing: border-box; padding: 0.6rem; margin: 0.5rem 0 1rem; border-radius: 6px; border: 1px solid #94a3b8; }}
    button {{ background: #2563eb; color: #fff; border: none; padding: 0.75rem 1.25rem; border-radius: 8px; font-size: 1rem; cursor: pointer; width: 100%; }}
    button:disabled {{ background: #94a3b8; cursor: not-allowed; }}
    .status {{ margin-top: 1rem; padding: 0.75rem; border-radius: 8px; background: #e2e8f0; word-break: break-word; }}
  </style>
</head>
<body>
  <div class="card">
    <h2>Placement Push Notifications</h2>
    <p>Authorize browser push alerts for {html.escape(student_note)} so new placement drives, schedule updates, and study reminders reach this device.</p>
    <label for="deviceLabel">Device Label</label>
    <input id="deviceLabel" type="text" maxlength="120" value="Android / Chrome Browser" />
    <button id="enableBtn" type="button">Enable &amp; Register This Device</button>
    <div id="statusBox" class="status">Ready. Tap the button above and grant notification permission.</div>
    <p style="margin-top:1rem;"><a href="{safe_app_url}/notifications">Back to Notifications Page</a></p>
  </div>
  <script src="{_SW_FIREBASE_APP_CDN}"></script>
  <script src="{_SW_FIREBASE_MSG_CDN}"></script>
  <script>
    (function () {{
      const firebaseConfig = {web_cfg_json};
      const vapidKey = {vapid_json};
      const regToken = {token_json};
      const btn = document.getElementById("enableBtn");
      const statusBox = document.getElementById("statusBox");
      const labelInput = document.getElementById("deviceLabel");

      function setStatus(msg, isErr) {{
        statusBox.textContent = msg;
        statusBox.style.background = isErr ? "#fee2e2" : "#dcfce7";
        statusBox.style.color = isErr ? "#991b1b" : "#166534";
      }}

      btn.addEventListener("click", async function () {{
        btn.disabled = true;
        statusBox.style.background = "#e2e8f0";
        statusBox.style.color = "#0f172a";
        statusBox.textContent = "Requesting notification permission...";
        try {{
          if (!("Notification" in window) || !("serviceWorker" in navigator)) {{
            throw new Error("Push notifications or Service Workers are unsupported in this browser context. Use http://localhost or HTTPS.");
          }}
          const permission = await Notification.requestPermission();
          if (permission !== "granted") {{
            throw new Error("Notification permission was not granted.");
          }}
          const swReg = await navigator.serviceWorker.register("/firebase-messaging-sw.js", {{ scope: "/" }});
          firebase.initializeApp(firebaseConfig);
          const messaging = firebase.messaging();
          const fcmToken = await messaging.getToken({{ vapidKey: vapidKey, serviceWorkerRegistration: swReg }});
          if (!fcmToken) {{
            throw new Error("Browser returned an empty FCM registration token.");
          }}
          const resp = await fetch("/api/devices/register", {{
            method: "POST",
            headers: {{ "Content-Type": "application/json" }},
            body: JSON.stringify({{
              reg_token: regToken,
              fcm_token: fcmToken,
              device_label: labelInput.value || "Browser"
            }})
          }});
          const data = await resp.json();
          if (!resp.ok) {{
            throw new Error(data.error || "Failed to save device registration.");
          }}
          setStatus("Device registered (" + data.masked_token_id + "). You can return to the dashboard and send a Test Push.", false);
        }} catch (err) {{
          setStatus(err && err.message ? err.message : String(err), true);
          btn.disabled = false;
        }}
      }});
    }})();
  </script>
</body>
</html>"""


def create_companion_app(
    *,
    session_factory: sessionmaker[Session] | None = None,
    settings_getter: Callable[[], Settings] = get_settings,
) -> Starlette:
    """Create the companion Starlette ASGI app serving PWA SW and push registration."""

    def _get_factory() -> sessionmaker[Session]:
        if session_factory is not None:
            return session_factory
        settings = settings_getter()
        engine = build_engine(settings.database_url)
        init_db(engine)
        return create_session_factory(engine)

    async def health(request: Request) -> JSONResponse:
        settings = settings_getter()
        return JSONResponse(
            {
                "status": "ok",
                "web_configured": settings.is_firebase_web_configured,
                "admin_configured": settings.is_firebase_admin_configured,
                "app_public_url": settings.app_public_url,
            }
        )

    async def manifest(request: Request) -> Response:
        settings = settings_getter()
        payload = {
            "name": settings.app_name,
            "short_name": "Placements",
            "start_url": "/register",
            "display": "standalone",
            "background_color": "#ffffff",
            "theme_color": "#2563eb",
        }
        return Response(
            content=json.dumps(payload),
            media_type="application/manifest+json",
            headers={"Cache-Control": "no-store"},
        )

    async def service_worker(request: Request) -> Response:
        settings = settings_getter()
        cfg_json = json.dumps(_public_firebase_config(settings))
        app_base_json = json.dumps(
            settings.app_public_url.strip().rstrip("/") or "http://localhost:8501"
        )
        sw_js = f"""importScripts("{_SW_FIREBASE_APP_CDN}");
importScripts("{_SW_FIREBASE_MSG_CDN}");

const firebaseConfig = {cfg_json};
const APP_PUBLIC_URL = {app_base_json};

if (firebaseConfig.apiKey && firebaseConfig.projectId) {{
  firebase.initializeApp(firebaseConfig);
  const messaging = firebase.messaging();
  messaging.onBackgroundMessage(function (payload) {{
    const data = payload.data || {{}};
    const notif = payload.notification || {{}};
    const title = notif.title || data.title || "Placement Intelligence";
    const body = notif.body || data.body || "";
    const tag = data.tag || "placement-alert";
    return self.registration.showNotification(title, {{
      body: body,
      tag: tag,
      renotify: false,
      data: {{
        click_url: data.click_url || APP_PUBLIC_URL,
        target_path: data.target_path || "/dashboard"
      }}
    }});
  }});
}}

self.addEventListener("notificationclick", function (event) {{
  event.notification.close();
  const data = (event.notification && event.notification.data) || {{}};
  let targetUrl = APP_PUBLIC_URL;
  if (typeof data.click_url === "string" && data.click_url.startsWith(APP_PUBLIC_URL)) {{
    targetUrl = data.click_url;
  }} else if (typeof data.target_path === "string" && data.target_path.startsWith("/")) {{
    targetUrl = APP_PUBLIC_URL + data.target_path;
  }}
  event.waitUntil(clients.openWindow(targetUrl));
}});
"""
        return Response(
            content=sw_js,
            media_type="application/javascript",
            headers={
                "Service-Worker-Allowed": "/",
                "Cache-Control": "no-store",
            },
        )

    async def register_page(request: Request) -> HTMLResponse:
        settings = settings_getter()
        reg_token = request.query_params.get("token", "").strip()
        student_id: int | None = None
        err: str | None = None
        if not reg_token:
            err = "Missing registration token. Open the registration link from the Notifications page."
        else:
            try:
                student_id = verify_push_token(reg_token, settings.token_encryption_key)
            except CryptoError as exc:
                err = str(exc)

        body = _render_register_html(
            settings=settings,
            reg_token=reg_token,
            student_id=student_id,
            error_message=err,
        )
        return HTMLResponse(content=body, status_code=400 if err else 200)

    async def register_device_api(request: Request) -> JSONResponse:
        settings = settings_getter()
        try:
            payload = await request.json()
        except (ValueError, json.JSONDecodeError):
            return JSONResponse({"error": "Invalid JSON body."}, status_code=400)

        if not isinstance(payload, dict):
            return JSONResponse({"error": "JSON object required."}, status_code=400)

        reg_token = str(payload.get("reg_token") or "").strip()
        fcm_token = str(payload.get("fcm_token") or "").strip()
        device_label = str(payload.get("device_label") or "Browser").strip()

        try:
            student_id = verify_push_token(reg_token, settings.token_encryption_key)
        except CryptoError as exc:
            return JSONResponse({"error": str(exc)}, status_code=401)

        factory = _get_factory()
        try:
            with session_scope(factory) as session:
                dto = NotificationService.register_device(
                    session,
                    student_id=student_id,
                    fcm_token=fcm_token,
                    encryption_key=settings.token_encryption_key,
                    device_label=device_label,
                )
        except NotificationError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)

        return JSONResponse(
            {
                "ok": True,
                "device_id": dto.id,
                "device_label": dto.device_label,
                "masked_token_id": dto.masked_token_id,
            },
            status_code=200,
        )

    routes = [
        Route("/health", endpoint=health, methods=["GET"]),
        Route("/manifest.webmanifest", endpoint=manifest, methods=["GET"]),
        Route("/firebase-messaging-sw.js", endpoint=service_worker, methods=["GET"]),
        Route("/register", endpoint=register_page, methods=["GET"]),
        Route("/api/devices/register", endpoint=register_device_api, methods=["POST"]),
    ]
    return Starlette(debug=False, routes=routes)


app = create_companion_app()
