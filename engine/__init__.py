"""Strategy, option exit, and risk execution engine for AutoCross."""

from engine.option_exit_manager import OptionExitManager
from engine.risk_manager import RiskManager, compute_limit_price
from engine.strategy_cross import (
    CANDLE_SEC,
    CrossParams,
    CrossStrategyEngine,
    detect_timestamp_offset,
    run_day_replay,
    run_stats_report,
    simulate_option_trade,
)

__all__ = [
    "CANDLE_SEC",
    "CrossParams",
    "CrossStrategyEngine",
    "OptionExitManager",
    "RiskManager",
    "compute_limit_price",
    "detect_timestamp_offset",
    "run_day_replay",
    "run_stats_report",
    "simulate_option_trade",
]
