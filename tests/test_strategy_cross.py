"""Unit and regression tests for CrossStrategyEngine (HTF, BOUNCE, BREAKOUT, CROSS)."""

from __future__ import annotations

from datetime import datetime

from config.settings import IST
from engine.strategy_cross import (
    CANDLE_SEC,
    CrossParams,
    CrossStrategyEngine,
    detect_timestamp_offset,
    run_day_replay,
    run_stats_report,
    simulate_option_trade,
)


def _ts(year: int, month: int, day: int, hour: int, minute: int) -> int:
    return int(IST.localize(datetime(year, month, day, hour, minute, 0)).timestamp())


def _make_bar(t: int, o: float, h: float, l: float, c: float) -> dict:
    return {"t": t, "o": o, "h": h, "l": l, "c": c}


def _warmup_day(eng: CrossStrategyEngine, day: int = 7, base: float = 26000.0) -> None:
    """Feed 16 flat/gentle 5m bars on a prior day to warm ATR(14) and swing pivots."""
    t0 = _ts(2026, 12, day, 9, 15)
    for i in range(16):
        o = base + (i % 3) * 2.0
        eng.on_close(_make_bar(t0 + i * CANDLE_SEC, o, o + 12.0, o - 12.0, o + 1.0))


def test_htf_swing_break_up_and_down() -> None:
    params = CrossParams(source="HTF", swing=1, htf_buf=0.1, stop_atr=0.5, warm=0)
    eng = CrossStrategyEngine(params)
    _warmup_day(eng, day=7, base=26000.0)

    t0 = _ts(2026, 12, 8, 9, 15)
    # Pivot high at bar 1 (high=26030), bar 2 lower high -> sets ceil=26030
    eng.on_close(_make_bar(t0 + 0 * CANDLE_SEC, 26000, 26010, 25990, 26005))
    eng.on_close(_make_bar(t0 + 1 * CANDLE_SEC, 26005, 26030, 25995, 26010))
    eng.on_close(_make_bar(t0 + 2 * CANDLE_SEC, 26010, 26020, 26000, 26008))

    # Breakout bar closes cleanly above ceil + 0.1*ATR (~26032.4)
    ev = eng.on_close(_make_bar(t0 + 3 * CANDLE_SEC, 26008, 26060, 26005, 26055))
    assert len(ev) == 1
    assert ev[0]["event"] == "ENTRY"
    assert ev[0]["side"] == "BUY"
    assert ev[0]["reason"] == "HTF break"


def test_box_bounce_mode() -> None:
    params = CrossParams(source="BOX", box_mode="BOUNCE", box_candles=1, warm=0, hold=2, trend=False)
    eng = CrossStrategyEngine(params)
    _warmup_day(eng, day=7, base=26000.0)

    t0 = _ts(2026, 12, 8, 9, 15)
    # 09:15 box: VAL=25980, VAH=26020 (half=20)
    eng.on_close(_make_bar(t0 + 0 * CANDLE_SEC, 26000, 26020, 25980, 26000))
    # 09:20 touches VAL (low=25975) -> since_l = 0
    eng.on_close(_make_bar(t0 + 1 * CANDLE_SEC, 26000, 26005, 25975, 25985))
    # 09:25 above VAL -> since_l = 1
    eng.on_close(_make_bar(t0 + 2 * CANDLE_SEC, 25985, 25995, 25982, 25990))
    # 09:30 hold == 2 and close < VAL + half (26000) -> Box bounce BUY
    ev = eng.on_close(_make_bar(t0 + 3 * CANDLE_SEC, 25990, 25998, 25985, 25995))
    assert len(ev) == 1
    assert ev[0]["event"] == "ENTRY"
    assert ev[0]["side"] == "BUY"
    assert ev[0]["reason"] == "Box bounce"


def test_box_breakout_mode() -> None:
    params = CrossParams(source="BOX", box_mode="BREAKOUT", box_candles=1, warm=0, confirm=1, trend=False)
    eng = CrossStrategyEngine(params)
    _warmup_day(eng, day=7, base=26000.0)

    t0 = _ts(2026, 12, 8, 9, 15)
    eng.on_close(_make_bar(t0 + 0 * CANDLE_SEC, 26000, 26020, 25980, 26000))
    # confirm + 1 = 2 consecutive closes > VAH (26020)
    ev1 = eng.on_close(_make_bar(t0 + 1 * CANDLE_SEC, 26015, 26030, 26010, 26025))
    assert ev1 == []
    ev2 = eng.on_close(_make_bar(t0 + 2 * CANDLE_SEC, 26025, 26040, 26022, 26035))
    assert len(ev2) == 1
    assert ev2[0]["reason"] == "Box breakout"
    assert ev2[0]["side"] == "BUY"


def test_cross_mode_never_fires_bounce_and_preserves_armed_wick_stop() -> None:
    # hold=2 would fire BOUNCE on bar 3 if CROSS didn't suppress BOUNCE!
    params = CrossParams(
        source="BOX",
        box_mode="CROSS",
        box_candles=1,
        warm=0,
        hold=2,
        cross_confirm=1,
        cross_wick=True,
        stop_atr=0.5,
        trend=False,
    )
    eng = CrossStrategyEngine(params)
    _warmup_day(eng, day=7, base=26000.0)

    t0 = _ts(2026, 12, 8, 9, 15)
    # 09:15 Box: VAL=25980, VAH=26020
    eng.on_close(_make_bar(t0 + 0 * CANDLE_SEC, 26000, 26020, 25980, 26000))
    # 09:20 Wick below VAL (25950) and close above VAL (25986) -> arms VAL "up" with arm_val_ext = 25950
    ev1 = eng.on_close(_make_bar(t0 + 1 * CANDLE_SEC, 25990, 25995, 25950, 25986))
    assert ev1 == []
    assert eng.arm_val == "up"
    assert eng.arm_val_ext == 25950.0

    # 09:25 Next bar (i - arm_val_idx == 1 >= cross_confirm) confirms VAL fade BUY; low is 25982 (NOT 25950!)
    ev2 = eng.on_close(_make_bar(t0 + 2 * CANDLE_SEC, 25986, 25998, 25982, 25995))
    assert len(ev2) == 1
    assert ev2[0]["reason"] == "VAL fade"
    assert ev2[0]["side"] == "BUY"
    # Stop MUST use armed wick extreme (25950 - 0.5*ATR), NOT bar's low (25982 - 0.5*ATR)
    hA = eng.hA[-1]
    assert hA is not None
    expected_stop = round(25950.0 - 0.5 * hA, 2)
    assert ev2[0]["sl"] == expected_stop

    # Ensure bar 3 does NOT fire a spurious Box bounce
    eng.live = False
    ev3 = eng.on_close(_make_bar(t0 + 3 * CANDLE_SEC, 25995, 26000, 25985, 25990))
    assert all(e.get("reason") != "Box bounce" for e in ev3)


def test_daily_limit_cooldown_and_day_rollover() -> None:
    params = CrossParams(source="HTF", swing=1, warm=0, cooldown=3, daily=1, hard=4, limit_all=True)
    eng = CrossStrategyEngine(params)
    _warmup_day(eng, day=7, base=26000.0)

    t0 = _ts(2026, 12, 8, 9, 15)
    eng.on_close(_make_bar(t0 + 0 * CANDLE_SEC, 26000, 26010, 25990, 26005))
    eng.on_close(_make_bar(t0 + 1 * CANDLE_SEC, 26005, 26030, 25995, 26010))
    eng.on_close(_make_bar(t0 + 2 * CANDLE_SEC, 26010, 26020, 26000, 26008))
    ev = eng.on_close(_make_bar(t0 + 3 * CANDLE_SEC, 26008, 26060, 26005, 26055))
    assert len(ev) == 1
    assert eng.sigs_today == 1

    # Hit chart stop then verify daily=1 blocks second signal same day
    eng.on_close(_make_bar(t0 + 4 * CANDLE_SEC, 26050, 26052, 25900, 25910))
    assert eng.live is False
    # Try another breakout same day
    eng.on_close(_make_bar(t0 + 5 * CANDLE_SEC, 25910, 25920, 25900, 25915))
    eng.on_close(_make_bar(t0 + 6 * CANDLE_SEC, 25915, 25930, 25910, 25920))
    ev_blocked = eng.on_close(_make_bar(t0 + 7 * CANDLE_SEC, 25920, 26090, 25920, 26085))
    assert ev_blocked == []

    # Next day resets sigs_today
    t_next = _ts(2026, 12, 9, 9, 15)
    eng.on_close(_make_bar(t_next, 26085, 26095, 26075, 26080))
    assert eng.sigs_today == 0


def test_timestamp_offset_and_diagnostics() -> None:
    t_day = _ts(2026, 12, 8, 9, 15)
    # Close-time stamped bars (09:20, 09:25, ...) -> offset should be -300
    ts_close = [t_day + 300, t_day + 600, t_day + 900]
    name, off = detect_timestamp_offset(ts_close, t_day + 1000)
    assert off == -CANDLE_SEC
    assert "CLOSE" in name

    candles = {}
    t0 = _ts(2026, 12, 7, 9, 15)
    for i in range(20):
        candles[t0 + i * CANDLE_SEC] = _make_bar(t0 + i * CANDLE_SEC, 26000 + i, 26010 + i, 25990 + i, 26005 + i)
    stats = run_stats_report(candles, CrossParams(warm=0))
    assert stats["candles"] == 20
    replay = run_day_replay(candles, CrossParams(warm=0), datetime(2026, 12, 7).date())
    assert len(replay) == 20


def test_simulate_option_trade_distinguishes_trail_from_lock() -> None:
    params = CrossParams(
        lot_size=65,
        risk_rupees=1500.0,
        reward_rupees=4500.0,
        be_after_r=1.0,
        t1_lock_rupees=650.0,
        trail_after_r=1.5,
        trail_amount_r=0.5,
    )
    t0 = _ts(2026, 12, 8, 9, 25)
    trade = {"dir": 1, "entry": 26000.0, "et": t0}

    # Case 1: Peak hits +2600 (>= 1.5R=2250), trailing stop = 2600 - 750 = 1850; Bar 2 dips to +1625 -> TRAIL
    candles_trail = {
        t0 + 1 * CANDLE_SEC: _make_bar(t0 + 1 * CANDLE_SEC, 26000.0, 26080.0, 25995.0, 26070.0),
        t0 + 2 * CANDLE_SEC: _make_bar(t0 + 2 * CANDLE_SEC, 26070.0, 26075.0, 26050.0, 26055.0),
        t0 + 3 * CANDLE_SEC: _make_bar(t0 + 3 * CANDLE_SEC, 26055.0, 26060.0, 26040.0, 26045.0),
    }
    pnl_trail, how_trail = simulate_option_trade(candles_trail, trade, params, delta=0.5)
    assert how_trail == "TRAIL"
    assert pnl_trail == 1850.0

    # Case 2: Peak hits +1787.5 (>= 1.0R=1500, < 1.5R=2250), arms LOCK=650; Bar 2 dips to +325 -> LOCK
    candles_lock = {
        t0 + 1 * CANDLE_SEC: _make_bar(t0 + 1 * CANDLE_SEC, 26000.0, 26055.0, 25995.0, 26045.0),
        t0 + 2 * CANDLE_SEC: _make_bar(t0 + 2 * CANDLE_SEC, 26045.0, 26048.0, 26010.0, 26015.0),
        t0 + 3 * CANDLE_SEC: _make_bar(t0 + 3 * CANDLE_SEC, 26015.0, 26020.0, 26005.0, 26010.0),
    }
    pnl_lock, how_lock = simulate_option_trade(candles_lock, trade, params, delta=0.5)
    assert how_lock == "LOCK"
    assert pnl_lock == 650.0
