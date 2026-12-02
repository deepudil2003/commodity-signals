"""Centralised configuration for the MCX commodity reversal bot.

Runs on the **Indian MCX market in rupees** - not the international
COMEX/NYMEX contracts. Prices come from the MCX front-month continuous
contracts (``MCX:GOLD1!`` etc.) and every number in an alert, a ledger entry
and the end-of-day report is in INR.

The entry/exit engine is a port of the Nifty option advisor's
``FreeOIReversalEngine`` (github.com/deepudil2003/nifty_option_advisor):

    15-minute velocity + OI proxy + PCR confirmation -> one alert,
    entry at the live price, a fixed stop-loss and target, exit on touch.

What changes is only the SCALE. The Nifty engine uses 8 points of 15-minute
velocity, a 45-point stop and a 100-point target. Against a ~25-point
15-minute ATR that is:

    velocity = 0.32 x ATR,  stop = 1.8 x ATR,  reward/risk = 2.22

The same ratios are applied here, so the rule fires identically on gold at
Rs 1,26,000/10 g and natural gas at Rs 329/mmBtu. Fixed rupee thresholds
would either never trigger (natural gas) or trigger on every bar (gold).

Everything is overridable from the environment so the thresholds can be
tuned without touching code.
"""
from __future__ import annotations

import math
import os
from dataclasses import dataclass
from pathlib import Path


# --------------------------------------------------------------------------- #
# Paths
# --------------------------------------------------------------------------- #
PROJECT_ROOT: Path = Path(__file__).resolve().parent
DATA_DIR: Path = PROJECT_ROOT / "data"
DATA_DIR.mkdir(parents=True, exist_ok=True)

STATE_PATH: Path = DATA_DIR / "monitor_state.json"
LEDGER_PATH: Path = DATA_DIR / "mcx_paper_ledger.json"
# 15-minute bucket closes, so the next poll can compute velocity from the
# previous MCX bucket instead of needing an intraday history API.
BUCKET_PATH: Path = DATA_DIR / "mcx_buckets.json"

CURRENCY: str = "\u20b9"  # Indian rupee


# --------------------------------------------------------------------------- #
# Instruments (MCX front-month continuous contracts, quoted in INR)
# --------------------------------------------------------------------------- #
@dataclass(frozen=True)
class CommoditySpec:
    """One tradable MCX contract.

    ``point_value`` is what one full rupee of quoted price is worth per lot,
    so P&L = price points moved x point_value -- exactly like the advisor's
    points x index lot size. Gold is quoted per 10 g and a lot is 1 kg, so a
    Re 1 move in the quote is Rs 100 on one lot.
    """

    symbol: str          # MCX symbol code, also the ledger key
    tv_symbol: str       # continuous front-month series used for pricing
    name: str
    point_value: float   # rupees per 1.00 of quoted price, per lot
    tick: float          # tick size in the quoted price
    lot_label: str       # human-readable lot, for the alerts
    quote_unit: str      # what the quoted price is per
    min_velocity: float = 0.0   # floor below the ATR-based threshold
    min_stop: float = 0.0


COMMODITIES: dict[str, CommoditySpec] = {
    "GOLD": CommoditySpec("GOLD", "MCX:GOLD1!", "Gold", 100.0, 1.0,
                          "1 kg", "\u20b9/10 g", 10.0, 40.0),
    "SILVER": CommoditySpec("SILVER", "MCX:SILVER1!", "Silver", 30.0, 1.0,
                            "30 kg", "\u20b9/kg", 25.0, 100.0),
    "CRUDEOIL": CommoditySpec("CRUDEOIL", "MCX:CRUDEOIL1!", "Crude Oil", 100.0, 1.0,
                              "100 bbl", "\u20b9/bbl", 2.0, 8.0),
    "NATURALGAS": CommoditySpec("NATURALGAS", "MCX:NATURALGAS1!", "Natural Gas", 1250.0, 0.1,
                                "1250 mmBtu", "\u20b9/mmBtu", 0.3, 1.0),
    "COPPER": CommoditySpec("COPPER", "MCX:COPPER1!", "Copper", 2500.0, 0.05,
                            "2500 kg", "\u20b9/kg", 0.5, 2.0),
}

# The 15-minute bar is what the reversal rule is defined on. Kept as a
# constant so nothing can silently switch the engine to a different horizon.
TIMEFRAME: str = "15m"
BAR_MINUTES: int = 15


# --------------------------------------------------------------------------- #
# Session (IST) - MCX commodity derivatives, 09:00-23:30 IST, Mon-Fri
# --------------------------------------------------------------------------- #
def _minutes(env_name: str, default_hhmm: str) -> int:
    """'HH:MM' from the environment as minutes past midnight, with a fallback."""
    raw = os.getenv(env_name, default_hhmm)
    try:
        hours, minutes = str(raw).split(":")
        return int(hours) * 60 + int(minutes)
    except Exception:
        hours, minutes = default_hhmm.split(":")
        return int(hours) * 60 + int(minutes)


SESSION_OPEN_MIN: int = _minutes("MARKET_OPEN_IST", "09:00")
SESSION_CLOSE_MIN: int = _minutes("MARKET_CLOSE_IST", "23:30")
# The end-of-day summary is due 15 minutes after the MCX close.
EOD_DUE_MIN: int = _minutes("EOD_DUE_IST", "23:45")

# Exchange holidays, as YYYY-MM-DD, comma separated. Unset means "weekdays
# only", which is right for every day the exchange is open.
HOLIDAYS: frozenset[str] = frozenset(
    part.strip() for part in os.getenv("MCX_HOLIDAYS", "").split(",") if part.strip()
)

# A bucket is the 15-minute window a poll's price belongs to.
BUCKET_SECONDS: int = BAR_MINUTES * 60
# If the previous bucket is older than this, the gap is a missing poll (an
# Actions delay) rather than a clean 15-minute move, so no signal is taken.
MAX_BUCKET_GAP_BUCKETS: int = int(os.getenv("MAX_BUCKET_GAP_BUCKETS", "2"))
BUCKET_HISTORY: int = int(os.getenv("BUCKET_HISTORY", "24"))

POLL_INTERVAL: int = int(os.getenv("POLL_INTERVAL", "60"))
HEARTBEAT_INTERVAL: int = int(os.getenv("HEARTBEAT_INTERVAL", "1800"))


# --------------------------------------------------------------------------- #
# Engine thresholds (ratios of the 15-minute ATR - same as the Nifty engine)
# --------------------------------------------------------------------------- #
VELOCITY_ATR_FACTOR: float = float(os.getenv("VELOCITY_ATR_FACTOR", "0.32"))
STOP_ATR_FACTOR: float = float(os.getenv("STOP_ATR_FACTOR", "1.8"))
RISK_REWARD: float = float(os.getenv("RISK_REWARD", "2.22"))

# The feed publishes a daily ATR (14) for each MCX contract, not a 15-minute
# one. Scaling it by sqrt(bars in a session) is the standard time-scaling of a
# range, and it reproduces the advisor's threshold in percentage terms: for
# gold that is 0.32 x 423 = 135 on 1,26,700, i.e. 0.11% -- the same relative
# move as Nifty's 8 points on 24,000.
BARS_PER_SESSION: int = max(1, (SESSION_CLOSE_MIN - SESSION_OPEN_MIN) // BAR_MINUTES)
DAILY_ATR_TO_15M: float = 1.0 / math.sqrt(BARS_PER_SESSION)

# A continuous series rolls into the next contract every month. A jump far
# larger than normal volatility is that roll, not a tradable move.
MAX_VELOCITY_ATR_MULT: float = float(os.getenv("MAX_VELOCITY_ATR_MULT", "6.0"))

# OI proxy. The Nifty engine turns a velocity of V points into
# call_oi = -V * 15000 and put_oi = V * 18000, and gates on OI > 50,000 at a
# velocity threshold of 8, i.e. 6,250 per point. Reproducing that per-point
# figure keeps the volume gate identical (it bites below a 1/2.4 volume
# ratio) while the velocity threshold itself scales with volatility.
CALL_OI_UNITS: float = float(os.getenv("CALL_OI_UNITS", "15000"))
PUT_OI_UNITS: float = float(os.getenv("PUT_OI_UNITS", "18000"))
OI_PER_POINT: float = float(os.getenv("OI_PER_POINT", "6250"))
OI_THRESHOLD_FLOOR: float = float(os.getenv("OI_THRESHOLD_FLOOR", "1000"))

# PCR proxy: 1 + velocity / (10 x velocity threshold). At the threshold that
# is exactly the advisor's 1.10 / 0.90 - i.e. the same confirmation gate.
PCR_BULL_MIN: float = float(os.getenv("PCR_BULL_MIN", "1.05"))
PCR_BEAR_MAX: float = float(os.getenv("PCR_BEAR_MAX", "0.90"))
PCR_DIVISOR_FACTOR: float = float(os.getenv("PCR_DIVISOR_FACTOR", "10.0"))


# --------------------------------------------------------------------------- #
# Disclaimer (printed with the end-of-day report)
# --------------------------------------------------------------------------- #
DISCLAIMER: str = (
    "PAPER TRADING ONLY. NOT INVESTMENT ADVICE.\n"
    "MCX front-month continuous prices in INR, one lot per trade, not live "
    "broker fills. Entry, stop and target use the same velocity/OI/PCR "
    "reversal rule as the Nifty advisor, with the point thresholds scaled to "
    "each contract's 15-minute ATR."
)
