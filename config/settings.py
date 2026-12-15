"""Application configuration, Shoonya aliases, strategy defaults, and secret redaction."""

from __future__ import annotations

import os
from datetime import date, datetime, time as dt_time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import pytz
from dotenv import load_dotenv
from pydantic import BaseModel, Field, field_validator

IST = pytz.timezone("Asia/Kolkata")

# Official 2026 NSE Equity/Derivatives Trading Holidays
NSE_HOLIDAYS_2026 = frozenset(
    {
        date(2026, 1, 26),   # Republic Day
        date(2026, 3, 3),    # Holi
        date(2026, 3, 26),   # Shri Ram Navami
        date(2026, 3, 31),   # Shri Mahavir Jayanti
        date(2026, 4, 3),    # Good Friday
        date(2026, 4, 14),   # Dr. Baba Saheb Ambedkar Jayanti
        date(2026, 5, 1),    # Maharashtra Day
        date(2026, 5, 28),   # Bakri Id
        date(2026, 6, 26),   # Muharram
        date(2026, 9, 14),   # Ganesh Chaturthi
        date(2026, 10, 2),   # Mahatma Gandhi Jayanti
        date(2026, 10, 20),  # Dussehra
        date(2026, 11, 10),  # Diwali-Balipratipada
        date(2026, 11, 24),  # Prakash Gurpurb Sri Guru Nanak Dev
        date(2026, 12, 25),  # Christmas
    }
)


def is_nse_trading_day(d: date) -> bool:
    """Return True if date d is a weekday (Mon-Fri) and not an official NSE holiday."""
    return d.weekday() < 5 and d not in NSE_HOLIDAYS_2026


SENSITIVE_FIELDS = frozenset(
    {
        "shoonya_password",
        "shoonya_totp_secret",
        "shoonya_api_key",
        "shoonya_secret_key",
        "database_url",
        "telegram_bot_token",
        "ui_pin",
    }
)

CREDENTIAL_KEYS = frozenset(
    {
        "shoonya_user_id",
        "shoonya_account_id",
        "shoonya_password",
        "shoonya_totp_secret",
        "shoonya_api_key",
        "shoonya_secret_key",
        "telegram_bot_token",
        "telegram_chat_id",
    }
)

RUNTIME_EDITABLE_KEYS = frozenset(
    {
        "mode",
        "bot_source",
        "bot_box_mode",
        "bot_swing",
        "bot_box_candles",
        "bot_warmup_min",
        "bot_hold_candles",
        "bot_confirm_candles",
        "bot_cross_confirm",
        "bot_cross_arm_wick",
        "bot_trend_filter",
        "bot_touch_tolerance",
        "bot_htf_buffer",
        "bot_stop_atr",
        "bot_r1",
        "bot_r2",
        "bot_box_r_targets",
        "bot_cooldown",
        "bot_limit_mode",
        "bot_daily_limit",
        "bot_hard_cap",
        "bot_breakeven_t1",
        "bot_skip_quiet_day",
        "bot_min_first_range",
        "exit_at_target",
        "bot_chart_squareoff",
        "use_option_exit",
        "option_exit_at_nifty_t1",
        "option_risk_rupees",
        "option_reward_rupees",
        "option_t1_lock_rupees",
        "option_be_after_r",
        "option_trail_after_r",
        "option_trail_r",
        "option_check_secs",
        "bot_fast_exit",
        "bot_poll_sec",
        "nifty_lots",
        "max_lots",
        "nifty_itm_steps",
        "nifty_skip_expiry_day",
        "nifty_premium_min",
        "nifty_premium_max",
        "nifty_premium_floor",
        "nifty_entry_start",
        "nifty_entry_end",
        "nifty_squareoff",
        "max_entries_per_day",
        "max_daily_loss",
        "limit_buffer_pct",
    }
)


def _env_str(key: str, default: str = "") -> str:
    val = os.getenv(key)
    if val is None:
        return default
    return val.strip()


def _env_int(key: str, default: int) -> int:
    raw = os.getenv(key)
    if raw is None or not raw.strip():
        return default
    try:
        return int(float(raw.strip()))
    except ValueError:
        return default


def _env_float(key: str, default: float) -> float:
    raw = os.getenv(key)
    if raw is None or not raw.strip():
        return default
    try:
        return float(raw.strip())
    except ValueError:
        return default


def _env_opt_float(key: str, default: Optional[float] = None) -> Optional[float]:
    raw = os.getenv(key)
    if raw is None or not raw.strip():
        return default
    try:
        return float(raw.strip())
    except ValueError:
        return default


def _env_bool(key: str, default: bool) -> bool:
    raw = os.getenv(key)
    if raw is None or not raw.strip():
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def parse_hhmm(value: str, fallback: dt_time) -> dt_time:
    """Parse HH:MM string into datetime.time, returning fallback on invalid input."""
    text = (value or "").strip()
    if ":" not in text:
        return fallback
    try:
        hh, mm = text.split(":", 1)
        return dt_time(int(hh), int(mm))
    except (ValueError, TypeError):
        return fallback


class AppSettings(BaseModel):
    """Typed configuration for the AutoCross NIFTY 50 options trading engine."""

    # Runtime mode & server
    mode: str = Field(default="PAPER")
    ui_host: str = Field(default="0.0.0.0")
    ui_port: int = Field(default=8000, ge=1, le=65535)
    ui_pin: str = Field(default="")
    headless_browser: bool = Field(default=True)
    database_url: str = Field(default="")
    data_dir: str = Field(default="data")
    log_dir: str = Field(default="logs")

    # Shoonya broker credentials
    shoonya_user_id: str = Field(default="")
    shoonya_account_id: str = Field(default="")
    shoonya_password: str = Field(default="")
    shoonya_totp_secret: str = Field(default="")
    shoonya_api_key: str = Field(default="")
    shoonya_secret_key: str = Field(default="")
    shoonya_vendor_code: str = Field(default="")
    shoonya_redirect_uri: str = Field(default="http://127.0.0.1:8000/callback")
    shoonya_host: str = Field(default="https://api.shoonya.com/NorenWClientAPI/")
    shoonya_ws_url: str = Field(default="wss://api.shoonya.com/NorenWSAPI/")
    shoonya_auth_host: str = Field(default="api.shoonya.com")

    # Telegram notifications
    telegram_bot_token: str = Field(default="")
    telegram_chat_id: str = Field(default="")

    # Cross / Box / HTF strategy parameters
    bot_source: str = Field(default="BOTH")       # BOTH | HTF | BOX
    bot_box_mode: str = Field(default="CROSS")    # CROSS | BOUNCE | BREAKOUT
    bot_swing: int = Field(default=1, ge=1, le=20)
    bot_box_candles: int = Field(default=1, ge=1, le=12)
    bot_warmup_min: int = Field(default=5, ge=0, le=120)
    bot_hold_candles: int = Field(default=2, ge=1, le=20)
    bot_confirm_candles: int = Field(default=1, ge=0, le=10)
    bot_cross_confirm: int = Field(default=1, ge=0, le=10)
    bot_cross_arm_wick: bool = Field(default=True)
    bot_trend_filter: bool = Field(default=True)
    bot_touch_tolerance: float = Field(default=0.0, ge=0.0)
    bot_htf_buffer: float = Field(default=0.1, ge=0.0)
    bot_stop_atr: float = Field(default=0.5, ge=0.0)
    bot_r1: float = Field(default=1.0, gt=0.0)
    bot_r2: float = Field(default=2.0, gt=0.0)
    bot_box_r_targets: bool = Field(default=False)
    bot_cooldown: int = Field(default=5, ge=0, le=60)
    bot_limit_mode: str = Field(default="ALL")    # ALL | T1
    bot_daily_limit: int = Field(default=2, ge=1, le=20)
    bot_hard_cap: int = Field(default=4, ge=1, le=30)
    bot_breakeven_t1: bool = Field(default=True)
    bot_skip_quiet_day: bool = Field(default=False)
    bot_min_first_range: float = Field(default=8.0, ge=0.0)
    exit_at_target: int = Field(default=1, ge=1, le=10)
    bot_chart_squareoff: str = Field(default="15:10")
    bot_grace_sec: int = Field(default=6, ge=0, le=60)
    bot_poll_sec: int = Field(default=5, ge=2, le=60)

    # Option selection & sizing
    nifty_lots: int = Field(default=1, ge=1, le=20)
    max_lots: int = Field(default=2, ge=1, le=20)
    nifty_lot_size: int = Field(default=65, ge=1)
    nifty_strike_step: int = Field(default=50, ge=1)
    nifty_itm_steps: int = Field(default=0, ge=-20, le=20)
    nifty_skip_expiry_day: bool = Field(default=False)
    nifty_premium_min: Optional[float] = Field(default=None)
    nifty_premium_max: Optional[float] = Field(default=None)
    nifty_premium_floor: float = Field(default=5.0, ge=0.5)
    nifty_premium_max_steps: int = Field(default=40, ge=1, le=80)

    # Option Rupee Exit Manager
    use_option_exit: bool = Field(default=True)
    option_exit_at_nifty_t1: bool = Field(default=False)
    option_risk_rupees: float = Field(default=1500.0, gt=0.0)
    option_reward_rupees: float = Field(default=4500.0, gt=0.0)
    option_t1_lock_rupees: float = Field(default=650.0, ge=0.0)
    option_be_after_r: float = Field(default=1.0, gt=0.0)
    option_trail_after_r: float = Field(default=1.5, gt=0.0)
    option_trail_r: float = Field(default=0.5, gt=0.0)
    option_check_secs: int = Field(default=3, ge=1, le=30)
    bot_fast_exit: bool = Field(default=True)

    # Execution & risk controls
    product_type: str = Field(default="INTRADAY")
    order_type: str = Field(default="LMT")
    limit_buffer_pct: float = Field(default=3.0, ge=0.0, le=25.0)
    max_entries_per_day: int = Field(default=4, ge=1, le=20)
    max_daily_loss: float = Field(default=5000.0, gt=0.0)
    nifty_entry_start: str = Field(default="09:20")
    nifty_entry_end: str = Field(default="15:30")
    nifty_squareoff: str = Field(default="15:25")
    ignore_trading_hours: bool = Field(default=False)

    @field_validator("mode")
    @classmethod
    def _validate_mode(cls, val: str) -> str:
        norm = (val or "PAPER").strip().upper()
        if norm in {"DRY", "DRY_RUN", "SIM"}:
            return "PAPER"
        if norm not in {"PAPER", "LIVE"}:
            raise ValueError("MODE must be PAPER or LIVE")
        return norm

    @field_validator("bot_source")
    @classmethod
    def _validate_source(cls, val: str) -> str:
        norm = (val or "BOTH").strip().upper()
        if norm not in {"BOTH", "HTF", "BOX"}:
            raise ValueError("BOT_SOURCE must be BOTH, HTF, or BOX")
        return norm

    @field_validator("bot_box_mode")
    @classmethod
    def _validate_box_mode(cls, val: str) -> str:
        norm = (val or "CROSS").strip().upper()
        if norm.startswith("BREAK"):
            return "BREAKOUT"
        if norm.startswith("CROSS"):
            return "CROSS"
        if norm.startswith("BOUNCE"):
            return "BOUNCE"
        raise ValueError("BOT_BOX_MODE must be CROSS, BOUNCE, or BREAKOUT")

    @field_validator("bot_limit_mode")
    @classmethod
    def _validate_limit_mode(cls, val: str) -> str:
        norm = (val or "ALL").strip().upper()
        return "ALL" if norm.startswith("ALL") else "T1"

    @property
    def is_live(self) -> bool:
        return self.mode == "LIVE"

    @property
    def effective_account_id(self) -> str:
        return (self.shoonya_account_id or self.shoonya_user_id).strip().upper()

    @property
    def effective_client_id(self) -> str:
        if self.shoonya_vendor_code:
            return self.shoonya_vendor_code.strip()
        if self.shoonya_api_key:
            return self.shoonya_api_key.strip()
        uid = self.shoonya_user_id.strip().upper()
        return f"{uid}_U" if uid else ""

    def public_config_dict(self) -> Dict[str, Any]:
        """Return runtime settings with all secrets strictly excluded."""
        raw = self.model_dump()
        for k in SENSITIVE_FIELDS:
            raw.pop(k, None)
        raw["has_shoonya_credentials"] = bool(
            self.shoonya_user_id and self.shoonya_secret_key
        )
        raw["has_totp_auto_login"] = bool(
            self.shoonya_user_id and self.shoonya_password and self.shoonya_totp_secret
        )
        raw["has_shoonya_password"] = bool(self.shoonya_password)
        raw["has_shoonya_totp"] = bool(self.shoonya_totp_secret)
        raw["has_shoonya_api_key"] = bool(self.shoonya_api_key)
        raw["has_shoonya_secret_key"] = bool(self.shoonya_secret_key)
        raw["has_postgres"] = "postgresql" in self.database_url.lower()
        raw["has_telegram"] = bool(self.telegram_bot_token and self.telegram_chat_id)
        raw["has_telegram_token"] = bool(self.telegram_bot_token)
        raw["pin_protected"] = bool(self.ui_pin)
        return raw

    def apply_credential_updates(
        self,
        updates: Dict[str, Any],
        clear_shoonya: bool = False,
        clear_telegram: bool = False,
    ) -> List[str]:
        """Validate and apply Shoonya/Telegram credentials without echoing secrets."""
        if clear_shoonya:
            for key in (
                "shoonya_user_id",
                "shoonya_account_id",
                "shoonya_password",
                "shoonya_totp_secret",
                "shoonya_api_key",
                "shoonya_secret_key",
            ):
                setattr(self, key, "")
        if clear_telegram:
            self.telegram_bot_token = ""
            self.telegram_chat_id = ""

        updated: List[str] = []
        for raw_k, raw_v in (updates or {}).items():
            key = str(raw_k).strip().lower()
            if key not in CREDENTIAL_KEYS:
                continue
            val = str(raw_v or "").strip()
            if not val:
                continue
            if key in {"shoonya_user_id", "shoonya_account_id"}:
                val = val.upper()
            setattr(self, key, val)
            updated.append(key)

        if self.shoonya_user_id and not self.shoonya_account_id:
            self.shoonya_account_id = self.shoonya_user_id
        return updated

    def apply_runtime_updates(self, updates: Dict[str, Any]) -> Tuple[Dict[str, Any], List[str]]:
        """Validate and apply a dictionary of runtime-editable config updates."""
        candidate = self.model_dump()
        applied: Dict[str, Any] = {}
        ignored: List[str] = []

        for raw_k, raw_v in (updates or {}).items():
            key = str(raw_k).strip().lower()
            if key not in RUNTIME_EDITABLE_KEYS:
                ignored.append(str(raw_k))
                continue
            if key in {"nifty_premium_min", "nifty_premium_max"} and (
                raw_v is None or str(raw_v).strip() == ""
            ):
                candidate[key] = None
                applied[key] = None
                continue
            candidate[key] = raw_v

        validated = AppSettings(**candidate)
        for key in applied.keys() | {
            str(k).strip().lower() for k in (updates or {}) if str(k).strip().lower() in RUNTIME_EDITABLE_KEYS
        }:
            val = getattr(validated, key)
            setattr(self, key, val)
            applied[key] = val
        return applied, ignored


def load_settings(env_path: Optional[str | Path] = None) -> AppSettings:
    """Load environment variables from .env (if present) into AppSettings."""
    if env_path:
        load_dotenv(dotenv_path=Path(env_path), override=False)
    else:
        load_dotenv(override=False)

    # Resolve MODE with DRY_RUN backward-compatibility
    raw_mode = _env_str("MODE")
    if not raw_mode:
        dry_run = os.getenv("DRY_RUN")
        if dry_run is not None:
            raw_mode = "PAPER" if _env_bool("DRY_RUN", True) else "LIVE"
        else:
            raw_mode = "PAPER"

    user_id = (_env_str("SHOONYA_USER_ID") or _env_str("SHOONYA_USER")).upper()
    account_id = (_env_str("SHOONYA_ACCOUNT_ID") or user_id).upper()
    secret_key = _env_str("SHOONYA_SECRET_KEY") or _env_str("SHOONYA_API_SECRET")
    api_key = _env_str("SHOONYA_API_KEY") or _env_str("SHOONYA_CLIENT_ID")
    vendor_code = _env_str("SHOONYA_VENDOR_CODE")

    port = _env_int("PORT", _env_int("UI_PORT", 8000))

    return AppSettings(
        mode=raw_mode,
        ui_host=_env_str("UI_HOST", "0.0.0.0"),
        ui_port=port,
        ui_pin=_env_str("UI_PIN", ""),
        headless_browser=_env_bool("HEADLESS_BROWSER", True),
        database_url=_env_str("DATABASE_URL", ""),
        data_dir=_env_str("DATA_DIR", "data"),
        log_dir=_env_str("LOG_DIR", "logs"),
        shoonya_user_id=user_id,
        shoonya_account_id=account_id,
        shoonya_password=_env_str("SHOONYA_PASSWORD", ""),
        shoonya_totp_secret=_env_str("SHOONYA_TOTP_SECRET", ""),
        shoonya_api_key=api_key,
        shoonya_secret_key=secret_key,
        shoonya_vendor_code=vendor_code,
        shoonya_redirect_uri=_env_str("SHOONYA_REDIRECT_URI", "http://127.0.0.1:8000/callback"),
        shoonya_host=_env_str("SHOONYA_HOST", "https://api.shoonya.com/NorenWClientAPI/"),
        shoonya_ws_url=_env_str("SHOONYA_WS_URL", "wss://api.shoonya.com/NorenWSAPI/"),
        shoonya_auth_host=_env_str("SHOONYA_AUTH_HOST", "api.shoonya.com"),
        telegram_bot_token=_env_str("TELEGRAM_BOT_TOKEN", ""),
        telegram_chat_id=_env_str("TELEGRAM_CHAT_ID", ""),
        bot_source=_env_str("BOT_SOURCE", "BOTH"),
        bot_box_mode=_env_str("BOT_BOX_MODE", "CROSS"),
        bot_swing=_env_int("BOT_SWING", 1),
        bot_box_candles=_env_int("BOT_BOX_CANDLES", 1),
        bot_warmup_min=_env_int("BOT_WARMUP_MIN", 5),
        bot_hold_candles=_env_int("BOT_HOLD_CANDLES", 2),
        bot_confirm_candles=_env_int("BOT_CONFIRM_CANDLES", 1),
        bot_cross_confirm=_env_int("BOT_CROSS_CONFIRM", 1),
        bot_cross_arm_wick=_env_bool("BOT_CROSS_ARM_WICK", True),
        bot_trend_filter=_env_bool("BOT_TREND_FILTER", True),
        bot_touch_tolerance=_env_float("BOT_TOUCH_TOLERANCE", 0.0),
        bot_htf_buffer=_env_float("BOT_HTF_BUFFER", 0.1),
        bot_stop_atr=_env_float("BOT_STOP_ATR", 0.5),
        bot_r1=_env_float("BOT_R1", 1.0),
        bot_r2=_env_float("BOT_R2", 2.0),
        bot_box_r_targets=_env_bool("BOT_BOX_R_TARGETS", False),
        bot_cooldown=_env_int("BOT_COOLDOWN", 5),
        bot_limit_mode=_env_str("BOT_LIMIT_MODE", "ALL"),
        bot_daily_limit=_env_int("BOT_DAILY_LIMIT", 2),
        bot_hard_cap=_env_int("BOT_HARD_CAP", 4),
        bot_breakeven_t1=_env_bool("BOT_BREAKEVEN_T1", True),
        bot_skip_quiet_day=_env_bool("BOT_SKIP_QUIET_DAY", False),
        bot_min_first_range=_env_float("BOT_MIN_FIRST_RANGE", 8.0),
        exit_at_target=_env_int("EXIT_AT_TARGET", 1),
        bot_chart_squareoff=_env_str("BOT_CHART_SQUAREOFF", "15:10"),
        bot_grace_sec=_env_int("BOT_GRACE_SEC", 6),
        bot_poll_sec=_env_int("BOT_POLL_SEC", 5),
        nifty_lots=_env_int("NIFTY_LOTS", 1),
        max_lots=_env_int("MAX_LOTS", 2),
        nifty_lot_size=_env_int("NIFTY_LOT_SIZE", 65),
        nifty_strike_step=_env_int("NIFTY_STRIKE_STEP", 50),
        nifty_itm_steps=_env_int("NIFTY_ITM_STEPS", 0),
        nifty_skip_expiry_day=_env_bool("NIFTY_SKIP_EXPIRY_DAY", False),
        nifty_premium_min=_env_opt_float("NIFTY_PREMIUM_MIN"),
        nifty_premium_max=_env_opt_float("NIFTY_PREMIUM_MAX"),
        nifty_premium_floor=_env_float("NIFTY_PREMIUM_FLOOR", 5.0),
        nifty_premium_max_steps=_env_int("NIFTY_PREMIUM_MAX_STEPS", 40),
        use_option_exit=_env_bool("USE_OPTION_EXIT", True),
        option_exit_at_nifty_t1=_env_bool("OPTION_EXIT_AT_NIFTY_T1", False),
        option_risk_rupees=_env_float("OPTION_RISK_RUPEES", 1500.0),
        option_reward_rupees=_env_float("OPTION_REWARD_RUPEES", 4500.0),
        option_t1_lock_rupees=_env_float("OPTION_T1_LOCK_RUPEES", 650.0),
        option_be_after_r=_env_float("OPTION_BE_AFTER_R", 1.0),
        option_trail_after_r=_env_float("OPTION_TRAIL_AFTER_R", 1.5),
        option_trail_r=_env_float("OPTION_TRAIL_R", 0.5),
        option_check_secs=_env_int("OPTION_CHECK_SECS", 3),
        bot_fast_exit=_env_bool("BOT_FAST_EXIT", True),
        product_type=_env_str("PRODUCT_TYPE", "INTRADAY").upper(),
        order_type=_env_str("ORDER_TYPE", "LMT").upper(),
        limit_buffer_pct=_env_float("LIMIT_BUFFER_PCT", 3.0),
        max_entries_per_day=_env_int("MAX_ENTRIES_PER_DAY", 4),
        max_daily_loss=_env_float("MAX_DAILY_LOSS", 5000.0),
        nifty_entry_start=_env_str("NIFTY_ENTRY_START", "09:20"),
        nifty_entry_end=_env_str("NIFTY_ENTRY_END", "15:30"),
        nifty_squareoff=_env_str("NIFTY_SQUAREOFF", "15:25"),
        ignore_trading_hours=_env_bool("IGNORE_TRADING_HOURS", False),
    )
