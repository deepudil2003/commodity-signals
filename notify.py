"""Telegram delivery + IST clock shared by every module.

Ported from the Nifty advisor's ``oi_monitor_github.py``, including the two
behaviours that stop a silent bot:

  * a message over Telegram's 4096-character limit is split instead of being
    rejected outright (which loses the whole alert), and
  * every delivery problem is recorded so the Actions run turns red instead
    of looking like a quiet market.
"""
from __future__ import annotations

import os
from datetime import datetime, timedelta

import requests

import config

TOKEN = os.getenv("TELEGRAM_BOT_TOKEN")
CHAT_ID = os.getenv("TELEGRAM_CHAT_ID")

TELEGRAM_MAX_CHARS = 3800  # headroom under the hard 4096-character limit

FAILURES: list[str] = []


def ist_now() -> datetime:
    """Current time in Asia/Kolkata (UTC+5:30)."""
    return datetime.utcnow() + timedelta(hours=5, minutes=30)


def record_failure(reason: str) -> None:
    """Remember an alert that never reached the operator."""
    FAILURES.append(reason)
    print("ALERT FAILURE: %s" % reason)


def safe_print(text: str) -> None:
    """Print without crashing on consoles that cannot encode the emoji."""
    try:
        print(text)
    except UnicodeEncodeError:
        print(text.encode("ascii", "replace").decode("ascii"))


def split_message(text: str, limit: int = TELEGRAM_MAX_CHARS) -> list[str]:
    """Split *text* into chunks of at most *limit* characters, on line breaks."""
    chunks: list[str] = []
    current = ""
    for line in str(text).split("\n"):
        while len(line) > limit:  # one line longer than a whole message
            if current:
                chunks.append(current)
                current = ""
            chunks.append(line[:limit])
            line = line[limit:]
        candidate = line if not current else current + "\n" + line
        if len(candidate) <= limit:
            current = candidate
        else:
            chunks.append(current)
            current = line
    if current or not chunks:
        chunks.append(current)
    return chunks


def send_telegram(msg: str) -> bool:
    """Send a Markdown message, splitting it when it is too long.

    Returns True only when every part was accepted. A missing token is a
    failure, not a no-op: otherwise the bot looks healthy while sending
    nothing at all.
    """
    if not TOKEN or not CHAT_ID:
        print("Telegram not configured (TELEGRAM_BOT_TOKEN / TELEGRAM_CHAT_ID missing).")
        safe_print(msg)
        record_failure("TELEGRAM_BOT_TOKEN / TELEGRAM_CHAT_ID is not set")
        return False

    url = "https://api.telegram.org/bot%s/sendMessage" % TOKEN
    parts = split_message(msg)
    all_ok = True
    for index, part in enumerate(parts, 1):
        suffix = "" if len(parts) == 1 else " part %d/%d" % (index, len(parts))
        try:
            response = requests.post(
                url,
                data={"chat_id": CHAT_ID, "text": part, "parse_mode": "Markdown",
                      "disable_web_page_preview": True},
                timeout=15,
            )
            if response.status_code != 200:
                # Retry once without Markdown so a formatting quirk can never
                # swallow an alert.
                print("Telegram HTTP %s: %s - retrying plain"
                      % (response.status_code, response.text[:200]))
                response = requests.post(
                    url,
                    data={"chat_id": CHAT_ID,
                          "text": part.replace("`", "").replace("*", "")},
                    timeout=15,
                )
            safe_print("Telegram sent (%s)%s." % (response.status_code, suffix))
            if response.status_code != 200:
                record_failure("Telegram rejected the message: HTTP %s %s"
                               % (response.status_code, response.text[:160]))
                all_ok = False
        except Exception as exc:  # network, DNS, timeout
            print("Telegram alert error: %s" % exc)
            record_failure("Telegram unreachable: %s" % exc)
            all_ok = False
    return all_ok


def esc(value) -> str:
    """Escape Telegram Markdown markers in free text."""
    backslash = chr(92)
    return str(value).replace("*", backslash + "*").replace("[", backslash + "[").replace("]", backslash + "]")


def label(value) -> str:
    """Display-friendly label: underscores become spaces."""
    return str(value).replace("_", " ")


def money(value) -> str:
    """Signed rupee amount: '\u20b9 +4,920.00' / '\u20b9 -1,150.50'."""
    return "%s %s" % (config.CURRENCY, "{:+,.2f}".format(float(value or 0.0)))


def currency(value) -> str:
    """Unsigned rupee amount: '\u20b9 100.00'."""
    return "%s %s" % (config.CURRENCY, "{:,.2f}".format(float(value or 0.0)))
