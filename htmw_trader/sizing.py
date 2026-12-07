from __future__ import annotations

import math
from dataclasses import dataclass

import pandas as pd


def atr_pct(daily: pd.DataFrame, days: int = 14) -> float | None:
    if daily is None or len(daily) < days + 1:
        return None
    h, l, c = daily["high"], daily["low"], daily["close"]
    tr = pd.concat([h - l, (h - c.shift()).abs(), (l - c.shift()).abs()], axis=1).max(axis=1)
    atr = tr.iloc[-days:].mean()
    return float(atr / c.iloc[-1] * 100)


@dataclass
class Exits:
    target: float
    stop: float
    target_pct: float
    stop_pct: float


def exit_levels(cfg: dict, entry: float, atr: float | None, symbol: str | None = None) -> Exits:
    ex = cfg["exits"]
    stop_pct, target_pct = ex["stop_pct"], ex["target_pct"]
    if atr is not None and atr * ex["atr_stop_mult"] > stop_pct:
        stop_pct = min(atr * ex["atr_stop_mult"], ex["max_stop_pct"])
        target_pct = ex["target_pct_high_vol"]
    override = (ex.get("stop_overrides") or {}).get(symbol)
    if override:
        stop_pct = float(override)
        target_pct = max(target_pct, ex["target_pct_high_vol"] if stop_pct > ex["stop_pct"] else target_pct)
    return Exits(round(entry * (1 + target_pct / 100), 2), round(entry * (1 - stop_pct / 100), 2),
                 round(target_pct, 2), round(stop_pct, 2))


def position_size(cfg: dict, contest: dict, equity: float, cash: float, exposure: float,
                  price: float, target_pct: float, stop_pct: float | None = None,
                  sector_exposure: float = 0.0) -> tuple[int, str]:
    """Return (shares, reason-if-zero). Full position size (before any scale-in split)."""
    sz = cfg["sizing"]
    dollars = equity * sz["pct_equity"]
    if stop_pct and sz.get("risk_per_trade_pct"):
        dollars = min(dollars, equity * sz["risk_per_trade_pct"] / (stop_pct / 100))
    dollars = min(max(dollars, sz["min_usd"]), sz["max_usd"])
    dollars = min(dollars, equity * contest.get("position_limit_pct", 100) / 100)
    room = equity * sz["max_total_exposure_pct"] - exposure
    sector_room = equity * sz.get("max_sector_exposure_pct", 1.0) - sector_exposure
    commission = contest.get("commission", 0.0)
    spendable = cash - commission - equity * sz.get("cash_reserve_pct", 0.0)
    dollars = min(dollars, room, sector_room, spendable)
    if dollars < sz["min_usd"]:
        which = ("sector cap" if dollars == sector_room else "exposure cap" if dollars == room
                 else "cash/reserve")
        return 0, f"{which}: only ${max(dollars, 0):,.0f} available"
    shares = math.floor(dollars / price)
    if shares <= 0:
        return 0, "price too high for size"
    split = cfg["execution"].get("exit_mode", "split") == "split" and cfg["execution"]["exit_split"] not in (0, 1)
    round_trip = commission * (3 if split else 2)
    if shares * price * target_pct / 100 < sz["min_reward_to_commission"] * round_trip:
        return 0, "target profit too small vs commissions"
    return shares, ""
