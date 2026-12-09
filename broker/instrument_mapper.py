"""NFO instrument master loader and NIFTY option strike selector."""

from __future__ import annotations

import csv
import io
import time
import zipfile
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path
from typing import Any, Dict, List, Optional

import requests

from broker.shoonya_client import ShoonyaClient, is_sane_option_ltp
from config.settings import IST, AppSettings
from utils.logger import get_logger

logger = get_logger("broker.instrument_mapper")

NFO_MASTER_ZIP_URL = "https://api.shoonya.com/NFO_symbols.txt.zip"


@dataclass(frozen=True)
class OptionContract:
    """Cached NFO NIFTY option contract metadata."""

    token: str
    tradingsymbol: str
    option_type: str  # CE or PE
    strike: int
    expiry: date
    lot_size: int
    tick_size: float = 0.05
    exchange: str = "NFO"


def round_to_strike(spot_price: float, step: int = 50) -> int:
    if step <= 0:
        raise ValueError("Strike step must be positive")
    return int(spot_price / step + 0.5) * step


def _parse_date(raw: str) -> Optional[date]:
    text = (raw or "").strip()
    for fmt, length in (("%d-%b-%Y", 11), ("%Y-%m-%d", 10), ("%d-%m-%Y", 10), ("%Y-%m-%d %H:%M:%S", 19)):
        try:
            return datetime.strptime(text[:length].title(), fmt).date()
        except ValueError:
            continue
    return None


class InstrumentMapper:
    """Loads daily Shoonya NFO_symbols master and selects NIFTY CE/PE contracts."""

    def __init__(self, client: ShoonyaClient, settings: AppSettings) -> None:
        self.client = client
        self.settings = settings
        self.data_dir = Path(settings.data_dir)
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self._cache_day: Optional[str] = None
        self._contracts: List[OptionContract] = []

    def _master_file_path(self) -> Path:
        today_tag = datetime.now(IST).strftime("%Y%m%d")
        return self.data_dir / f"nfo_symbols_{today_tag}.txt"

    def ensure_master_loaded(self, force_refresh: bool = False) -> List[OptionContract]:
        today_iso = datetime.now(IST).date().isoformat()
        if not force_refresh and self._cache_day == today_iso and self._contracts:
            return self._contracts

        path = self._master_file_path()
        if force_refresh or not path.exists():
            try:
                logger.info("Downloading Shoonya NFO instrument master...")
                resp = requests.get(NFO_MASTER_ZIP_URL, headers={"User-Agent": "Mozilla/5.0"}, timeout=60)
                resp.raise_for_status()
                blob = resp.content
                if blob[:2] == b"PK":
                    with zipfile.ZipFile(io.BytesIO(blob)) as zf:
                        blob = zf.read(zf.namelist()[0])
                tmp = path.with_suffix(".part")
                tmp.write_bytes(blob)
                tmp.replace(path)
                for old in self.data_dir.glob("nfo_symbols_*.txt"):
                    if old != path:
                        try:
                            old.unlink()
                        except OSError:
                            pass
            except Exception as exc:
                older = sorted(self.data_dir.glob("nfo_symbols_*.txt"))
                if not older:
                    raise RuntimeError(f"Failed downloading NFO master: {exc}") from exc
                path = older[-1]
                logger.warning("NFO master download failed (%s); using fallback %s", exc, path.name)

        contracts = self._parse_master_file(path)
        self._contracts = contracts
        self._cache_day = today_iso
        logger.info("Loaded %d NIFTY option contracts from %s", len(contracts), path.name)
        return contracts

    def load_contracts_directly(self, contracts: List[OptionContract]) -> None:
        """Inject pre-built contracts (primarily for deterministic unit tests)."""
        self._contracts = list(contracts)
        self._cache_day = datetime.now(IST).date().isoformat()

    @staticmethod
    def _parse_master_file(path: Path) -> List[OptionContract]:
        contracts: List[OptionContract] = []
        with path.open("r", encoding="utf-8-sig", errors="replace", newline="") as fh:
            reader = csv.DictReader(fh)
            reader.fieldnames = [f.strip() for f in (reader.fieldnames or [])]
            required = {"Token", "LotSize", "Symbol", "TradingSymbol", "Expiry", "Instrument", "OptionType", "StrikePrice"}
            missing = required - set(reader.fieldnames)
            if missing:
                raise RuntimeError(f"Instrument master missing columns: {sorted(missing)}")

            for row in reader:
                if (row.get("Instrument") or "").strip() != "OPTIDX":
                    continue
                if (row.get("Symbol") or "").strip() != "NIFTY":
                    continue
                exp = _parse_date(row.get("Expiry") or "")
                if exp is None:
                    continue
                try:
                    strike = int(round(float(row["StrikePrice"])))
                    lot = int(float(row["LotSize"]))
                except (ValueError, TypeError):
                    continue
                try:
                    tick = float(row.get("TickSize") or 0.05) or 0.05
                except (ValueError, TypeError):
                    tick = 0.05
                opt = (row.get("OptionType") or "").strip().upper()
                if opt not in {"CE", "PE"}:
                    continue
                token = str(row["Token"]).strip().split(".")[0]
                tsym = str(row["TradingSymbol"]).strip()
                contracts.append(
                    OptionContract(
                        token=token,
                        tradingsymbol=tsym,
                        option_type=opt,
                        strike=strike,
                        expiry=exp,
                        lot_size=lot,
                        tick_size=tick,
                    )
                )
        return contracts

    def pick_nifty_option(
        self,
        option_type: str,
        spot_price: float,
        today: Optional[date] = None,
    ) -> tuple[OptionContract, Optional[float]]:
        """Select NIFTY CE/PE contract via Premium Window or ATM +/- ITM steps."""
        opt = option_type.strip().upper()
        if opt not in {"CE", "PE"}:
            raise ValueError(f"Invalid option_type: {option_type}")
        contracts = self.ensure_master_loaded()
        ref_day = today or datetime.now(IST).date()

        rows = [c for c in contracts if c.option_type == opt and c.expiry >= ref_day]
        if not rows:
            raise RuntimeError(f"No NIFTY {opt} contracts found on/after {ref_day}")

        expiries = sorted({c.expiry for c in rows})
        target_exp = expiries[0]
        if self.settings.nifty_skip_expiry_day and target_exp == ref_day and len(expiries) > 1:
            target_exp = expiries[1]

        step = self.settings.nifty_strike_step
        atm = round_to_strike(spot_price, step)
        exp_rows = [c for c in rows if c.expiry == target_exp]

        pmin = self.settings.nifty_premium_min
        pmax = self.settings.nifty_premium_max
        if pmin is not None and pmax is not None and pmax >= pmin:
            cands: List[OptionContract] = []
            for i in range(self.settings.nifty_premium_max_steps + 1):
                k = atm + i * step if opt == "CE" else atm - i * step
                cands.extend([c for c in exp_rows if c.strike == k])
            if not cands:
                raise RuntimeError(f"No NIFTY {target_exp} {opt} strikes around {atm}")

            prices: Dict[str, float] = {}
            for cand in cands:
                ltp = self.client.get_validated_ltp(
                    "NFO",
                    cand.token,
                    tradingsymbol=cand.tradingsymbol,
                    strike=cand.strike,
                    option_type=opt,
                    spot_price=spot_price,
                )
                if ltp is not None:
                    prices[cand.token] = ltp
                time.sleep(0.05)

            in_band = [c for c in cands if c.token in prices and pmin <= prices[c.token] <= pmax]
            if in_band:
                chosen = in_band[0]
                return chosen, prices[chosen.token]

            floor = self.settings.nifty_premium_floor
            under = [c for c in cands if c.token in prices and floor <= prices[c.token] <= pmax]
            if under:
                chosen = max(under, key=lambda c: prices[c.token])
                logger.info(
                    "No strike inside %.2f-%.2f; selected dearest under max (%s @ %.2f)",
                    pmin,
                    pmax,
                    chosen.tradingsymbol,
                    prices[chosen.token],
                )
                return chosen, prices[chosen.token]

            raise RuntimeError(f"No NIFTY {target_exp} {opt} strike priced in [{pmin}, {pmax}] or [{floor}, {pmax}]")

        itm = self.settings.nifty_itm_steps
        target_strike = atm - itm * step if opt == "CE" else atm + itm * step
        matched = [c for c in exp_rows if c.strike == target_strike]
        if not matched:
            # Nearest available strike fallback
            matched = sorted(exp_rows, key=lambda c: abs(c.strike - target_strike))
        chosen = matched[0]
        ltp = self.client.get_validated_ltp(
            "NFO",
            chosen.token,
            tradingsymbol=chosen.tradingsymbol,
            strike=chosen.strike,
            option_type=opt,
            spot_price=spot_price,
        )
        return chosen, ltp

    def get_atm_summary(self, spot_price: float) -> Dict[str, Any]:
        """Return ATM CE/PE symbol & cached/live LTP summary for UI display."""
        if not self._contracts:
            return {}
        today = datetime.now(IST).date()
        rows = [c for c in self._contracts if c.expiry >= today]
        if not rows:
            return {}
        exp = min(c.expiry for c in rows)
        atm = round_to_strike(spot_price, self.settings.nifty_strike_step)
        out: Dict[str, Any] = {"atm_strike": atm, "expiry": exp.isoformat()}
        for opt in ("CE", "PE"):
            hit = next((c for c in rows if c.expiry == exp and c.option_type == opt and c.strike == atm), None)
            if hit:
                ltp = self.client.get_ltp(f"NFO|{hit.token}")
                out[opt] = {"symbol": hit.tradingsymbol, "token": hit.token, "ltp": ltp}
        return out
