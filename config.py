"""Centralised configuration for the commodity reversal bot.

The entry/exit engine is a port of the Nifty option advisor's
``FreeOIReversalEngine`` (github.com/deepudil2003/nifty_option_advisor):

    15-minute velocity + OI proxy + PCR confirmation -> one alert,
    entry at the live price, a fixed stop-loss and target, exit on touch.

What changes is only the SCALE. The Nifty engine uses 8 points of 15-minute
velocity, a 45-point stop and a 100-point target. Against a ~25-point
15-minute ATR that is:

    velocity = 0.32 x ATR,  stop = 1.8 x ATR,  reward/risk = 2.22

Those same ratios are applied to each commodity's own ATR here, so the
identical rule fires on a $4,000 gold contract and a $3 natural-gas
contract. Fixed point values would either never trigger (natural gas) or
trigger on every bar (gold).

Everything is overridable from the environment so the thresholds can be
tuned without touching code.
"""
from __future__ import annotations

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
LEDGER_PATH: Path = DATA_DIR / "paper_commodity_ledger.json"


# --------------------------------------------------------------------------- #
# Instruments (Yahoo Finance continuous futures)
# --------------------------------------------------------------------------- #
@dataclass(frozen=True)
class CommoditySpec:
    """One tradable contract.

    ``lot_size`` is the contract size in units (one CME/NYMEX lot), so
    P&L = price points moved x lot_size, exactly like the advisor's
    points x index lot size.
    """

    symbol: str
    name: str
    lot_size: float
    tick: float
    currency: str = "$"
    min_velocity: float = 0.0
    min_stop: float = 0.0


COMMODITIES: dict[str, CommoditySpec] = {
    "GC=F": CommoditySpec("GC=F", "Gold", 100.0, 0.1),
    "SI=F": CommoditySpec("SI=F", "Silver", 5000.0, 0.005),
    "CL=F": CommoditySpec("CL=F", "Crude Oil", 1000.0, 0.01),
    "NG=F": CommoditySpec("NG=F", "Natural Gas", 10000.0, 0.001),
    "HG=F": CommoditySpec("HG=F", "Copper", 25000.0, 0.0005),
}

# The 15-minute bar is what the reversal rule is defined on. Kept as a
# constant so nothing can silently switch the engine to a different horizon.
TIMEFRAME: str = "15m"
BAR_MINUTES: int = 15


# --------------------------------------------------------------------------- #
# Session (IST) - CME/NYMEX futures, 09:00-23:30 IST is the liquid window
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
# The end-of-day summary is due after the close. 23:45 IST still lands in the
# US afternoon session, so the summary covers the busiest part of the day.
EOD_DUE_MIN: int = _minutes("EOD_DUE_IST", "23:45")

# A feed that keeps serving yesterday's bars must never open or close a trade.
MAX_BAR_AGE_SECONDS: int = int(os.getenv("MAX_BAR_AGE_SECONDS", "2700"))  # 45 min

POLL_INTERVAL: int = int(os.getenv("POLL_INTERVAL", "60"))
HEARTBEAT_INTERVAL: int = int(os.getenv("HEARTBEAT_INTERVAL", "1800"))


# --------------------------------------------------------------------------- #
# Engine thresholds (ratios of the 15-minute ATR - same as the Nifty engine)
# --------------------------------------------------------------------------- #
VELOCITY_ATR_FACTOR: float = float(os.getenv("VELOCITY_ATR_FACTOR", "0.32"))
STOP_ATR_FACTOR: float = float(os.getenv("STOP_ATR_FACTOR", "1.8"))
RISK_REWARD: float = float(os.getenv("RISK_REWARD", "2.22"))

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

ATR_PERIOD: int = int(os.getenv("ATR_PERIOD", "14"))


# --------------------------------------------------------------------------- #
# Disclaimer (printed with the end-of-day report)
# --------------------------------------------------------------------------- #
DISCLAIMER: str = (
    "PAPER TRADING ONLY. NOT INVESTMENT ADVICE.\n"
    "P&L is computed on Yahoo continuous-futures prices (USD, one contract "
    "per trade), not on live broker fills. Entry, stop and target use the "
    "same velocity/OI/PCR reversal rule as the Nifty advisor, with the point "
    "thresholds scaled to each contract's 15-minute ATR."
)
