"""PIN-protected FastAPI dashboard, OAuth callback, and diagnostics API for AutoCross."""

from __future__ import annotations

import hmac
from datetime import date, datetime
from pathlib import Path
from typing import Any, Dict, Optional

from fastapi import Depends, FastAPI, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel

from config.settings import IST
from utils.logger import get_recent_logs

TEMPLATES_DIR = Path(__file__).resolve().parent / "templates"
STATIC_DIR = Path(__file__).resolve().parent / "static"


class PinVerifyRequest(BaseModel):
    pin: str


class ModeRequest(BaseModel):
    mode: str


class ConfigUpdateRequest(BaseModel):
    updates: Dict[str, Any]


class OAuthCodeRequest(BaseModel):
    code_or_url: str


class CredentialsUpdateRequest(BaseModel):
    shoonya_user_id: Optional[str] = None
    shoonya_account_id: Optional[str] = None
    shoonya_password: Optional[str] = None
    shoonya_totp_secret: Optional[str] = None
    shoonya_api_key: Optional[str] = None
    shoonya_secret_key: Optional[str] = None
    enable_telegram: Optional[bool] = None
    telegram_bot_token: Optional[str] = None
    telegram_chat_id: Optional[str] = None


class CredentialsClearRequest(BaseModel):
    clear_shoonya: bool = False
    clear_telegram: bool = False


def create_app(orchestrator: Any) -> FastAPI:
    app = FastAPI(title="AutoCross Trading Terminal", version="1.0.0")
    if STATIC_DIR.exists():
        app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")
    templates = Jinja2Templates(directory=str(TEMPLATES_DIR))

    def _require_pin(request: Request) -> None:
        expected = (orchestrator.settings.ui_pin or "").strip()
        if not expected:
            return
        provided = (
            request.headers.get("X-UI-Pin")
            or request.cookies.get("autocross_pin")
            or ""
        ).strip()
        if not provided or not hmac.compare_digest(provided, expected):
            raise HTTPException(status_code=401, detail="Invalid or missing UI PIN")

    @app.get("/health")
    def health() -> Dict[str, Any]:
        return {
            "status": "ok",
            "app": "AutoCross",
            "mode": orchestrator.settings.mode,
            "auth_ok": orchestrator.auth.is_authenticated,
            "ws_connected": orchestrator.client.ws_connected,
            "ist_time": datetime.now(IST).strftime("%Y-%m-%d %H:%M:%S IST"),
        }

    @app.get("/", response_class=HTMLResponse)
    def index(request: Request) -> Any:
        return templates.TemplateResponse(request, "index.html", {"app_name": "AutoCross"})

    @app.get("/callback", response_class=HTMLResponse)
    def oauth_callback(code: Optional[str] = None) -> HTMLResponse:
        if not code:
            return HTMLResponse("<h3>Missing OAuth ?code= parameter.</h3>", status_code=400)
        ok, msg = orchestrator.handle_oauth_callback(code)
        status = 200 if ok else 400
        color = "#4ade80" if ok else "#f87171"
        return HTMLResponse(
            f"<html><body style='background:#0f1419;color:#e2e8f0;font-family:sans-serif;padding:32px'>"
            f"<h2 style='color:{color}'>AutoCross OAuth</h2><p>{msg}</p>"
            f"<p><a href='/' style='color:#60a5fa'>Return to Dashboard</a></p></body></html>",
            status_code=status,
        )

    @app.post("/api/auth/verify-pin")
    def verify_pin(body: PinVerifyRequest) -> JSONResponse:
        expected = (orchestrator.settings.ui_pin or "").strip()
        if expected and not hmac.compare_digest(body.pin.strip(), expected):
            raise HTTPException(status_code=401, detail="Invalid PIN")
        resp = JSONResponse({"ok": True, "pin_protected": bool(expected)})
        if expected:
            resp.set_cookie(key="autocross_pin", value=expected, httponly=True, samesite="lax")
        return resp

    @app.get("/api/status")
    def get_status() -> Dict[str, Any]:
        return orchestrator.get_status_snapshot()

    @app.get("/api/logs")
    def get_logs(limit: int = Query(default=200, ge=1, le=300)) -> Dict[str, Any]:
        return {"logs": get_recent_logs(limit=limit)}

    @app.post("/api/control/start", dependencies=[Depends(_require_pin)])
    def control_start() -> Dict[str, Any]:
        orchestrator.set_paused(False)
        return {"ok": True, "paused": False}

    @app.post("/api/control/pause", dependencies=[Depends(_require_pin)])
    def control_pause() -> Dict[str, Any]:
        orchestrator.set_paused(True)
        return {"ok": True, "paused": True}

    @app.post("/api/control/mode", dependencies=[Depends(_require_pin)])
    def control_mode(body: ModeRequest) -> Dict[str, Any]:
        try:
            mode = orchestrator.set_mode(body.mode)
            return {"ok": True, "mode": mode}
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/api/control/panic-exit", dependencies=[Depends(_require_pin)])
    def control_panic_exit() -> Dict[str, Any]:
        ok = orchestrator.panic_exit_all("PANIC_KILL_SWITCH")
        return {"ok": ok, "paused": True}

    @app.post("/api/control/config", dependencies=[Depends(_require_pin)])
    def control_config(body: ConfigUpdateRequest) -> Dict[str, Any]:
        try:
            applied, ignored = orchestrator.update_runtime_config(body.updates)
            return {"ok": True, "applied": applied, "ignored": ignored}
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.get("/api/auth/oauth-url", dependencies=[Depends(_require_pin)])
    def get_oauth_url() -> Dict[str, Any]:
        return {"url": orchestrator.auth.get_oauth_authorize_url()}

    @app.post("/api/auth/login", dependencies=[Depends(_require_pin)])
    def trigger_login() -> Dict[str, Any]:
        ok, msg = orchestrator.trigger_auto_login()
        return {"ok": ok, "msg": msg}

    @app.post("/api/auth/oauth-code", dependencies=[Depends(_require_pin)])
    def submit_oauth_code(body: OAuthCodeRequest) -> Dict[str, Any]:
        ok, msg = orchestrator.handle_oauth_callback(body.code_or_url)
        if not ok:
            raise HTTPException(status_code=400, detail=msg)
        return {"ok": True, "msg": msg}

    @app.post("/api/auth/credentials", dependencies=[Depends(_require_pin)])
    def update_credentials(body: CredentialsUpdateRequest) -> Dict[str, Any]:
        updates: Dict[str, Any] = {}
        for field in (
            "shoonya_user_id",
            "shoonya_account_id",
            "shoonya_password",
            "shoonya_totp_secret",
            "shoonya_api_key",
            "shoonya_secret_key",
        ):
            val = getattr(body, field)
            if val is not None:
                updates[field] = val

        clear_tg = body.enable_telegram is False
        if not clear_tg:
            if body.telegram_bot_token is not None:
                updates["telegram_bot_token"] = body.telegram_bot_token
            if body.telegram_chat_id is not None:
                updates["telegram_chat_id"] = body.telegram_chat_id

        res = orchestrator.update_credentials(updates, clear_telegram=clear_tg)
        return {"ok": True, **res}

    @app.post("/api/auth/credentials/clear", dependencies=[Depends(_require_pin)])
    def clear_credentials(body: CredentialsClearRequest) -> Dict[str, Any]:
        res = orchestrator.update_credentials(
            {},
            clear_shoonya=body.clear_shoonya,
            clear_telegram=body.clear_telegram,
        )
        return {"ok": True, **res}

    @app.get("/api/diagnostics/day")
    def diagnostics_day(day: str = Query(default="")) -> Dict[str, Any]:
        try:
            target = date.fromisoformat(day) if day else datetime.now(IST).date()
        except ValueError as exc:
            raise HTTPException(status_code=400, detail="Use YYYY-MM-DD date format") from exc
        return orchestrator.diagnostics_day(target)

    @app.get("/api/diagnostics/stats")
    def diagnostics_stats(days: int = Query(default=30, ge=1, le=90)) -> Dict[str, Any]:
        return orchestrator.diagnostics_stats(days=days)

    return app
