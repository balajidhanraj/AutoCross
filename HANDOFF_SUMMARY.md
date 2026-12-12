# AutoCross — Laptop Migration & Deployment Handoff Summary

**Date:** 2026-12-12  
**Local Repository:** `C:\Users\balaji.ethiraj\.gemini\antigravity\scratch\AutoCross`  
**GitHub Remote (`origin`):** `https://github.com/balajidhanraj/AutoCross.git`  
**Target Render Workspace:** `Rama's workspace` (`tea-dcch8hnf3r2c73finhj0`)  
**Target Render Service:** `autocross` (separate standalone `*.onrender.com` host URL; completely isolated from `AutoORB`)

---

## 1. Project Isolation Overview

`AutoCross` was built as a **100% standalone project** for your friend's NIFTY 50 options strategy (`Pycode - Cross`), keeping `AutoORB` completely untouched:

| Layer | `AutoORB` (Untouched) | `AutoCross` (New Standalone Project) |
| :--- | :--- | :--- |
| **Local Folder** | `C:\Users\balaji.ethiraj\.gemini\antigravity\scratch\AutoORB` | `C:\Users\balaji.ethiraj\.gemini\antigravity\scratch\AutoCross` |
| **GitHub Repo** | `https://github.com/balajidhanraj/AutoORB.git` | `https://github.com/balajidhanraj/AutoCross.git` |
| **Render Service** | `autoorb` (`https://autoorb-eu.onrender.com`) | `autocross` (separate dedicated host URL) |
| **Persistence Table** | `system_runtime_state` | `autocross_runtime_state` (`state_key="autocross"`) |
| **Broker Credentials** | Your Shoonya credentials | Friend's Shoonya credentials (in Render env vars only) |

---

## 2. Review of `Pycode - Cross` & All 6 Bugs Fixed

During the port from the original local `Pycode - Cross` zip (`shoonya_bot.py`, `shoonya_bridge.py`, `panel.py`) into `AutoCross`, the following 6 issues were identified and resolved:

1. **Live Order Crash (`UnboundLocalError`) & Wrong Limit Direction (`engine/risk_manager.py`)**
   - *Original bug*: `shoonya_bridge.py` had a duplicate `if otype == "LMT":` block that referenced `e` unconditionally (causing `UnboundLocalError` on live quote success) and priced both `BUY` and `SELL` limits at `ltp - offset` while returning `True` even if the order remained `OPEN`.
   - *Fix*: Implemented directional marketable limit pricing (`compute_limit_price`: `BUY` at `ltp + buffer`, `SELL` at `ltp - buffer`) and `_confirm_order_fill()` polling `SingleOrdStatus` for `COMPLETE` + actual `avgprc` (canceling timed-out `OPEN` orders so phantom positions cannot be created).
2. **`CROSS` Mode Overlap & Lost Wick Stop-Loss (`engine/strategy_cross.py`)**
   - *Original bug*: `g_bnc_up`/`g_bnc_dn` only checked `not P.brk_mode` (allowing `BOUNCE` to fire during `CROSS` mode), and `arm_vah_ext`/`arm_val_ext` were cleared to `None` before stop-loss computation read them.
   - *Fix*: Gated `BOUNCE` with `and not P.cross_on`, captured `arm_vah_ext`/`arm_val_ext` before resetting arm state, and isolated buy/sell `CROSS` sources (`VAH break`, `VAH fade`, `VAL break`, `VAL fade`).
3. **Stale `opt_ok_t` Freshness Gate (`engine/option_exit_manager.py`)**
   - *Original bug*: `self.opt_ok_t` stayed `0.0` in `shoonya_bot.py`, causing `option_in_charge()` to always return `False` and letting Nifty spot chart stops override rupee exit rules.
   - *Fix*: `OptionExitManager.record_fresh_price()` updates `opt_ok_t` on every validated option price evaluation (`<90s` in charge, `<300s` blocks chart exits, `>300s` falls back cleanly).
4. **Shoonya `GetQuotes` Index Bleed & 1m Candle Lag (`broker/shoonya_client.py`)**
   - *Original issue*: `bot.log` confirmed Shoonya intermittently returned `Nifty 50` (~26034) when queried for an option token, forcing `try_ltp()` to fall back to 1-minute `TPSeries` REST polling every 3s.
   - *Fix*: Added WebSocket streaming for `NSE|26000` + active `NFO|<token>`, identity verification on `GetQuotes` (`token`/`exch`/`tsym`), and `is_sane_option_ltp()` validation.
5. **Ephemeral Render Disk & `peak_px` Persistence (`services/runtime_state_store.py`)**
   - *Original issue*: `peak_px` was stored only in RAM, and Render containers wipe local files on restart/redeploy.
   - *Fix*: `RuntimeStateStore` persists active position, `peak_px`, daily stats, config overrides, and OAuth token to Postgres (`autocross_runtime_state`) with atomic local JSON mirror (`data/runtime_state.json`).
6. **Unauthenticated `panel.py` Secret Leak (`ui/dashboard.py`, `config/settings.py`)**
   - *Original issue*: `panel.py` had no authentication and returned the entire `.env` via `/api/status` and `/api/env`.
   - *Fix*: Replaced with PIN-protected FastAPI endpoints (`UI_PIN` via `X-UI-Pin` header or `autocross_pin` cookie), strict `SENSITIVE_FIELDS` redaction in `public_config_dict()`, `/health` check, `/callback` OAuth redirect handler, and built-in Day Replay + Stats diagnostics.

---

## 3. What Is Completed & Verified

- **Codebase Scaffolded (`31` files committed on local `main`, root commit `aa57e6d`)**:
  - Deployment: `Dockerfile`, `render.yaml`, `requirements.txt` (includes `greenlet>=3.0.0`), `.gitignore`, `.dockerignore`, `.env.example`, `.github/workflows/keepalive_render.yml`, `README.md`
  - Config & Infra: `config/settings.py`, `utils/logger.py`, `utils/notifier.py`, `services/runtime_state_store.py`
  - Broker: `broker/shoonya_client.py`, `broker/auth.py` (08:40 IST headless Selenium + TOTP OAuth + UI fallback), `broker/instrument_mapper.py`
  - Engine: `engine/strategy_cross.py`, `engine/option_exit_manager.py`, `engine/risk_manager.py`
  - UI & Orchestrator: `ui/dashboard.py`, `ui/templates/index.html`, `ui/static/styles.css`, `main.py`
  - Tests: `tests/test_strategy_cross.py`, `tests/test_execution_safety.py`
- **Automated Tests Verified**:
  - `.venv\Scripts\python.exe -m pytest tests/ -v` -> **11 passed in 3.92s** (`test_strategy_cross.py`: 6 passed; `test_execution_safety.py`: 5 passed).
  - Note: Local `.venv/` is gitignored and does not get pushed to GitHub.
- **GitHub & Render Current State**:
  - Empty GitHub repo `https://github.com/balajidhanraj/AutoCross` was created.
  - **Pending push**: Pushing from the agent runner timed out/hit local SSL proxy (`self-signed certificate in certificate chain` / timeout), so local `main` commits still need to be pushed from your own terminal.
  - **Render MCP**: Configured globally in `~/.gemini/config/mcp_config.json` (`https://mcp.render.com/mcp`) and verified connected to `Rama's workspace` (`tea-dcch8hnf3r2c73finhj0`, currently 0 services).
  - **Pending Render creation**: `create_web_service` returned `400: passed in repository URL is invalid or unfetchable` because `main` is not pushed yet and/or Render's GitHub App in Rama's workspace needs access to the private `balajidhanraj/AutoCross` repo.

---

## 4. Checklist BEFORE Changing Laptops (Important!)

1. **Push `AutoCross` to GitHub from your PowerShell terminal** (so all code + this `HANDOFF_SUMMARY.md` are backed up on GitHub):
   ```powershell
   cd C:\Users\balaji.ethiraj\.gemini\antigravity\scratch\AutoCross
   git push -u origin main
   ```
2. **Back up untracked local secrets separately (never commit to Git)**:
   - Any `.env` files you use locally (e.g., `AutoORB/.env`, original `Pycode - Cross/.env`, Shoonya credentials/TOTP secret, Telegram bot token/chat ID).
   - Your Render API key (or generate a new one later under Render Dashboard -> Account Settings -> API Keys).
   - If you have uncommitted edits in `AutoORB` (e.g. `AutoORB/ui/templates/index.html` had local modifications), commit/stash/back those up separately before wiping the old laptop.

---

## 5. Checklist ON the New Laptop

1. **Clone `AutoCross`**:
   ```powershell
   git clone https://github.com/balajidhanraj/AutoCross.git
   cd AutoCross
   ```
2. **(Optional) Local Dev / Test Setup**:
   ```powershell
   python -m venv .venv
   .venv\Scripts\Activate.ps1
   pip install -r requirements.txt
   pytest tests/ -v
   ```
3. **Re-enable Render MCP (and optional GitHub MCP) in Antigravity**:
   - Edit `~/.gemini/config/mcp_config.json` and add:
     ```json
     "render": {
       "url": "https://mcp.render.com/mcp",
       "headers": {
         "Authorization": "Bearer <YOUR_RENDER_API_KEY>"
       }
     }
     ```
   - Refresh **Additional Options (...) > MCP Servers**.
4. **Grant Render Access to `balajidhanraj/AutoCross`**:
   - In Render Dashboard (`Rama's workspace` / `tea-dcch8hnf3r2c73finhj0`), authorize the **Render GitHub App** for the private repository `balajidhanraj/AutoCross` (if Rama's Render workspace uses a different GitHub account, invite that GitHub user as a collaborator on `balajidhanraj/AutoCross` first).
5. **Provision the Standalone `autocross` Render Web Service**:
   - Either ask Antigravity to run Render MCP `create_web_service` (using `workspaceId: "tea-dcch8hnf3r2c73finhj0"`, `name: "autocross"`, `runtime: "docker"`, `region: "singapore"`, `plan: "free"`, `repo: "https://github.com/balajidhanraj/AutoCross"`, `branch: "main"`), or deploy via **New + > Blueprint** using `render.yaml`.
   - Once created, note the new dedicated host URL (e.g., `https://autocross-xxxx.onrender.com`).
6. **Set Render Environment Variables (Friend's Account Only)**:
   - `MODE=PAPER` (keep `PAPER` for 2-3 market days before switching to `LIVE`)
   - `UI_PIN` (strong PIN for dashboard lock)
   - `SHOONYA_USER_ID`, `SHOONYA_ACCOUNT_ID`, `SHOONYA_PASSWORD`, `SHOONYA_TOTP_SECRET`, `SHOONYA_API_KEY`, `SHOONYA_SECRET_KEY`
   - `SHOONYA_REDIRECT_URI=https://<your-autocross-host>/callback`
   - `DATABASE_URL` (dedicated free Neon Postgres or Render Postgres URL so state survives Render restarts)
   - Optional: `TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHAT_ID`
7. **Enable GitHub Actions Keepalive**:
   - In GitHub `balajidhanraj/AutoCross` -> **Settings > Secrets and variables > Actions > Variables**, create `RENDER_APP_URL` = `https://<your-autocross-host>`.
   - Manually trigger **Keep Render Free Tier Awake** (`workflow_dispatch`) and confirm `/health` returns `200 OK`.
8. **Go-Live Validation**:
   - Confirm `08:40 IST` auto-login, `08:55 IST` NFO master download, and `09:14 IST` WebSocket feed in `MODE=PAPER` for 2-3 market days, then switch to `MODE=LIVE` with `NIFTY_LOTS=1`.
   - Note: Shoonya requires API static IP whitelisting; `AutoCross` alerts via Telegram and shows the current outbound IP in the UI if Render's IP changes.
