"""23/5 session model (America/New_York).

Overnight 21:00-04:00, pre-market 04:00-09:30, regular 09:30-16:00, after-hours 16:00-20:00,
closed 20:00-21:00 daily and Friday 20:00 -> Sunday 21:00. A trading day runs 20:00 -> 20:00 and is
labelled by the date of the regular session it contains.
"""
from __future__ import annotations

import datetime as dt
from zoneinfo import ZoneInfo

ET = ZoneInfo("America/New_York")
OVERNIGHT, PREMARKET, REGULAR, AFTERHOURS, CLOSED = "overnight", "premarket", "regular", "afterhours", "closed"
# first overnight session: Sunday Dec 6, 2026 21:00 ET
NIGHT_SESSION_START = dt.datetime(2026, 12, 6, 21, 0, tzinfo=ET)
REGULAR_OPEN = dt.time(9, 30)


def to_et(ts) -> dt.datetime:
    if hasattr(ts, "to_pydatetime"):
        ts = ts.to_pydatetime()
    if ts.tzinfo is None:
        return ts.replace(tzinfo=ET)
    return ts.astimezone(ET)


def now_et() -> dt.datetime:
    return dt.datetime.now(ET)


class Calendar:
    def __init__(self, holidays=(), early_closes=()):
        self.holidays = set(holidays)
        self.early_closes = set(early_closes)

    @classmethod
    def from_config(cls, cfg: dict) -> "Calendar":
        ev = cfg.get("events", {})
        return cls(ev.get("holidays", []), ev.get("early_closes", []))

    # --- trading-day arithmetic -------------------------------------------------
    def is_trading_day(self, d: dt.date) -> bool:
        return d.weekday() < 5 and d not in self.holidays

    def next_trading_day(self, d: dt.date) -> dt.date:
        d += dt.timedelta(days=1)
        while not self.is_trading_day(d):
            d += dt.timedelta(days=1)
        return d

    def prev_trading_day(self, d: dt.date) -> dt.date:
        d -= dt.timedelta(days=1)
        while not self.is_trading_day(d):
            d -= dt.timedelta(days=1)
        return d

    def add_trading_days(self, d: dt.date, n: int) -> dt.date:
        for _ in range(n):
            d = self.next_trading_day(d)
        return d

    def trading_days_between(self, a: dt.date, b: dt.date) -> int:
        """Number of trading days after `a` up to and including `b`."""
        n, d = 0, a
        while d < b:
            d += dt.timedelta(days=1)
            if self.is_trading_day(d):
                n += 1
        return n

    def regular_close(self, d: dt.date) -> dt.time:
        return dt.time(13, 0) if d in self.early_closes else dt.time(16, 0)

    # --- sessions -----------------------------------------------------------------
    def trading_day_of(self, ts) -> dt.date:
        ts = to_et(ts)
        d = ts.date()
        if ts.time() >= dt.time(20, 0):
            d += dt.timedelta(days=1)
        while not self.is_trading_day(d):
            d += dt.timedelta(days=1)
        return d

    def session_of(self, ts) -> str:
        ts = to_et(ts)
        t, d, wd = ts.time(), ts.date(), ts.weekday()
        if dt.time(20) <= t < dt.time(21):
            return CLOSED
        if wd == 5 or (wd == 6 and t < dt.time(21)) or (wd == 4 and t >= dt.time(20)):
            return CLOSED
        if t >= dt.time(21) or t < dt.time(4):
            if ts < NIGHT_SESSION_START:
                return CLOSED
            natural = d + dt.timedelta(days=1) if t >= dt.time(21) else d
            return CLOSED if natural in self.holidays else OVERNIGHT
        if d in self.holidays:
            return CLOSED
        if t < REGULAR_OPEN:
            return PREMARKET
        if t < self.regular_close(d):
            return REGULAR
        return AFTERHOURS

    def next_break(self, ts, horizon_hours: int = 72) -> dt.datetime:
        """First moment at or after `ts` (5-min steps) when the market is closed."""
        t = to_et(ts).replace(second=0, microsecond=0)
        t -= dt.timedelta(minutes=t.minute % 5)
        for _ in range(horizon_hours * 12):
            t += dt.timedelta(minutes=5)
            if self.session_of(t) == CLOSED:
                return t
        return t

    def last_close_day(self, now) -> dt.date:
        """Date of the most recent completed 4pm regular close as seen at `now`."""
        now = to_et(now)
        td = self.trading_day_of(now)
        if self.session_of(now) == AFTERHOURS or (
            now.date() == td and now.time() >= self.regular_close(td)
        ):
            return td
        return self.prev_trading_day(td)

    def regular_open_dt(self, d: dt.date) -> dt.datetime:
        return dt.datetime.combine(d, REGULAR_OPEN, tzinfo=ET)

    def regular_close_dt(self, d: dt.date) -> dt.datetime:
        return dt.datetime.combine(d, self.regular_close(d), tzinfo=ET)


def tag_sessions(df, cal: Calendar):
    """Add `session` and `trading_day` columns to an intraday OHLCV frame indexed by timestamp."""
    df = df.copy()
    df["session"] = [cal.session_of(ts) for ts in df.index]
    df["trading_day"] = [cal.trading_day_of(ts) for ts in df.index]
    return df
