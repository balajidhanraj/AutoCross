"""Bug-fixed port of Pycode-Cross strategy engine (HTF swing break + Opening Box CROSS/BOUNCE/BREAKOUT)."""

from __future__ import annotations

import copy
from dataclasses import dataclass
from datetime import date, datetime
from typing import Any, Dict, List, Optional, Tuple

from config.settings import IST, AppSettings

MINTICK = 0.05
CANDLE_SEC = 300
SYMBOL = "NIFTY1!"

TS_VARIANTS: Tuple[Tuple[str, int], ...] = (
    ("candle open time", 0),
    ("candle CLOSE time", -CANDLE_SEC),
)


def ist_dt(ts: float) -> datetime:
    return datetime.fromtimestamp(ts, IST)


def mins(ts: float) -> int:
    d = ist_dt(ts)
    return d.hour * 60 + d.minute


def hhmm(ts: float) -> str:
    return ist_dt(ts).strftime("%H:%M")


def px(val: Optional[float]) -> str:
    return "-" if val is None else f"{val:.2f}"


def detect_timestamp_offset(timestamps: List[int], now_ts: float) -> Tuple[str, int]:
    """Detect whether Shoonya TPSeries timestamps denote candle open or candle close time."""
    if not timestamps:
        raise RuntimeError("No candle timestamps provided for offset detection")
    best: Optional[Tuple[Tuple[int, float], str, int, int, int]] = None
    for name, off in TS_VARIANTS:
        first: Dict[date, int] = {}
        for x in timestamps:
            t = int(x) + off
            dday = ist_dt(t).date()
            first[dday] = min(first.get(dday, t), t)
        score = sum(1 for t in first.values() if mins(t) == 9 * 60 + 15)
        gap = abs(max(timestamps) + off - now_ts)
        key = (score, -gap)
        if best is None or key > best[0]:
            best = (key, name, off, len(first), score)
    assert best is not None
    _, name, off, ndays, score = best
    if score < 1 or score < 0.5 * ndays or abs(max(timestamps) + off - now_ts) > 5 * 86400:
        raise RuntimeError(
            f"Could not detect Shoonya candle timestamp alignment (best: {name}, {score}/{ndays} days)"
        )
    return name, off


@dataclass
class CrossParams:
    source: str = "BOTH"          # BOTH | HTF | BOX
    box_mode: str = "CROSS"       # CROSS | BOUNCE | BREAKOUT
    swing: int = 1
    box_candles: int = 1
    warm: int = 5
    hold: int = 2
    confirm: int = 1
    cross_confirm: int = 1
    cross_wick: bool = True
    trend: bool = True
    tol: float = 0.0
    htf_buf: float = 0.1
    stop_atr: float = 0.5
    r1: float = 1.0
    r2: float = 2.0
    box_r: bool = False
    cooldown: int = 5
    limit_all: bool = True
    daily: int = 2
    hard: int = 4
    breakeven: bool = True
    skip_quiet: bool = False
    min_range: float = 8.0
    exit_at: int = 1
    sq_min: Optional[int] = 15 * 60 + 10
    long_only: bool = False

    # Option rupee parameters (used by sim_option / stats)
    risk_rupees: float = 1500.0
    reward_rupees: float = 4500.0
    be_after_r: float = 1.0
    t1_lock_rupees: float = 650.0
    trail_after_r: float = 1.5
    trail_amount_r: float = 0.5
    use_option_exit: bool = True
    nifty_t1_exit: bool = False
    lot_size: int = 65

    @property
    def brk_mode(self) -> bool:
        return self.box_mode.upper().startswith("BREAK")

    @property
    def cross_on(self) -> bool:
        return self.box_mode.upper().startswith("CROSS")

    @classmethod
    def from_settings(cls, settings: AppSettings) -> "CrossParams":
        sq = (settings.bot_chart_squareoff or "15:10").strip().lower()
        try:
            sq_min = None if sq in ("", "off", "0") else int(sq.split(":")[0]) * 60 + int(sq.split(":")[1])
        except (ValueError, IndexError):
            sq_min = 15 * 60 + 10

        return cls(
            source=settings.bot_source.upper(),
            box_mode=settings.bot_box_mode.upper(),
            swing=max(1, settings.bot_swing),
            box_candles=max(1, settings.bot_box_candles),
            warm=settings.bot_warmup_min,
            hold=settings.bot_hold_candles,
            confirm=settings.bot_confirm_candles,
            cross_confirm=max(0, settings.bot_cross_confirm),
            cross_wick=settings.bot_cross_arm_wick,
            trend=settings.bot_trend_filter,
            tol=settings.bot_touch_tolerance,
            htf_buf=settings.bot_htf_buffer,
            stop_atr=settings.bot_stop_atr,
            r1=settings.bot_r1,
            r2=settings.bot_r2,
            box_r=settings.bot_box_r_targets,
            cooldown=settings.bot_cooldown,
            limit_all=settings.bot_limit_mode.upper().startswith("ALL"),
            daily=settings.bot_daily_limit,
            hard=settings.bot_hard_cap,
            breakeven=settings.bot_breakeven_t1,
            skip_quiet=settings.bot_skip_quiet_day,
            min_range=settings.bot_min_first_range,
            exit_at=max(1, settings.exit_at_target),
            sq_min=sq_min,
            risk_rupees=settings.option_risk_rupees,
            reward_rupees=settings.option_reward_rupees,
            be_after_r=settings.option_be_after_r,
            t1_lock_rupees=settings.option_t1_lock_rupees,
            trail_after_r=settings.option_trail_after_r,
            trail_amount_r=settings.option_trail_r,
            use_option_exit=settings.use_option_exit,
            nifty_t1_exit=settings.option_exit_at_nifty_t1,
            lot_size=settings.nifty_lot_size * settings.nifty_lots,
        )


class CrossStrategyEngine:
    """5-minute NIFTY strategy engine combining HTF swings and Opening Box (CROSS/BOUNCE/BREAKOUT)."""

    def __init__(self, params: Optional[CrossParams] = None) -> None:
        self.P = params or CrossParams()
        self.c: List[Dict[str, Any]] = []
        self.tr: List[float] = []
        self.atr: List[Optional[float]] = []
        self.ceil: Optional[float] = None
        self.floor: Optional[float] = None
        self.ceil_h: List[Optional[float]] = []
        self.floor_h: List[Optional[float]] = []
        self.hC: List[Optional[float]] = []
        self.hF: List[Optional[float]] = []
        self.hA: List[Optional[float]] = []
        self.hBuf: List[float] = []

        self.day: Optional[date] = None
        self.box_start: Optional[int] = None
        self.run_hi: Optional[float] = None
        self.run_lo: Optional[float] = None
        self.open_hi: Optional[float] = None
        self.open_lo: Optional[float] = None
        self.va_h: Optional[float] = None
        self.va_l: Optional[float] = None
        self.up_run = 0
        self.dn_run = 0
        self.since_l: Optional[int] = None
        self.since_h: Optional[int] = None
        self.low_at_l: Optional[float] = None
        self.high_at_h: Optional[float] = None

        self.live = False
        self.dir = 0
        self.entry: Optional[float] = None
        self.stop: Optional[float] = None
        self.risk: Optional[float] = None
        self.orig_stop: Optional[float] = None
        self.entry_idx: Optional[int] = None
        self.trade_id: Optional[int] = None
        self.hits = 0
        self.tgts: List[float] = []
        self.t_kind = 0
        self.t_step: Optional[float] = None
        self.t_base: Optional[float] = None
        self.t_boxh: Optional[float] = None
        self.src = ""
        self.sigs_today = 0
        self.t1_today = 0
        self.last_sig: Optional[int] = None
        self.last_stop_t: Optional[int] = None
        self.closed: List[Dict[str, Any]] = []
        self.notes: List[str] = []
        self.prev_close: Optional[float] = None

        self.arm_vah: Optional[str] = None
        self.arm_vah_idx: Optional[int] = None
        self.arm_vah_ext: Optional[float] = None
        self.arm_val: Optional[str] = None
        self.arm_val_idx: Optional[int] = None
        self.arm_val_ext: Optional[float] = None

    def _note(self, ts: int, text: str) -> None:
        self.notes.append(f"{hhmm(ts)}  {text}")

    def _add_target(self) -> None:
        assert self.entry is not None and self.risk is not None
        n = len(self.tgts) + 1
        prev = self.tgts[-1] if self.tgts else self.entry
        is_buy = self.dir == 1
        if self.t_kind == 0:
            step = self.t_step if self.t_step is not None else self.P.r1
            raw = self.entry + (self.P.r1 + (n - 1) * step) * self.risk * (1 if is_buy else -1)
        else:
            assert self.t_base is not None and self.t_boxh is not None
            raw = self.t_base + self.t_boxh * 0.5 * n * (1 if is_buy else -1)
        self.tgts.append(max(raw, prev + MINTICK) if is_buy else min(raw, prev - MINTICK))

    def _msg(self, event: str, reason: str, price: float, target: int) -> Dict[str, Any]:
        return {
            "event": event,
            "side": "BUY" if self.dir == 1 else "SELL",
            "reason": reason,
            "id": self.trade_id,
            "symbol": SYMBOL,
            "price": round(price, 2),
            "sl": round(self.stop or 0.0, 2),
            "t1": round(self.tgts[0], 2) if len(self.tgts) > 0 else 0.0,
            "t2": round(self.tgts[1], 2) if len(self.tgts) > 1 else 0.0,
            "target": target,
        }

    def _close(self, kind: int, exit_r: float, ts: int) -> None:
        if self.risk is None or self.entry is None or len(self.tgts) < 2:
            return
        a1 = abs(self.tgts[0] - self.entry) / self.risk
        a2 = abs(self.tgts[1] - self.entry) / self.risk
        h, n = self.hits, self.P.exit_at
        if kind == 0:
            win = h >= n
            rr = (a2 if h >= 2 else a1) if win else -1.0
        elif h >= n:
            win, rr = True, (a2 if h >= 2 else a1)
        else:
            win, rr = exit_r > 0, exit_r

        if h >= n:
            bot_r = abs(self.tgts[n - 1] - self.entry) / self.risk
        elif kind == 0:
            bot_r = 0.0 if (self.P.breakeven and h >= 1) else -1.0
        else:
            bot_r = exit_r

        et = self.c[self.entry_idx]["t"] if self.entry_idx is not None and self.entry_idx < len(self.c) else ts
        self.closed.append(
            {
                "t": ts,
                "dir": self.dir,
                "src": self.src,
                "hits": h,
                "win": win,
                "r": rr,
                "bot_r": bot_r,
                "kind": kind,
                "day": self.day,
                "entry": self.entry,
                "stop0": self.orig_stop,
                "et": et,
            }
        )

    def cancel_entry(self) -> None:
        if self.live:
            self.live = False
            self.sigs_today = max(0, self.sigs_today - 1)
            self.dir = 0
            self.entry = self.stop = self.risk = None
            self.entry_idx = self.trade_id = None
            self.tgts = []
            self.notes.append("      (entry not executed - chart trade released)")

    def track(self, high: float, low: float, price: float, ev: List[Dict[str, Any]], ts: int) -> bool:
        if not self.live or self.stop is None or self.entry is None:
            return False
        if (low <= self.stop) if self.dir == 1 else (high >= self.stop):
            reason = f"STOP after T{self.hits}" if self.hits > 0 else "STOP"
            ev.append(self._msg("EXIT", reason, price, 0))
            self._note(ts, f"{reason} at {px(self.stop)}")
            self._close(0, 0.0, ts)
            self.live = False
            self.last_stop_t = ts
            return True

        reached = self.hits
        while reached < 200:
            while len(self.tgts) < reached + 1:
                self._add_target()
            nxt = self.tgts[reached]
            if (high >= nxt) if self.dir == 1 else (low <= nxt):
                reached += 1
            else:
                break

        if reached > self.hits:
            if self.hits == 0:
                self.t1_today += 1
            self.hits = reached
            self._note(ts, f"T{reached} reached ({px(self.tgts[reached - 1])}) - stop ratcheted")
            if self.P.breakeven and self.orig_stop is not None and self.risk:
                trail = self.tgts[self.hits - 2] if self.hits >= 2 else self.entry
                self.stop = max(self.stop, trail) if self.dir == 1 else min(self.stop, trail)

        while len(self.tgts) < max(4, self.hits + 1):
            self._add_target()
        return False

    def on_close(self, k: Dict[str, Any]) -> List[Dict[str, Any]]:
        P = self.P
        box_secs = CANDLE_SEC * P.box_candles
        ev: List[Dict[str, Any]] = []
        i = len(self.c)
        prev = self.c[-1] if self.c else None
        self.c.append(k)

        tr = (
            k["h"] - k["l"]
            if prev is None
            else max(k["h"] - k["l"], abs(k["h"] - prev["c"]), abs(k["l"] - prev["c"]))
        )
        self.tr.append(tr)
        if i == 13:
            atr: Optional[float] = sum(self.tr[:14]) / 14.0
        elif i > 13 and self.atr[-1] is not None:
            atr = (self.atr[-1] * 13 + tr) / 14.0
        else:
            atr = None
        self.atr.append(atr)

        hC = self.ceil_h[-1] if i > 0 else None
        hF = self.floor_h[-1] if i > 0 else None
        hA = self.atr[i - 1] if i > 0 else None
        buf = P.htf_buf * hA if hA is not None else 0.0
        self.hC.append(hC)
        self.hF.append(hF)
        self.hA.append(hA)
        self.hBuf.append(buf)

        sw = P.swing
        p = i - sw
        if p - sw >= 0:
            ph, pl = self.c[p]["h"], self.c[p]["l"]
            if ph > max(x["h"] for x in self.c[p - sw : p]) and ph >= max(x["h"] for x in self.c[p + 1 : i + 1]):
                self.ceil = ph
            if pl < min(x["l"] for x in self.c[p - sw : p]) and pl <= min(x["l"] for x in self.c[p + 1 : i + 1]):
                self.floor = pl
        self.ceil_h.append(self.ceil)
        self.floor_h.append(self.floor)

        d = ist_dt(k["t"]).date()
        if d != self.day:
            if self.live:
                self._note(k["t"], "DAY END (chart trade closed)")
                if prev is not None and self.risk and self.entry is not None:
                    self._close(2, self.dir * (prev["c"] - self.entry) / self.risk, k["t"])
                self.live = False
            self.day = d
            self.notes = []
            self.sigs_today = 0
            self.t1_today = 0
            self.box_start = int(k["t"])
            self.run_hi = self.run_lo = self.open_hi = self.open_lo = self.va_h = self.va_l = None
            self.up_run = self.dn_run = 0
            self.since_l = self.since_h = None
            self.low_at_l = self.high_at_h = None
            self.arm_vah = self.arm_vah_idx = self.arm_vah_ext = None
            self.arm_val = self.arm_val_idx = self.arm_val_ext = None

        stop_evt = False
        if self.live and self.entry_idx is not None and i > self.entry_idx:
            stop_evt = self.track(k["h"], k["l"], k["c"], ev, k["t"])
        if self.last_stop_t is not None and k["t"] <= self.last_stop_t < k["t"] + CANDLE_SEC:
            stop_evt = True

        if self.live and P.sq_min is not None and mins(k["t"]) >= P.sq_min:
            self._note(k["t"], "SQUARE-OFF (chart trade closed)")
            if self.risk and self.entry is not None:
                self._close(2, self.dir * (k["c"] - self.entry) / self.risk, k["t"])
            self.live = False

        close, opn, high, low = k["c"], k["o"], k["h"], k["l"]
        limit_hit = self.sigs_today >= P.hard or (
            self.sigs_today >= P.daily if P.limit_all else self.t1_today >= P.daily
        )
        in_win = 9 * 60 + 15 <= mins(k["t"]) < 15 * 60 + 30
        assert self.box_start is not None
        warm_ok = P.warm == 0 or k["t"] >= self.box_start + max(P.warm * 60, box_secs)
        range_ok = (
            not P.skip_quiet
            or self.open_hi is None
            or self.open_lo is None
            or (self.open_hi - self.open_lo) >= P.min_range
        )
        ok = in_win and warm_ok and hA is not None and not limit_hit and range_ok
        use_htf = P.source in ("BOTH", "HTF")
        use_gann = P.source in ("BOTH", "BOX")

        buf1 = self.hBuf[i - 1] if i > 0 else buf
        hC1 = self.hC[i - 1] if i > 0 and self.hC[i - 1] is not None else hC
        hF1 = self.hF[i - 1] if i > 0 and self.hF[i - 1] is not None else hF
        c1 = prev["c"] if prev else None
        brk_up = bool(use_htf and ok and hC is not None and c1 is not None and hC1 is not None and close > hC + buf and c1 <= hC1 + buf1)
        brk_dn = bool(use_htf and ok and hF is not None and c1 is not None and hF1 is not None and close < hF - buf and c1 >= hF1 - buf1)

        va_ready = (
            self.va_h is not None
            and self.va_l is not None
            and self.va_h > self.va_l
            and k["t"] >= self.box_start + box_secs
        )
        zone = 0 if hC is None or hF is None else (1 if close > hC + buf else (-1 if close < hF - buf else 0))
        g_ok = use_gann and ok and va_ready

        tch_l = va_ready and self.va_l is not None and low <= self.va_l + P.tol
        tch_h = va_ready and self.va_h is not None and high >= self.va_h - P.tol
        nxt_l = 0 if tch_l else (None if self.since_l is None else self.since_l + 1)
        nxt_h = 0 if tch_h else (None if self.since_h is None else self.since_h + 1)
        half = (self.va_h - self.va_l) * 0.5 if (va_ready and self.va_h is not None and self.va_l is not None) else 0.0
        nxt_up = self.up_run + 1 if (va_ready and self.va_h is not None and close > self.va_h) else 0
        nxt_dn = self.dn_run + 1 if (va_ready and self.va_l is not None and close < self.va_l) else 0

        # Fix #1: BOUNCE must not fire when CROSS mode is active
        is_bounce_mode = not P.brk_mode and not P.cross_on
        g_brk_up = bool(g_ok and P.brk_mode and nxt_up == P.confirm + 1 and (not P.trend or zone != -1))
        g_brk_dn = bool(g_ok and P.brk_mode and nxt_dn == P.confirm + 1 and (not P.trend or zone != 1))
        g_bnc_up = bool(
            g_ok
            and is_bounce_mode
            and self.va_l is not None
            and nxt_l == P.hold
            and close < self.va_l + half
            and (not P.trend or zone != -1)
        )
        g_bnc_dn = bool(
            g_ok
            and is_bounce_mode
            and self.va_h is not None
            and nxt_h == P.hold
            and close > self.va_h - half
            and (not P.trend or zone != 1)
        )
        g_up, g_dn = g_brk_up or g_bnc_up, g_brk_dn or g_bnc_dn
        self.up_run, self.dn_run = nxt_up, nxt_dn
        if tch_l:
            self.low_at_l = min(self.low_at_l if self.low_at_l is not None else low, low) if self.since_l == 0 else low
        if tch_h:
            self.high_at_h = max(self.high_at_h if self.high_at_h is not None else high, high) if self.since_h == 0 else high
        self.since_l, self.since_h = nxt_l, nxt_h

        # Fix #2 & #3: Preserve armed extremes before clearing arm state and isolate buy/sell sources
        cross_buy = cross_sell = False
        cross_buy_src = cross_sell_src = ""
        cross_buy_ext: Optional[float] = None
        cross_sell_ext: Optional[float] = None
        if P.cross_on and g_ok and va_ready and self.va_h is not None and self.va_l is not None:
            n_conf = P.cross_confirm
            if self.arm_vah is None:
                if P.cross_wick and high >= self.va_h and close < self.va_h:
                    self.arm_vah, self.arm_vah_idx, self.arm_vah_ext = "dn", i, high
                elif close > self.va_h:
                    self.arm_vah, self.arm_vah_idx, self.arm_vah_ext = "up", i, high
            else:
                self.arm_vah_ext = max(self.arm_vah_ext if self.arm_vah_ext is not None else high, high)
                if self.arm_vah_idx is not None and i - self.arm_vah_idx >= n_conf:
                    ext_h = self.arm_vah_ext
                    if (self.arm_vah == "up" and close > self.va_h) or (self.arm_vah != "up" and close >= self.va_h):
                        cross_buy, cross_buy_src, cross_buy_ext = True, "VAH break", ext_h
                    else:
                        cross_sell, cross_sell_src, cross_sell_ext = True, "VAH fade", ext_h
                    self.arm_vah = self.arm_vah_idx = self.arm_vah_ext = None

            if self.arm_val is None:
                if P.cross_wick and low <= self.va_l and close > self.va_l:
                    self.arm_val, self.arm_val_idx, self.arm_val_ext = "up", i, low
                elif close < self.va_l:
                    self.arm_val, self.arm_val_idx, self.arm_val_ext = "dn", i, low
            else:
                self.arm_val_ext = min(self.arm_val_ext if self.arm_val_ext is not None else low, low)
                if self.arm_val_idx is not None and i - self.arm_val_idx >= n_conf:
                    ext_l = self.arm_val_ext
                    if (self.arm_val == "dn" and close < self.va_l) or (self.arm_val != "dn" and close <= self.va_l):
                        cross_sell, cross_sell_src, cross_sell_ext = True, "VAL break", ext_l
                    else:
                        cross_buy, cross_buy_src, cross_buy_ext = True, "VAL fade", ext_l
                    self.arm_val = self.arm_val_idx = self.arm_val_ext = None

        cd_ok = self.last_sig is None or i - self.last_sig >= P.cooldown
        want_b = brk_up or g_up or cross_buy
        want_s = brk_dn or g_dn or cross_sell
        if P.long_only:
            want_s = False

        buy = bool(want_b and (not want_s or close > opn) and not self.live and not stop_evt and (cd_ok or self.dir == -1))
        sell = bool(want_s and (not want_b or close < opn) and not self.live and not stop_evt and (cd_ok or self.dir == 1))

        if (buy or sell) and hA is not None:
            is_b = buy
            is_htf = brk_up if is_b else brk_dn
            self.dir = 1 if is_b else -1
            self.entry, self.entry_idx, self.trade_id = close, i, int(k["t"])
            self.hits, self.live, self.last_sig = 0, True, i
            self.sigs_today += 1

            if is_htf:
                key = hC if is_b else hF
                assert key is not None
                self.stop = (min(low, key) - P.stop_atr * hA) if is_b else (max(high, key) + P.stop_atr * hA)
                self.risk = max(abs(self.entry - self.stop), MINTICK)
                self.t_kind = 0
                self.t_step = P.r2 - P.r1 if P.r2 > P.r1 else P.r1
                self.t_base = self.t_boxh = None
                self.src = "HTF break"

            elif P.cross_on and ((is_b and cross_buy_src) or (not is_b and cross_sell_src)):
                assert self.va_h is not None and self.va_l is not None
                if is_b:
                    ext = cross_buy_ext if cross_buy_ext is not None else low
                    self.stop = max(min(ext, self.va_l) - P.stop_atr * hA, 0.0)
                    self.t_base = self.va_l
                    self.src = cross_buy_src
                else:
                    ext = cross_sell_ext if cross_sell_ext is not None else high
                    self.stop = max(ext, self.va_h) + P.stop_atr * hA
                    self.t_base = self.va_h
                    self.src = cross_sell_src
                self.risk = max(abs(self.entry - self.stop), MINTICK)
                self.t_kind, self.t_step, self.t_boxh = 1, None, (self.va_h - self.va_l)
                if P.box_r:
                    self.t_kind, self.t_step = 0, (P.r2 - P.r1 if P.r2 > P.r1 else P.r1)

            else:
                assert self.va_h is not None and self.va_l is not None
                box_h = self.va_h - self.va_l
                if g_brk_up if is_b else g_brk_dn:
                    mid = (self.va_h + self.va_l) / 2.0
                    self.stop = max(mid - P.stop_atr * hA, 0.0) if is_b else mid + P.stop_atr * hA
                    self.t_base = self.va_h if is_b else self.va_l
                    self.src = "Box breakout"
                else:
                    lo_t = self.low_at_l if self.low_at_l is not None else low
                    hi_t = self.high_at_h if self.high_at_h is not None else high
                    self.stop = (
                        max(min(lo_t, self.va_l) - P.stop_atr * hA, 0.0)
                        if is_b
                        else max(hi_t, self.va_h) + P.stop_atr * hA
                    )
                    self.t_base = self.va_l if is_b else self.va_h
                    self.src = "Box bounce"
                self.risk = max(abs(self.entry - self.stop), MINTICK)
                self.t_kind, self.t_step, self.t_boxh = 1, None, box_h
                if P.box_r:
                    self.t_kind, self.t_step = 0, (P.r2 - P.r1 if P.r2 > P.r1 else P.r1)

            self.orig_stop = self.stop
            self.tgts = []
            for _ in range(4):
                self._add_target()
            ev.append(self._msg("ENTRY", self.src, close, 0))
            opt_lbl = "CE" if is_b else "PE"
            self._note(
                k["t"],
                f"{'BUY' if is_b else 'SELL'} ({self.src}) -> {opt_lbl} @ {px(close)} SL {px(self.stop)} "
                f"T1 {px(self.tgts[0])} T2 {px(self.tgts[1])}",
            )

        self.run_hi = high if self.run_hi is None else max(self.run_hi, high)
        self.run_lo = low if self.run_lo is None else min(self.run_lo, low)
        if k["t"] < self.box_start + box_secs:
            self.open_hi, self.open_lo = self.run_hi, self.run_lo
        self.va_h, self.va_l = self.open_hi, self.open_lo
        self.prev_close = close
        return ev

    def snapshot(self) -> Dict[str, Any]:
        return {
            "day": self.day.isoformat() if self.day else None,
            "box_vah": round(self.va_h, 2) if self.va_h is not None else None,
            "box_val": round(self.va_l, 2) if self.va_l is not None else None,
            "htf_ceil": round(self.hC[-1], 2) if self.hC and self.hC[-1] is not None else None,
            "htf_floor": round(self.hF[-1], 2) if self.hF and self.hF[-1] is not None else None,
            "atr14": round(self.atr[-1], 2) if self.atr and self.atr[-1] is not None else None,
            "signals_today": self.sigs_today,
            "t1_today": self.t1_today,
            "chart_live": self.live,
            "chart_dir": "BUY" if self.dir == 1 else ("SELL" if self.dir == -1 else None),
            "chart_entry": round(self.entry, 2) if self.entry is not None else None,
            "chart_stop": round(self.stop, 2) if self.stop is not None else None,
            "chart_src": self.src or None,
            "notes": list(self.notes[-20:]),
        }


def simulate_option_trade(
    candles_by_t: Dict[int, Dict[str, Any]],
    trade: Dict[str, Any],
    params: CrossParams,
    delta: float = 0.5,
) -> Tuple[float, str]:
    """Approximate rupee option P&L for a closed chart trade."""
    d, entry, qty = trade["dir"], trade["entry"], params.lot_size
    risk, reward = params.risk_rupees, params.reward_rupees
    lock_rupees = params.t1_lock_rupees
    peak = 0.0
    last = 0.0
    et_day = ist_dt(trade["et"]).date()
    for t in sorted(candles_by_t):
        if t < trade["et"] + CANDLE_SEC or ist_dt(t).date() != et_day:
            continue
        c = candles_by_t[t]
        adv, fav = (c["l"], c["h"]) if d == 1 else (c["h"], c["l"])
        pnl_adv = d * (adv - entry) * delta * qty
        pnl_fav = d * (fav - entry) * delta * qty
        stop_lvl = -risk
        stop_how = "STOP"
        if peak >= params.be_after_r * risk and lock_rupees > stop_lvl:
            stop_lvl = lock_rupees
            stop_how = "LOCK"
        if params.trail_after_r < 100 and peak >= params.trail_after_r * risk:
            trail_lvl = peak - params.trail_amount_r * risk
            if trail_lvl > stop_lvl:
                stop_lvl = trail_lvl
                stop_how = "TRAIL"
        if pnl_adv <= stop_lvl:
            return round(stop_lvl, 2), stop_how
        peak = max(peak, pnl_fav)
        if pnl_fav >= reward:
            return round(reward, 2), "TARGET"
        last = d * (c["c"] - entry) * delta * qty
        if mins(t) >= 15 * 60 + 10:
            return round(last, 2), "SQUARE-OFF"
    return round(last, 2), "SQUARE-OFF"


def run_stats_report(
    candles_by_t: Dict[int, Dict[str, Any]],
    params: CrossParams,
    now_ts: Optional[float] = None,
    delta: float = 0.5,
) -> Dict[str, Any]:
    """Replay historical candles and return structured strategy + option rupee stats."""
    eng = CrossStrategyEngine(copy.copy(params))
    cutoff = now_ts if now_ts is not None else float("inf")
    for t in sorted(candles_by_t):
        if t + CANDLE_SEC <= cutoff:
            eng.on_close(candles_by_t[t])
    trades = eng.closed
    if not trades:
        return {"candles": len(candles_by_t), "trades": 0, "summary": {}, "items": []}

    wins = sum(1 for x in trades if x["win"])
    sim = [simulate_option_trade(candles_by_t, x, params, delta) for x in trades]
    pnls = [r[0] for r in sim]
    gp = sum(v for v in pnls if v > 0)
    gl = -sum(v for v in pnls if v < 0)
    eq = peak = mdd = 0.0
    for v in pnls:
        eq += v
        peak = max(peak, eq)
        mdd = max(mdd, peak - eq)

    items = []
    for x, (opnl, how) in zip(trades, sim):
        items.append(
            {
                "date": ist_dt(x["et"]).strftime("%Y-%m-%d"),
                "time": hhmm(x["et"]),
                "side": "BUY" if x["dir"] == 1 else "SELL",
                "source": x["src"],
                "entry": round(x["entry"], 2),
                "stop": round(x["stop0"] or 0.0, 2),
                "hits": x["hits"],
                "win": x["win"],
                "chart_r": round(x["r"], 2),
                "option_pnl": round(opnl, 2),
                "exit_how": how,
            }
        )

    return {
        "candles": len(candles_by_t),
        "trades": len(trades),
        "summary": {
            "chart_wins": wins,
            "chart_win_rate_pct": round(100.0 * wins / len(trades), 1),
            "chart_net_r": round(sum(x["r"] for x in trades), 2),
            "option_net_rupees": round(sum(pnls), 2),
            "option_wins": sum(1 for v in pnls if v > 0),
            "profit_factor": round(gp / gl, 2) if gl > 0 else None,
            "max_drawdown_rupees": round(mdd, 2),
        },
        "items": items[-50:],
    }


def run_day_replay(
    candles_by_t: Dict[int, Dict[str, Any]],
    params: CrossParams,
    target_day: date,
) -> List[Dict[str, Any]]:
    """Replay candles up to target_day and return per-candle events for that day."""
    eng = CrossStrategyEngine(copy.copy(params))
    rows: List[Dict[str, Any]] = []
    for t in sorted(candles_by_t):
        c = candles_by_t[t]
        ev = eng.on_close(c)
        if ist_dt(t).date() != target_day:
            continue
        rows.append(
            {
                "time": hhmm(t),
                "o": round(c["o"], 2),
                "h": round(c["h"], 2),
                "l": round(c["l"], 2),
                "c": round(c["c"], 2),
                "vah": round(eng.va_h, 2) if eng.va_h is not None else None,
                "val": round(eng.va_l, 2) if eng.va_l is not None else None,
                "events": ev,
            }
        )
    return rows
