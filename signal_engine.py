"""Commodity feed + reversal engine.

A direct port of ``FreeLiveFeedScraper`` / ``FreeOIReversalEngine`` from
github.com/deepudil2003/nifty_option_advisor, with the point scale derived
from each contract's 15-minute ATR instead of hard-coded index points.

Per poll, for one contract:

  * last two 15-minute closes give ``velocity_15m`` in price points,
  * velocity is turned into call/put OI changes and a PCR proxy exactly as
    the Nifty engine does,
  * BULLISH_REVERSAL fires when velocity >= threshold, put OI builds and
    PCR >= 1.05,
  * BEARISH_REVERSAL fires when velocity <= -threshold, call OI builds and
    PCR <= 0.90,
  * entry is the live price, stop and target come from ATR (1.8x / 2.22 R).

Data quality matters more for futures than for indices: Yahoo keeps serving
the previous session's bars when the market is shut, and trading those bars
is what once booked phantom trades in the Nifty repo. Every reading carries
its bar age, and anything older than ``MAX_BAR_AGE_SECONDS`` is marked stale
and never traded.
"""
from __future__ import annotations

import json
import ssl
import time
import urllib.parse
import urllib.request
from datetime import datetime, timedelta

import config
import notify


# --------------------------------------------------------------------------- #
# Time / session helpers
# --------------------------------------------------------------------------- #
def ist_now() -> datetime:
    return notify.ist_now()


FORCE_WINDOW = False
FORCE_EOD = False


def is_trading_day(day) -> bool:
    """Futures trade Monday-Friday; weekends have no session."""
    return day.weekday() < 5


def in_session(now: datetime | None = None) -> bool:
    """True inside the commodity session (09:00-23:30 IST, Mon-Fri)."""
    if FORCE_WINDOW:
        return True
    now = now or ist_now()
    if not is_trading_day(now.date()):
        return False
    minutes = now.hour * 60 + now.minute
    return config.SESSION_OPEN_MIN <= minutes <= config.SESSION_CLOSE_MIN


def seconds_until_open(now: datetime | None = None) -> int | None:
    """Seconds until the session opens, or None when today's session is over."""
    now = now or ist_now()
    if not is_trading_day(now.date()):
        return None
    if now.hour * 60 + now.minute > config.SESSION_CLOSE_MIN:
        return None
    open_at = now.replace(hour=config.SESSION_OPEN_MIN // 60,
                          minute=config.SESSION_OPEN_MIN % 60,
                          second=0, microsecond=0)
    if now >= open_at:
        return 0
    return int((open_at - now).total_seconds())


# --------------------------------------------------------------------------- #
# Maths helpers
# --------------------------------------------------------------------------- #
def tick_round(value: float, tick: float) -> float:
    """Round a price distance to the contract's tick size."""
    if not tick:
        return round(float(value), 6)
    return round(round(float(value) / tick) * tick, 8)


def atr(bars: list[dict], period: int = config.ATR_PERIOD) -> float:
    """Wilder ATR over the supplied bars."""
    if len(bars) < 2:
        return 0.0
    true_ranges = []
    for index in range(1, len(bars)):
        high = bars[index]["h"]
        low = bars[index]["l"]
        prev_close = bars[index - 1]["c"]
        true_ranges.append(max(high - low, abs(high - prev_close), abs(low - prev_close)))
    if not true_ranges:
        return 0.0
    value = true_ranges[0]
    for tr in true_ranges[1:]:
        value = (value * (period - 1) + tr) / period
    return value


def _num(value, default: float = 0.0) -> float:
    try:
        if value is None:
            return default
        number = float(value)
        if number != number:  # NaN
            return default
        return number
    except (TypeError, ValueError):
        return default


# --------------------------------------------------------------------------- #
# Feed
# --------------------------------------------------------------------------- #
class CommodityFeed:
    """Yahoo 15-minute bars, direct chart API first, yfinance as fallback."""

    def __init__(self) -> None:
        self.ctx = ssl.create_default_context()
        self.ctx.check_hostname = False
        self.ctx.verify_mode = ssl.CERT_NONE
        self.headers = {
            "User-Agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                           "AppleWebKit/537.36 (KHTML, like Gecko) "
                           "Chrome/120.0.0.0 Safari/537.36")
        }

    def _measure(self, bars: list[dict], spot=None, prev_close=None,
                 bar_unix=None) -> dict | None:
        if not bars:
            return None

        # Yahoo appends a filler bar that repeats the previous close. Left in
        # place it makes velocity_15m exactly 0 and suppresses every signal.
        while len(bars) >= 2 and bars[-1]["c"] == bars[-2]["c"]:
            bars.pop()

        if len(bars) < max(config.ATR_PERIOD, 5):
            return None

        last = bars[-1]
        velocity = round(last["c"] - bars[-2]["c"], 8)

        volume_recent = _num(last.get("v"))
        volume_prev = _num(bars[-2].get("v"))
        if volume_recent > 0 and volume_prev > 0:
            volume_ratio = volume_recent / volume_prev
        else:
            volume_ratio = 1.0
        # One anomalous volume print must not gate (or un-gate) the signal.
        volume_ratio = max(0.1, min(5.0, volume_ratio))

        bar_unix = bar_unix or last.get("t") or time.time()
        age = max(0.0, time.time() - float(bar_unix))

        return {
            "spot": round(_num(spot or last["c"]), 6),
            "prev_close": round(_num(prev_close), 6) if prev_close else None,
            "velocity_15m": velocity,
            "atr_15": round(atr(bars), 8),
            "volume_ratio": round(volume_ratio, 3),
            "bar_time": datetime.utcfromtimestamp(float(bar_unix) + 19800).strftime("%Y-%m-%d %H:%M:%S"),
            "age_seconds": int(age),
            "stale": age > config.MAX_BAR_AGE_SECONDS,
            "timestamp": ist_now().strftime("%H:%M:%S"),
        }

    @staticmethod
    def _bars_from_yahoo(quote: dict, stamps: list) -> list[dict]:
        bars = []
        length = len(stamps)
        for index in range(length):
            close = quote["close"][index] if index < len(quote.get("close") or []) else None
            if close is None:
                continue
            bars.append({
                "t": stamps[index],
                "h": _num(quote["high"][index], close) if index < len(quote.get("high") or []) else close,
                "l": _num(quote["low"][index], close) if index < len(quote.get("low") or []) else close,
                "c": float(close),
                "v": _num(quote["volume"][index]) if index < len(quote.get("volume") or []) else 0.0,
            })
        return bars

    def _fetch_direct(self, domain: str, ticker: str) -> dict | None:
        quoted = urllib.parse.quote(ticker, safe="")
        url = ("https://%s/v8/finance/chart/%s?range=5d&interval=15m&includePrePost=false"
               % (domain, quoted))
        request = urllib.request.Request(url, headers=self.headers)
        with urllib.request.urlopen(request, context=self.ctx, timeout=15) as response:
            payload = json.loads(response.read().decode("utf-8"))

        result = payload["chart"]["result"][0]
        meta = result.get("meta", {})
        quote = result["indicators"]["quote"][0]
        stamps = result.get("timestamp") or []
        bars = self._bars_from_yahoo(quote, stamps)

        return self._measure(
            bars,
            spot=meta.get("regularMarketPrice") or (bars[-1]["c"] if bars else None),
            prev_close=meta.get("chartPreviousClose") or meta.get("previousClose"),
            bar_unix=meta.get("regularMarketTime"),
        )

    def _fetch_yfinance(self, ticker: str) -> dict | None:
        try:
            import yfinance as yf
        except Exception as exc:
            print("yfinance fallback unavailable for %s: %s" % (ticker, exc))
            return None
        try:
            frame = yf.download(ticker, period="5d", interval="15m",
                                progress=False, auto_adjust=False)
            if frame is None or frame.empty or len(frame) < config.ATR_PERIOD:
                return None
            if getattr(frame.columns, "nlevels", 1) > 1:
                frame.columns = [column[0] for column in frame.columns]
            bars = []
            for stamp, row in frame.iterrows():
                close = row.get("Close")
                if close is None or close != close:  # NaN
                    continue
                bars.append({
                    "t": int(stamp.timestamp()),
                    "h": _num(row.get("High"), close),
                    "l": _num(row.get("Low"), close),
                    "c": float(close),
                    "v": _num(row.get("Volume")),
                })
            return self._measure(bars)
        except Exception as exc:
            print("yfinance fallback failed for %s: %s" % (ticker, exc))
            return None

    def fetch_one(self, spec: config.CommoditySpec) -> dict | None:
        data = None
        for domain in ("query1.finance.yahoo.com", "query2.finance.yahoo.com"):
            try:
                data = self._fetch_direct(domain, spec.symbol)
                if data:
                    break
            except Exception:
                continue
        if not data:
            data = self._fetch_yfinance(spec.symbol)
        if data:
            data["symbol"] = spec.symbol
            data["display_name"] = spec.name
            data["lot_size"] = spec.lot_size
            data["tick"] = spec.tick
        return data

    def fetch_all(self) -> dict:
        results = {}
        for spec in config.COMMODITIES.values():
            data = self.fetch_one(spec)
            if data and data.get("stale"):
                print("%s: stale 15m bar (%ss old) - not tradable this pass."
                      % (spec.name, data["age_seconds"]))
            if data:
                results[spec.symbol] = data
            else:
                print("No data for %s (%s)" % (spec.name, spec.symbol))
        return results


# --------------------------------------------------------------------------- #
# Engine
# --------------------------------------------------------------------------- #
class ReversalEngine:
    """Same rule as the Nifty advisor, scaled to one contract's volatility."""

    def __init__(self, spec: config.CommoditySpec) -> None:
        self.spec = spec

    def thresholds(self, data: dict) -> tuple[float, float, float]:
        """(velocity, stop, target) in price points for this reading."""
        tick = self.spec.tick or 0.0
        atr_value = _num(data.get("atr_15"))
        velocity = max(config.VELOCITY_ATR_FACTOR * atr_value,
                       self.spec.min_velocity, 3 * tick)
        stop = max(config.STOP_ATR_FACTOR * atr_value,
                   self.spec.min_stop, 6 * tick)
        target = max(config.RISK_REWARD * stop, stop + 6 * tick)
        return tick_round(velocity, tick), tick_round(stop, tick), tick_round(target, tick)

    def evaluate(self, data: dict | None) -> dict | None:
        if not data or data.get("stale"):
            return None

        spot = _num(data.get("spot"))
        velocity = _num(data.get("velocity_15m"))
        if spot <= 0:
            return None

        velocity_threshold, stop_points, target_points = self.thresholds(data)
        if velocity_threshold <= 0 or stop_points <= 0:
            return None

        volume_ratio = _num(data.get("volume_ratio"), 1.0)

        call_oi_change = int(-velocity * config.CALL_OI_UNITS * volume_ratio)
        put_oi_change = int(velocity * config.PUT_OI_UNITS * volume_ratio)
        oi_threshold = int(max(config.OI_THRESHOLD_FLOOR,
                               config.OI_PER_POINT * velocity_threshold))
        pcr = round(max(0.4, min(1.8, 1.0 + velocity / (config.PCR_DIVISOR_FACTOR * velocity_threshold))), 2)

        base = {
            "symbol": data.get("symbol", self.spec.symbol),
            "display_name": data.get("display_name", self.spec.name),
            "lot_size": self.spec.lot_size,
            "velocity_15m": velocity,
            "velocity_threshold": velocity_threshold,
            "atr_15": _num(data.get("atr_15")),
            "pcr": pcr,
            "volume_ratio": volume_ratio,
            "bar_time": data.get("bar_time"),
        }

        if velocity >= velocity_threshold and put_oi_change > oi_threshold and pcr >= config.PCR_BULL_MIN:
            return dict(
                base,
                type="BULLISH_REVERSAL (15m)",
                entry=spot,
                sl=tick_round(spot - stop_points, self.spec.tick),
                target=tick_round(spot + target_points, self.spec.tick),
                rr=round(target_points / stop_points, 2),
                stop_points=stop_points,
                target_points=target_points,
                reason=("Strong +%g pts 15m move | Put OI +%s | PCR: %s"
                        % (velocity, "{:,}".format(put_oi_change), pcr)),
            )

        if velocity <= -velocity_threshold and call_oi_change > oi_threshold and pcr <= config.PCR_BEAR_MAX:
            return dict(
                base,
                type="BEARISH_REVERSAL (15m)",
                entry=spot,
                sl=tick_round(spot + stop_points, self.spec.tick),
                target=tick_round(spot - target_points, self.spec.tick),
                rr=round(target_points / stop_points, 2),
                stop_points=stop_points,
                target_points=target_points,
                reason=("Sharp %g pts 15m drop | Call OI +%s | PCR: %s"
                        % (velocity, "{:,}".format(call_oi_change), pcr)),
            )

        return None


def status_line(data: dict | None, spec: config.CommoditySpec) -> str:
    """One line of market state, used by the heartbeat."""
    if not data:
        return "- %s: `no data`" % notify.esc(spec.name)
    velocity = _num(data.get("velocity_15m"))
    near = ""
    if data.get("atr_15"):
        if abs(velocity) >= config.VELOCITY_ATR_FACTOR * data["atr_15"] * 0.8:
            near = " near-signal"
    change = ""
    if data.get("prev_close"):
        pct = (data["spot"] - data["prev_close"]) / data["prev_close"] * 100.0
        change = " (%+.2f%%)" % pct
    stale = " STALE" if data.get("stale") else ""
    return "- %s: `%s`%s 15m `%+g`%s%s" % (
        notify.esc(spec.name), data["spot"], change, velocity, near, stale)
