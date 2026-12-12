# AutoCross — Standalone NIFTY 50 Options Cross & Box Automated Terminal

Standalone automated NIFTY 50 options buying bot for **Finvasia Shoonya**, built on a cloud-ready FastAPI + WebSocket + Postgres architecture for **Render** and local execution.

## Features
- **Unattended Morning IST Schedule**:
  - `08:40 IST` Headless Selenium + TOTP OAuth 2.0 auto-login (plus `/callback` and UI code fallback).
  - `08:55 IST` Daily `NFO_symbols.txt.zip` instrument master cache.
  - `09:14 IST` Shoonya WebSocket live tick feed + 8-day 5m candle backfill.
  - `09:15–15:30 IST` 5m candle evaluation + 1s–3s option rupee SL/Target/Lock/Trail exit monitoring + broker `PositionBook` reconciliation.
  - `15:25 IST` Auto square-off & `15:35 IST` EOD Telegram summary.
- **Strategy (`engine/strategy_cross.py`)**:
  - **HTF Swing Break** (`BOT_SWING`, `BOT_HTF_BUFFER × ATR(14)`).
  - **Opening Box** (`CROSS`, `BOUNCE`, and `BREAKOUT` modes, with `CROSS`/`BOUNCE` isolation and armed wick stop-loss preservation).
- **Option Rupee Exit Manager (`engine/option_exit_manager.py`)**:
  - Hard Rupee SL, Target, Profit Lock after `BE_AFTER_R`, and Peak Trailing Stop after `TRAIL_AFTER_R`.
  - Real-time WebSocket option LTP with `is_sane_option_ltp()` protection and `opt_ok_t` freshness gating.
  - Persists `peak_px` and active position state to Postgres / local JSON so Render restarts preserve exit levels.
- **PIN-Protected FastAPI Dashboard (`ui/dashboard.py`)**:
  - Live spot, Box VAH/VAL, HTF Ceil/Floor, open option P&L & exit levels, `PAPER`/`LIVE` toggle, Start/Pause, Panic Kill Switch, runtime config editor (secrets redacted), and built-in Day Replay & 60-day Stats diagnostics.

## Quick Start (Local)
```bash
cp .env.example .env
pip install -r requirements.txt
python main.py
```
Open `http://127.0.0.1:8000`.

## Run Tests
```bash
pytest tests/ -v
```

## Render Deployment
Deploy directly using `render.yaml` (`autocross` Docker web service, `/health` check, `frankfurt` region) and configure `RENDER_APP_URL` in GitHub Actions variables for `.github/workflows/keepalive_render.yml`.
