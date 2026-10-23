import os
import time
import threading
from fastapi import FastAPI
import uvicorn
from intraday_commodity_signals import fetch_and_signal, build_telegram_msg, send_telegram, COMMODITIES

app = FastAPI()

# Global state to track when we last sent signals
last_run_time = 0
RUN_INTERVAL = 15 * 60  # 15 minutes in seconds

def run_signals_logic():
    """The core logic extracted from the original main() loop"""
    print(f"[{time.strftime('%H:%M:%S')}] Fetching data...")
    results = []
    for symbol, name in COMMODITIES.items():
        res = fetch_and_signal(symbol, name, "15m")
        if res:
            results.append(res)
        time.sleep(0.25)
    
    if results:
        results.sort(key=lambda x: x["strength"], reverse=True)
        msg = build_telegram_msg(results, "15m")
        send_telegram(msg)
        print("Telegram signals sent.")
    else:
        print("No data found.")

def scheduler():
    """Background thread that checks every 30 seconds if it's time to run"""
    global last_run_time
    while True:
        now = time.time()
        if now - last_run_time >= RUN_INTERVAL:
            try:
                run_signals_logic()
                last_run_time = now
            except Exception as e:
                print(f"Error in scheduler: {e}")
        time.sleep(30)

@app.get("/")
def health_check():
    """Endpoint for the 'Pinger' to call to keep the app awake"""
    return {"status": "alive", "last_run": time.ctime(last_run_time)}

@app.get("/trigger")
def manual_trigger():
    """Endpoint to manually force a signal run"""
    threading.Thread(target=run_signals_logic).start()
    return {"message": "Signal run triggered in background"}

if __name__ == "__main__":
    daemon_thread = threading.Thread(target=scheduler, daemon=True)
    daemon_thread.start()
    port = int(os.environ.get("PORT", 8000))
    uvicorn.run(app, host="0.0.0.0", port=port)
