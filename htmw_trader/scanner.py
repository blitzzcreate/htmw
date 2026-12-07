"""Scanner: rank dip candidates and build trade plans."""
from __future__ import annotations

import datetime as dt
from dataclasses import dataclass

from .config import reference_symbols, scale_in_enabled
from .sessions import Calendar, to_et
from .signals import READY, SKIP, WATCH, Candidate, evaluate
from .sizing import Exits, exit_levels, position_size


@dataclass
class TradePlan:
    symbol: str
    session: str
    dip_pct: float
    entry_low: float
    entry_high: float
    limit_price: float
    shares: int
    target: float
    stop: float
    target_pct: float
    stop_pct: float
    time_stop: dt.date
    target_shares: int
    stop_shares: int
    first_shares: int
    status: str
    notes: str


def load_market(cfg: dict, provider, symbols: list[str] | None = None):
    syms = sorted(set(symbols or cfg["universe"]["symbols"]) | set(reference_symbols(cfg)))
    daily = provider.daily(syms, days=90)
    intraday = provider.intraday(syms, days=5, interval=cfg["data"]["intraday_interval"])
    return daily, intraday


def scan(cfg, contest, cal: Calendar, provider, now, daily=None, intraday=None, newsdesk=None) -> list[Candidate]:
    now = to_et(now)
    if daily is None:
        daily, intraday = load_market(cfg, provider)
    out = []
    for sym in cfg["universe"]["symbols"]:
        # cheap pre-check before quote/earnings lookups
        c = evaluate(cfg, contest, cal, sym, now, daily, intraday, provider=None, earnings=[])
        if c.reason not in ("no dip",) and not c.reason.startswith(("fewer", "price $", "low average", "no price")) and "max" not in c.reason:
            c = evaluate(cfg, contest, cal, sym, now, daily, intraday, provider=provider, newsdesk=newsdesk)
        out.append(c)
    order = {READY: 0, WATCH: 1, SKIP: 2}
    return sorted(out, key=lambda c: (order[c.status], -c.score, c.dip_pct))


def make_plan(cfg, contest, cal: Calendar, c: Candidate, now, equity: float, cash: float,
              exposure: float, sector_exposure: float = 0.0) -> tuple[TradePlan | None, str]:
    buf = cfg["entry_timing"]["entry_limit_buffer_pct"] / 100
    limit = round(c.price * (1 + buf), 2)
    ex: Exits = exit_levels(cfg, limit, c.atr_pct, c.symbol)
    shares, why = position_size(cfg, contest, equity, cash, exposure, limit, ex.target_pct, ex.stop_pct,
                                sector_exposure)
    if shares == 0:
        return None, why
    si = cfg["sizing"].get("scale_in", {})
    first = max(1, round(shares * si.get("first_fraction", 0.5))) if scale_in_enabled(cfg, contest) and shares > 1 \
        else shares
    split = cfg["execution"]["exit_split"]
    t_sh = max(1, round(shares * split)) if shares > 1 else 0
    today = cal.trading_day_of(now)
    notes = "; ".join(x for x in [c.reason, c.earnings_note, c.news_note, *c.notes,
                                  "with sector/market" if c.with_market else "stock-specific"] if x)
    return TradePlan(
        symbol=c.symbol, session=c.session, dip_pct=c.dip_pct,
        entry_low=round(c.confirm_level or c.price * 0.995, 2), entry_high=limit, limit_price=limit,
        shares=shares, target=ex.target, stop=ex.stop, target_pct=ex.target_pct, stop_pct=ex.stop_pct,
        time_stop=cal.add_trading_days(today, cfg["exits"]["hold_days"]),
        target_shares=t_sh, stop_shares=shares - t_sh, first_shares=first, status=c.status, notes=notes), ""
