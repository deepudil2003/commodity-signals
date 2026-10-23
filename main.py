import os
import time
import threading
from fastapi import FastAPI
import uvicorn
from intraday_commodity_signals import fetch_and_signal, build_telegram_msg, send_telegram, COMMODITIES

app = FastAPI()

last_run_time = 0
RUN_INTERVAL = 15 * 60 

def run_signals_logic():
    global last_run_time
    print(f"[{time.strftime('%H:%M:%S')}] Starting signal run...")
    try:
        results = []
        for symbol, name in COMMODITIES.items():
            res = fetch_and_signal(symbol, name, "15m")
            if res:
                results.append(res)
            time.sleep(0.5)
        
        if results:
            results.sort(key=lambda x: x["strength"], reverse=True)
            msg = build_telegram_msg(results, "15m")
            send_telegram(msg)
            print("Successfully sent signals to Telegram.")
        else:
            print("Run completed: No signals generated for any commodity.")
    except Exception as e:
        error_msg = f"❌ Bot Error: {str(e)}"
        print(error_msg)
        send_telegram(error_msg) # Tell you on Telegram if it fails!

def scheduler():
    global last_run_time
    # Run once immediately on startup
    run_signals_logic()
    last_run_time = time.time()
    
    while True:
        now = time.time()
        if now - last_run_time >= RUN_INTERVAL:
            try:
                run_signals_logic()
                last_run_time = now
            except Exception as e:
                print(f"Scheduler crash: {e}")
        time.sleep(30)

@app.get("/")
def health_check():
    return {"status": "alive", "last_run": time.ctime(last_run_time)}

@app.get("/trigger")
def manual_trigger():
    threading.Thread(target=run_signals_logic).start()
    return {"message": "Signal run triggered"}

if __name__ == "__main__":
    daemon_thread = threading.Thread(target=scheduler, daemon=True)
    daemon_thread.start()
    port = int(os.environ.get("PORT", 8000))
    uvicorn.run(app, host="0.0.0.0", port=port)
