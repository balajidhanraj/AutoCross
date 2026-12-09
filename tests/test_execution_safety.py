"""Safety tests for limit pricing, order fill confirmation, option exits, persistence, and UI security."""

from __future__ import annotations

import asyncio
from datetime import date, datetime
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
