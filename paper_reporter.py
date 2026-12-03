"""MCX end-of-day P&L report in rupees - same layout as the Nifty advisor's.

One Telegram summary per session, sent after the close: trades, WINS/LOSS,
win rate and P/L. The gate is "the most recent session that has already
closed and is not recorded in the ledger yet", so a run that lands late (or
the next morning) still delivers the report instead of missing a narrow
clock window.

Message format is intentionally identical to ``paper180_reporter.py``:

    📊 *EOD 2026-12-02*

    Trades: `3`
    WINS / LOSS: `2 / 1`
    Win rate: `66.7%`
    Realised P/L: `₹ +1,234.00`
    Open: `1` (MTM `₹ -50.00`)
    *Total P/L: ₹ +1,184.00*

    _All time: 42 trades, ₹ +12,345.00_
"""
from __future__ import annotations

import json
import os
import sys
from datetime import datetime, timedelta

import config
import notify

LEDGER_PATH = os.getenv("COMMODITY_LEDGER", str(config.LEDGER_PATH))

LOOKBACK_DAYS = 10


# --------------------------------------------------------------------------- #
# Ledger
# --------------------------------------------------------------------------- #
def load_ledger(path: str | None = None) -> dict:
    """The ledger dict, or {} when it does not exist yet (first ever run)."""
    path = path or LEDGER_PATH
    try:
        with open(path, "r") as handle:
            return json.load(handle)
    except Exception:
        return {}


def is_trading_day(day) -> bool:
    """MCX trades Monday-Friday, except on an exchange holiday."""
    if day.weekday() >= 5:
        return False
    return day.isoformat() not in config.HOLIDAYS


# --------------------------------------------------------------------------- #
# Numbers
# --------------------------------------------------------------------------- #
def live_prices() -> dict[str, float]:
    """Latest quoted price per commodity symbol; {} when the feed is down.

    A plain quote request, not a feed pass: marking open trades to market must
    not record a 15-minute bucket outside the session.
    """
    try:
        import signal_engine
        feed = signal_engine.McxFeed()
        quotes = feed._post([spec.tv_symbol for spec in config.COMMODITIES.values()])
    except Exception as exc:
        print("Could not read live prices for MTM: %s" % exc)
        return {}

    prices = {}
    for symbol, spec in config.COMMODITIES.items():
        try:
            close = float((quotes.get(spec.tv_symbol) or {}).get("close"))
        except (TypeError, ValueError):
            continue
        if close > 0:
            prices[symbol] = close
    return prices


def position_pnl(position: dict, prices: dict | None = None) -> float:
    """P&L of one open trade at the latest price, else its last stored mark."""
    marked = float(position.get("pnl") or 0.0)
    spot = (prices or {}).get(position.get("symbol"))
    if not spot:
        return marked
    entry = float(position.get("entry") or 0.0)
    point_value = float(position.get("point_value") or 1)
    if str(position.get("type", "")).startswith("BULLISH"):
        points = spot - entry
    else:
        points = entry - spot
    return round(points * point_value, 2)


def session_stats(ledger: dict, session, prices: dict | None = None) -> dict:
    """High-level numbers for one session, from the paper ledger.

    A trade counts for ``session`` when it was CLOSED on that date
    (``exit_time``), which is what a daily report is about. Trades still open
    are summarised separately as MTM so the report never mixes the two.

    ``prices`` marks the open trades to market. Without it the report would
    print the stored ``pnl``, which is only refreshed while the session runs,
    so every open trade would show a zero MTM.
    """
    positions = ledger.get("positions", []) or []
    closed = [p for p in positions
              if str(p.get("exit_time", "")).startswith(str(session))]
    wins = [p for p in closed if float(p.get("pnl") or 0.0) > 0]
    losses = [p for p in closed if float(p.get("pnl") or 0.0) < 0]
    open_positions = [p for p in positions if p.get("status") == "OPEN"]

    realised = sum(float(p.get("pnl") or 0.0) for p in closed)
    unrealised = sum(position_pnl(p, prices) for p in open_positions)
    trades = len(closed)

    return {
        "session": str(session),
        "trades": trades,
        "wins": len(wins),
        "losses": len(losses),
        "win_rate": (100.0 * len(wins) / trades) if trades else 0.0,
        "realised": realised,
        "open_positions": len(open_positions),
        "unrealised": unrealised,
        "total": realised + unrealised,
        "all_time_trades": len([p for p in positions
                                if str(p.get("status", "")).startswith("CLOSED")]),
        "all_time_net": float(ledger.get("meta", {}).get("net_pnl") or 0.0),
    }


def summary_message(session, ledger: dict | None = None, note: str = "",
                    prices: dict | None = None) -> str:
    """The high-level EOD message: trades, WINS/LOSS, win rate, P/L."""
    ledger = ledger if ledger is not None else load_ledger()
    if prices is None:
        prices = live_prices()
    stats = session_stats(ledger, session, prices=prices)

    lines = ["\U0001f4ca *EOD %s*" % stats["session"], ""]
    if stats["trades"] == 0:
        lines.append("Trades: `0`")
        lines.append("WINS / LOSS: `0 / 0`")
        lines.append("Win rate: `-`")
    else:
        lines.append("Trades: `%d`" % stats["trades"])
        lines.append("WINS / LOSS: `%d / %d`" % (stats["wins"], stats["losses"]))
        lines.append("Win rate: `%.1f%%`" % stats["win_rate"])
    lines.append("Realised P/L: `%s`" % notify.money(stats["realised"]))
    if stats["open_positions"]:
        lines.append("Open: `%d` (MTM `%s`)" % (stats["open_positions"],
                                                notify.money(stats["unrealised"])))
    lines.append("*Total P/L: %s*" % notify.money(stats["total"]))
    lines.append("")
    lines.append("_All time: %d trades, %s_" % (stats["all_time_trades"],
                                                notify.money(stats["all_time_net"])))
    if note:
        lines.append("")
        lines.append(note)
    return "\n".join(lines)


# --------------------------------------------------------------------------- #
# Reporting gate
# --------------------------------------------------------------------------- #
def last_closed_session(now: datetime | None = None):
    """Most recent session whose end-of-day report is already due."""
    now = now or notify.ist_now()
    day = now.date()
    if now.hour * 60 + now.minute < config.EOD_DUE_MIN:
        day -= timedelta(days=1)
    for _ in range(LOOKBACK_DAYS):
        if is_trading_day(day):
            return day
        day -= timedelta(days=1)
    return None


def mark_reported(session) -> None:
    """Record that *session*'s summary has been delivered."""
    ledger = load_ledger()
    ledger["last_reported_date"] = str(session)
    os.makedirs(os.path.dirname(LEDGER_PATH) or ".", exist_ok=True)
    with open(LEDGER_PATH, "w") as handle:
        json.dump(ledger, handle, indent=2)


def run_reporter() -> bool:
    """Send the newest session that is still unreported. True if nothing is owed."""
    now = notify.ist_now()
    due = last_closed_session(now)
    if due is None:
        print("No recent session - no end-of-day report.")
        return True
    due_str = due.isoformat()

    if not os.path.exists(LEDGER_PATH):
        print("No ledger at %s - no end-of-day report." % LEDGER_PATH)
        return True

    ledger = load_ledger()
    last_reported = str(ledger.get("last_reported_date") or "")
    if last_reported >= due_str:
        print("EOD report for %s already sent (last_reported_date=%s)."
              % (due_str, last_reported))
        return True

    note = ""
    if due != now.date():
        note = "_Sent late: no run landed after the close on %s._" % due_str

    message = summary_message(due_str, ledger=ledger, note=note)
    if not notify.send_telegram(message):
        # Leave last_reported_date untouched so the next run retries instead
        # of dropping the day permanently.
        print("EOD report for %s NOT delivered - will retry on the next run." % due_str)
        return False

    mark_reported(due_str)
    print("EOD report for %s sent and recorded." % due_str)
    return True


if __name__ == "__main__":
    sys.exit(0 if run_reporter() else 1)
