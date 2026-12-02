"""MCX feed + reversal engine (Indian market, rupees).

A direct port of ``FreeLiveFeedScraper`` / ``FreeOIReversalEngine`` from
github.com/deepudil2003/nifty_option_advisor, with the point scale derived
from each contract's 15-minute ATR instead of hard-coded index points.

Per poll, for one MCX contract:

  * the front-month price is read from the MCX continuous series,
  * the price is stored against its 15-minute bucket, and the difference to
    the previous bucket's close gives ``velocity_15m`` in rupees,
  * velocity is turned into call/put OI changes and a PCR proxy exactly as
    the Nifty engine does,
  * BULLISH_REVERSAL fires when velocity >= threshold, put OI builds and
    PCR >= 1.05,
  * BEARISH_REVERSAL fires when velocity <= -threshold, call OI builds and
    PCR <= 0.90,
  * entry is the live price, stop and target come from ATR (1.8x / 2.22 R).

Data quality matters more for a continuous futures series than for an index:

  * the series rolls into the next contract each month, so a velocity many
    times the ATR is treated as a roll, not a move, and is never traded;
  * a poll that lands two or more buckets after the previous one is a
    missing poll, so its velocity is not a clean 15-minute move;
  * a quote that is not streaming is marked stale and never traded.
"""
from __future__ import annotations

import json
import os
import ssl
import time
import urllib.request
from datetime import datetime, timedelta

import config
import notify

SCANNER_URL = "https://scanner.tradingview.com/global/scan"
COLUMNS = ["close", "open", "high", "low", "volume", "change", "ATR",
           "open_interest", "update_mode"]


# --------------------------------------------------------------------------- #
# Time / session helpers
# --------------------------------------------------------------------------- #
def ist_now() -> datetime:
    return notify.ist_now()


FORCE_WINDOW = False
FORCE_EOD = False


def is_trading_day(day) -> bool:
    """MCX trades Monday-Friday, except on an exchange holiday."""
    if day.weekday() >= 5:
        return False
    return day.isoformat() not in config.HOLIDAYS


def in_session(now: datetime | None = None) -> bool:
    """True inside the MCX session (09:00-23:30 IST, Mon-Fri)."""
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


def bucket_stamp(bucket: int) -> str:
    """IST time of a 15-minute bucket, for logs and alerts."""
    return (datetime.utcfromtimestamp(bucket * config.BUCKET_SECONDS)
            + timedelta(hours=5, minutes=30)).strftime("%Y-%m-%d %H:%M")


# --------------------------------------------------------------------------- #
# Bucket store - the previous 15-minute closes
# --------------------------------------------------------------------------- #
class BucketStore:
    """Per-symbol 15-minute closes, persisted so velocity survives between runs.

    The MCX scanner publishes a live price but no intraday history, so each
    poll records the price against its bucket. The next poll reads the two
    most recent buckets and gets velocity without any history API.
    """

    def __init__(self, path: str | None = None) -> None:
        self.path = path or os.getenv("MCX_BUCKET_PATH", str(config.BUCKET_PATH))
        self.data: dict[str, list[dict]] = self._load()

    def _load(self) -> dict:
        try:
            with open(self.path, "r") as handle:
                loaded = json.load(handle)
            if isinstance(loaded, dict):
                return {key: list(rows) for key, rows in loaded.items()
                        if isinstance(rows, list)}
        except Exception:
            pass
        return {}

    def save(self) -> None:
        directory = os.path.dirname(self.path)
        if directory:
            os.makedirs(directory, exist_ok=True)
        with open(self.path, "w") as handle:
            json.dump(self.data, handle, indent=2)

    def add(self, symbol: str, bucket: int, close: float,
            day_volume: float, open_interest: float) -> list[dict]:
        """Record this bucket's close (replacing a repeat poll) and return rows."""
        rows = self.data.setdefault(symbol, [])
        rows[:] = [row for row in rows if int(row.get("b", -1)) != bucket]
        rows.append({"b": bucket, "c": round(float(close), 4),
                     "v": _num(day_volume), "oi": _num(open_interest)})
        rows.sort(key=lambda row: int(row["b"]))
        del rows[:-max(2, config.BUCKET_HISTORY)]
        return rows


# --------------------------------------------------------------------------- #
# Feed
# --------------------------------------------------------------------------- #
class McxFeed:
    """Live MCX front-month quotes for every configured contract."""

    def __init__(self, buckets: BucketStore | None = None) -> None:
        self.ctx = ssl.create_default_context()
        self.ctx.check_hostname = False
        self.ctx.verify_mode = ssl.CERT_NONE
        self.headers = {
            "User-Agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                           "AppleWebKit/537.36 (KHTML, like Gecko) "
                           "Chrome/120.0.0.0 Safari/537.36"),
            "Content-Type": "application/json",
        }
        self.buckets = buckets or BucketStore()

    # -- source ------------------------------------------------------------- #
    def _post(self, tickers: list[str]) -> dict[str, dict]:
        body = json.dumps({
            "symbols": {"tickers": tickers, "query": {"types": []}},
            "columns": COLUMNS,
        }).encode("utf-8")
        request = urllib.request.Request(SCANNER_URL, data=body, headers=self.headers)
        with urllib.request.urlopen(request, context=self.ctx, timeout=20) as response:
            payload = json.loads(response.read().decode("utf-8"))
        quotes = {}
        for row in payload.get("data") or []:
            quotes[str(row.get("s"))] = dict(zip(COLUMNS, row.get("d") or []))
        return quotes

    # -- measurement -------------------------------------------------------- #
    def _measure(self, spec: config.CommoditySpec, quote: dict) -> dict | None:
        close = _num(quote.get("close"))
        if close <= 0:
            return None

        now = ist_now()
        bucket = int(time.time() // config.BUCKET_SECONDS)
        rows = self.buckets.add(spec.symbol, bucket, close,
                                _num(quote.get("volume")),
                                _num(quote.get("open_interest")))

        # Velocity is measured against the previous recorded bucket. A repeat
        # poll in the same bucket is skipped, and a gap of more than
        # MAX_BUCKET_GAP_BUCKETS means a poll was missed, so the move is not a
        # clean 15-minute one.
        previous = None
        for row in reversed(rows[:-1]):
            previous = row
            break
        gap = (bucket - int(previous["b"])) if previous else None
        gap_ok = gap is not None and 1 <= gap <= config.MAX_BUCKET_GAP_BUCKETS

        velocity = None
        volume_ratio = 1.0
        if previous is not None:
            velocity = round(close - float(previous["c"]), 4)
            recent = _num(rows[-1].get("v")) - _num(previous.get("v"))
            earlier = (0.0 if len(rows) < 3 else
                       _num(rows[-2].get("v")) - _num(rows[-3].get("v")))
            if recent > 0 and earlier > 0:
                # One anomalous print must not gate (or un-gate) the signal.
                volume_ratio = max(0.1, min(5.0, recent / earlier))

        atr_day = _num(quote.get("ATR"))
        atr_15 = atr_day * config.DAILY_ATR_TO_15M

        # A roll into the next contract jumps the continuous series. Treat any
        # move many times the ATR as that roll and stand aside for one bucket.
        rollover = bool(velocity is not None and atr_15 > 0
                        and abs(velocity) > config.MAX_VELOCITY_ATR_MULT * atr_15)

        stale = str(quote.get("update_mode") or "") != "streaming"

        return {
            "symbol": spec.symbol,
            "display_name": spec.name,
            "spot": round(close, 4),
            "open": _num(quote.get("open")),
            "high": _num(quote.get("high")),
            "low": _num(quote.get("low")),
            "day_change_pct": _num(quote.get("change")),
            "open_interest": int(_num(quote.get("open_interest"))),
            "velocity_15m": velocity,
            "velocity_gap": gap,
            "gap_ok": gap_ok,
            "atr_day": round(atr_day, 4),
            "atr_15": round(atr_15, 4),
            "volume_ratio": round(volume_ratio, 3),
            "bucket": bucket,
            "bar_time": bucket_stamp(bucket),
            "rollover": rollover,
            "stale": stale,
            "timestamp": now.strftime("%H:%M:%S"),
        }

    # -- public ------------------------------------------------------------- #
    def fetch_one(self, spec: config.CommoditySpec, quotes: dict | None = None) -> dict | None:
        quotes = quotes if quotes is not None else self._post([spec.tv_symbol])
        quote = quotes.get(spec.tv_symbol)
        if not quote:
            return None
        return self._measure(spec, quote)

    def fetch_all(self) -> dict:
        specs = list(config.COMMODITIES.values())
        quotes: dict[str, dict] = {}
        try:
            quotes = self._post([spec.tv_symbol for spec in specs])
        except Exception as exc:
            print("MCX quote request failed: %s" % exc)

        results = {}
        for spec in specs:
            data = self.fetch_one(spec, quotes)
            if not data:
                print("No MCX quote for %s (%s)" % (spec.name, spec.tv_symbol))
                continue
            if data.get("stale"):
                print("%s: quote not streaming - not tradable this pass." % spec.name)
            if data.get("rollover"):
                print("%s: %.2f jump is a contract roll - standing aside."
                      % (spec.name, data["velocity_15m"] or 0.0))
            if data.get("velocity_15m") is None:
                print("%s: first bucket of the session - velocity needs two." % spec.name)
            results[spec.symbol] = data
        self.buckets.save()
        return results


# --------------------------------------------------------------------------- #
# Engine
# --------------------------------------------------------------------------- #
class ReversalEngine:
    """Same rule as the Nifty advisor, scaled to one contract's volatility."""

    def __init__(self, spec: config.CommoditySpec) -> None:
        self.spec = spec

    def thresholds(self, data: dict) -> tuple[float, float, float]:
        """(velocity, stop, target) in quoted rupees for this reading."""
        tick = self.spec.tick or 0.0
        atr_value = _num(data.get("atr_15"))
        velocity = max(config.VELOCITY_ATR_FACTOR * atr_value,
                       self.spec.min_velocity, 3 * tick)
        stop = max(config.STOP_ATR_FACTOR * atr_value,
                   self.spec.min_stop, 6 * tick)
        target = max(config.RISK_REWARD * stop, stop + 6 * tick)
        return tick_round(velocity, tick), tick_round(stop, tick), tick_round(target, tick)

    def evaluate(self, data: dict | None) -> dict | None:
        if not data or data.get("stale") or data.get("rollover"):
            return None

        velocity = data.get("velocity_15m")
        spot = _num(data.get("spot"))
        if velocity is None or spot <= 0 or not data.get("gap_ok"):
            return None
        velocity = _num(velocity)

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
            "point_value": self.spec.point_value,
            "lot_label": self.spec.lot_label,
            "quote_unit": self.spec.quote_unit,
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
    velocity = data.get("velocity_15m")
    near = ""
    if velocity is not None and data.get("atr_15"):
        if abs(_num(velocity)) >= config.VELOCITY_ATR_FACTOR * data["atr_15"] * 0.8:
            near = " near-signal"
    change = " (%+.2f%%)" % _num(data.get("day_change_pct")) if data.get("day_change_pct") else ""
    stale = " STALE" if data.get("stale") else ""
    if data.get("rollover"):
        stale += " ROLL"
    velocity_text = "`--`" if velocity is None else ("`%+g`" % velocity)
    return "- %s: `%s`%s 15m %s%s%s" % (
        notify.esc(spec.name), data["spot"], change, velocity_text, near, stale)
