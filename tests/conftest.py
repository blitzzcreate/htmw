import datetime as dt

import numpy as np
import pandas as pd
import pytest

from htmw_trader.config import load_config, reference_symbols
from htmw_trader.sessions import ET, Calendar


@pytest.fixture
def cfg():
    c = load_config()
    c["execution"]["htmw_night_fills"] = False   # tests use regular hours unless they turn night trading on
    for k in c["contests"]:                      # base settings; tests of the contest overrides add them back
        k.pop("overrides", None)
    return c


@pytest.fixture
def cal(cfg):
    return Calendar.from_config(cfg)


def make_daily(cal, end: dt.date, n=60, price=100.0, seed=0, vol=5_000_000):
    rng = np.random.default_rng(seed)
    days, d = [], end
    while len(days) < n:
        if cal.is_trading_day(d):
            days.append(d)
        d -= dt.timedelta(days=1)
    days.reverse()
    closes = price * np.cumprod(1 + rng.normal(0, 0.01, n))
    df = pd.DataFrame({"open": closes, "high": closes * 1.01, "low": closes * 0.99, "close": closes,
                       "volume": vol}, index=days)
    return df


def make_intraday(day: dt.date, prev_close: float, path: list[float], start="09:30", vol=50_000):
    """5-minute regular-session bars following `path` of closes (as fractions of prev_close)."""
    t0 = dt.datetime.combine(day, dt.time.fromisoformat(start), tzinfo=ET)
    rows, idx = [], []
    prev = path[0]
    for i, f in enumerate(path):
        c = prev_close * f
        o = prev_close * prev
        rows.append({"open": o, "high": max(o, c) * 1.001, "low": min(o, c) * 0.999, "close": c, "volume": vol})
        idx.append(t0 + dt.timedelta(minutes=5 * i))
        prev = f
    return pd.DataFrame(rows, index=pd.DatetimeIndex(idx))


@pytest.fixture
def market(cfg, cal):
    """A Tuesday where NVDA dips 4% with SMH -2.5% and then forms a higher low; everything else flat."""
    day = dt.date(2026, 12, 15)
    prev = cal.prev_trading_day(day)
    daily, intra = {}, {}
    syms = list(cfg["universe"]["symbols"]) + reference_symbols(cfg)
    for i, s in enumerate(sorted(set(syms))):
        df = make_daily(cal, prev, seed=i)
        daily[s] = df
        pc = float(df["close"].iloc[-1])
        intra[s] = make_intraday(day, pc, [1.0] * 24)
    pc = float(daily["NVDA"]["close"].iloc[-1])
    # gap down 3%, slide to -4.5% by 10:00, then higher lows and a bounce to -3.6%
    path = [0.97, 0.965, 0.96, 0.955, 0.958, 0.956, 0.958, 0.962, 0.964, 0.965, 0.966, 0.964]
    intra["NVDA"] = make_intraday(day, pc, path)
    smh_pc = float(daily["SMH"]["close"].iloc[-1])
    intra["SMH"] = make_intraday(day, smh_pc, [0.975] * 12)
    return day, daily, intra
