"""Safety tests for limit pricing, order fill confirmation, option exits, persistence, and UI security."""

from __future__ import annotations

import asyncio
import json
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional

import httpx

from broker.instrument_mapper import InstrumentMapper, OptionContract
from broker.shoonya_client import ShoonyaClient, is_sane_option_ltp
from config.settings import IST, AppSettings
from engine.option_exit_manager import OptionExitManager
from engine.risk_manager import RiskManager, compute_limit_price
from main import AutoCrossOrchestrator
from services.runtime_state_store import RuntimeStateStore
from ui.dashboard import create_app


class _FakeAPI:
    """Minimal mock Shoonya Noren API for execution safety tests."""

    def __init__(self, fill_sequence: Optional[List[Dict[str, Any]]] = None) -> None:
        self.access_token = "tok"
        self.susertoken = "stok"
        self._quick_susertoken = "stok"
        self._use_bearer = True
        self.placed_orders: List[Dict[str, Any]] = []
        self.canceled_orders: List[str] = []
        self.positions: List[Dict[str, Any]] = []
        self._fill_sequence = list(fill_sequence or [{"status": "COMPLETE", "avgprc": "152.50"}])
        self._status_idx = 0

    def getOAuthURL(self) -> str:
        return "https://api.shoonya.com/OAuthlogin/authorize/oauth?client_id=TEST_U"

    def injectOAuthHeader(self, *args: Any, **kwargs: Any) -> None:
        return

    def get_limits(self, _retry: bool = True) -> Dict[str, Any]:
        return {"stat": "Ok"}

    def get_quotes(self, exchange: str, token: str) -> Dict[str, Any]:
        return {"stat": "Ok", "exch": exchange, "token": token, "tsym": "NIFTY15DEC26C26000", "lp": "150.00"}

    def get_time_price_series(self, *args: Any, **kwargs: Any) -> List[Dict[str, Any]]:
        return []

    def place_order(self, **kwargs: Any) -> Dict[str, Any]:
        self.placed_orders.append(dict(kwargs))
        return {"stat": "Ok", "norenordno": "ORD123"}

    def single_order_status(self, orderno: str) -> Dict[str, Any]:
        idx = min(self._status_idx, len(self._fill_sequence) - 1)
        self._status_idx += 1
        return dict(self._fill_sequence[idx])

    def cancel_order(self, orderno: str) -> Dict[str, Any]:
        self.canceled_orders.append(orderno)
        return {"stat": "Ok"}

    def get_positions(self) -> List[Dict[str, Any]]:
        return list(self.positions)

    def start_websocket(self, *args: Any, **kwargs: Any) -> None:
        return

    def close_websocket(self) -> None:
        return

    def subscribe(self, *args: Any, **kwargs: Any) -> None:
        return


def _make_settings(tmp_path: Path, **overrides: Any) -> AppSettings:
    base = {
        "mode": "LIVE",
        "data_dir": str(tmp_path / "data"),
        "log_dir": str(tmp_path / "logs"),
        "ignore_trading_hours": True,
        "nifty_lots": 1,
        "max_lots": 2,
        "limit_buffer_pct": 3.0,
        "option_risk_rupees": 1500.0,
        "option_reward_rupees": 4500.0,
        "option_t1_lock_rupees": 650.0,
        "option_be_after_r": 1.0,
        "option_trail_after_r": 1.5,
        "option_trail_r": 0.5,
        "shoonya_user_id": "FA1234",
        "shoonya_password": "SUPER_SECRET_PASSWORD",
        "shoonya_totp_secret": "SUPER_SECRET_TOTP",
        "shoonya_api_key": "SUPER_SECRET_APIKEY",
        "shoonya_secret_key": "SUPER_SECRET_KEY",
        "database_url": "postgresql://user:SUPER_SECRET_DBPASS@host/db",
        "telegram_bot_token": "999999:SUPER_SECRET_TG_TOKEN",
        "ui_pin": "4321",
    }
    base.update(overrides)
    return AppSettings(**base)


def test_directional_limit_price_and_option_sanity() -> None:
    buy_px = compute_limit_price(150.0, "BUY", buffer_pct=3.0, tick=0.05)
    sell_px = compute_limit_price(150.0, "SELL", buffer_pct=3.0, tick=0.05)
    assert buy_px == 154.50 and buy_px > 150.0
    assert sell_px == 145.50 and sell_px < 150.0

    # Reject underlying index price bleed (~26000) for option contract
    assert is_sane_option_ltp(26034.0, strike=26050, option_type="PE", spot_price=26034.0) is False
    assert is_sane_option_ltp(165.45, strike=26050, option_type="PE", spot_price=26034.0) is True


def test_open_order_timeout_cancels_and_prevents_ghost_position(tmp_path: Path) -> None:
    settings = _make_settings(tmp_path)
    api = _FakeAPI(fill_sequence=[{"status": "OPEN"}, {"status": "OPEN"}])
    client = ShoonyaClient(settings, raw_api=api)
    mapper = InstrumentMapper(client, settings)
    mapper.load_contracts_directly(
        [OptionContract(token="52821", tradingsymbol="NIFTY15DEC26C26000", option_type="CE", strike=26000, expiry=date(2099, 12, 31), lot_size=65)]
    )
    rm = RiskManager(settings, client, mapper, fill_timeout_sec=0.05, fill_poll_sec=0.01)

    ok = rm.execute_entry({"event": "ENTRY", "side": "BUY", "id": 101, "reason": "VAH break"}, spot_price=26000.0)
    assert ok is False
    assert rm.position is None
    assert api.canceled_orders == ["ORD123"]
    assert api.placed_orders[0]["price"] == compute_limit_price(150.0, "BUY", 3.0)


def test_complete_fill_captures_actual_avgprc(tmp_path: Path) -> None:
    settings = _make_settings(tmp_path)
    api = _FakeAPI(fill_sequence=[{"status": "COMPLETE", "avgprc": "153.25"}])
    client = ShoonyaClient(settings, raw_api=api)
    mapper = InstrumentMapper(client, settings)
    mapper.load_contracts_directly(
        [OptionContract(token="52821", tradingsymbol="NIFTY15DEC26C26000", option_type="CE", strike=26000, expiry=date(2099, 12, 31), lot_size=65)]
    )
    rm = RiskManager(settings, client, mapper, fill_timeout_sec=0.2, fill_poll_sec=0.01)

    ok = rm.execute_entry({"event": "ENTRY", "side": "BUY", "id": 102, "reason": "HTF break"}, spot_price=26000.0)
    assert ok is True
    assert rm.position is not None
    assert rm.position["entry_px"] == 153.25
    assert rm.position["peak_px"] == 153.25


def test_option_exit_manager_levels_opt_ok_t_and_peak_persistence(tmp_path: Path) -> None:
    settings = _make_settings(tmp_path, mode="PAPER")
    mgr = OptionExitManager(settings)
    pos: Dict[str, Any] = {"symbol": "NIFTY15DEC26C26000", "qty": 65, "entry_px": 100.0, "peak_px": 100.0}

    # Before fresh price, option is NOT in charge
    assert mgr.is_option_in_charge(pos, now=1000.0) is False

    # Peak moves to 136 (+2340 >= 1.5R=2250 -> arms BE lock & trail)
    reason, metrics, peak_up = mgr.evaluate(pos, ltp=136.0, now=1000.0)
    assert reason is None
    assert peak_up is True
    assert pos["peak_px"] == 136.0
    assert metrics["trail_armed"] is True

    # opt_ok_t is now updated -> option is in charge (<90s) and blocks chart exits (<300s)
    assert mgr.is_option_in_charge(pos, now=1030.0) is True
    assert mgr.should_block_chart_exit(pos, now=1150.0) is True
    assert mgr.should_block_chart_exit(pos, now=1305.0) is False  # stale > 300s fallback

    # Persist peak_px and verify restore
    store = RuntimeStateStore(settings.data_dir, enable_remote_db=False)
    today = datetime.now(IST).date().isoformat()
    store.save({"risk": {"day": today, "position": {**pos, "day": today, "token": "52821"}}}, sync=True)
    loaded = store.load()
    assert loaded["risk"]["position"]["peak_px"] == 136.0

    # Trailing stop triggers when ltp drops >= trail_dist (0.5R = 750 / 65 = 11.54) below 136
    reason_trail, _, _ = mgr.evaluate(pos, ltp=124.0, now=1010.0)
    assert reason_trail is not None and "TRAIL" in reason_trail

    # Hard STOP triggers at <= entry - 1500/65 (76.92)
    pos_sl = {"symbol": "NIFTY15DEC26C26000", "qty": 65, "entry_px": 100.0, "peak_px": 100.0}
    reason_sl, _, _ = mgr.evaluate(pos_sl, ltp=76.5, now=1020.0)
    assert reason_sl is not None and "STOP" in reason_sl

    # Target triggers at >= entry + 4500/65 (169.23)
    pos_tp = {"symbol": "NIFTY15DEC26C26000", "qty": 65, "entry_px": 100.0, "peak_px": 100.0}
    reason_tp, _, _ = mgr.evaluate(pos_tp, ltp=170.0, now=1030.0)
    assert reason_tp is not None and "TARGET" in reason_tp


def test_dashboard_health_pin_auth_and_secret_redaction(tmp_path: Path) -> None:
    settings = _make_settings(tmp_path, mode="PAPER")
    orch = AutoCrossOrchestrator(settings=settings)
    app = create_app(orch)

    async def _run() -> None:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            # /health is 200 OK
            h = await client.get("/health")
            assert h.status_code == 200
            assert h.json()["status"] == "ok"

            # /api/status never leaks any secret
            st = await client.get("/api/status")
            assert st.status_code == 200
            body_text = st.text
            for secret in (
                "SUPER_SECRET_PASSWORD",
                "SUPER_SECRET_TOTP",
                "SUPER_SECRET_APIKEY",
                "SUPER_SECRET_KEY",
                "SUPER_SECRET_DBPASS",
                "SUPER_SECRET_TG_TOKEN",
                "4321",
            ):
                assert secret not in body_text

            # Mutating control endpoints require UI_PIN
            assert (await client.post("/api/control/pause")).status_code == 401
            assert (await client.post("/api/auth/verify-pin", json={"pin": "wrong"})).status_code == 401

            # Valid PIN unlocks via header or cookie
            assert (await client.post("/api/control/pause", headers={"X-UI-Pin": "4321"})).status_code == 200
            assert (await client.post("/api/auth/verify-pin", json={"pin": "4321"})).status_code == 200
            assert (await client.post("/api/control/start")).status_code == 200

    try:
        asyncio.run(_run())
    finally:
        orch.stop()


def test_late_manual_oauth_starts_websocket_and_backfill(tmp_path: Path) -> None:
    class _LateAuthFakeAPI(_FakeAPI):
        def __init__(self) -> None:
            super().__init__()
            self.access_token = ""
            self.susertoken = ""
            self._quick_susertoken = ""
            self.ws_started = 0
            self.tp_calls = 0

        def getAccessToken(self, code: str) -> Dict[str, Any]:
            return {"stat": "Ok", "access_token": f"tok-{code}", "susertoken": f"stok-{code}"}

        def injectOAuthHeader(
            self,
            access_token: str,
            user_id: str,
            account_id: str,
            susertoken: str = "",
            use_bearer: bool = True,
        ) -> None:
            self.access_token = access_token if use_bearer else ""
            self.susertoken = susertoken or access_token
            self._use_bearer = bool(use_bearer and access_token)

        def start_websocket(self, *args: Any, **kwargs: Any) -> None:
            self.ws_started += 1

        def get_time_price_series(self, *args: Any, **kwargs: Any) -> List[Dict[str, Any]]:
            self.tp_calls += 1
            return []

    settings = _make_settings(tmp_path, mode="PAPER")
    orch = AutoCrossOrchestrator(settings=settings)
    fake_api = _LateAuthFakeAPI()
    orch.client.api = fake_api
    orch.auth.api = fake_api
    try:
        tue_0915 = IST.localize(datetime(2026, 12, 8, 9, 15, 0))
        tue_0922 = IST.localize(datetime(2026, 12, 8, 9, 22, 0))
        tue_0925 = IST.localize(datetime(2026, 12, 8, 9, 25, 0))
        tue_1600 = IST.localize(datetime(2026, 12, 8, 16, 0, 0))
        sun_1000 = IST.localize(datetime(2026, 12, 13, 10, 0, 0))

        # Before auth, 09:15 must NOT lock out the "ws" milestone for the day
        assert orch._start_market_feed_if_ready(now_ist=tue_0915) is False
        assert fake_api.ws_started == 0
        assert "ws" not in orch._milestone_done

        # Late manual OAuth exchange authenticates session
        ok, _ = orch.handle_oauth_callback("https://example.com/callback?code=ABC123")
        assert ok is True
        assert orch.auth.is_authenticated is True
        ws_after_cb = fake_api.ws_started
        tp_after_cb = fake_api.tp_calls

        # Outside market hours / weekend must stay gated
        assert orch._start_market_feed_if_ready(now_ist=tue_1600) is False
        assert orch._start_market_feed_if_ready(now_ist=sun_1000) is False

        # Once authenticated during trading hours, WS + backfill start once for that day
        assert orch._start_market_feed_if_ready(now_ist=tue_0922) is True
        assert fake_api.ws_started == ws_after_cb + 1
        assert fake_api.tp_calls >= tp_after_cb + 1

        # Subsequent calls same day do not duplicate WS startup
        assert orch._start_market_feed_if_ready(now_ist=tue_0925) is False
        assert fake_api.ws_started == ws_after_cb + 1
    finally:
        orch.stop()


def test_config_overrides_only_persist_explicit_changes(tmp_path: Path) -> None:
    settings1 = _make_settings(tmp_path, mode="PAPER", nifty_lots=1, option_risk_rupees=1500.0)
    orch1 = AutoCrossOrchestrator(settings=settings1)
    try:
        orch1.set_paused(True)
        state_file = Path(settings1.data_dir) / "runtime_state.json"
        saved1 = json.loads(state_file.read_text(encoding="utf-8"))
        assert saved1["config_overrides"] == {}

        orch1.update_runtime_config({"option_risk_rupees": 2000.0, "nifty_lots": 1})
        saved2 = json.loads(state_file.read_text(encoding="utf-8"))
        assert saved2["config_overrides"] == {"option_risk_rupees": 2000.0}
    finally:
        orch1.stop()

    # Redeploy with updated env baseline (nifty_lots=2, mode=LIVE): non-overridden env vars must win
    settings2 = _make_settings(tmp_path, mode="LIVE", nifty_lots=2, option_risk_rupees=1500.0)
    orch2 = AutoCrossOrchestrator(settings=settings2)
    try:
        assert orch2.settings.mode == "LIVE"
        assert orch2.settings.nifty_lots == 2
        assert orch2.settings.option_risk_rupees == 2000.0

        # Reverting override back to baseline clears it from persisted overrides
        orch2.update_runtime_config({"option_risk_rupees": 1500.0})
        saved3 = json.loads((Path(settings2.data_dir) / "runtime_state.json").read_text(encoding="utf-8"))
        assert saved3["config_overrides"] == {}
    finally:
        orch2.stop()


def test_option_exit_freshness_resets_across_trades_and_panic_exit(tmp_path: Path) -> None:
    settings = _make_settings(tmp_path, mode="PAPER")
    orch = AutoCrossOrchestrator(settings=settings)
    orch.client.api = _FakeAPI()
    orch.auth.api = orch.client.api
    orch.mapper.load_contracts_directly(
        [
            OptionContract(
                token="52821",
                tradingsymbol="NIFTY15DEC26C26000",
                option_type="CE",
                strike=26000,
                expiry=date(2099, 12, 31),
                lot_size=65,
            )
        ]
    )
    orch.client.update_ltp("NFO|52821", 150.0)
    try:
        assert orch.risk_manager.execute_entry(
            {"event": "ENTRY", "side": "BUY", "id": 1, "reason": "VAH break"},
            spot_price=26000.0,
        )
        orch.strategy.live = True
        orch.option_exit.record_fresh_price(now=1000.0)
        assert orch.option_exit.opt_ok_t == 1000.0

        assert orch.panic_exit_all("TEST_PANIC") is True
        assert orch.risk_manager.position is None
        assert orch.strategy.live is False
        assert orch.option_exit.opt_ok_t == 0.0

        orch.set_paused(False)
        orch.option_exit.record_fresh_price(now=2000.0)
        assert orch.risk_manager.execute_entry(
            {"event": "ENTRY", "side": "BUY", "id": 2, "reason": "HTF break"},
            spot_price=26000.0,
        )
        assert orch.option_exit.opt_ok_t == 0.0

        # Non-position state changes (like pausing) must NOT wipe active freshness
        orch.option_exit.record_fresh_price(now=3000.0)
        orch.set_paused(True)
        assert orch.option_exit.opt_ok_t == 3000.0
    finally:
        orch.stop()


def test_fetch_candles_parses_shoonya_ist_timestamps(tmp_path: Path) -> None:
    d = datetime.now(IST).date()
    while d.weekday() >= 5:
        d -= timedelta(days=1)
    day_str = d.strftime("%d-%m-%Y")

    class _CandleFakeAPI(_FakeAPI):
        def get_time_price_series(self, *args: Any, **kwargs: Any) -> List[Dict[str, Any]]:
            return [
                {"stat": "Ok", "time": f"{day_str} 09:25:00", "into": "26010", "inth": "26020", "intl": "26005", "intc": "26015"},
                {"stat": "Ok", "time": f"{day_str} 09:20:00", "into": "26005", "inth": "26015", "intl": "26000", "intc": "26010"},
                {"stat": "Ok", "time": f"{day_str} 09:15:00", "into": "26000", "inth": "26010", "intl": "25995", "intc": "26005"},
            ]

    settings = _make_settings(tmp_path, mode="PAPER")
    orch = AutoCrossOrchestrator(settings=settings)
    fake_api = _CandleFakeAPI()
    orch.client.api = fake_api
    orch.auth.api = fake_api
    try:
        got = orch.fetch_candles(days_back=2)
        assert got == 3
        assert orch.ts_offset == 0
        assert len(orch.candles_by_t) == 3
        earliest = min(orch.candles_by_t)
        assert datetime.fromtimestamp(earliest, IST).strftime("%H:%M") == "09:15"
    finally:
        orch.stop()


def test_pin_protected_credential_setup_persistence_and_redaction(tmp_path: Path) -> None:
    empty_overrides = {
        "mode": "PAPER",
        "shoonya_user_id": "",
        "shoonya_account_id": "",
        "shoonya_password": "",
        "shoonya_totp_secret": "",
        "shoonya_api_key": "",
        "shoonya_secret_key": "",
        "telegram_bot_token": "",
        "telegram_chat_id": "",
        "ui_pin": "4321",
    }
    settings1 = _make_settings(tmp_path, **empty_overrides)
    orch1 = AutoCrossOrchestrator(settings=settings1)
    app1 = create_app(orch1)

    async def _run_setup() -> None:
        transport = httpx.ASGITransport(app=app1)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            unauth = await client.post("/api/auth/credentials", json={"shoonya_user_id": "NEWUSER"})
            assert unauth.status_code == 401

            save_resp = await client.post(
                "/api/auth/credentials",
                headers={"X-UI-Pin": "4321"},
                json={
                    "shoonya_user_id": "newuser",
                    "shoonya_password": "NEW_PASSWORD_XYZ",
                    "shoonya_totp_secret": "NEW_TOTP_BASE32",
                    "shoonya_api_key": "NEWUSER_U",
                    "shoonya_secret_key": "NEW_SECRET_KEY",
                    "enable_telegram": True,
                    "telegram_bot_token": "888888:NEW_TG_TOKEN",
                    "telegram_chat_id": "77777777",
                },
            )
            assert save_resp.status_code == 200
            body = save_resp.json()
            assert body["ok"] is True
            assert body["has_shoonya_credentials"] is True
            assert body["has_totp_auto_login"] is True
            assert body["has_telegram"] is True

            st = await client.get("/api/status")
            assert st.status_code == 200
            combined_text = save_resp.text + st.text
            for secret in (
                "NEW_PASSWORD_XYZ",
                "NEW_TOTP_BASE32",
                "NEWUSER_U",
                "NEW_SECRET_KEY",
                "888888:NEW_TG_TOKEN",
                "4321",
            ):
                assert secret not in combined_text
            cfg = st.json()["config"]
            assert cfg["shoonya_user_id"] == "NEWUSER"
            assert cfg["has_shoonya_credentials"] is True
            assert cfg["has_telegram"] is True

    try:
        asyncio.run(_run_setup())
        assert orch1.client.api.username == "NEWUSER"
        assert orch1.notifier.enabled is True
    finally:
        orch1.stop()

    # Restart with empty env credentials -> saved credentials must restore from runtime state
    settings2 = _make_settings(tmp_path, **empty_overrides)
    orch2 = AutoCrossOrchestrator(settings=settings2)
    app2 = create_app(orch2)

    async def _run_verify_and_clear() -> None:
        transport = httpx.ASGITransport(app=app2)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            clr = await client.post(
                "/api/auth/credentials/clear",
                headers={"X-UI-Pin": "4321"},
                json={"clear_shoonya": True, "clear_telegram": True},
            )
            assert clr.status_code == 200
            assert clr.json()["has_shoonya_credentials"] is False
            assert clr.json()["has_telegram"] is False

    try:
        assert orch2.settings.shoonya_user_id == "NEWUSER"
        assert orch2.settings.shoonya_secret_key == "NEW_SECRET_KEY"
        assert orch2.notifier.enabled is True
        asyncio.run(_run_verify_and_clear())
        assert orch2.settings.shoonya_user_id == ""
        assert orch2.settings.shoonya_secret_key == ""
        assert orch2.notifier.enabled is False
    finally:
        orch2.stop()
