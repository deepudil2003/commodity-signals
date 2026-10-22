#!/usr/bin/env python3
import yfinance as yf
import pandas as pd
import numpy as np
from datetime import datetime
import argparse
import os
import time
import requests
from ta.trend import EMAIndicator
from ta.momentum import RSIIndicator

COMMODITIES = {"GC=F": "Gold", "SI=F": "Silver", "CL=F": "Crude Oil", "NG=F": "Natural Gas", "HG=F": "Copper"}
DEFAULT_INTERVAL = "15m"
PERIOD = "5d"
ATR_PERIOD = 10
ATR_MULTIPLIER = 3.0
EMA_FAST = 9
EMA_SLOW = 21
RSI_PERIOD = 14
RSI_BUY_MIN = 48
RSI_SELL_MAX = 52
USE_VWAP_FILTER = True
USE_VOLUME_FILTER = True
VOLUME_LOOKBACK = 20
MIN_REL_VOLUME = 1.1
TELEGRAM_BOT_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "")
TELEGRAM_CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID", "")

def flatten_columns(df):
    if isinstance(df.columns, pd.MultiIndex):
        df = df.copy()
        df.columns = [c[0] if isinstance(c, tuple) else c for c in df.columns]
    return df

def calculate_supertrend(df, period=10, multiplier=3.0):
    high, low, close = df["High"], df["Low"], df["Close"]
    tr = pd.concat([high - low, (high - close.shift(1)).abs(), (low - close.shift(1)).abs()], axis=1).max(axis=1)
    atr = tr.ewm(span=period, adjust=False).mean()
    hl2 = (high + low) / 2
    upper = hl2 + (multiplier * atr)
    lower = hl2 - (multiplier * atr)
    supertrend = pd.Series(index=df.index, dtype=float)
    direction = pd.Series(index=df.index, dtype=int)
    supertrend.iloc[0] = upper.iloc[0]
    direction.iloc[0] = 1
    for i in range(1, len(df)):
        if close.iloc[i] > supertrend.iloc[i - 1]:
            direction.iloc[i] = 1
        elif close.iloc[i] < supertrend.iloc[i - 1]:
            direction.iloc[i] = -1
        else:
            direction.iloc[i] = direction.iloc[i - 1]
        if direction.iloc[i] == 1:
            supertrend.iloc[i] = max(lower.iloc[i], supertrend.iloc[i - 1]) if direction.iloc[i - 1] == 1 else lower.iloc[i]
        else:
            supertrend.iloc[i] = min(upper.iloc[i], supertrend.iloc[i - 1]) if direction.iloc[i - 1] == -1 else upper.iloc[i]
    return supertrend, direction

def calculate_vwap(df):
    typical = (df["High"] + df["Low"] + df["Close"]) / 3
    vol = df["Volume"].replace(0, np.nan)
    return ((typical * vol).cumsum() / vol.cumsum()).ffill()

def generate_signals(df):
    df = flatten_columns(df)
    if len(df) < max(ATR_PERIOD, EMA_SLOW, RSI_PERIOD, VOLUME_LOOKBACK) + 5:
        return None
    close, volume = df["Close"], df["Volume"]
    st, st_dir = calculate_supertrend(df, ATR_PERIOD, ATR_MULTIPLIER)
    ema_fast = EMAIndicator(close, window=EMA_FAST).ema_indicator()
    ema_slow = EMAIndicator(close, window=EMA_SLOW).ema_indicator()
    rsi = RSIIndicator(close, window=RSI_PERIOD).rsi()
    vwap = calculate_vwap(df)
    vol_avg = volume.rolling(VOLUME_LOOKBACK).mean()
    rel_vol = float(volume.iloc[-1] / vol_avg.iloc[-1]) if vol_avg.iloc[-1] > 0 else 0.0
    last_close = float(close.iloc[-1])
    last_dir = int(st_dir.iloc[-1])
    prev_dir = int(st_dir.iloc[-2])
    last_ema_f = float(ema_fast.iloc[-1])
    last_ema_s = float(ema_slow.iloc[-1])
    last_rsi = float(rsi.iloc[-1])
    last_vwap = float(vwap.iloc[-1]) if not pd.isna(vwap.iloc[-1]) else last_close
    bullish_st, bearish_st = last_dir == 1, last_dir == -1
    ema_bull, ema_bear = last_ema_f > last_ema_s, last_ema_f < last_ema_s
    vol_ok = (not USE_VOLUME_FILTER) or (rel_vol >= MIN_REL_VOLUME)
    signal, strength, reasons = "NEUTRAL", 0, []
    if bullish_st and ema_bull and last_rsi >= RSI_BUY_MIN and (not USE_VWAP_FILTER or last_close > last_vwap) and vol_ok:
        signal, strength = "BUY", 3 if prev_dir != -1 else 4
        reasons = ["ST up", "EMA aligned"]
    elif bearish_st and ema_bear and last_rsi <= RSI_SELL_MAX and (not USE_VWAP_FILTER or last_close < last_vwap) and vol_ok:
        signal, strength = "SELL", 3 if prev_dir != 1 else 4
        reasons = ["ST down", "EMA aligned"]
    elif bullish_st and ema_bull:
        signal, strength, reasons = "BUY (weak)", 2, ["partial"]
    elif bearish_st and ema_bear:
        signal, strength, reasons = "SELL (weak)", 2, ["partial"]
    return {
        "price": round(last_close, 4 if last_close < 20 else 2),
        "st_dir": "UP" if last_dir == 1 else "DOWN",
        "ema9": round(last_ema_f, 4 if last_ema_f < 20 else 2),
        "ema21": round(last_ema_s, 4 if last_ema_s < 20 else 2),
        "rsi": round(last_rsi, 1),
        "vwap": round(last_vwap, 4 if last_vwap < 20 else 2),
        "rel_vol": round(rel_vol, 2),
        "signal": signal,
        "strength": strength,
        "reason": " | ".join(reasons),
    }

def get_seconds_until_next_15m():
    now = datetime.now()
    # Calculate minutes since the last 15-minute mark
    minutes_since_last_mark = now.minute % 15
    # Minutes until the next 15-minute mark
    minutes_until_next_mark = 15 - minutes_since_last_mark
    # Total seconds until the next mark, removing current seconds and microseconds
    seconds_until_next_mark = (minutes_until_next_mark * 60) - now.second - (now.microsecond / 1_000_000)
    return seconds_until_next_mark

def send_telegram(text):
    if not TELEGRAM_BOT_TOKEN or not TELEGRAM_CHAT_ID:
        return
    try:
        requests.post(
            f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage",
            json={"chat_id": TELEGRAM_CHAT_ID, "text": text, "parse_mode": "HTML", "disable_web_page_preview": True},
            timeout=10,
        )
    except Exception as e:
        print("Telegram error:", e)

def fetch_and_signal(symbol, name, interval):
    try:
        data = yf.download(symbol, period=PERIOD, interval=interval, progress=False, auto_adjust=True)
        if data.empty or len(data) < 30:
            return None
        result = generate_signals(data)
        if result:
            result["symbol"] = symbol
            result["name"] = name
        return result
    except Exception as e:
        print("Error", symbol, e)
        return None

def build_telegram_msg(results, interval):
    now = datetime.now().strftime("%d-%b %H:%M IST")
    lines = [f"<b>Commodity Signals ({interval})</b>  {now}", ""]
    for r in results:
        tag = "BUY" if "BUY" in r["signal"] else ("SELL" if "SELL" in r["signal"] else "FLAT")
        lines.append(f"{tag} <b>{r['name']}</b> {r['price']} -> <b>{r['signal']}</b> (str {r['strength']})")
    lines.append("")
    lines.append(f"<i>{interval} | Not financial advice</i>")
    return "\n".join(lines)

def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--loop", type=int, default=0, help="Sleep interval in seconds. If 0, defaults to 15m smart-sync alignment.")
    parser.add_argument("--telegram", action="store_true")
    parser.add_argument("--interval", default=DEFAULT_INTERVAL, choices=["5m", "15m", "30m"])
    args = parser.parse_args()
    while True:
        print(f"[{datetime.now().strftime('%H:%M:%S')}] Fetching {args.interval} data...")
        results = []
        for symbol, name in COMMODITIES.items():
            res = fetch_and_signal(symbol, name, args.interval)
            if res:
                results.append(res)
            time.sleep(0.25)
        if results:
            results.sort(key=lambda x: x["strength"], reverse=True)
            for r in results:
                print(r["name"], r["price"], r["signal"], "str", r["strength"])
            if args.telegram or (TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID):
                send_telegram(build_telegram_msg(results, args.interval))
                print("Telegram sent.")
        else:
            print("No data.")

    if args.loop > 0:
        print(f"Sleeping for {args.loop} seconds...")
        time.sleep(args.loop)
    else:
        # If running in a non-looping environment (like GitHub Actions),
        # we should exit after one execution instead of waiting for the next 15m mark.
# GitHub Action Trigger - ensuring scheduler is active
if os.environ.get("GITHUB_ACTIONS") == "true":
    return
        wait_time = get_seconds_until_next_15m()
        print(f"Smart-sync: Waiting {round(wait_time, 2)} seconds until next 15m mark...")
        time.sleep(wait_time)

if __name__ == "__main__":
    main()
