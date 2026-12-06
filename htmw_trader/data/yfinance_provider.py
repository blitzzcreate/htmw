from __future__ import annotations

import datetime as dt
import logging

import pandas as pd

from ..sessions import ET
from .base import DataProvider, normalize, register_provider

log = logging.getLogger(__name__)


def _split(raw: pd.DataFrame, symbols: list[str]) -> dict[str, pd.DataFrame]:
    out = {}
    if raw is None or raw.empty:
        return out
    for s in symbols:
        try:
            sub = raw[s] if isinstance(raw.columns, pd.MultiIndex) else raw
        except KeyError:
            continue
        sub = normalize(sub)
        if not sub.empty:
            out[s] = sub
    return out


@register_provider("yfinance")
class YFinanceProvider(DataProvider):
    """Yahoo Finance via yfinance. Has regular + pre/post bars; may not have 23/5 overnight bars."""

    def __init__(self, **_):
        import yfinance as yf
        self.yf = yf

    def daily(self, symbols, start=None, end=None, days=90):
        kw = {"start": start, "end": end + dt.timedelta(days=1) if end else None} if start else {"period": f"{days}d"}
        raw = self.yf.download(symbols, interval="1d", group_by="ticker", auto_adjust=False,
                               progress=False, threads=True, **kw)
        out = _split(raw, symbols)
        for s, df in out.items():
            df.index = pd.to_datetime(df.index).date
        return out

    def intraday(self, symbols, days=5, interval="5m"):
        raw = self.yf.download(symbols, period=f"{days}d", interval=interval, prepost=True,
                               group_by="ticker", auto_adjust=False, progress=False, threads=True)
        out = _split(raw, symbols)
        for s, df in out.items():
            idx = pd.to_datetime(df.index)
            df.index = idx.tz_localize("UTC").tz_convert(ET) if idx.tz is None else idx.tz_convert(ET)
        return out

    def quote(self, symbol):
        try:
            info = self.yf.Ticker(symbol).info
            return {"bid": info.get("bid") or None, "ask": info.get("ask") or None,
                    "last": info.get("regularMarketPrice")}
        except Exception as e:  # noqa: BLE001
            log.warning("quote %s failed: %s", symbol, e)
            return {"bid": None, "ask": None, "last": None}

    def earnings(self, symbol):
        try:
            df = self.yf.Ticker(symbol).get_earnings_dates(limit=12)
        except Exception as e:  # noqa: BLE001
            log.warning("earnings %s failed: %s", symbol, e)
            return []
        if df is None or df.empty:
            return []
        out = []
        for ts, row in df.iterrows():
            ts = pd.Timestamp(ts)
            ts = ts.tz_convert(ET) if ts.tzinfo else ts.tz_localize(ET)
            s = row.get("Surprise(%)")
            out.append({"date": ts.date(), "time": ts.time(),
                        "surprise_pct": None if pd.isna(s) else float(s)})
        return sorted(out, key=lambda e: e["date"])
