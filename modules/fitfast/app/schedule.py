"""When a download may run: hours of the day, and a start time.

A schedule is ``{"slots", "tz", "after"}``:

- ``slots``: 48 characters, one per half hour from 00:00, "1" where the
  download may run. "" is any time.
- ``tz``: the IANA time zone of the hours: the homelab's, ``TZ_NAME``
  (FITFAST_TZ in homelab.json), whatever the browser is set to.
- ``after``: epoch seconds before which it doesn't start, or None.

Hours are wall-clock ones: 01:00-07:00 stays that across a daylight saving
change.
"""
from __future__ import annotations

import os
import time
from datetime import datetime
from zoneinfo import ZoneInfo

SLOTS = 48
TZ_NAME = os.environ.get("FITFAST_TZ") or "Africa/Casablanca"
MAX_DELAY_MIN = 30 * 24 * 60
_STEP = 900              # every zone's offset is a multiple of 15 min, so slots start on one


def clean(data, old: dict | None = None, now: float | None = None) -> dict | None:
    """A schedule from the API's {slots, tz, delay_minutes}. None when it
    restricts nothing. Without ``delay_minutes``, ``old``'s start time stays.
    Raises ValueError with something to show."""
    if data is None:
        return None
    if not isinstance(data, dict):
        raise ValueError("the schedule isn't valid")
    now = time.time() if now is None else now
    slots = data.get("slots") or ""
    if not isinstance(slots, str) or (slots and (len(slots) != SLOTS or set(slots) - {"0", "1"})):
        raise ValueError("the schedule's hours aren't valid")
    if slots and "1" not in slots:
        raise ValueError("pick at least one half hour for the download to run in")
    if "0" not in slots:
        slots = ""
    tz = str(data.get("tz") or TZ_NAME)
    try:
        ZoneInfo(tz)
    except Exception as e:
        raise ValueError(f"unknown time zone: {tz[:60]}") from e
    delay = data.get("delay_minutes")
    if delay is None:
        after = (old or {}).get("after")
    else:
        if isinstance(delay, bool) or not isinstance(delay, (int, float)) or not 0 <= delay <= MAX_DELAY_MIN:
            raise ValueError("the start delay must be between 0 and 30 days")
        after = now + delay * 60 if delay else None
    if not slots and not after:
        return None
    return {"slots": slots, "tz": tz, "after": after}


def load(data) -> dict | None:
    """A schedule from the saved queue; None if it's damaged."""
    try:
        s = clean({"slots": data.get("slots"), "tz": data.get("tz")},
                  {"after": float(data["after"]) if data.get("after") else None})
    except (AttributeError, TypeError, ValueError):
        return None
    return s


def clock(now: float, tz: str = "") -> datetime:
    return datetime.fromtimestamp(now, ZoneInfo(tz or TZ_NAME))


def label(t: float, now: float, tz: str = "") -> str:
    """"06:00", or "Sat 26 Dec 06:00" on another day. Made here because a
    browser's time zone data can be older than the server's."""
    at = clock(t, tz)
    return at.strftime("%H:%M" if at.date() == clock(now, tz).date() else "%a %-d %b %H:%M")


def is_open(s: dict | None, now: float) -> bool:
    if not s:
        return True
    if s["after"] and now < s["after"]:
        return False
    if not s["slots"]:
        return True
    t = clock(now, s["tz"])
    return s["slots"][t.hour * 2 + t.minute // 30] == "1"


def next_change(s: dict | None, now: float) -> float | None:
    """When it next opens (if closed) or closes (if open). None: never."""
    if not s:
        return None
    was = is_open(s, now)
    if not was and s["after"] and s["after"] > now and is_open(s, s["after"]):
        return s["after"]
    t = max(now, s["after"] or 0) if not was else now
    t = (t // _STEP + 1) * _STEP
    for _ in range(3 * 96):          # three days: past any daylight saving change
        if is_open(s, t) != was:
            return t
        t += _STEP
    return None
