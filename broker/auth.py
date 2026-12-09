"""Automated Selenium + TOTP OAuth 2.0 login and daily token manager for Shoonya."""

from __future__ import annotations

import gc
import json
import threading
import time
from datetime import datetime
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any, Callable, Dict, Optional, Tuple
from urllib.parse import parse_qs, urlparse

import pyotp

from config.settings import IST, AppSettings
from utils.logger import get_logger
from utils.notifier import TelegramNotifier

logger = get_logger("broker.auth")

_AUTH_FLOW_LOCK = threading.RLock()
_BROWSER_AUTH_LOCK = threading.Lock()


def _quit_driver_safely(driver: Any) -> None:
    if driver is None:
        return
    try:
        driver.quit()
    except Exception:
        pass
    try:
        svc = getattr(driver, "service", None)
        proc = getattr(svc, "process", None) if svc is not None else None
        if proc is not None and proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=3)
            except Exception:
                proc.kill()
    except Exception:
        pass
    gc.collect()


def parse_oauth_code_from_url(url_or_code: str) -> Optional[str]:
    """Extract OAuth authorization code from a redirect URL or raw code string."""
    text = (url_or_code or "").strip().strip('"').strip("'")
    if not text:
        return None
    if "code=" in text:
        parsed = urlparse(text)
        params = parse_qs(parsed.query)
        codes = params.get("code")
        if codes and codes[0].strip():
            return codes[0].strip()
        return text.split("code=", 1)[1].split("&", 1)[0].strip() or None
    if "://" in text:
        return None
    return text


def should_wait_for_totp_window(
    current_epoch: Optional[float] = None,
    threshold: float = 26.0,
) -> Tuple[bool, float]:
    now = time.time() if current_epoch is None else current_epoch
    remainder = now % 30.0
    if remainder > threshold:
        wait_seconds = max(5.0, (30.0 - remainder) + 0.5)
        return True, round(wait_seconds, 2)
    return False, 0.0


class _OAuthCallbackServer:
    """Ephemeral local HTTP listener to capture OAuth redirect code during Selenium login."""

    def __init__(self, redirect_uri: str) -> None:
        parsed = urlparse(redirect_uri)
        self.host = parsed.hostname or "127.0.0.1"
        self.port = parsed.port or 8000
        self.captured_code: Optional[str] = None
        self._server: Optional[HTTPServer] = None
        self._thread: Optional[threading.Thread] = None

    def start(self) -> bool:
        parent = self

        class _Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:  # noqa: N802
                code = parse_oauth_code_from_url(self.path)
                if code:
                    parent.captured_code = code
                body = b"<html><body><h3>Shoonya OAuth code captured. You may close this tab.</h3></body></html>"
                self.send_response(200)
                self.send_header("Content-Type", "text/html")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                return

        try:
            self._server = HTTPServer((self.host, self.port), _Handler)
        except OSError as exc:
            logger.debug("Callback server bind skipped (%s:%s): %s", self.host, self.port, exc)
            return False

        self._thread = threading.Thread(target=self._server.serve_forever, name="oauth-callback", daemon=True)
        self._thread.start()
        return True

    def stop(self) -> None:
        if self._server is not None:
            try:
                self._server.shutdown()
                self._server.server_close()
            except Exception:
                pass
            self._server = None


class ShoonyaAuthenticator:
    """Handles automated TOTP + OAuth 2.0 login, manual code exchange, and daily token caching."""

    RETRY_BACKOFFS_SEC = (15, 30)

    def __init__(
        self,
        settings: AppSettings,
        api: Any,
        notifier: Optional[TelegramNotifier] = None,
        sleep_fn: Callable[[float], None] = time.sleep,
    ) -> None:
        self.settings = settings
        self.api = api
        self.notifier = notifier
        self._sleep = sleep_fn
        self.token_path = Path(settings.data_dir) / "shoonya_session.json"
        self.last_login_status: str = "NOT_AUTHENTICATED"
        self.last_token_date: Optional[str] = None
        self._token_persist_callback: Optional[Callable[[Dict[str, Any]], None]] = None

    @property
    def is_authenticated(self) -> bool:
        return bool(
            getattr(self.api, "access_token", "")
            or getattr(self.api, "susertoken", "")
        )

    def register_token_persist_callback(self, callback: Callable[[Dict[str, Any]], None]) -> None:
        self._token_persist_callback = callback

    @staticmethod
    def _today_ist_str() -> str:
        return datetime.now(IST).date().isoformat()

    def get_oauth_authorize_url(self) -> str:
        return self.api.getOAuthURL()

    def load_cached_token(self, external_payload: Optional[Dict[str, Any]] = None) -> Optional[str]:
        """Validate and activate today's cached OAuth token from disk or persisted state."""
        today_str = self._today_ist_str()
        data: Optional[Dict[str, Any]] = None

        if self.token_path.exists():
            try:
                parsed = json.loads(self.token_path.read_text(encoding="utf-8"))
                if isinstance(parsed, dict) and parsed.get("date") == today_str:
                    data = parsed
            except Exception:
                pass

        if data is None and isinstance(external_payload, dict) and external_payload.get("date") == today_str:
            data = dict(external_payload)

        if not data:
            return None

        tok = str(data.get("access_token") or data.get("susertoken") or "").strip()
        if not tok:
            return None
        suser = str(data.get("susertoken") or tok).strip()
        ws_tok = str(data.get("ws_susertoken") or suser).strip()
        use_bearer = bool(data.get("use_bearer", True))

        if ws_tok:
            self.api._quick_susertoken = ws_tok
        self.api.injectOAuthHeader(
            tok,
            self.settings.shoonya_user_id,
            self.settings.effective_account_id,
            susertoken=suser,
            use_bearer=use_bearer,
        )
        try:
            limits = self.api.get_limits(_retry=False)
            if isinstance(limits, dict) and limits.get("stat") == "Ok":
                self.last_login_status = "AUTHENTICATED (CACHED)"
                self.last_token_date = today_str
                logger.info("Loaded and verified cached Shoonya session for %s", today_str)
                return tok
        except Exception as exc:
            logger.warning("Cached token validation failed: %s", exc)
        return None

    def save_token(self, access_token: str, use_bearer: bool = True) -> None:
        today_str = self._today_ist_str()
        self.token_path.parent.mkdir(parents=True, exist_ok=True)
        ws_tok = str(getattr(self.api, "_quick_susertoken", "") or getattr(self.api, "susertoken", "") or access_token).strip()
        payload = {
            "date": today_str,
            "access_token": access_token,
            "susertoken": getattr(self.api, "susertoken", "") or access_token,
            "ws_susertoken": ws_tok,
            "use_bearer": bool(use_bearer),
            "user_id": self.settings.shoonya_user_id,
            "created_at": datetime.now(IST).isoformat(),
        }
        self.token_path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
        self.last_token_date = today_str
        self.last_login_status = "AUTHENTICATED"
        if self._token_persist_callback is not None:
            try:
                self._token_persist_callback(payload)
            except Exception as exc:
                logger.warning("Token persist callback failed: %s", exc)

    def generate_totp(self) -> str:
        if not self.settings.shoonya_totp_secret:
            raise ValueError("SHOONYA_TOTP_SECRET is not configured")
        should_wait, wait_sec = should_wait_for_totp_window()
        if should_wait:
            logger.info("Near 30s TOTP boundary; sleeping %.2fs", wait_sec)
            self._sleep(wait_sec)
        return pyotp.TOTP(self.settings.shoonya_totp_secret).now()

    def _create_webdriver(self) -> Any:
        from selenium import webdriver
        from selenium.webdriver.chrome.options import Options
        from selenium.webdriver.chrome.service import Service

        options = Options()
        if self.settings.headless_browser:
            options.add_argument("--headless=new")
        options.add_argument("--no-sandbox")
        options.add_argument("--disable-dev-shm-usage")
        options.add_argument("--disable-gpu")
        options.add_argument("--window-size=800,600")
        options.add_argument("--renderer-process-limit=1")
        options.add_argument("--js-flags=--max-old-space-size=128")
        options.add_argument("--blink-settings=imagesEnabled=false")
        options.page_load_strategy = "eager"

        for driver_path in ("/usr/bin/chromedriver", "/usr/local/bin/chromedriver"):
            if Path(driver_path).exists():
                return webdriver.Chrome(service=Service(driver_path), options=options)

        try:
            from webdriver_manager.chrome import ChromeDriverManager

            return webdriver.Chrome(service=Service(ChromeDriverManager().install()), options=options)
        except Exception:
            return webdriver.Chrome(options=options)

    def _fetch_code_via_selenium(self) -> str:
        from selenium.webdriver.common.by import By
        from selenium.webdriver.common.keys import Keys
        from selenium.webdriver.support import expected_conditions as EC
        from selenium.webdriver.support.ui import WebDriverWait

        oauth_url = self.get_oauth_authorize_url()
        with _BROWSER_AUTH_LOCK:
            callback_server = _OAuthCallbackServer(self.settings.shoonya_redirect_uri)
            callback_server.start()
            driver = None
            try:
                driver = self._create_webdriver()
                wait = WebDriverWait(driver, 20)
                driver.get(oauth_url)

                user_input = wait.until(
                    EC.visibility_of_element_located(
                        (By.CSS_SELECTOR, "input[name*='user' i], input[id*='user' i], input[type='text']")
                    )
                )
                pwd_input = wait.until(
                    EC.visibility_of_element_located((By.CSS_SELECTOR, "input[type='password']"))
                )
                user_input.clear()
                user_input.send_keys(self.settings.shoonya_user_id)
                pwd_input.clear()
                pwd_input.send_keys(self.settings.shoonya_password)

                inline_otp = [
                    el
                    for el in driver.find_elements(By.CSS_SELECTOR, "input#lgnotp, input[autocomplete='one-time-code']")
                    if el.is_displayed()
                ]
                if inline_otp:
                    inline_otp[0].clear()
                    inline_otp[0].send_keys(self.generate_totp())

                submit_btns = driver.find_elements(
                    By.CSS_SELECTOR, "button[type='submit'], button.lgnBtnClss, input[type='submit']"
                )
                if submit_btns:
                    submit_btns[0].click()
                else:
                    pwd_input.send_keys(Keys.RETURN)

                if not inline_otp:
                    wait.until(
                        EC.presence_of_element_located(
                            (By.CSS_SELECTOR, "input#lgnotp, input[name*='otp' i], input[id*='otp' i], input[type='tel']")
                        )
                    )
                    otp_el = driver.find_element(
                        By.CSS_SELECTOR, "input#lgnotp, input[name*='otp' i], input[id*='otp' i], input[type='tel']"
                    )
                    otp_el.clear()
                    otp_el.send_keys(self.generate_totp())
                    otp_btns = driver.find_elements(
                        By.CSS_SELECTOR, "button[type='submit'], button.lgnBtnClss, input[type='submit']"
                    )
                    if otp_btns:
                        otp_btns[0].click()

                redirect_prefix = self.settings.shoonya_redirect_uri.split("?")[0]
                deadline = time.monotonic() + 25.0
                auth_code: Optional[str] = None
                while time.monotonic() < deadline:
                    if callback_server.captured_code:
                        auth_code = callback_server.captured_code
                        break
                    current_url = driver.current_url or ""
                    if current_url.startswith(redirect_prefix) or "code=" in current_url:
                        auth_code = parse_oauth_code_from_url(current_url)
                        if auth_code:
                            break
                    self._sleep(0.25)

                if not auth_code:
                    raise RuntimeError("Timed out waiting for Shoonya OAuth redirect code")
                return auth_code
            finally:
                callback_server.stop()
                _quit_driver_safely(driver)

    def exchange_oauth_code(self, code_or_url: str) -> str:
        """Exchange a manual or captured OAuth code/redirect URL for today's access token."""
        if not (self.settings.shoonya_user_id and self.settings.shoonya_secret_key):
            raise ValueError("SHOONYA_USER_ID and SHOONYA_SECRET_KEY are required")
        code = parse_oauth_code_from_url(code_or_url)
        if not code:
            raise ValueError("No OAuth code found in input")

        token_resp = self.api.getAccessToken(code)
        if not isinstance(token_resp, dict):
            raise RuntimeError(f"Invalid access token response: {token_resp}")
        if token_resp.get("stat") == "Not_Ok":
            raise RuntimeError(f"GenAcsTok rejected code: {token_resp.get('emsg') or token_resp}")

        access_token = str(token_resp.get("access_token") or token_resp.get("susertoken") or "").strip()
        if not access_token:
            raise RuntimeError(f"Missing access_token in response: {token_resp}")

        ws_tok = str(getattr(self.api, "_quick_susertoken", "") or "").strip()
        gen_susertoken = str(token_resp.get("susertoken") or ws_tok or access_token).strip()
        self.api.injectOAuthHeader(
            access_token,
            self.settings.shoonya_user_id,
            self.settings.effective_account_id,
            susertoken=gen_susertoken,
            use_bearer=True,
        )
        limits = self.api.get_limits(_retry=False)
        if not isinstance(limits, dict) or limits.get("stat") != "Ok":
            raise RuntimeError(f"Session check failed after OAuth exchange: {limits}")

        use_bearer = bool(getattr(self.api, "_use_bearer", True))
        self.save_token(access_token, use_bearer=use_bearer)
        logger.info("Shoonya OAuth login verified (%s)", self.settings.shoonya_user_id)
        return access_token

    def login_automated(self) -> str:
        """Run QuickAuth handshake or Headless Selenium TOTP login and activate session."""
        if not all([
            self.settings.shoonya_user_id,
            self.settings.shoonya_password,
            self.settings.shoonya_totp_secret,
            self.settings.shoonya_secret_key,
        ]):
            raise ValueError("Missing SHOONYA_USER_ID, PASSWORD, TOTP_SECRET, or SECRET_KEY")

        auth_code: Optional[str] = None
        if hasattr(self.api, "fetch_oauth_code_direct"):
            try:
                auth_code = self.api.fetch_oauth_code_direct(
                    self.settings.shoonya_user_id,
                    self.settings.shoonya_password,
                    self.generate_totp(),
                    client_id=self.settings.effective_client_id,
                )
            except Exception as exc:
                logger.warning("Direct QuickAuth failed (%s); falling back to headless Selenium", exc)

        if not auth_code:
            auth_code = self._fetch_code_via_selenium()

        try:
            return self.exchange_oauth_code(auth_code)
        except Exception as exc:
            # Handle dynamic IP fallback when QuickAuth returned a valid susertoken
            quick_tok = str(getattr(self.api, "susertoken", "") or "").strip()
            if "INVALID_IP" in str(exc) and quick_tok:
                self.api.injectOAuthHeader(
                    quick_tok,
                    self.settings.shoonya_user_id,
                    self.settings.effective_account_id,
                    susertoken=quick_tok,
                    use_bearer=False,
                )
                limits = self.api.get_limits(_retry=False)
                if isinstance(limits, dict) and limits.get("stat") == "Ok":
                    self.save_token(quick_tok, use_bearer=False)
                    self.last_login_status = "AUTHENTICATED (JKEY_FALLBACK)"
                    return quick_tok
            raise

    def ensure_authenticated(self, force_refresh: bool = False) -> Optional[str]:
        if not force_refresh:
            cached = self.load_cached_token()
            if cached:
                return cached

        if self.settings.mode == "PAPER" and not self.settings.shoonya_user_id:
            self.last_login_status = "PAPER_SANDBOX"
            return None

        with _AUTH_FLOW_LOCK:
            if not force_refresh:
                cached = self.load_cached_token()
                if cached:
                    return cached
            last_err: Optional[Exception] = None
            for attempt in range(1, 4):
                try:
                    tok = self.login_automated()
                    if self.notifier:
                        self.notifier.send_async(f"Shoonya OAuth Login Successful ({self.settings.shoonya_user_id})")
                    return tok
                except Exception as exc:
                    last_err = exc
                    logger.error("OAuth attempt %d/3 failed: %s", attempt, exc)
                    if "INVALID_IP" in str(exc):
                        break
                    if attempt < 3:
                        self._sleep(self.RETRY_BACKOFFS_SEC[attempt - 1])

            self.last_login_status = f"LOGIN_FAILED: {last_err}"
            if self.notifier:
                self.notifier.send_async(f"CRITICAL: Shoonya login failed: {last_err}")
            return None
