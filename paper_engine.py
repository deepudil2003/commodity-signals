"""One-lot paper trading ledger for the MCX reversal signals (rupees).

Port of ``paper180_engine.py`` from the Nifty advisor:

  * every alert that fires opens ONE lot at the live price,
  * an instrument can hold only one open trade at a time,
  * the position is marked to market on every pass and closed when price
    touches its stop or target,
  * realised P&L = price points moved x point_value (rupees per point for
    one MCX lot), accumulated into ``meta.net_pnl`` so the end-of-day report
    has a running total.

The ledger lives in ``data/mcx_paper_ledger.json`` and is committed
back to the repository by the workflow, so it survives between runs.
"""
from __future__ import annotations

import json
import os
from typing import Iterable

import config
import notify

LEDGER_PATH = os.getenv("COMMODITY_LEDGER", str(config.LEDGER_PATH))


# --------------------------------------------------------------------------- #
# Ledger persistence
# --------------------------------------------------------------------------- #
def _fresh_ledger() -> dict:
    return {
        "meta": {
            "start_date": notify.ist_now().date().isoformat(),
            "total_trades": 0,
            "net_pnl": 0.0,
            "unrealized_pnl": 0.0,
            "last_signal_keys": {},
        },
        "positions": [],
        "daily_history": [],
    }


def load_ledger() -> dict:
    if not os.path.exists(LEDGER_PATH):
        return _fresh_ledger()
    try:
        with open(LEDGER_PATH, "r") as handle:
            ledger = json.load(handle)
    except Exception as exc:
        print("Could not read ledger (%s) - starting a fresh one." % exc)
        return _fresh_ledger()
    ledger.setdefault("meta", {})
    ledger["meta"].setdefault("total_trades", 0)
    ledger["meta"].setdefault("net_pnl", 0.0)
    ledger["meta"].setdefault("unrealized_pnl", 0.0)
    ledger["meta"].setdefault("last_signal_keys", {})
    ledger.setdefault("positions", [])
    ledger.setdefault("daily_history", [])
    return ledger


def save_ledger(ledger: dict) -> None:
    os.makedirs(os.path.dirname(LEDGER_PATH) or ".", exist_ok=True)
    with open(LEDGER_PATH, "w") as handle:
        json.dump(ledger, handle, indent=2)


# --------------------------------------------------------------------------- #
# Messages
# --------------------------------------------------------------------------- #
def _entry_message(pos: dict) -> str:
    return (
        "\U0001f916 *PAPER MCX AUTO-TRADE ENTERED* \U0001f916\n\n"
        "Commodity: `%s` (MCX)\n"
        "Direction: `%s`\n"
        "Entry Price: `%s`\n"
        "Stop Loss: `%s`\n"
        "Target: `%s`\n"
        "Lot: `1 (%s)`\n"
        "Point Value: `%s`\n\n"
        "\U0001f4a1 One lot, paper-managed 100%% on Cloud via GitHub Actions."
    ) % (
        notify.esc(pos["name"]), notify.esc(notify.label(pos["type"])),
        pos["entry"], pos["sl"], pos["target"],
        notify.esc(pos.get("lot_label", "")), notify.currency(pos.get("point_value")),
    )


def _exit_message(pos: dict) -> str:
    return (
        "\U0001f4e2 *PAPER MCX TRADE CLOSED* \U0001f4e2\n\n"
        "Commodity: `%s`\n"
        "Type: `%s`\n"
        "Exit Price: `%s`\n"
        "P&L: `%s`\n"
        "Status: `%s`"
    ) % (
        notify.esc(pos["name"]), notify.esc(notify.label(pos["type"])),
        pos["exit_price"], notify.money(pos["pnl"]), notify.esc(notify.label(pos["status"])),
    )


# --------------------------------------------------------------------------- #
# Pass
# --------------------------------------------------------------------------- #
def manage_open_positions(ledger: dict, all_data: dict) -> float:
    """Mark every open trade to market; close the ones that hit stop/target.

    Returns the unrealised P&L of positions still open at the end.
    """
    unrealized = 0.0

    for pos in ledger["positions"]:
        if pos.get("status") != "OPEN":
            continue

        data = all_data.get(pos["symbol"])
        # No data (or a stale bar) means no trustworthy price: keep the last
        # mark instead of closing a trade on yesterday's print.
        if not data or data.get("stale"):
            unrealized += float(pos.get("pnl") or 0.0)
            continue

        spot = float(data["spot"])
        point_value = float(pos.get("point_value") or pos.get("lot_size") or 1)
        is_long = str(pos.get("type", "")).startswith("BULLISH")

        if is_long:
            points = spot - pos["entry"]
            if spot <= pos["sl"]:
                status = "CLOSED_SL"
            elif spot >= pos["target"]:
                status = "CLOSED_TARGET"
            else:
                status = None
        else:
            points = pos["entry"] - spot
            if spot >= pos["sl"]:
                status = "CLOSED_SL"
            elif spot <= pos["target"]:
                status = "CLOSED_TARGET"
            else:
                status = None

        pos["current_price"] = spot
        pos["pnl"] = round(points * point_value, 2)

        if status is None:
            unrealized += pos["pnl"]
            continue

        pos["status"] = status
        pos["exit_price"] = spot
        pos["exit_time"] = notify.ist_now().strftime("%Y-%m-%d %H:%M:%S")
        ledger["meta"]["net_pnl"] = round(
            float(ledger["meta"].get("net_pnl") or 0.0) + pos["pnl"], 2)
        notify.send_telegram(_exit_message(pos))
        print("CLOSED %s %s @ %s -> %s" % (pos["name"], pos["status"], spot,
                                           notify.money(pos["pnl"])))

    return unrealized


def open_new_positions(ledger: dict, signals: Iterable[dict],
                       already_open: set) -> list[dict]:
    """Open one lot per newly fired signal, at most one trade per instrument."""
    opened = []
    taken = set(already_open)

    for signal in signals or []:
        symbol = signal["symbol"]
        if symbol in taken:
            continue

        spec = config.COMMODITIES.get(symbol)
        point_value = float(signal.get("point_value") or (spec.point_value if spec else 1))
        lot_label = signal.get("lot_label") or (spec.lot_label if spec else "1 lot")
        position = {
            "id": len(ledger["positions"]) + 1,
            "timestamp": notify.ist_now().strftime("%Y-%m-%d %H:%M:%S"),
            "symbol": symbol,
            "name": signal.get("display_name") or (spec.name if spec else symbol),
            "type": signal["type"],
            "entry": round(float(signal["entry"]), 6),
            "sl": signal["sl"],
            "target": signal["target"],
            "lots": 1,
            "point_value": point_value,
            "lot_label": lot_label,
            "status": "OPEN",
            "pnl": 0.0,
            "current_price": round(float(signal["entry"]), 6),
        }
        ledger["positions"].append(position)
        ledger["meta"]["total_trades"] = int(ledger["meta"].get("total_trades") or 0) + 1
        taken.add(symbol)
        opened.append(position)
        notify.send_telegram(_entry_message(position))
        print("OPENED %s %s @ %s (SL %s / TGT %s)" % (
            position["name"], position["type"], position["entry"],
            position["sl"], position["target"]))

    return opened


def run_pass(all_data: dict, signals: Iterable[dict]) -> bool:
    """One manage-then-open cycle. Returns True when a trade was opened."""
    ledger = load_ledger()
    open_at_start = {pos["symbol"] for pos in ledger["positions"]
                     if pos.get("status") == "OPEN"}

    unrealized = manage_open_positions(ledger, all_data)
    opened = open_new_positions(ledger, signals, open_at_start)
    ledger["meta"]["unrealized_pnl"] = round(unrealized, 2)
    save_ledger(ledger)
    return bool(opened)
