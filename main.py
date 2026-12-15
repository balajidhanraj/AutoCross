"""Entry point: IST daily scheduler, Shoonya WebSocket loop, and FastAPI Web UI server."""

from __future__ import annotations

import argparse
import os
import threading
import time
import urllib.request
from datetime import date, datetime, time as dt_time, timedelta
from typing import Any, Dict, Optional, Tuple

import uvicorn

from broker.auth import ShoonyaAuthenticator
from broker.instrument_mapper import InstrumentMapper
from broker.shoonya_client import ShoonyaClient
from config.settings import (
    CREDENTIAL_KEYS,
    IST,
    RUNTIME_EDITABLE_KEYS,
    AppSettings,
    is_nse_trading_day,
    load_settings,
)
from engine.option_exit_manager import OptionExitManager
from engine.risk_manager import RiskManager
from engine.strategy_cross import (
    CANDLE_SEC,
    CrossParams,
    CrossStrategyEngine,
    detect_timestamp_offset,
    mins,
    run_day_replay,
    run_stats_report,
)
from services.runtime_state_store import RuntimeStateStore
from ui.dashboard import create_app
from utils.logger import get_logger, setup_logging
from utils.notifier import TelegramNotifier

logger = get_logger("main")

INDEX_EXCH = "NSE"
INDEX_TOKEN = "26000"
INDEX_KEY = f"{INDEX_EXCH}|{INDEX_TOKEN}"
HIST_DAYS = 8


class AutoCrossOrchestrator:
    """Coordinates auth, market data, Cross/Box strategy, option rupee exits, and IST schedule."""

    def __init__(self, settings: Optional[AppSettings] = None) -> None:
        self.settings = settings or load_settings()
        setup_logging(self.settings.log_dir)

        self.notifier = TelegramNotifier(
            bot_token=self.settings.telegram_bot_token,
            chat_id=self.settings.telegram_chat_id,
        )
        self.client = ShoonyaClient(self.settings)
        self.auth = ShoonyaAuthenticator(self.settings, self.client.api, notifier=self.notifier)
        self.mapper = InstrumentMapper(self.client, settings=self.settings)
        self.strategy = CrossStrategyEngine(CrossParams.from_settings(self.settings))
        self.option_exit = OptionExitManager(self.settings)
        self.risk_manager = RiskManager(
            self.settings,
            self.client,
            self.mapper,
            notifier=self.notifier,
        )

        self.state_store = RuntimeStateStore(
            self.settings.data_dir,
            database_url=self.settings.database_url,
            state_key="autocross",
        )

        self._lock = threading.RLock()
        self._stop_event = threading.Event()
        self._loop_thread: Optional[threading.Thread] = None

        self.candles_by_t: Dict[int, Dict[str, Any]] = {}
        self.ts_offset: Optional[int] = None
        self.done_t: Optional[int] = None
        self._last_fetch: float = 0.0
        self._last_opt_check: float = 0.0
        self._last_reconcile: float = 0.0
        self._last_ip_check: float = 0.0
        self._milestone_done: Dict[str, date] = {}

        self.public_ip: str = "detecting..."
        self.previous_public_ip: str = ""

        self._env_baseline_config: Dict[str, Any] = {
            k: getattr(self.settings, k) for k in RUNTIME_EDITABLE_KEYS
        }
        self._runtime_config_overrides: Dict[str, Any] = {}
        self._saved_credentials: Dict[str, str] = {}
        self._tracked_position_key: Optional[Tuple[str, Any]] = None

        self.client.subscribe([INDEX_KEY])
        self.client.register_reauth_callback(self._handle_reauth)
        self.auth.register_token_persist_callback(self._on_token_persisted)
        self.risk_manager.register_state_change_callback(self._on_risk_state_change)

        restored_token = self._restore_state()
        self._tracked_position_key = self._current_position_key()
        if self.settings.shoonya_user_id and restored_token:
            try:
                self.auth.load_cached_token(external_payload=restored_token)
            except Exception as exc:
                logger.debug("Startup cached token check skipped: %s", exc)

        if os.getenv("PYTEST_CURRENT_TEST"):
            self.public_ip = "test"
        else:
            threading.Thread(target=self._detect_public_ip, name="public-ip", daemon=True).start()

    def _on_token_persisted(self, _payload: Dict[str, Any]) -> None:
        self._persist_state()

    def _current_position_key(self) -> Optional[Tuple[str, Any]]:
        pos = self.risk_manager.position
        if not pos:
            return None
        return (str(pos.get("symbol") or ""), pos.get("opened"))

    def _on_risk_state_change(self) -> None:
        with self._lock:
            cur_key = self._current_position_key()
            if cur_key != self._tracked_position_key:
                self._tracked_position_key = cur_key
                self.option_exit.reset_freshness()
        self._persist_state()

    def _record_config_overrides(self, applied: Dict[str, Any]) -> None:
        for key, val in applied.items():
            if key not in RUNTIME_EDITABLE_KEYS:
                continue
            if val != self._env_baseline_config.get(key):
                self._runtime_config_overrides[key] = val
            else:
                self._runtime_config_overrides.pop(key, None)

    def _sync_credential_clients(self) -> None:
        api = self.client.api
        api.username = self.settings.shoonya_user_id
        api.account_id = self.settings.effective_account_id
        api.api_key = self.settings.shoonya_api_key
        api.secret_key = self.settings.shoonya_secret_key
        self.notifier.reconfigure(
            self.settings.telegram_bot_token,
            self.settings.telegram_chat_id,
        )

    def _clear_shoonya_session(self) -> None:
        api = self.client.api
        api.access_token = ""
        api.susertoken = ""
        api._quick_susertoken = ""
        api._use_bearer = False
        sess = getattr(api, "_session", None)
        if sess is not None and hasattr(sess, "headers"):
            sess.headers.pop("Authorization", None)
        if self.auth.token_path.exists():
            try:
                self.auth.token_path.unlink()
            except OSError:
                pass
        self.auth.last_login_status = "NOT_AUTHENTICATED"
        self._milestone_done.pop("ws", None)

    def _restore_state(self) -> Optional[Dict[str, Any]]:
        state = self.state_store.load()
        if not state:
            return None
        if isinstance(state.get("credentials"), dict) and state["credentials"]:
            to_apply: Dict[str, Any] = {}
            saved_clean: Dict[str, str] = {}
            for raw_k, raw_v in state["credentials"].items():
                key = str(raw_k).strip().lower()
                val = str(raw_v or "").strip()
                if key not in CREDENTIAL_KEYS or not val:
                    continue
                saved_clean[key] = val
                if not str(getattr(self.settings, key, "") or "").strip():
                    to_apply[key] = val
            self._saved_credentials = saved_clean
            if to_apply:
                self.settings.apply_credential_updates(to_apply)
            self._sync_credential_clients()
        if isinstance(state.get("config_overrides"), dict) and state["config_overrides"]:
            try:
                applied, _ = self.settings.apply_runtime_updates(state["config_overrides"])
                self._record_config_overrides(applied)
                self.strategy.P = CrossParams.from_settings(self.settings)
            except Exception as exc:
                logger.warning("Failed restoring config overrides: %s", exc)
        if isinstance(state.get("risk"), dict):
            self.risk_manager.restore_state(state["risk"])
        tok = state.get("oauth_token")
        return tok if isinstance(tok, dict) else None

    def _persist_state(self, sync: bool = False) -> None:
        with self._lock:
            token_payload = None
            if self.auth.token_path.exists():
                try:
                    import json
                    token_payload = json.loads(self.auth.token_path.read_text(encoding="utf-8"))
                except Exception:
                    token_payload = None
            payload = {
                "updated_at": datetime.now(IST).isoformat(timespec="seconds"),
                "config_overrides": dict(self._runtime_config_overrides),
                "credentials": dict(self._saved_credentials),
                "risk": self.risk_manager.export_state(),
                "oauth_token": token_payload,
            }
            self.state_store.save(payload, sync=sync)

    def _handle_reauth(self, urgent: bool = False, failed_token: str = "") -> bool:
        logger.info("Re-auth triggered (urgent=%s)", urgent)
        tok = self.auth.ensure_authenticated(force_refresh=True)
        return bool(tok)

    def _detect_public_ip(self) -> None:
        for url in ("https://api.ipify.org", "https://ifconfig.me/ip"):
            try:
                with urllib.request.urlopen(url, timeout=6) as resp:
                    ip = resp.read().decode("utf-8", "replace").strip()
                if ip and "." in ip:
                    if self.previous_public_ip and self.previous_public_ip != ip and self.notifier:
                        self.notifier.send_async(
                            f"<b>AutoCross Render Public IP Changed</b>\n"
                            f"Old: <code>{self.previous_public_ip}</code>\nNew: <code>{ip}</code>\n"
                            f"Update Shoonya API Key IP if orders fail."
                        )
                    self.previous_public_ip = self.public_ip if self.public_ip != "detecting..." else ip
                    self.public_ip = ip
                    return
            except Exception:
                continue
        if self.public_ip == "detecting...":
            self.public_ip = "unknown"

    def _start_market_feed_if_ready(self, now_ist: Optional[datetime] = None) -> bool:
        """Start WebSocket and backfill 5m history once per trading day after auth."""
        dt = now_ist or datetime.now(IST)
        today = dt.date()
        with self._lock:
            if not self.auth.is_authenticated:
                return False
            if not is_nse_trading_day(today) or not (dt_time(9, 14) <= dt.time() <= dt_time(15, 35)):
                return False
            if self._milestone_done.get("ws") == today:
                return False
            self._milestone_done["ws"] = today

        try:
            self.client.start_websocket()
            self._backfill_history(HIST_DAYS)
            return True
        except Exception:
            logger.exception("Failed starting market feed / backfilling history")
            with self._lock:
                if self._milestone_done.get("ws") == today:
                    self._milestone_done.pop("ws", None)
            return False

    def handle_oauth_callback(self, code_or_url: str) -> Tuple[bool, str]:
        try:
            self.auth.exchange_oauth_code(code_or_url)
            self._persist_state()
            self._start_market_feed_if_ready()
            return True, "Shoonya OAuth session active."
        except Exception as exc:
            return False, str(exc)

    def trigger_auto_login(self) -> Tuple[bool, str]:
        tok = self.auth.ensure_authenticated(force_refresh=True)
        if tok:
            self._persist_state()
            self._start_market_feed_if_ready()
            return True, f"Authenticated ({self.settings.shoonya_user_id})."
        return False, self.auth.last_login_status

    def set_paused(self, paused: bool) -> None:
        with self._lock:
            self.risk_manager.paused = paused
            self._persist_state()

    def set_mode(self, mode: str) -> str:
        with self._lock:
            applied, _ = self.settings.apply_runtime_updates({"mode": mode})
            self._record_config_overrides(applied)
            self._persist_state()
            return str(applied["mode"])

    def update_runtime_config(self, updates: Dict[str, Any]) -> Tuple[Dict[str, Any], list[str]]:
        with self._lock:
            applied, ignored = self.settings.apply_runtime_updates(updates)
            self._record_config_overrides(applied)
            self.strategy.P = CrossParams.from_settings(self.settings)
            self._persist_state()
            return applied, ignored

    def update_credentials(
        self,
        updates: Dict[str, Any],
        clear_shoonya: bool = False,
        clear_telegram: bool = False,
    ) -> Dict[str, Any]:
        with self._lock:
            prev_shoonya = (
                self.settings.shoonya_user_id,
                self.settings.shoonya_account_id,
                self.settings.shoonya_password,
                self.settings.shoonya_totp_secret,
                self.settings.shoonya_api_key,
                self.settings.shoonya_secret_key,
            )
            updated = self.settings.apply_credential_updates(
                updates,
                clear_shoonya=clear_shoonya,
                clear_telegram=clear_telegram,
            )
            self._saved_credentials = {
                k: str(getattr(self.settings, k, "") or "").strip()
                for k in CREDENTIAL_KEYS
                if str(getattr(self.settings, k, "") or "").strip()
            }
            self._sync_credential_clients()
            cur_shoonya = (
                self.settings.shoonya_user_id,
                self.settings.shoonya_account_id,
                self.settings.shoonya_password,
                self.settings.shoonya_totp_secret,
                self.settings.shoonya_api_key,
                self.settings.shoonya_secret_key,
            )
            if clear_shoonya or cur_shoonya != prev_shoonya:
                self._clear_shoonya_session()
            self._persist_state(sync=True)
            return {
                "updated": updated,
                "has_shoonya_credentials": bool(
                    self.settings.shoonya_user_id and self.settings.shoonya_secret_key
                ),
                "has_totp_auto_login": bool(
                    self.settings.shoonya_user_id
                    and self.settings.shoonya_password
                    and self.settings.shoonya_totp_secret
                ),
                "has_telegram": bool(
                    self.settings.telegram_bot_token and self.settings.telegram_chat_id
                ),
            }

    def panic_exit_all(self, reason: str = "PANIC_KILL_SWITCH") -> bool:
        ok = self.risk_manager.panic_exit_all(reason)
        if ok:
            self.strategy.live = False
            self.option_exit.reset_freshness()
        return ok

    def fetch_candles(self, days_back: int = 0, window: Optional[Tuple[int, int]] = None) -> int:
        if not self.auth.is_authenticated:
            return 0
        now = time.time()
        if window:
            st_ts, et_ts = window
        else:
            start = datetime.fromtimestamp(now, IST).replace(hour=0, minute=0, second=0, microsecond=0) - timedelta(days=days_back)
            st_ts, et_ts = int(start.timestamp()), int(now) + 600

        rows_raw = self.client.get_time_price_series(INDEX_EXCH, INDEX_TOKEN, starttime=st_ts, endtime=et_ts, intrv="5")
        if not rows_raw:
            return 0

        parsed = []
        for row in rows_raw:
            if not isinstance(row, dict) or row.get("stat") not in (None, "Ok"):
                continue
            try:
                t = int(IST.localize(datetime.strptime(row["time"], "%d-%m-%Y %H:%M:%S")).timestamp())
                parsed.append((t, float(row["into"]), float(row["inth"]), float(row["intl"]), float(row["intc"])))
            except (KeyError, ValueError, TypeError):
                continue
        if not parsed:
            return 0
        parsed.sort()
        if self.ts_offset is None:
            name, self.ts_offset = detect_timestamp_offset([r[0] for r in parsed], now)
            logger.info("Detected Shoonya 5m candle alignment: %s (offset=%ds)", name, self.ts_offset)

        for t0, o, h, l, c in parsed:
            t = t0 + self.ts_offset
            dt = datetime.fromtimestamp(t, IST)
            if dt.weekday() >= 5 or not (9 * 60 + 15 <= mins(t) < 15 * 60 + 30) or (t + 19800) % CANDLE_SEC != 0:
                continue
            self.candles_by_t[t] = {"t": t, "o": o, "h": h, "l": l, "c": c}
        return len(parsed)

    def _backfill_history(self, days: int = HIST_DAYS) -> None:
        got = self.fetch_candles(days_back=days)
        if not got:
            return
        now = time.time()
        for t in sorted(self.candles_by_t):
            if t + CANDLE_SEC + self.settings.bot_grace_sec > now or (self.done_t is not None and t <= self.done_t):
                continue
            self.strategy.on_close(self.candles_by_t[t])
            self.done_t = t
        if self.strategy.live and self.risk_manager.position is None:
            logger.info("History replay left chart trade open with no live position; releasing chart trade")
            self.strategy.cancel_entry()

    def _process_new_candles(self) -> None:
        now = time.time()
        for t in sorted(self.candles_by_t):
            if t + CANDLE_SEC + self.settings.bot_grace_sec > now or (self.done_t is not None and t <= self.done_t):
                continue
            c = self.candles_by_t[t]
            events = self.strategy.on_close(c)
            self.done_t = t
            for ev in events:
                if ev["event"] == "EXIT" and self.option_exit.should_block_chart_exit(self.risk_manager.position, now):
                    logger.info("Chart %s blocked: option rupee exit manager is in charge", ev["reason"])
                    continue
                ok = self.risk_manager.handle_strategy_event(ev, spot_price=float(c["c"]))
                if ev["event"] == "ENTRY" and not ok:
                    self.strategy.cancel_entry()

    def _fast_option_check(self) -> None:
        if not self.settings.bot_fast_exit:
            return
        now = time.time()
        if (now - self._last_opt_check) < self.settings.option_check_secs:
            return
        self._last_opt_check = now

        pos = self.risk_manager.position
        if pos and pos.get("entry_px") and self.settings.use_option_exit:
            spot_ltp = self.client.get_ltp(INDEX_KEY)
            opt_ltp = self.client.get_validated_ltp(
                pos.get("exchange", "NFO"),
                pos["token"],
                tradingsymbol=pos["symbol"],
                strike=pos.get("strike"),
                option_type=pos.get("option_type", ""),
                spot_price=spot_ltp,
            )
            if opt_ltp is not None:
                reason, _metrics, peak_updated = self.option_exit.evaluate(pos, opt_ltp, now)
                if peak_updated:
                    self._persist_state()
                if reason:
                    if self.risk_manager.execute_exit(reason, exit_ltp=opt_ltp):
                        self.strategy.live = False
                        self.option_exit.reset_freshness()
                    return
            if self.option_exit.is_option_in_charge(pos, now):
                return

        if not self.strategy.live or self.strategy.entry_idx is None:
            return
        spot = self.client.get_ltp(INDEX_KEY)
        if spot is None:
            return
        ev: list[Dict[str, Any]] = []
        self.strategy.track(spot, spot, spot, ev, int(now))
        for item in ev:
            ok = self.risk_manager.handle_strategy_event(item, spot_price=spot)
            if item.get("event") == "EXIT" and ok:
                self.option_exit.reset_freshness()

    def _run_scheduler_loop(self) -> None:
        logger.info("AutoCross scheduler loop started (%s mode)", self.settings.mode)
        while not self._stop_event.is_set():
            try:
                now_ist = datetime.now(IST)
                today = now_ist.date()
                self.risk_manager.roll_day(today.isoformat())

                if is_nse_trading_day(today):
                    if now_ist.time() >= dt_time(8, 40) and self._milestone_done.get("auth") != today:
                        self._milestone_done["auth"] = today
                        if self.settings.shoonya_user_id and not self.auth.is_authenticated:
                            self.auth.ensure_authenticated()

                    if now_ist.time() >= dt_time(8, 55) and self._milestone_done.get("master") != today:
                        self._milestone_done["master"] = today
                        try:
                            self.mapper.ensure_master_loaded()
                        except Exception as exc:
                            logger.warning("Morning NFO master load failed: %s", exc)

                    if dt_time(9, 14) <= now_ist.time() <= dt_time(15, 35) and self._milestone_done.get("ws") != today:
                        self._start_market_feed_if_ready(now_ist)

                    if dt_time(9, 15) <= now_ist.time() <= dt_time(15, 35):
                        now_m = time.monotonic()
                        self.client.check_ws_watchdog(now_ist)
                        if (now_m - self._last_fetch) >= self.settings.bot_poll_sec:
                            self._last_fetch = now_m
                            self.fetch_candles(0)
                            self._process_new_candles()
                        self._fast_option_check()
                        if (now_m - self._last_reconcile) >= 15.0:
                            self._last_reconcile = now_m
                            self.risk_manager.reconcile_positions()

                    if self.risk_manager.past_squareoff(now_ist) and self.risk_manager.position:
                        if self.risk_manager.execute_exit("SQUARE-OFF time"):
                            self.strategy.live = False
                            self.option_exit.reset_freshness()

                    if now_ist.time() >= dt_time(15, 35) and self._milestone_done.get("eod") != today:
                        self._milestone_done["eod"] = today
                        if self.notifier.enabled:
                            self.notifier.send_async(
                                f"<b>AutoCross EOD Summary ({today.isoformat()})</b>\n"
                                f"Mode: {self.settings.mode} | Trades: {len(self.risk_manager.closed_trades)}\n"
                                f"Realized P&amp;L: <b>Rs {self.risk_manager.daily_realized_pnl:+.2f}</b>"
                            )

                if (time.monotonic() - self._last_ip_check) >= 300.0:
                    self._last_ip_check = time.monotonic()
                    self._detect_public_ip()

            except Exception:
                logger.exception("Scheduler iteration error")

            self._stop_event.wait(timeout=1.0 if dt_time(9, 10) <= datetime.now(IST).time() <= dt_time(15, 40) else 10.0)

    def start_background_loop(self) -> None:
        if self._loop_thread is not None and self._loop_thread.is_alive():
            return
        self._loop_thread = threading.Thread(target=self._run_scheduler_loop, name="autocross-loop", daemon=True)
        self._loop_thread.start()

    def stop(self) -> None:
        self._stop_event.set()
        self.client.api.close_websocket()
        self.notifier.stop()

    def get_status_snapshot(self) -> Dict[str, Any]:
        pos = self.risk_manager.position
        opt_metrics = None
        if pos and pos.get("entry_px"):
            spot_ltp = self.client.get_ltp(INDEX_KEY)
            opt_ltp = self.client.get_ltp(f"NFO|{pos['token']}")
            levels = self.option_exit.compute_levels(float(pos["entry_px"]), int(pos["qty"]))
            if opt_ltp is not None:
                pnl = round((opt_ltp - float(pos["entry_px"])) * int(pos["qty"]), 2)
                pct = round(((opt_ltp - float(pos["entry_px"])) / float(pos["entry_px"])) * 100.0, 2)
            else:
                pnl, pct = None, None
            opt_metrics = {
                "ltp": round(opt_ltp, 2) if opt_ltp is not None else None,
                "peak_px": pos.get("peak_px"),
                "pnl_rupees": pnl,
                "pnl_pct": pct,
                **levels,
            }
        return {
            "app": "AutoCross",
            "mode": self.settings.mode,
            "paused": self.risk_manager.paused,
            "auth_ok": self.auth.is_authenticated,
            "login_status": self.auth.last_login_status,
            "ws_connected": self.client.ws_connected,
            "public_ip": self.public_ip,
            "spot_ltp": self.client.get_ltp(INDEX_KEY),
            "strategy": self.strategy.snapshot(),
            "position": dict(pos) if pos else None,
            "option_metrics": opt_metrics,
            "daily_realized_pnl": self.risk_manager.daily_realized_pnl,
            "entries_today": self.risk_manager.entries_today,
            "closed_trades": list(self.risk_manager.closed_trades[-20:]),
            "config": self.settings.public_config_dict(),
        }

    def diagnostics_day(self, target_day: date) -> Dict[str, Any]:
        if not self.candles_by_t and self.auth.is_authenticated:
            self.fetch_candles(days_back=max(10, (datetime.now(IST).date() - target_day).days + 10))
        rows = run_day_replay(self.candles_by_t, self.strategy.P, target_day)
        return {"day": target_day.isoformat(), "rows": rows}

    def diagnostics_stats(self, days: int = 30) -> Dict[str, Any]:
        if not self.candles_by_t and self.auth.is_authenticated:
            self.fetch_candles(days_back=days)
        return run_stats_report(self.candles_by_t, self.strategy.P, now_ts=time.time())


def main() -> None:
    parser = argparse.ArgumentParser(description="AutoCross NIFTY 50 Automated Trading Terminal")
    parser.add_argument("--host", default=None)
    parser.add_argument("--port", type=int, default=None)
    args = parser.parse_args()

    settings = load_settings()
    if args.host:
        settings.ui_host = args.host
    if args.port:
        settings.ui_port = args.port
    else:
        settings.ui_port = int(os.getenv("PORT") or settings.ui_port or 8000)

    orchestrator = AutoCrossOrchestrator(settings=settings)
    orchestrator.start_background_loop()
    app = create_app(orchestrator)
    uvicorn.run(app, host=settings.ui_host, port=settings.ui_port, log_level="info")


if __name__ == "__main__":
    main()
