"""Own-news flags, earnings checks and scheduled-event (flatten) rules."""
from __future__ import annotations

import datetime as dt
import re

from .config import parse_hhmm
from .sessions import PREMARKET, ET, Calendar, to_et


def manual_flag(cfg: dict, symbol: str, day: dt.date) -> str | None:
    for f in cfg.get("news_flags", []):
        if f.get("symbol") == symbol and f["from"] <= day <= f["until"]:
            return f.get("reason") or "manual news flag"
    return None


def recent_earnings(earnings: list[dict], cal: Calendar, last_close_day: dt.date, today: dt.date,
                    lookback: int = 1) -> dict | None:
    """Earnings reported between the reference close (minus lookback) and today."""
    start = last_close_day
    for _ in range(max(lookback - 1, 0)):
        start = cal.prev_trading_day(start)
    for e in reversed(earnings):
        if start <= e["date"] <= today:
            return e
    return None


def next_earnings(earnings: list[dict], today: dt.date) -> dt.date | None:
    future = [e["date"] for e in earnings if e["date"] >= today]
    return min(future) if future else None


def next_earnings_event(earnings: list[dict], today: dt.date) -> dict | None:
    future = sorted((e for e in earnings if e["date"] >= today), key=lambda e: e["date"])
    return future[0] if future else None


def _close_dt(cal: Calendar, d: dt.date) -> dt.datetime:
    return cal.regular_close_dt(d)


def event_windows(cfg: dict, cal: Calendar, today: dt.date, earnings: dict | None = None
                  ) -> list[tuple[str, dt.datetime, dt.datetime]]:
    """(name, flat-by deadline, resume time) for scheduled events from `today` on.
    Between the deadline and the resume time the bot holds nothing and buys nothing."""
    ex = cfg["exits"]
    buf = dt.timedelta(minutes=ex.get("flatten_buffer_minutes", 10))
    before = dt.timedelta(minutes=ex.get("event_pause_before_minutes", 15))
    after = dt.timedelta(minutes=ex.get("event_resume_after_minutes", 15))
    xc = cfg.get("execution", {})
    night_pause = xc.get("htmw_night_fills") and xc.get("night", {}).get("pause_premarket_releases", True)
    out = []

    def add_release(name: str, day: dt.date, t: dt.time, short_pause_ok: bool = False):
        release = dt.datetime.combine(day, t, tzinfo=ET)
        if cal.is_trading_day(day) and cal.regular_open_dt(day) < release < cal.regular_close_dt(day):
            out.append((name, release - before, release + after))           # intraday: short pause
        elif night_pause and short_pause_ok and cal.is_trading_day(day) and cal.session_of(release) == PREMARKET:
            out.append((name, release - before, release + after))           # night trading: short pause
        elif release <= cal.regular_open_dt(day) or not cal.is_trading_day(day):
            prev = cal.prev_trading_day(day)                                    # before the open
            nxt = day if cal.is_trading_day(day) else cal.next_trading_day(day)
            out.append((name, _close_dt(cal, prev) - buf, cal.regular_open_dt(nxt)))
        else:                                                                   # after the close
            out.append((name, _close_dt(cal, day) - buf, cal.regular_open_dt(cal.next_trading_day(day))))

    if ex.get("flatten_before_macro", True):
        pat = re.compile(ex.get("flatten_macro_pattern") or ".", re.I)
        for e in cfg["events"]["macro"]:
            if e["date"] >= today - dt.timedelta(days=1) and pat.search(e["name"]):
                add_release(e["name"], e["date"], parse_hhmm(e.get("time", "08:30")), short_pause_ok=True)
    if ex.get("flatten_before_holidays", True):
        for d in cfg["events"]["holidays"]:
            if d >= today:
                add_release("market holiday", d, dt.time(0, 0))
        for d in cfg["events"]["early_closes"]:
            if d >= today:
                out.append(("early close", _close_dt(cal, d) - buf, cal.regular_open_dt(cal.next_trading_day(d))))
    if earnings and ex.get("flatten_before_earnings", True):
        t = earnings.get("time")
        # unknown time -> assume before the open (the conservative choice)
        add_release("own earnings", earnings["date"], t if isinstance(t, dt.time) and t != dt.time(0, 0) else dt.time(8, 0))
    return sorted(out, key=lambda w: w[1])


NON_MACRO_EVENTS = ("market holiday", "early close", "own earnings")


def flatten_event(cfg: dict, cal: Calendar, now, earnings: dict | None = None):
    """The event window (name, deadline, resume) to be flat for now, if any."""
    now = to_et(now)
    lead = dt.timedelta(minutes=cfg["exits"].get("flatten_lead_minutes", 25))
    for w in event_windows(cfg, cal, now.date(), earnings):
        if w[1] - lead <= now < w[2]:
            return w
    return None


def flatten_reason(cfg: dict, cal: Calendar, now, earnings: dict | None = None) -> str | None:
    """Flatten when within `flatten_lead_minutes` of an event deadline (or already in the pause)."""
    w = flatten_event(cfg, cal, now, earnings)
    return f"{w[0]}: flat by {w[1]:%a %H:%M}, resume {w[2]:%a %H:%M}" if w else None


def entries_blocked(cfg: dict, cal: Calendar, now) -> str | None:
    """No new entries during an event pause, or when a forced flatten is too close to be worth it."""
    now = to_et(now)
    soon = dt.timedelta(minutes=cfg["exits"].get("min_minutes_before_flatten", 60))
    for name, deadline, resume in event_windows(cfg, cal, now.date()):
        if deadline - soon <= now < resume:
            return f"{name}: paused until {resume:%a %H:%M}"
    return None


def entry_blocked_by_earnings(cfg: dict, cal: Calendar, now, earnings: dict | None) -> str | None:
    if not earnings:
        return None
    now = to_et(now)
    soon = dt.timedelta(minutes=cfg["exits"].get("min_minutes_before_flatten", 60))
    for name, deadline, resume in event_windows({**cfg, "events": {"macro": [], "holidays": [], "early_closes": []}},
                                                cal, now.date(), earnings):
        if deadline - soon <= now < resume:
            return f"{name}: flat by {deadline:%a %H:%M}"
    return None
