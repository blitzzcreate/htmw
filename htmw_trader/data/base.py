"""Swappable market-data layer.

Every provider returns plain pandas frames with lower-case columns open/high/low/close/volume:
  daily():    index = datetime.date (one row per regular session, close = 4pm close)
  intraday(): index = tz-aware America/New_York timestamps (bar start), all sessions it has
To add a provider for overnight bars, subclass DataProvider, decorate with @register_provider("name")
and set data.extended_hours_provider: name in config.yaml.
"""
from __future__ import annotations

import datetime as dt
from abc import ABC, abstractmethod

import pandas as pd

_REGISTRY: dict[str, type] = {}
COLS = ["open", "high", "low", "close", "volume"]


def register_provider(name: str):
    def deco(cls):
        _REGISTRY[name] = cls
        return cls
    return deco


class DataProvider(ABC):
    @abstractmethod
    def daily(self, symbols: list[str], start: dt.date | None = None, end: dt.date | None = None,
              days: int = 90) -> dict[str, pd.DataFrame]: ...

    @abstractmethod
    def intraday(self, symbols: list[str], days: int = 5, interval: str = "5m") -> dict[str, pd.DataFrame]: ...

    def quote(self, symbol: str) -> dict:
        """{'bid': float|None, 'ask': float|None, 'last': float|None}"""
        return {"bid": None, "ask": None, "last": None}

    def earnings(self, symbol: str) -> list[dict]:
        """[{'date': date, 'surprise_pct': float|None}] past and upcoming, newest last."""
        return []


class CompositeProvider(DataProvider):
    """Uses `base` for everything, but takes intraday bars from `extended` when configured."""

    def __init__(self, base: DataProvider, extended: DataProvider | None = None):
        self.base, self.extended = base, extended

    def daily(self, *a, **k):
        return self.base.daily(*a, **k)

    def intraday(self, *a, **k):
        return (self.extended or self.base).intraday(*a, **k)

    def quote(self, symbol):
        q = self.extended.quote(symbol) if self.extended else {}
        return q if q.get("bid") is not None else self.base.quote(symbol)

    def earnings(self, symbol):
        return self.base.earnings(symbol)


def make_provider(cfg: dict, **kwargs) -> DataProvider:
    d = cfg.get("data", {})
    base = _REGISTRY[d.get("provider", "yfinance")](**kwargs)
    ext_name = d.get("extended_hours_provider")
    ext = _REGISTRY[ext_name]() if ext_name else None
    return CompositeProvider(base, ext) if ext else base


def normalize(df: pd.DataFrame) -> pd.DataFrame:
    df = df.rename(columns=lambda c: str(c).lower().replace("adj close", "adj_close"))
    df = df[[c for c in COLS if c in df.columns]].dropna(subset=["close"])
    return df.sort_index()
