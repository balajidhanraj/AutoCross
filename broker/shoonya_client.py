"""Thread-safe Shoonya NorenRestApiOAuth REST, WebSocket, and PAPER simulator."""

from __future__ import annotations

import hashlib
import json
import threading
import time
import uuid
from datetime import datetime, time as dt_time
from typing import Any, Callable, Dict, List, Optional, Tuple

import requests
import websocket

from config.settings import IST, AppSettings, is_nse_trading_day
from utils.logger import get_logger

logger = get_logger("broker.client")


def is_sane_option_ltp(
    ltp: Optional[float],
    strike: int,
    option_type: str,
    spot_price: Optional[float] = None,
) -> bool:
    """Validate an option LTP so underlying index spot/futures quotes never leak into option legs."""
    try:
        val = float(ltp)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return False
    if not (0.0 < val < 10000.0) or val != val:
        return False
    if spot_price is not None:
        try:
            sp = float(spot_price)
        except (TypeError, ValueError):
            sp = 0.0
        if sp > 0.0:
            opt = str(option_type or "").strip().upper()
            intrinsic = max(0.0, sp - float(strike)) if opt == "CE" else max(0.0, float(strike) - sp)
            if val >= sp * 0.50:
                return False
            if abs(val - sp) <= sp * 0.05:
                return False
            if val > intrinsic + max(1500.0, sp * 0.25):
                return False
    return True


class CompatibleNorenApi:
    """Lightweight REST + WebSocket Shoonya OAuth API client."""

    ORDER_CRITICAL_ENDPOINTS = frozenset({"PlaceOrder", "ModifyOrder", "CancelOrder"})

    def __init__(
        self,
        host: str = "https://api.shoonya.com/NorenWClientAPI/",
        websocket_url: str = "wss://api.shoonya.com/NorenWSAPI/",
        api_key: str = "",
        secret_key: str = "",
        redirect_uri: str = "http://127.0.0.1:8000/callback",
        user_id: str = "",
        auth_host: str = "api.shoonya.com",
    ) -> None:
        self.host = host.rstrip("/") + "/"
        self.websocket_url = websocket_url
        self.api_key = api_key
        self.secret_key = secret_key
        self.redirect_uri = redirect_uri
        self.auth_host = auth_host or "api.shoonya.com"
        self.access_token: str = ""
        self.susertoken: str = ""
        self._quick_susertoken: str = ""
        self._use_bearer: bool = False
        self.username: str = user_id.strip().upper()
        self.account_id: str = user_id.strip().upper()
        self._session = requests.Session()
        self._http_lock = threading.RLock()
        self._ws_app: Optional[websocket.WebSocketApp] = None
        self._ws_thread: Optional[threading.Thread] = None
        self._ws_connected = False
        self._reauth_callback: Optional[Callable[..., bool]] = None

    def _invoke_reauth(self, urgent: bool = False, failed_token: str = "") -> bool:
        cb = self._reauth_callback
        if cb is None:
            return False
        try:
            return bool(cb(urgent=urgent, failed_token=failed_token))
        except TypeError:
            try:
                return bool(cb(urgent=urgent))
            except TypeError:
                return bool(cb())

    def _resolve_client_id(self) -> str:
        """Resolve Shoonya OAuth client_id (typically <USER_ID>_U)."""
        if self.api_key and self.api_key != self.secret_key and len(self.api_key) != 64:
            if not self.api_key.endswith("_U") and self.username and self.api_key == self.username:
                return f"{self.api_key}_U"
            return self.api_key
        if self.username:
            return f"{self.username}_U"
        return self.api_key

    def getOAuthURL(self) -> str:  # noqa: N802
        client_id = self._resolve_client_id()
        return f"https://{self.auth_host}/OAuthlogin/authorize/oauth?client_id={client_id}"

    def fetch_oauth_code_direct(
        self,
        user_id: str,
        password: str,
        totp_code: str,
        client_id: Optional[str] = None,
    ) -> str:
        """Obtain the OAuth authorization code via Shoonya QuickAuth NOREN_API handshake."""
        uid = user_id.strip().upper()
        self.username = uid
        self.account_id = self.account_id or uid
        if client_id and client_id != self.secret_key and len(client_id) != 64:
            cid = client_id
        else:
            cid = self._resolve_client_id() or f"{uid}_U"

        pwd_hash = hashlib.sha256(password.encode("utf-8")).hexdigest()
        app_hash = hashlib.sha256(f"{uid}|S3cur3!d".encode("utf-8")).hexdigest()
        payload = {
            "apkversion": "W2_20260827",
            "uid": uid,
            "pwd": pwd_hash,
            "factor2": totp_code,
            "appkey": app_hash,
            "imei": str(uuid.uuid4()),
            "addldivinf": "Mozilla/5.0",
            "app_key": cid,
            "source": "API",
            "vc": "NOREN_API",
        }
        resp = self._session.post(
            f"{self.host}QuickAuth",
            data=f"jData={json.dumps(payload)}",
            timeout=15,
        )
        data = resp.json()
        if data.get("stat") == "Ok":
            if data.get("susertoken"):
                self._quick_susertoken = str(data["susertoken"]).strip()
                self.susertoken = self._quick_susertoken
            if data.get("code"):
                return str(data["code"]).strip()
        raise RuntimeError(f"QuickAuth OAuth code request failed: {data}")

    def exchange_oauth_code(self, code: str) -> Dict[str, Any]:
        cid = self._resolve_client_id()
        uid = self.username
        checksum = hashlib.sha256((cid + self.secret_key + code).encode("utf-8")).hexdigest()
        payload: Dict[str, Any] = {"code": code, "checksum": checksum}
        if uid:
            payload["uid"] = uid
        resp = self._session.post(
            f"{self.host}GenAcsTok",
            data=f"jData={json.dumps(payload)}",
            timeout=15,
        )
        data = resp.json()
        if isinstance(data, dict) and data.get("susertoken") and not data.get("access_token"):
            data["access_token"] = data["susertoken"]
        return data

    def getAccessToken(self, code: str) -> Dict[str, Any]:  # noqa: N802
        return self.exchange_oauth_code(code)

    def injectOAuthHeader(
        self,
        access_token: str,
        user_id: str,
        account_id: str,
        susertoken: str = "",
        use_bearer: bool = True,
    ) -> None:  # noqa: N802
        self._use_bearer = bool(use_bearer and access_token)
        self.access_token = access_token if use_bearer else ""
        self.susertoken = susertoken or access_token
        self.username = (user_id or "").strip().upper()
        self.account_id = (account_id or user_id or "").strip().upper()
        if use_bearer and access_token:
            self._session.headers.update({"Authorization": f"Bearer {access_token}"})
        else:
            self._session.headers.pop("Authorization", None)

    def _post(
        self,
        endpoint: str,
        body: Dict[str, Any],
        _retry: bool = True,
        _allow_jkey_fallback: bool = True,
    ) -> Any:
        res: Any = None
        is_order_critical = endpoint in self.ORDER_CRITICAL_ENDPOINTS
        used_token = ""
        try:
            with self._http_lock:
                use_bearer = bool(self._use_bearer and self.access_token)
                token_to_send = self.susertoken or self.access_token
                used_token = str(self.access_token or self.susertoken or "")
                if use_bearer:
                    data = f"jData={json.dumps(body)}"
                elif token_to_send:
                    data = f"jData={json.dumps(body)}&jKey={token_to_send}"
                else:
                    data = f"jData={json.dumps(body)}"

                resp = self._session.post(f"{self.host}{endpoint}", data=data, timeout=15)
                try:
                    res = resp.json()
                except ValueError:
                    res = None

                if endpoint in ("PositionBook", "OrderBook", "TradeBook"):
                    if isinstance(res, dict) and res.get("stat") == "Not_Ok":
                        if "no data" in str(res.get("emsg") or "").lower():
                            return []
                    if res is None and resp.status_code == 404:
                        return []

                resp_snippet = ""
                if resp.status_code == 401:
                    raw_txt = getattr(resp, "text", "")
                    resp_snippet = raw_txt.strip()[:140] if isinstance(raw_txt, str) else ""
                    if _allow_jkey_fallback and use_bearer:
                        alt_tok = self._quick_susertoken or self.susertoken or self.access_token
                        if alt_tok:
                            orig_auth = self._session.headers.pop("Authorization", None)
                            try:
                                fb_resp = self._session.post(
                                    f"{self.host}{endpoint}",
                                    data=f"jData={json.dumps(body)}&jKey={alt_tok}",
                                    timeout=15,
                                )
                            except Exception:
                                if orig_auth:
                                    self._session.headers["Authorization"] = orig_auth
                                raise
                            try:
                                fb_res = fb_resp.json()
                            except ValueError:
                                fb_res = None
                            if endpoint in ("PositionBook", "OrderBook", "TradeBook") and isinstance(fb_res, dict):
                                if fb_res.get("stat") == "Not_Ok" and "no data" in str(fb_res.get("emsg") or "").lower():
                                    self._use_bearer = False
                                    self.access_token = ""
                                    self.susertoken = alt_tok
                                    return []
                            if fb_resp.status_code != 401:
                                self._use_bearer = False
                                self.access_token = ""
                                self.susertoken = alt_tok
                                resp = fb_resp
                                res = fb_res
                            elif orig_auth:
                                self._session.headers["Authorization"] = orig_auth

            if resp.status_code == 401 and _retry and self._reauth_callback:
                logger.warning("Shoonya API returned 401 on %s (%s); re-authenticating...", endpoint, resp_snippet)
                if self._invoke_reauth(urgent=is_order_critical, failed_token=used_token):
                    return self._post(endpoint, body, _retry=False, _allow_jkey_fallback=False)

            if res is None:
                if resp.status_code == 404 and endpoint in ("PositionBook", "OrderBook", "TradeBook"):
                    return []
                resp.raise_for_status()
                return {}

            if isinstance(res, dict) and res.get("stat") == "Not_Ok":
                emsg = str(res.get("emsg") or "").lower()
                if endpoint in ("PositionBook", "OrderBook", "TradeBook") and "no data" in emsg:
                    return []
                if _retry and self._reauth_callback:
                    if any(err in emsg for err in ("session", "invalid session", "not logged in", "expired", "token")):
                        logger.warning("Shoonya session invalid on %s (%s); triggering re-auth...", endpoint, emsg)
                        if self._invoke_reauth(urgent=is_order_critical, failed_token=used_token):
                            return self._post(endpoint, body, _retry=False, _allow_jkey_fallback=False)
            return res
        except requests.HTTPError as exc:
            if exc.response is not None and exc.response.status_code == 401 and _retry and self._reauth_callback:
                if self._invoke_reauth(urgent=is_order_critical, failed_token=used_token):
                    return self._post(endpoint, body, _retry=False, _allow_jkey_fallback=False)
            raise

    def get_limits(self, _retry: bool = True) -> Dict[str, Any]:
        return self._post("Limits", {"uid": self.username, "actid": self.account_id}, _retry=_retry)

    def get_quotes(self, exchange: str, token: str) -> Dict[str, Any]:
        resp = self._post("GetQuotes", {"uid": self.username, "exch": exchange, "token": str(token)})
        return resp if isinstance(resp, dict) else {}

    def get_time_price_series(
        self,
        exchange: str,
        token: str,
        starttime: Optional[int] = None,
        endtime: Optional[int] = None,
        intrv: str = "5",
    ) -> List[Dict[str, Any]]:
        payload: Dict[str, Any] = {
            "uid": self.username,
            "exch": exchange,
            "token": str(token),
            "intrv": str(intrv),
        }
        if starttime is not None:
            payload["st"] = str(int(starttime))
        if endtime is not None:
            payload["et"] = str(int(endtime))
        resp = self._post("TPSeries", payload)
        return resp if isinstance(resp, list) else []

    def place_order(self, **kwargs: Any) -> Dict[str, Any]:
        payload = {
            "ordersource": "API",
            "uid": self.username,
            "actid": self.account_id,
            "exch": kwargs["exchange"],
            "tsym": kwargs["tradingsymbol"],
            "qty": str(int(kwargs["quantity"])),
            "prc": str(kwargs.get("price", 0)),
            "trgprc": str(kwargs.get("trigger_price", 0)),
            "dscqty": str(kwargs.get("discloseqty", 0)),
            "prd": kwargs.get("product_type", "I"),
            "trantype": kwargs["buy_or_sell"],
            "prctyp": kwargs.get("price_type", "LMT"),
            "ret": kwargs.get("retention", "DAY"),
            "remarks": kwargs.get("remarks", "AutoCross"),
            "amo": kwargs.get("amo", "NO"),
        }
        return self._post("PlaceOrder", payload)

    def single_order_status(self, orderno: str) -> Dict[str, Any]:
        resp = self._post(
            "SingleOrdStatus",
            {"uid": self.username, "actid": self.account_id, "norenordno": str(orderno)},
        )
        if isinstance(resp, list):
            return resp[0] if resp else {}
        return resp if isinstance(resp, dict) else {}

    def cancel_order(self, orderno: str) -> Dict[str, Any]:
        return self._post(
            "CancelOrder",
            {"ordersource": "API", "uid": self.username, "norenordno": str(orderno)},
        )

    def get_positions(self) -> List[Dict[str, Any]]:
        resp = self._post("PositionBook", {"uid": self.username, "actid": self.account_id})
        return resp if isinstance(resp, list) else []

    def get_order_book(self) -> List[Dict[str, Any]]:
        resp = self._post("OrderBook", {"uid": self.username})
        return resp if isinstance(resp, list) else []

    def start_websocket(
        self,
        order_update_callback: Optional[Callable[[Dict[str, Any]], None]] = None,
        subscribe_callback: Optional[Callable[[Dict[str, Any]], None]] = None,
        socket_open_callback: Optional[Callable[[], None]] = None,
        socket_close_callback: Optional[Callable[[], None]] = None,
        socket_error_callback: Optional[Callable[[Any], None]] = None,
    ) -> None:
        def _on_open(ws: Any) -> None:
            token_to_send = self._quick_susertoken or self.susertoken or self.access_token
            connect_msg = {
                "t": "c",
                "uid": self.username,
                "actid": self.account_id,
                "susertoken": token_to_send,
                "source": "API",
            }
            ws.send(json.dumps(connect_msg))

        def _on_message(_ws: Any, message: str) -> None:
            try:
                data = json.loads(message)
            except Exception:
                return
            msg_type = data.get("t")
            if msg_type in {"ck", "ak"}:
                if data.get("s") in ("OK", "Ok"):
                    self._ws_connected = True
                    logger.info("Shoonya WebSocket handshake confirmed (%s=OK)", msg_type)
                    if socket_open_callback:
                        socket_open_callback()
                else:
                    logger.error("Shoonya WebSocket auth rejected: %s", data)
                    if self._reauth_callback:
                        threading.Thread(target=self._reauth_callback, name="ws-reauth", daemon=True).start()
                    if socket_error_callback:
                        socket_error_callback(data)
            elif msg_type in {"tk", "tf", "dk", "df"} and subscribe_callback:
                subscribe_callback(data)
            elif msg_type == "om" and order_update_callback:
                order_update_callback(data)

        def _on_error(_ws: Any, error: Any) -> None:
            if socket_error_callback:
                socket_error_callback(error)

        def _on_close(_ws: Any, *_args: Any) -> None:
            self._ws_connected = False
            if socket_close_callback:
                socket_close_callback()

        self._ws_app = websocket.WebSocketApp(
            self.websocket_url,
            on_open=_on_open,
            on_message=_on_message,
            on_error=_on_error,
            on_close=_on_close,
        )
        self._ws_thread = threading.Thread(
            target=self._ws_app.run_forever,
            kwargs={"ping_interval": 20, "ping_timeout": 10},
            name="shoonya-ws",
            daemon=True,
        )
        self._ws_thread.start()

    def close_websocket(self) -> None:
        if self._ws_app is not None:
            try:
                self._ws_app.close()
            except Exception:
                pass
            self._ws_app = None
            self._ws_connected = False

    def subscribe(self, instrument: Any) -> None:
        if self._ws_app is None or not self._ws_connected:
            return
        keys = instrument if isinstance(instrument, list) else [instrument]
        payload = {"t": "t", "k": "#".join(str(k) for k in keys)}
        self._ws_app.send(json.dumps(payload))

    def unsubscribe(self, instrument: Any) -> None:
        if self._ws_app is None or not self._ws_connected:
            return
        keys = instrument if isinstance(instrument, list) else [instrument]
        payload = {"t": "u", "k": "#".join(str(k) for k in keys)}
        self._ws_app.send(json.dumps(payload))


class ShoonyaClient:
    """Thread-safe Shoonya broker client supporting LIVE and PAPER modes with WebSocket streaming."""

    def __init__(self, settings: AppSettings, raw_api: Optional[Any] = None) -> None:
        self.settings = settings
        self._lock = threading.RLock()
        self._tick_store: Dict[str, Tuple[float, float, float]] = {}  # key -> (ltp, monotonic_ts, wall_ts)
        self.subscribed_tokens: set[str] = set()
        self.last_tick_monotonic: float = 0.0
        self.ws_connected: bool = False

        # Paper simulator state
        self._paper_orders: Dict[str, Dict[str, Any]] = {}
        self._paper_positions: Dict[str, Dict[str, Any]] = {}
        self._token_by_tsym: Dict[str, str] = {}

        # Callbacks
        self._tick_listeners: List[Callable[[Dict[str, Any]], None]] = []
        self._reauth_callback: Optional[Callable[..., bool]] = None
        self._last_reconnect_monotonic: float = 0.0

        if raw_api is not None:
            self.api = raw_api
        else:
            self.api = CompatibleNorenApi(
                host=settings.shoonya_host,
                websocket_url=settings.shoonya_ws_url,
                api_key=settings.shoonya_api_key,
                secret_key=settings.shoonya_secret_key,
                redirect_uri=settings.shoonya_redirect_uri,
                user_id=settings.shoonya_user_id,
                auth_host=settings.shoonya_auth_host,
            )

    def register_tick_listener(self, callback: Callable[[Dict[str, Any]], None]) -> None:
        with self._lock:
            self._tick_listeners.append(callback)

    def register_reauth_callback(self, callback: Callable[..., bool]) -> None:
        with self._lock:
            self._reauth_callback = callback
            if hasattr(self.api, "_reauth_callback"):
                self.api._reauth_callback = callback

    def register_symbol_token(self, tradingsymbol: str, exchange: str, token: str) -> None:
        with self._lock:
            self._token_by_tsym[tradingsymbol] = f"{exchange}|{token}"

    def update_ltp(self, key: str, ltp: float) -> None:
        """Update cached LTP & timestamps for a token key (e.g. NSE|26000 or NFO|52821)."""
        now_m = time.monotonic()
        now_w = time.time()
        with self._lock:
            self._tick_store[key] = (float(ltp), now_m, now_w)
            self.last_tick_monotonic = now_m

    def get_ltp(self, key: str) -> Optional[float]:
        with self._lock:
            item = self._tick_store.get(key)
            return item[0] if item else None

    def get_ltp_with_ts(self, key: str) -> Tuple[Optional[float], float, float]:
        """Return (ltp, monotonic_ts, wall_ts) for key, or (None, 0.0, 0.0)."""
        with self._lock:
            return self._tick_store.get(key, (None, 0.0, 0.0))

    def start_websocket(self) -> None:
        def _on_tick(tick: Dict[str, Any]) -> None:
            exch = tick.get("e", "")
            tok = tick.get("tk", "")
            key = f"{exch}|{tok}" if exch and tok else ""
            raw_lp = tick.get("lp")
            if key and raw_lp is not None:
                try:
                    self.update_ltp(key, float(raw_lp))
                except (ValueError, TypeError):
                    pass
            for listener in list(self._tick_listeners):
                try:
                    listener(tick)
                except Exception as exc:
                    logger.error("Tick listener error: %s", exc)

        def _on_open() -> None:
            with self._lock:
                self.ws_connected = True
                self.last_tick_monotonic = time.monotonic()
                tokens = list(self.subscribed_tokens)
            logger.info("Shoonya WebSocket connected; subscribing to %d tokens", len(tokens))
            if tokens:
                try:
                    self.api.subscribe(tokens)
                except Exception as exc:
                    logger.error("Failed re-subscribing tokens on WS open: %s", exc)

        def _on_close() -> None:
            with self._lock:
                self.ws_connected = False
            logger.warning("Shoonya WebSocket closed")

        def _on_error(err: Any) -> None:
            logger.error("Shoonya WebSocket error: %s", err)

        self.api.start_websocket(
            subscribe_callback=_on_tick,
            socket_open_callback=_on_open,
            socket_close_callback=_on_close,
            socket_error_callback=_on_error,
        )

    def reconnect_websocket(self) -> None:
        logger.info("Restarting Shoonya WebSocket connection...")
        with self._lock:
            self.ws_connected = False
        try:
            self.api.close_websocket()
        except Exception:
            pass
        self.start_websocket()

    def subscribe(self, keys: List[str]) -> None:
        with self._lock:
            new_keys = [k for k in keys if k]
            self.subscribed_tokens.update(new_keys)
        if new_keys and self.ws_connected:
            try:
                self.api.subscribe(new_keys)
            except Exception as exc:
                logger.error("WebSocket subscribe error: %s", exc)

    def unsubscribe(self, keys: List[str]) -> None:
        with self._lock:
            rem_keys = [k for k in keys if k]
            for k in rem_keys:
                self.subscribed_tokens.discard(k)
        if rem_keys and self.ws_connected and hasattr(self.api, "unsubscribe"):
            try:
                self.api.unsubscribe(rem_keys)
            except Exception as exc:
                logger.debug("WebSocket unsubscribe error: %s", exc)

    def check_ws_watchdog(self, now_ist: Optional[datetime] = None) -> bool:
        """Reconnect WebSocket if disconnected or silent during active market hours."""
        dt = now_ist or datetime.now(IST)
        if not is_nse_trading_day(dt.date()):
            return False
        if not (dt_time(9, 15) <= dt.time() <= dt_time(15, 30)) or not self.subscribed_tokens:
            return False
        now_m = time.monotonic()
        if not self.ws_connected:
            if (now_m - self._last_reconnect_monotonic) < 60.0:
                return False
        else:
            if dt.time() < dt_time(9, 16, 30):
                return False
            elapsed = now_m - self.last_tick_monotonic if self.last_tick_monotonic > 0 else 999.0
            if elapsed <= 90.0 or (now_m - self._last_reconnect_monotonic) < 120.0:
                return False

        self._last_reconnect_monotonic = now_m
        logger.warning("WebSocket watchdog reconnecting...")
        self.reconnect_websocket()
        return True

    def get_quotes(self, exchange: str, token: str, expected_tsym: str = "") -> Dict[str, Any]:
        """Fetch quotes and reject mismatched responses (e.g. Shoonya returning Nifty 50 for an option)."""
        if not hasattr(self.api, "get_quotes"):
            return {}
        req_exch = str(exchange or "").strip().upper()
        req_tok = str(token or "").strip()
        req_tsym = str(expected_tsym or "").strip().upper()
        for attempt in range(1, 3):
            resp = self.api.get_quotes(exchange=exchange, token=token)
            if not isinstance(resp, dict) or not resp or resp.get("stat") != "Ok":
                if attempt == 1:
                    time.sleep(0.15)
                    continue
                return {}
            resp_tok = str(resp.get("token") or "").strip()
            resp_exch = str(resp.get("exch") or "").strip().upper()
            resp_tsym = str(resp.get("tsym") or "").strip().upper()
            mismatch = (
                (bool(resp_tok) and resp_tok != req_tok)
                or (bool(resp_exch) and resp_exch != req_exch)
                or (bool(req_tsym) and bool(resp_tsym) and resp_tsym != req_tsym)
            )
            if not mismatch:
                return resp
            logger.warning(
                "Shoonya GetQuotes mismatch (%d/2): asked %s|%s (%s), got %s|%s (%s)",
                attempt,
                req_exch,
                req_tok,
                req_tsym or "--",
                resp_exch or "--",
                resp_tok or "--",
                resp_tsym or "--",
            )
            time.sleep(0.2)
        return {}

    def get_validated_ltp(
        self,
        exchange: str,
        token: str,
        tradingsymbol: str = "",
        strike: Optional[int] = None,
        option_type: str = "",
        spot_price: Optional[float] = None,
        max_ws_age_sec: float = 15.0,
    ) -> Optional[float]:
        """Prefer fresh WebSocket tick; fall back to validated GetQuotes, then 1m TPSeries close."""
        key = f"{exchange}|{token}"
        ws_ltp, mono_ts, _ = self.get_ltp_with_ts(key)
        if ws_ltp is not None and (time.monotonic() - mono_ts) <= max_ws_age_sec:
            if exchange != "NFO" or strike is None or is_sane_option_ltp(ws_ltp, strike, option_type, spot_price):
                return ws_ltp

        q = self.get_quotes(exchange, token, expected_tsym=tradingsymbol)
        if q and q.get("lp") is not None:
            try:
                lp = float(q["lp"])
                if exchange != "NFO" or strike is None or is_sane_option_ltp(lp, strike, option_type, spot_price):
                    self.update_ltp(key, lp)
                    return lp
            except (ValueError, TypeError):
                pass

        if exchange == "NFO":
            # Fallback to 1m candle close (Shoonya TPSeries is token-isolated)
            try:
                now = time.time()
                start_ts = int(datetime.fromtimestamp(now, IST).replace(hour=0, minute=0, second=0, microsecond=0).timestamp())
                series = self.get_time_price_series("NFO", str(token), starttime=start_ts, endtime=int(now) + 600, intrv="1")
                best_t = -1
                best_c: Optional[float] = None
                for row in series:
                    try:
                        t = int(datetime.strptime(row["time"], "%d-%m-%Y %H:%M:%S").replace(tzinfo=IST).timestamp())
                        c_px = float(row["intc"])
                        if t > best_t:
                            best_t, best_c = t, c_px
                    except (KeyError, TypeError, ValueError):
                        continue
                if best_c is not None and (strike is None or is_sane_option_ltp(best_c, strike, option_type, spot_price)):
                    d = abs(now - best_t)
                    if min(d, abs(d - 19800), abs(d + 19800)) <= 180:
                        self.update_ltp(key, best_c)
                        return best_c
            except Exception:
                pass
        return ws_ltp

    def get_time_price_series(
        self,
        exchange: str,
        token: str,
        starttime: int,
        endtime: Optional[int] = None,
        intrv: str = "5",
    ) -> List[Dict[str, Any]]:
        return self.api.get_time_price_series(
            exchange=exchange,
            token=token,
            starttime=starttime,
            endtime=endtime,
            intrv=intrv,
        )

    def place_order(
        self,
        buy_or_sell: str,
        exchange: str,
        tradingsymbol: str,
        quantity: int,
        price_type: str = "LMT",
        price: float = 0.0,
        product_type: str = "I",
        remarks: str = "AutoCross",
    ) -> Dict[str, Any]:
        if self.settings.mode == "LIVE":
            return self.api.place_order(
                buy_or_sell=buy_or_sell,
                exchange=exchange,
                tradingsymbol=tradingsymbol,
                quantity=quantity,
                price_type=price_type,
                price=price,
                product_type=product_type,
                remarks=remarks,
            )
        return self._paper_place_order(
            buy_or_sell=buy_or_sell,
            exchange=exchange,
            tradingsymbol=tradingsymbol,
            quantity=quantity,
            price_type=price_type,
            price=price,
            product_type=product_type,
        )

    def _paper_place_order(
        self,
        buy_or_sell: str,
        exchange: str,
        tradingsymbol: str,
        quantity: int,
        price_type: str,
        price: float,
        product_type: str,
    ) -> Dict[str, Any]:
        with self._lock:
            orderno = f"PAPER-{int(time.time() * 1000)}-{len(self._paper_orders) + 1}"
            key = self._token_by_tsym.get(tradingsymbol, "")
            fill_px = self.get_ltp(key) if key else None
            if fill_px is None:
                fill_px = float(price) if price > 0 else 100.0
            order = {
                "stat": "Ok",
                "norenordno": orderno,
                "tsym": tradingsymbol,
                "exch": exchange,
                "trantype": buy_or_sell,
                "qty": str(quantity),
                "prctyp": price_type,
                "prc": f"{price:.2f}",
                "avgprc": f"{fill_px:.2f}",
                "status": "COMPLETE",
                "prd": product_type,
            }
            self._paper_orders[orderno] = order
            signed = int(quantity) if buy_or_sell == "B" else -int(quantity)
            pos = self._paper_positions.get(tradingsymbol)
            if pos is None:
                self._paper_positions[tradingsymbol] = {
                    "exch": exchange,
                    "tsym": tradingsymbol,
                    "token": key.split("|")[1] if "|" in key else "",
                    "netqty": str(signed),
                    "avgprc": f"{fill_px:.2f}",
                    "prd": product_type,
                }
            else:
                new_qty = int(pos["netqty"]) + signed
                pos["netqty"] = str(new_qty)
                if new_qty == 0:
                    self._paper_positions.pop(tradingsymbol, None)
            logger.info("[PAPER] %s %s x%d filled @ %.2f (%s)", buy_or_sell, tradingsymbol, quantity, fill_px, orderno)
            return {"stat": "Ok", "norenordno": orderno}

    def single_order_status(self, orderno: str) -> Dict[str, Any]:
        if self.settings.mode == "LIVE":
            return self.api.single_order_status(orderno)
        with self._lock:
            return dict(self._paper_orders.get(str(orderno), {}))

    def cancel_order(self, orderno: str) -> Dict[str, Any]:
        if self.settings.mode == "LIVE":
            return self.api.cancel_order(orderno)
        with self._lock:
            order = self._paper_orders.get(str(orderno))
            if not order:
                return {"stat": "Not_Ok", "emsg": "Paper order not found"}
            if order.get("status") != "COMPLETE":
                order["status"] = "CANCELED"
            return {"stat": "Ok", "result": orderno}

    def get_positions(self) -> List[Dict[str, Any]]:
        if self.settings.mode == "LIVE":
            return self.api.get_positions()
        with self._lock:
            return [dict(p) for p in self._paper_positions.values()]

    def get_limits(self) -> Dict[str, Any]:
        if self.settings.mode == "LIVE" or self.api.access_token or self.api.susertoken:
            return self.api.get_limits()
        return {"stat": "Ok", "cash": "0.00", "mode": "PAPER"}
