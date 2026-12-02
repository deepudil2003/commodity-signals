#!/usr/bin/env python3
"""Commodity 15-minute reversal signals + one-lot paper bot.

Entry point used by GitHub Actions, the systemd service and the FastAPI
wrapper in ``main.py``.

Each pass:
  * inside the session (09:00-23:30 IST, Mon-Fri) -> evaluate all five
    commodities, send any NEW reversal signal, run the one-lot paper engine
    and send a heartbeat every 30 minutes;
  * after the close -> send the end-of-day P&L summary once;
  * outside the session -> one proof-of-life message per day plus any EOD
    report that is still owed (so a missed post-close run catches up).

State (last signal per commodity, today's signals, heartbeat time, EOD date)
is persisted in ``data/monitor_state.json`` so short, frequent polls never
re-send the same alert and never re-open the same paper trade.

Testing overrides:
  ONCE=1 / --once          single pass then exit (what CI uses)
  FORCE_WINDOW=1           pretend the session is open
  FORCE_EOD=1              pretend the session has closed
  TEST_MODE=1              send a heartbeat immediately
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time

import config
import notify
import paper_engine
import paper_reporter
import signal_engine
from signal_engine import CommodityFeed, ReversalEngine


STATE_PATH = os.getenv("MONITOR_STATE_PATH", str(config.STATE_PATH))

TEST_MODE = os.getenv("TEST_MODE", "0").strip() in ("1", "true", "yes", "on")
ONCE = os.getenv("ONCE", "0").strip() in ("1", "true", "yes", "on")

signal_engine.FORCE_WINDOW = os.getenv("FORCE_WINDOW", "0").strip() in ("1", "true", "yes", "on")
signal_engine.FORCE_EOD = os.getenv("FORCE_EOD", "0").strip() in ("1", "true", "yes", "on")

_SCRAPER: CommodityFeed | None = None
_ENGINES: dict[str, ReversalEngine] | None = None


# --------------------------------------------------------------------------- #
# State
# --------------------------------------------------------------------------- #
def load_state() -> dict:
    try:
        with open(STATE_PATH, "r") as handle:
            return json.load(handle)
    except Exception:
        return {}


def save_state(state: dict) -> None:
    try:
        os.makedirs(os.path.dirname(STATE_PATH) or ".", exist_ok=True)
        with open(STATE_PATH, "w") as handle:
            json.dump(state, handle, indent=2)
    except Exception as exc:
        print("Could not save state: %s" % exc)


def fresh_state_if_new_day(state: dict, today: str) -> dict:
    if state.get("date") == today:
        return state
    return {
        "date": today,
        "last_signal": {},
        "signals_today": [],
        "last_heartbeat_ts": 0.0,
        "polls_today": 0,
        "eod_date": state.get("eod_date"),
        "offhours_ping_date": state.get("offhours_ping_date"),
    }


def eod_due(state: dict, now) -> bool:
    """True once per session, after the close."""
    if signal_engine.FORCE_EOD:
        return state.get("eod_date") != now.date().isoformat()
    if not signal_engine.is_trading_day(now.date()):
        return False
    if now.hour * 60 + now.minute < config.EOD_DUE_MIN:
        return False
    return state.get("eod_date") != now.date().isoformat()


# --------------------------------------------------------------------------- #
# Runtime
# --------------------------------------------------------------------------- #
def runtime() -> tuple[CommodityFeed, dict[str, ReversalEngine]]:
    global _SCRAPER, _ENGINES
    if _SCRAPER is None:
        _SCRAPER = CommodityFeed()
    if _ENGINES is None:
        _ENGINES = {symbol: ReversalEngine(spec)
                    for symbol, spec in config.COMMODITIES.items()}
    return _SCRAPER, _ENGINES


# --------------------------------------------------------------------------- #
# Messages
# --------------------------------------------------------------------------- #
def signal_message(signal: dict) -> str:
    return (
        "🚨 *%s 15M REVERSAL SIGNAL* 🚨\n\n"
        "Direction: `%s`\n"
        "Entry Price: `%s`\n"
        "Stop Loss: `%s`\n"
        "Target: `%s`\n"
        "Risk/Reward: `%s`\n\n"
        "💡 *Reason:* %s"
    ) % (
        notify.esc(str(signal["display_name"]).upper()),
        notify.esc(notify.label(signal["type"])),
        signal["entry"], signal["sl"], signal["target"], signal["rr"],
        signal["reason"],
    )


def fire_signals(all_data: dict, engines: dict, state: dict) -> list[dict]:
    """Send every NEW signal for this 15-minute bucket and return them."""
    fired = []
    bucket = int(time.time() // (config.BAR_MINUTES * 60))

    for symbol, data in all_data.items():
        engine = engines.get(symbol)
        if engine is None:
            continue
        signal = engine.evaluate(data)
        if not signal:
            continue

        # Deduplicate within the same 15-minute bucket so a poll every few
        # minutes never re-sends the same alert.
        key = "%s_%s_%s" % (signal["type"], symbol, bucket)
        if state.setdefault("last_signal", {}).get(symbol) == key:
            continue
        state["last_signal"][symbol] = key

        notify.send_telegram(signal_message(signal))
        print("SIGNAL FIRED: %s %s @ %s" % (
            signal["type"], signal["display_name"], signal["entry"]))

        fired.append(signal)
        state.setdefault("signals_today", []).append({
            "symbol": symbol,
            "name": signal["display_name"],
            "type": signal["type"],
            "entry": signal["entry"],
            "time": notify.ist_now().strftime("%H:%M"),
        })

    return fired


def maybe_heartbeat(all_data: dict, state: dict, force: bool = False) -> bool:
    now_ts = time.time()
    if not force and now_ts - float(state.get("last_heartbeat_ts") or 0) < config.HEARTBEAT_INTERVAL:
        return False
    state["last_heartbeat_ts"] = now_ts

    lines = [signal_engine.status_line(all_data.get(symbol), spec)
             for symbol, spec in config.COMMODITIES.items()]
    return notify.send_telegram(
        "🟢 *Commodity Monitor Heartbeat*\n"
        "Time: `%s` IST\n%s\nScanning %d contracts on 15m bars." % (
            notify.ist_now().strftime("%H:%M:%S"), chr(10).join(lines),
            len(config.COMMODITIES))
    )


def send_eod(state: dict, now) -> bool:
    day = now.date().isoformat()
    scans = int(state.get("polls_today") or 0)
    note = ""
    if scans == 0:
        # Nothing was evaluated, so the numbers are not evidence the monitor
        # watched the market. Say so and fail the run.
        notify.record_failure(
            "EOD %s: 0 in-session scans - no poll ran during market hours" % day)
        note = "_0 market-hours scans: the schedule did not run today._"

    if not notify.send_telegram(paper_reporter.summary_message(day, note=note)):
        return False
    # Record delivery in the ledger too, so the standalone reporter does not
    # send the same summary again.
    paper_reporter.mark_reported(day)
    print("End-of-day summary sent and recorded.")
    return True


def offhours_ping(all_data: dict, now) -> bool:
    lines = [signal_engine.status_line(all_data.get(symbol), spec)
             for symbol, spec in config.COMMODITIES.items()]
    return notify.send_telegram(
        "🟡 *Commodity monitor alive - market closed*\n"
        "Time: `%s` IST\n%s\nNext signal scan: %02d:%02d IST." % (
            now.strftime("%H:%M:%S"), chr(10).join(lines),
            config.SESSION_OPEN_MIN // 60, config.SESSION_OPEN_MIN % 60)
    )


# --------------------------------------------------------------------------- #
# One poll
# --------------------------------------------------------------------------- #
def run_pass(scraper: CommodityFeed, engines: dict, state: dict) -> bool:
    """One poll. Returns True when state changed and should be saved."""
    all_data = scraper.fetch_all()
    if not all_data:
        message = "No market data returned (Yahoo unreachable) - skipping this pass."
        print(message)
        if signal_engine.in_session():
            notify.record_failure(message)
        return False

    now = notify.ist_now()
    changed = False

    if signal_engine.in_session(now):
        # Only scans inside the session count: "no signals" after zero scans
        # is a broken schedule, not a quiet market.
        state["polls_today"] = int(state.get("polls_today") or 0) + 1
        state["last_poll_ist"] = now.strftime("%H:%M:%S")
        changed = True

        fired = fire_signals(all_data, engines, state)
        changed |= bool(fired)
        paper_engine.run_pass(all_data, fired)

        first_of_day = not state.get("last_heartbeat_ts")
        changed |= maybe_heartbeat(all_data, state, force=first_of_day)

    elif eod_due(state, now):
        if send_eod(state, now):
            state["eod_date"] = now.date().isoformat()
            changed = True

    else:
        today = now.date().isoformat()
        if state.get("offhours_ping_date") != today:
            if offhours_ping(all_data, now):
                state["offhours_ping_date"] = today
                changed = True
        # Catch up on a session whose summary never went out (a run that
        # landed after midnight included).
        paper_reporter.run_reporter()
        print("Market closed (%s IST) - nothing else due this pass."
              % now.strftime("%H:%M"))

    return changed


def run_once() -> bool:
    """One full pass using the persisted state (used by the FastAPI wrapper)."""
    scraper, engines = runtime()
    state = fresh_state_if_new_day(load_state(), notify.ist_now().date().isoformat())
    changed = run_pass(scraper, engines, state)
    if changed:
        save_state(state)
    return changed


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #
def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Commodity 15m reversal signals + one-lot paper bot")
    parser.add_argument("--once", action="store_true", help="run one pass and exit")
    parser.add_argument("--loop", type=int, default=0,
                        help="seconds between passes in continuous mode")
    parser.add_argument("--telegram", action="store_true",
                        help="kept for compatibility; alerts send whenever "
                             "TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID are set")
    parser.add_argument("--interval", default=config.TIMEFRAME,
                        help="ignored: the reversal engine is defined on 15m bars")
    args = parser.parse_args(argv)

    if args.interval != config.TIMEFRAME:
        print("Note: --interval %s ignored; reversal signals use 15m bars."
              % args.interval)

    single_pass = args.once or ONCE or (
        os.getenv("GITHUB_ACTIONS") == "true" and not args.loop)

    scraper, engines = runtime()
    state = fresh_state_if_new_day(load_state(), notify.ist_now().date().isoformat())

    if TEST_MODE:
        all_data = scraper.fetch_all()
        lines = [signal_engine.status_line(all_data.get(symbol), spec)
                 for symbol, spec in config.COMMODITIES.items()]
        notify.send_telegram(
            "🟢 *Commodity Monitor Heartbeat* (Test Mode)\n"
            "Time: `%s` IST\n%s\nStatus: active and scanning 15m bars." % (
                notify.ist_now().strftime("%H:%M:%S"), chr(10).join(lines))
        )

    if single_pass:
        if run_pass(scraper, engines, state):
            save_state(state)
        print("ONCE mode - single pass complete.")
    else:
        while True:
            try:
                if run_pass(scraper, engines, state):
                    save_state(state)
            except Exception as exc:
                print("Pass failed: %s" % exc)
                notify.record_failure("Pass failed: %s" % exc)

            now = notify.ist_now()
            if signal_engine.in_session(now):
                wait = args.loop or config.POLL_INTERVAL
            else:
                until_open = signal_engine.seconds_until_open(now)
                if until_open is None:
                    wait = max(60, min(args.loop or config.POLL_INTERVAL, 900))
                else:
                    wait = min(max(until_open, 1), 300)
            time.sleep(wait)

    if notify.FAILURES:
        print("\n%d alert failure(s) this run:" % len(notify.FAILURES))
        for reason in notify.FAILURES:
            print(" - %s" % reason)
        # A red run on the Actions page: an alert that did not arrive must
        # never look like a successful poll.
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
