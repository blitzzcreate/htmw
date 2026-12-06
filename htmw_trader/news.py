"""Own-news flags, earnings checks and scheduled-event (flatten) rules."""
from __future__ import annotations

import datetime as dt

from .config import parse_hhmm
from .sessions import Calendar, to_et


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


def upcoming_events(cfg: dict, cal: Calendar, today: dt.date) -> list[tuple[dt.date, str]]:
    """Scheduled events relevant to the flatten rules: (event date, name)."""
    ex = cfg["exits"]
    ev = []
    if ex.get("flatten_before_macro", True):
        ev += [(e["date"], e["name"]) for e in cfg["events"]["macro"]]
    if ex.get("flatten_before_holidays", True):
        ev += [(d, "market holiday") for d in cfg["events"]["holidays"]]
        ev += [(d, "early close") for d in cfg["events"]["early_closes"]]
    return sorted(e for e in ev if e[0] >= today)


def flatten_reason(cfg: dict, cal: Calendar, now, earnings_date: dt.date | None = None) -> str | None:
    """Should open positions be flattened now? Flat by `flatten_time` on the trading day before an
    event (for early closes: 30 minutes before the early close, same day)."""
    now = to_et(now)
    today = now.date()
    if not cal.is_trading_day(today):
        return None
    ftime = parse_hhmm(cfg["exits"]["flatten_time"])
    nxt = cal.next_trading_day(today)
    for d, name in upcoming_events(cfg, cal, today):
        if name == "early close":
            if d == today and now.time() >= (dt.datetime.combine(d, cal.regular_close(d)) - dt.timedelta(minutes=30)).time():
                return f"early close today"
            continue
        if d == today:
            return f"{name} today"
        # trading day immediately before the event (holidays: the last session before the closure)
        if (d <= nxt) and now.time() >= ftime:
            return f"{name} on {d}"
    if earnings_date and cfg["exits"].get("flatten_before_earnings", True):
        if earnings_date == today:
            return "own earnings today"
        if earnings_date <= nxt and now.time() >= ftime:
            return f"own earnings on {earnings_date}"
    return None


def entries_blocked(cfg: dict, cal: Calendar, now) -> str | None:
    """No new entries on an event day or the trading day before it (we'd have to flatten anyway)."""
    today = to_et(now).date()
    nxt = cal.next_trading_day(today)
    for d, name in upcoming_events(cfg, cal, today):
        if d <= nxt and name != "early close":
            return f"{name} on {d}"
        if d == today and name == "early close":
            return "early close today"
    return None
