"""Optional FastAPI wrapper around the commodity signal bot.

Kept for the Oracle VM deployment: it runs the same pass as the CLI every
15 minutes and exposes a health check plus a manual trigger.
"""
from __future__ import annotations

import os
import threading
import time

import uvicorn
from fastapi import FastAPI

import intraday_commodity_signals as monitor

app = FastAPI(title="Commodity Signals Bot")

RUN_INTERVAL = 15 * 60
last_run_time = 0.0


def run_signals_logic() -> None:
    global last_run_time
    print("[%s] Starting signal run..." % time.strftime("%H:%M:%S"))
    try:
        monitor.run_once()
    except Exception as exc:
        print("Signal run failed: %s" % exc)
    finally:
        last_run_time = time.time()


def scheduler() -> None:
    while True:
        run_signals_logic()
        time.sleep(RUN_INTERVAL)


@app.get("/")
def health_check():
    return {"status": "alive", "last_run": time.ctime(last_run_time)}


@app.get("/trigger")
def manual_trigger():
    threading.Thread(target=run_signals_logic).start()
    return {"message": "Signal run triggered"}


if __name__ == "__main__":
    threading.Thread(target=scheduler, daemon=True).start()
    uvicorn.run(app, host="0.0.0.0", port=int(os.environ.get("PORT", 8000)))
