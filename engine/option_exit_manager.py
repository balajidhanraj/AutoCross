"""Real-time option rupee exit manager (Hard SL, Target, Profit Lock, Peak Trailing Stop)."""

from __future__ import annotations

import time
from typing import Any, Dict, Optional, Tuple

from config.settings import AppSettings


class OptionExitManager:
    """Evaluates live option LTP against rupee SL, target, breakeven lock, and peak trail."""

    def __init__(self, settings: AppSettings) -> None:
        self.settings = settings
        self.opt_ok_t: float = 0.0

    def record_fresh_price(self, now: Optional[float] = None) -> None:
        """Record timestamp of a fresh validated option tick/quote."""
        self.opt_ok_t = time.time() if now is None else float(now)

    def reset_freshness(self) -> None:
        self.opt_ok_t = 0.0

    def is_option_in_charge(self, pos: Optional[Dict[str, Any]], now: Optional[float] = None) -> bool:
        """Return True when option rupee exits are active and option feed is fresh (<90s)."""
        cur = time.time() if now is None else float(now)
        return bool(
            self.settings.use_option_exit
            and not self.settings.option_exit_at_nifty_t1
            and pos
            and pos.get("entry_px")
            and self.opt_ok_t > 0.0
            and (cur - self.opt_ok_t) < 90.0
        )

    def should_block_chart_exit(self, pos: Optional[Dict[str, Any]], now: Optional[float] = None) -> bool:
        """Block Nifty-spot chart exits unless option price feed has been stale >300s."""
        cur = time.time() if now is None else float(now)
        return bool(
            self.settings.use_option_exit
            and not self.settings.option_exit_at_nifty_t1
            and pos
            and pos.get("entry_px")
            and self.opt_ok_t > 0.0
            and (cur - self.opt_ok_t) < 300.0
        )

    def compute_levels(self, entry_px: float, qty: int) -> Dict[str, float]:
        q = max(1, int(qty))
        risk = float(self.settings.option_risk_rupees)
        reward = float(self.settings.option_reward_rupees)
        lock_rs = float(self.settings.option_t1_lock_rupees)
        be_r = float(self.settings.option_be_after_r)
        trail_after_r = float(self.settings.option_trail_after_r)
        trail_r = float(self.settings.option_trail_r)

        stop_dist = risk / q
        reward_dist = reward / q
        trail_dist = trail_r * risk / q

        return {
            "stop_px": round(entry_px - stop_dist, 2),
            "target_px": round(entry_px + reward_dist, 2),
            "lock_px": round(entry_px + lock_rs / q, 2),
            "be_arm_px": round(entry_px + be_r * risk / q, 2),
            "trail_arm_px": round(entry_px + trail_after_r * risk / q, 2),
            "trail_dist": round(trail_dist, 2),
        }

    def evaluate(
        self,
        pos: Dict[str, Any],
        ltp: float,
        now: Optional[float] = None,
    ) -> Tuple[Optional[str], Dict[str, Any], bool]:
        """
        Evaluate option exit rules on fresh `ltp`.

        Returns: (exit_reason_or_None, metrics_dict, peak_updated_bool)
        """
        self.record_fresh_price(now)
        entry_px = float(pos["entry_px"])
        qty = max(1, int(pos.get("qty") or (self.settings.nifty_lot_size * self.settings.nifty_lots)))
        risk = float(self.settings.option_risk_rupees)
        levels = self.compute_levels(entry_px, qty)

        peak = float(pos.get("peak_px") or entry_px)
        peak_updated = False
        if ltp > peak:
            pos["peak_px"] = float(ltp)
            peak = float(ltp)
            peak_updated = True

        rupee_pnl = (ltp - entry_px) * qty
        pct = ((ltp - entry_px) / entry_px * 100.0) if entry_px > 0 else 0.0
        peak_rupees = (peak - entry_px) * qty
        be_armed = peak_rupees >= self.settings.option_be_after_r * risk
        trail_armed = peak_rupees >= self.settings.option_trail_after_r * risk

        metrics = {
            "ltp": round(ltp, 2),
            "entry_px": round(entry_px, 2),
            "peak_px": round(peak, 2),
            "pnl_rupees": round(rupee_pnl, 2),
            "pnl_pct": round(pct, 2),
            "be_armed": be_armed,
            "trail_armed": trail_armed,
            **levels,
        }

        if ltp <= levels["stop_px"]:
            return (f"STOP -Rs {abs(rupee_pnl):.0f} ({pct:+.1f}%)", metrics, peak_updated)
        if ltp >= levels["target_px"]:
            return (f"TARGET +Rs {rupee_pnl:.0f} ({pct:+.1f}%)", metrics, peak_updated)
        if trail_armed and ltp <= (peak - levels["trail_dist"]):
            drop_rs = (peak - ltp) * qty
            return (f"TRAIL -Rs {drop_rs:.0f} from peak ({pct:+.1f}%)", metrics, peak_updated)
        if be_armed and ltp <= levels["lock_px"]:
            return (f"LOCKED +Rs {rupee_pnl:.0f} ({pct:+.1f}%)", metrics, peak_updated)

        return (None, metrics, peak_updated)
