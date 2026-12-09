"""Execution, marketable limit pricing, fill verification, and risk guardrails."""

from __future__ import annotations

import math
import threading
import time
from datetime import datetime
from typing import Any, Callable, Dict, List, Optional

from broker.instrument_mapper import InstrumentMapper
from broker.shoonya_client import ShoonyaClient
from config.settings import IST, AppSettings, parse_hhmm
from utils.logger import get_logger
from utils.notifier import TelegramNotifier

logger = get_logger("engine.risk_manager")

PRODUCT_CODES = {"INTRADAY": "I", "MIS": "I", "I": "I", "MARGIN": "M", "NRML": "M", "M": "M"}


def compute_limit_price(
    ltp: float,
    txn: str,
    buffer_pct: float = 3.0,
    tick: float = 0.05,
) -> float:
    """Compute directional marketable limit price: BUY >= LTP, SELL <= LTP."""
    if ltp <= 0:
        raise ValueError(f"Invalid LTP for limit pricing: {ltp}")
    step = tick if tick > 0 else 0.05
    side = txn.strip().upper()
    factor = max(0.0, float(buffer_pct)) / 100.0
    if side in {"B", "BUY"}:
        raw = ltp * (1.0 + factor)
        ticks = math.ceil(raw / step - 1e-9)
        return round(max(step, ticks * step), 2)
    raw = ltp * (1.0 - factor)
    ticks = math.floor(raw / step + 1e-9)
    return round(max(step, ticks * step), 2)


class RiskManager:
    """Manages trade entry/exit execution, fill confirmation, daily limits, and reconciliation."""

    def __init__(
        self,
        settings: AppSettings,
        client: ShoonyaClient,
        mapper: InstrumentMapper,
        notifier: Optional[TelegramNotifier] = None,
        fill_timeout_sec: float = 5.0,
        fill_poll_sec: float = 0.5,
    ) -> None:
        self.settings = settings
        self.client = client
        self.mapper = mapper
        self.notifier = notifier
        self.fill_timeout_sec = fill_timeout_sec
        self.fill_poll_sec = fill_poll_sec

        self._lock = threading.RLock()
        self._state_callbacks: List[Callable[[], None]] = []

        self.day: str = datetime.now(IST).date().isoformat()
        self.entries_today: int = 0
        self.seen: List[str] = []
        self.position: Optional[Dict[str, Any]] = None
        self.daily_realized_pnl: float = 0.0
        self.closed_trades: List[Dict[str, Any]] = []
        self.paused: bool = False

    def register_state_change_callback(self, cb: Callable[[], None]) -> None:
        with self._lock:
            self._state_callbacks.append(cb)

    def _notify_state_change(self) -> None:
        for cb in list(self._state_callbacks):
            try:
                cb()
            except Exception as exc:
                logger.warning("State change callback failed: %s", exc)

    def roll_day(self, today_str: Optional[str] = None) -> None:
        today = today_str or datetime.now(IST).date().isoformat()
        with self._lock:
            if self.day != today:
                self.day = today
                self.entries_today = 0
                self.seen = []
                self.daily_realized_pnl = 0.0
                self.closed_trades = []
                if self.position and self.position.get("day") != today:
                    logger.warning("Dropping stale intraday position from %s", self.position.get("day"))
                    self.position = None
                self._notify_state_change()

    def export_state(self) -> Dict[str, Any]:
        with self._lock:
            return {
                "day": self.day,
                "entries_today": self.entries_today,
                "seen": list(self.seen[-300:]),
                "position": dict(self.position) if self.position else None,
                "daily_realized_pnl": round(self.daily_realized_pnl, 2),
                "closed_trades": list(self.closed_trades[-50:]),
                "paused": self.paused,
            }

    def restore_state(self, state: Dict[str, Any]) -> None:
        if not isinstance(state, dict):
            return
        with self._lock:
            today = datetime.now(IST).date().isoformat()
            saved_day = str(state.get("day") or today)
            self.paused = bool(state.get("paused", False))
            if saved_day == today:
                self.day = saved_day
                self.entries_today = int(state.get("entries_today") or 0)
                self.seen = list(state.get("seen") or [])[-300:]
                self.daily_realized_pnl = float(state.get("daily_realized_pnl") or 0.0)
                self.closed_trades = list(state.get("closed_trades") or [])[-50:]
                pos = state.get("position")
                if isinstance(pos, dict) and pos.get("symbol"):
                    self.position = dict(pos)
                    if pos.get("token"):
                        self.client.subscribe([f"NFO|{pos['token']}"])
            else:
                self.day = today

    def in_entry_window(self, now_ist: Optional[datetime] = None) -> bool:
        if self.settings.ignore_trading_hours:
            return True
        dt = now_ist or datetime.now(IST)
        if dt.weekday() >= 5:
            return False
        start_t = parse_hhmm(self.settings.nifty_entry_start, datetime.strptime("09:20", "%H:%M").time())
        end_t = parse_hhmm(self.settings.nifty_entry_end, datetime.strptime("15:30", "%H:%M").time())
        return start_t <= dt.time() < end_t

    def past_squareoff(self, now_ist: Optional[datetime] = None) -> bool:
        if self.settings.ignore_trading_hours:
            return False
        dt = now_ist or datetime.now(IST)
        sq_t = parse_hhmm(self.settings.nifty_squareoff, datetime.strptime("15:25", "%H:%M").time())
        return dt.time() >= sq_t

    def _confirm_order_fill(self, orderno: str, fallback_px: float) -> tuple[bool, float, str]:
        """Poll SingleOrdStatus until COMPLETE, REJECTED/CANCELED, or timeout (canceling OPEN orders)."""
        deadline = time.monotonic() + self.fill_timeout_sec
        last_status = "UNKNOWN"
        while True:
            st = self.client.single_order_status(orderno)
            status = str(st.get("status") or "").strip().upper()
            if status:
                last_status = status
            if status == "COMPLETE":
                try:
                    avg = float(st.get("avgprc") or st.get("prc") or fallback_px)
                except (TypeError, ValueError):
                    avg = fallback_px
                return True, avg if avg > 0 else fallback_px, status
            if status in {"REJECTED", "CANCELED", "CANCELLED"}:
                rej = str(st.get("rejreason") or "").strip()
                logger.error("Order %s %s: %s", orderno, status, rej)
                return False, 0.0, f"{status} {rej}".strip()
            if time.monotonic() >= deadline:
                break
            time.sleep(self.fill_poll_sec)

        logger.warning("Order %s remained %s after %.1fs; canceling to prevent ghost position", orderno, last_status, self.fill_timeout_sec)
        try:
            self.client.cancel_order(orderno)
        except Exception as exc:
            logger.error("CancelOrder failed for %s: %s", orderno, exc)
        return False, 0.0, f"TIMEOUT_{last_status}"

    def _send_and_confirm(
        self,
        txn: str,
        exchange: str,
        token: str,
        tradingsymbol: str,
        qty: int,
        ltp: float,
        tick: float = 0.05,
    ) -> tuple[bool, float, str]:
        prd = PRODUCT_CODES.get(self.settings.product_type.upper(), "I")
        otype = self.settings.order_type.upper()
        limit_px = compute_limit_price(ltp, txn, buffer_pct=self.settings.limit_buffer_pct, tick=tick) if otype == "LMT" else 0.0
        self.client.register_symbol_token(tradingsymbol, exchange, token)

        resp = self.client.place_order(
            buy_or_sell="B" if txn == "BUY" else "S",
            exchange=exchange,
            tradingsymbol=tradingsymbol,
            quantity=qty,
            price_type="LMT" if otype == "LMT" else "MKT",
            price=limit_px,
            product_type=prd,
            remarks="AutoCross",
        )
        if not isinstance(resp, dict) or resp.get("stat") != "Ok" or not resp.get("norenordno"):
            logger.error("PlaceOrder rejected (%s %s x%d): %s", txn, tradingsymbol, qty, resp)
            return False, 0.0, str(resp)

        orderno = str(resp["norenordno"])
        return self._confirm_order_fill(orderno, ltp if limit_px <= 0 else ltp)

    def handle_strategy_event(self, event: Dict[str, Any], spot_price: float) -> bool:
        """Process an ENTRY or EXIT event emitted by CrossStrategyEngine."""
        with self._lock:
            self.roll_day()
            ev_type = str(event.get("event", "")).upper()
            dedup_key = f"{ev_type}|{event.get('id')}|{event.get('reason')}|{event.get('target')}"
            if dedup_key in self.seen:
                logger.info("Duplicate signal ignored: %s", dedup_key)
                return False
            self.seen = (self.seen + [dedup_key])[-300:]

            if ev_type == "ENTRY":
                ok = self.execute_entry(event, spot_price)
                self._notify_state_change()
                return ok
            if ev_type == "EXIT":
                if self.position and str(event.get("id")) != str(self.position.get("trade_id")):
                    logger.info("Chart EXIT ignored (belongs to older trade %s)", event.get("id"))
                    return False
                reason = str(event.get("reason") or "CHART_EXIT")
                ok = self.execute_exit(reason)
                self._notify_state_change()
                return ok
            return False

    def execute_entry(self, event: Dict[str, Any], spot_price: float) -> bool:
        with self._lock:
            if self.paused:
                logger.info("ENTRY skipped: engine is paused")
                return False
            if not self.in_entry_window():
                logger.info("ENTRY skipped: outside entry window")
                if self.position:
                    self.execute_exit("Opposite signal outside entry window")
                return False
            if self.daily_realized_pnl <= -abs(self.settings.max_daily_loss):
                logger.warning("ENTRY blocked: MAX_DAILY_LOSS reached (Rs %.0f)", self.daily_realized_pnl)
                return False
            if self.entries_today >= self.settings.max_entries_per_day:
                logger.info("ENTRY blocked: MAX_ENTRIES_PER_DAY (%d) reached", self.settings.max_entries_per_day)
                return False
            if self.position is not None:
                if not self.execute_exit("Reversed by new ENTRY"):
                    logger.error("ENTRY aborted: failed closing open position")
                    return False

            side = str(event.get("side", "")).upper()
            if side not in {"BUY", "SELL"}:
                return False
            opt_type = "CE" if side == "BUY" else "PE"
            lots = self.settings.nifty_lots
            if lots < 1 or lots > self.settings.max_lots:
                logger.error("ENTRY blocked: NIFTY_LOTS=%d outside 1..MAX_LOTS(%d)", lots, self.settings.max_lots)
                return False

            try:
                contract, quoted_ltp = self.mapper.pick_nifty_option(opt_type, spot_price)
            except Exception as exc:
                logger.error("Contract selection failed: %s", exc)
                return False

            self.client.subscribe([f"NFO|{contract.token}"])
            ltp = quoted_ltp or self.client.get_validated_ltp(
                "NFO",
                contract.token,
                tradingsymbol=contract.tradingsymbol,
                strike=contract.strike,
                option_type=contract.option_type,
                spot_price=spot_price,
            )
            if ltp is None or ltp <= 0:
                if self.settings.is_live:
                    logger.error("ENTRY aborted (%s): no trustworthy option LTP", contract.tradingsymbol)
                    return False
                ltp = 120.0

            qty = lots * contract.lot_size
            filled, fill_px, detail = self._send_and_confirm(
                txn="BUY",
                exchange=contract.exchange,
                token=contract.token,
                tradingsymbol=contract.tradingsymbol,
                qty=qty,
                ltp=ltp,
                tick=contract.tick_size,
            )
            if not filled:
                logger.error("ENTRY not filled for %s: %s", contract.tradingsymbol, detail)
                return False

            self.position = {
                "token": contract.token,
                "symbol": contract.tradingsymbol,
                "exchange": contract.exchange,
                "option_type": contract.option_type,
                "strike": contract.strike,
                "qty": qty,
                "tick": contract.tick_size,
                "entry_px": round(fill_px, 2),
                "peak_px": round(fill_px, 2),
                "trade_id": str(event.get("id")),
                "source": str(event.get("reason") or ""),
                "day": self.day,
                "opened": datetime.now(IST).isoformat(timespec="seconds"),
            }
            self.entries_today += 1
            logger.info(
                "ENTRY CONFIRMED [%s] %s x%d @ %.2f (source=%s)",
                self.settings.mode,
                contract.tradingsymbol,
                qty,
                fill_px,
                self.position["source"],
            )
            if self.notifier:
                self.notifier.send_async(
                    f"<b>AutoCross ENTRY ({self.settings.mode})</b>\n"
                    f"{contract.tradingsymbol} x{qty} @ <b>{fill_px:.2f}</b>\n"
                    f"Signal: {side} ({self.position['source']})"
                )
            self._notify_state_change()
            return True

    def _broker_net_qty(self, token: str, symbol: str) -> Optional[int]:
        try:
            positions = self.client.get_positions()
        except Exception as exc:
            logger.error("PositionBook lookup failed: %s", exc)
            return None
        total = 0
        for row in positions:
            if str(row.get("token") or "") == str(token) or str(row.get("tsym") or "").upper() == symbol.upper():
                try:
                    total += int(float(row.get("netqty", 0)))
                except (TypeError, ValueError):
                    continue
        return total

    def execute_exit(self, reason: str, exit_ltp: Optional[float] = None) -> bool:
        with self._lock:
            pos = self.position
            if not pos:
                return True

            held_qty = int(pos["qty"])
            if self.settings.is_live:
                net = self._broker_net_qty(pos["token"], pos["symbol"])
                if net is None:
                    logger.error("Skipping blind exit for %s: PositionBook unavailable", pos["symbol"])
                    return False
                held_qty = max(net, 0)
                if held_qty == 0:
                    logger.warning("%s is already flat at broker; clearing local position", pos["symbol"])
                    self.position = None
                    self._notify_state_change()
                    return True

            ltp = exit_ltp or self.client.get_validated_ltp(
                pos.get("exchange", "NFO"),
                pos["token"],
                tradingsymbol=pos["symbol"],
                strike=pos.get("strike"),
                option_type=pos.get("option_type", ""),
            )
            if ltp is None or ltp <= 0:
                if self.settings.is_live:
                    logger.error("EXIT aborted (%s): no trustworthy option LTP", pos["symbol"])
                    return False
                ltp = float(pos["entry_px"])

            filled, fill_px, detail = self._send_and_confirm(
                txn="SELL",
                exchange=pos.get("exchange", "NFO"),
                token=pos["token"],
                tradingsymbol=pos["symbol"],
                qty=held_qty,
                ltp=ltp,
                tick=float(pos.get("tick", 0.05)),
            )
            if not filled:
                logger.error("EXIT failed for %s: %s", pos["symbol"], detail)
                return False

            entry_px = float(pos["entry_px"])
            realized = round((fill_px - entry_px) * held_qty, 2)
            self.daily_realized_pnl = round(self.daily_realized_pnl + realized, 2)
            self.closed_trades.append(
                {
                    "symbol": pos["symbol"],
                    "qty": held_qty,
                    "entry_px": entry_px,
                    "exit_px": round(fill_px, 2),
                    "pnl": realized,
                    "reason": reason,
                    "source": pos.get("source", ""),
                    "opened": pos.get("opened"),
                    "closed": datetime.now(IST).isoformat(timespec="seconds"),
                }
            )
            self.client.unsubscribe([f"NFO|{pos['token']}"])
            self.position = None
            logger.info(
                "EXIT CONFIRMED [%s] %s x%d @ %.2f | P&L Rs %+.2f | Reason: %s",
                self.settings.mode,
                pos["symbol"],
                held_qty,
                fill_px,
                realized,
                reason,
            )
            if self.notifier:
                self.notifier.send_async(
                    f"<b>AutoCross EXIT ({self.settings.mode})</b>\n"
                    f"{pos['symbol']} x{held_qty} @ <b>{fill_px:.2f}</b>\n"
                    f"P&amp;L: <b>Rs {realized:+.2f}</b> | {reason}"
                )
            self._notify_state_change()
            return True

    def reconcile_positions(self) -> None:
        """Verify local position state matches broker PositionBook in LIVE mode."""
        with self._lock:
            if not self.settings.is_live or not self.position:
                return
            net = self._broker_net_qty(self.position["token"], self.position["symbol"])
            if net is not None and net <= 0:
                logger.warning("Reconciliation: %s is flat at broker; clearing local state", self.position["symbol"])
                self.position = None
                self._notify_state_change()

    def panic_exit_all(self, reason: str = "PANIC_KILL_SWITCH") -> bool:
        with self._lock:
            self.paused = True
            ok = self.execute_exit(reason)
            self._notify_state_change()
            return ok
