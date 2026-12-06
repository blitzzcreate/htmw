from __future__ import annotations

import datetime as dt
from pathlib import Path

import pandas as pd

from ..sessions import ET
from .base import DataProvider, normalize, register_provider


@register_provider("csv")
class CSVProvider(DataProvider):
    """Offline data: <dir>/<SYM>.csv (daily: date,open,high,low,close,volume) and
    <dir>/<SYM>_<interval>.csv (intraday: timestamp,...). Optional earnings.csv (symbol,date,surprise_pct)."""

    def __init__(self, data_dir: str | Path = "data", **_):
        self.dir = Path(data_dir)

    def daily(self, symbols, start=None, end=None, days=90):
        out = {}
        for s in symbols:
            p = self.dir / f"{s}.csv"
            if not p.exists():
                continue
            df = normalize(pd.read_csv(p, index_col=0, parse_dates=True))
            df.index = pd.to_datetime(df.index).date
            if start:
                df = df[df.index >= start]
            if end:
                df = df[df.index <= end]
            out[s] = df
        return out

    def intraday(self, symbols, days=5, interval="5m"):
        out = {}
        for s in symbols:
            p = self.dir / f"{s}_{interval}.csv"
            if not p.exists():
                continue
            df = normalize(pd.read_csv(p, index_col=0))
            idx = pd.to_datetime(df.index, utc=True)
            df.index = idx.tz_convert(ET)
            out[s] = df
        return out

    def earnings(self, symbol):
        p = self.dir / "earnings.csv"
        if not p.exists():
            return []
        df = pd.read_csv(p)
        df = df[df["symbol"] == symbol]
        return [{"date": dt.date.fromisoformat(str(r.date)),
                 "surprise_pct": None if pd.isna(r.surprise_pct) else float(r.surprise_pct)}
                for r in df.itertuples()]
