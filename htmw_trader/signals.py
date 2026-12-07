"""Dip detection, liquidity filters, sector context, news checks and entry confirmation."""
from __future__ import annotations

import datetime as dt
from dataclasses import dataclass, field

import pandas as pd

from . import news
from .sessions import REGULAR, Calendar, tag_sessions, to_et
from .sizing import atr_pct

READY, WATCH, SKIP = "ready", "watch", "skip"


@dataclass
class Candidate:
    symbol: str
    status: str = SKIP
    reason: str = ""
    session: str = ""
    price: float = 0.0
    last_close: float = 0.0
    dip_pct: float = 0.0
    session_volume: float = 0.0
    spread_pct: float | None = None
    sector: str | None = None
    sector_dip: float | None = None
    market_dip: float | None = None
    with_market: bool = False
    earnings_note: str = ""
    news_note: str = ""
    news_headline: str = ""
    confirm: str = ""
    confirm_level: float | None = None
    atr_pct: float | None = None
    score: float = 0.0
    notes: list[str] = field(default_factory=list)


def last_close(daily: pd.DataFrame, ref_day: dt.date) -> float | None:
    if daily is None or daily.empty:
        return None
    d = daily[daily.index <= ref_day]
    return float(d["close"].iloc[-1]) if len(d) else None


def current_bar(intraday: pd.DataFrame | None, now) -> pd.Series | None:
    if intraday is None or intraday.empty:
        return None
    bars = intraday[intraday.index <= to_et(now)]
    return bars.iloc[-1] if len(bars) else None


def move_pct(daily, intraday, cal: Calendar, now) -> tuple[float | None, float | None, float | None]:
    """(dip %, price, last close) of a symbol vs its last 4pm close."""
    lc = last_close(daily, cal.last_close_day(now))
    bar = current_bar(intraday, now)
    if lc is None or bar is None:
        return None, None, lc
    price = float(bar["close"])
    return (price / lc - 1) * 100, price, lc


def universe_ok(cfg: dict, contest: dict, daily: pd.DataFrame | None) -> str | None:
    u = cfg["universe"]
    if daily is None or len(daily) < u["min_history_days"]:
        return f"fewer than {u['min_history_days']} days of history"
    px = float(daily["close"].iloc[-1])
    if px < max(u["min_price"], contest.get("min_price", 0)):
        return f"price ${px:.2f} below floor"
    if daily["volume"].iloc[-20:].mean() < u["min_avg_volume"]:
        return "low average volume"
    return None


def confirm_entry(cfg: dict, cal: Calendar, bars: pd.DataFrame, last_close_px: float, now) -> tuple[str, str, float | None]:
    """Regular-session entry timing. Returns (status, description, confirmation level)."""
    et = cfg["entry_timing"]
    now = to_et(now)
    day = now.date()
    session = cal.session_of(now)
    if session != REGULAR and cfg["execution"].get("htmw_night_fills"):
        return _confirm_extended(cfg, cal, bars, now, session)
    reg = bars[(bars["session"] == REGULAR) & (bars["trading_day"] == day) & (bars.index <= now)]
    if reg.empty:
        return WATCH, "waiting for the regular session", None
    open_dt = cal.regular_open_dt(day)
    minutes = (now - open_dt).total_seconds() / 60
    gap_down = float(reg["open"].iloc[0]) <= last_close_px * (1 - et["gap_down_pct"] / 100)
    if gap_down and minutes < et["gap_down_wait_minutes"]:
        return WATCH, f"gap-down day: waiting {et['gap_down_wait_minutes']}m after the open", None
    or_end = open_dt + dt.timedelta(minutes=et["opening_range_minutes"])
    if now < or_end:
        return WATCH, "opening range still forming", None
    # only completed bars (bar start + interval <= now); the 5m interval is implied by data spacing
    or_bars = reg[reg.index < or_end]
    after = reg[reg.index >= or_end]
    or_low = float(or_bars["low"].min())
    last_close_bar = float(reg["close"].iloc[-1])
    if len(after) and float(after["low"].min()) < or_low and last_close_bar > or_low:
        return READY, f"reclaimed opening-range low {or_low:.2f}", or_low
    lows, highs = reg["low"].to_numpy(), reg["high"].to_numpy()
    j = int(lows.argmin())
    if j <= len(lows) - 3 and lows[-1] > lows[j] and last_close_bar > highs[j]:
        return READY, f"higher low above {lows[j]:.2f}", float(lows[j])
    return WATCH, "still falling (no higher low / OR-low reclaim yet)", None


def _confirm_extended(cfg, cal, bars, now, session) -> tuple[str, str, float | None]:
    """Overnight / pre-market / after-hours (only when HTMW fills then): no opening range, so the
    entry needs a higher low inside the current session after enough bars to see one."""
    need = cfg["execution"].get("night", {}).get("min_session_bars", 6)
    cur = bars[(bars["session"] == session) & (bars["trading_day"] == cal.trading_day_of(now)) & (bars.index <= now)]
    if len(cur) < need:
        return WATCH, f"{session} session: waiting for {need} bars ({len(cur)} so far)", None
    lows, highs = cur["low"].to_numpy(), cur["high"].to_numpy()
    j = int(lows.argmin())
    last = float(cur["close"].iloc[-1])
    if j <= len(lows) - 3 and lows[-1] > lows[j] and last > highs[j]:
        return READY, f"{session}: higher low above {lows[j]:.2f}", float(lows[j])
    return WATCH, f"{session}: still falling (no higher low yet)", None


def active_catalyst(cfg: dict, symbol: str, day: dt.date) -> str | None:
    for c in cfg.get("events", {}).get("catalysts", []):
        if symbol in c.get("symbols", []) and c["from"] <= day <= c["until"]:
            return c["name"]
    return None


def evaluate(cfg: dict, contest: dict, cal: Calendar, symbol: str, now, daily: dict, intraday: dict,
             provider=None, earnings: list[dict] | None = None, newsdesk=None) -> Candidate:
    now = to_et(now)
    sig = cfg["signal"]
    c = Candidate(symbol)
    d = daily.get(symbol)
    bad = universe_ok(cfg, contest, d)
    if bad:
        c.reason = bad
        return c
    bars = intraday.get(symbol)
    dip, price, lc = move_pct(d, bars, cal, now)
    if dip is None:
        c.reason = "no price data"
        return c
    c.dip_pct, c.price, c.last_close = round(dip, 2), price, lc
    bars = tag_sessions(bars[bars.index <= now], cal)
    c.session = bars["session"].iloc[-1]
    c.atr_pct = atr_pct(d, cfg["exits"]["atr_days"])
    if dip > -sig["dip_min_pct"]:
        c.reason = "no dip"
        return c
    max_wm = sig.get("dip_max_pct_with_market", sig["dip_max_pct"])
    if dip < -max_wm:
        c.reason = f"drop {dip:.1f}% deeper than {max_wm}% max"
        return c
    too_deep_alone = dip < -sig["dip_max_pct"]   # allowed only if the market/sector is falling too

    # per-session liquidity
    f = sig["session_filters"].get(c.session)
    if f is None:
        c.reason = f"market {c.session}"
        return c
    last = bars.iloc[-1]
    same = bars[(bars["session"] == c.session) & (bars["trading_day"] == last["trading_day"])]
    c.session_volume = float(same["volume"].sum())
    if c.session_volume < f["min_volume"]:
        c.reason = f"{c.session} volume {c.session_volume:,.0f} < {f['min_volume']:,}"
        return c
    q = provider.quote(symbol) if provider and f.get("max_spread_pct") is not None else {}
    if q.get("bid") and q.get("ask") and abs((q["bid"] + q["ask"]) / 2 / float(last["close"]) - 1) > 0.01:
        q = {}                  # Yahoo's bid/ask is stale (more than 1% away from the last trade): ignore it
    if q.get("bid") and q.get("ask"):
        mid = (q["bid"] + q["ask"]) / 2
        c.spread_pct = round((q["ask"] - q["bid"]) / mid * 100, 3)
        if c.spread_pct > f["max_spread_pct"]:
            c.reason = f"{c.session} spread {c.spread_pct:.2f}% > {f['max_spread_pct']}%"
            return c
    elif f.get("require_quote"):
        c.reason = f"no bid/ask quote for {c.session} spread check"
        return c

    # market / sector context
    u = cfg["universe"]
    c.sector = u["sector_of"].get(symbol)
    if c.sector:
        c.sector_dip = _dip_of(c.sector, daily, intraday, cal, now)
    c.market_dip = _dip_of(u["market_symbol"], daily, intraday, cal, now)
    ratio = sig["with_market_ratio"]
    c.with_market = any(x is not None and x <= dip * ratio for x in (c.sector_dip, c.market_dip))

    # news
    today = cal.trading_day_of(now)
    flag = news.manual_flag(cfg, symbol, today)
    if flag:
        c.reason = f"own news: {flag}"
        return c
    earnings = earnings if earnings is not None else (provider.earnings(symbol) if provider else [])
    e_cfg = sig["earnings"]
    rec = news.recent_earnings(earnings, cal, cal.last_close_day(now), today, e_cfg["lookback_trading_days"])
    overreaction = False
    if rec:
        s = rec.get("surprise_pct")
        if s is None or s < e_cfg["small_miss_pct"]:
            c.reason = f"own earnings ({'surprise ' + format(s, '.1f') + '%' if s is not None else 'surprise unknown'})"
            return c
        overreaction = True
        c.earnings_note = f"earnings overreaction (surprise {s:+.1f}%)"
    nxt = news.next_earnings(earnings, today)
    if nxt and nxt > today and cal.trading_days_between(today, nxt) <= e_cfg["block_entry_within_days"]:
        c.reason = f"own earnings on {nxt}"
        return c
    # online news: is it the company's own bad news, or external/market-wide factors?
    ncfg = cfg.get("news", {})
    positive = False
    if newsdesk is not None and getattr(newsdesk, "enabled", True):
        v = newsdesk.company(symbol, {"dip": dip, "sector_dip": c.sector_dip, "market_dip": c.market_dip})
        c.news_headline = v.key_headline
        levels = {"none": 0, "minor": 1, "major": 2}
        if v.company_negative and levels.get(v.severity, 0) >= levels.get(ncfg.get("skip_on", "major"), 2):
            c.reason = f"own news ({v.severity}, {v.method}): {v.reason}"
            return c
        if v.market_driven and not c.with_market:
            c.with_market = True   # headlines explain the drop by external factors
        positive = v.positive_catalyst
        c.news_note = f"news ({v.method}): {v.reason}"
    if too_deep_alone and not c.with_market:
        c.reason = f"drop {dip:.1f}% deeper than {sig['dip_max_pct']}% and not market-driven"
        return c
    if too_deep_alone:
        c.notes.append(f"deep market-driven dip (allowed to {max_wm:.0f}%)")
    if not c.with_market and not overreaction and dip <= -sig["idiosyncratic_skip_dip_pct"]:
        c.reason = "company-specific drop (sector and market flat)"
        return c

    cat = active_catalyst(cfg, symbol, today)
    is_etf = symbol in u.get("etfs", [])
    c.score = round(abs(dip) + (2.0 if c.with_market else 0) + (1.0 if overreaction else 0)
                    + (ncfg.get("positive_catalyst_bonus", 1.0) if positive or cat else 0)
                    + (1.0 if is_etf else 0)
                    - (c.spread_pct or 0) * 5, 2)
    if cat:
        c.notes.append(f"catalyst: {cat}")
    if is_etf:
        c.notes.append("ETF: cleanest dip")
    if c.session != REGULAR:
        c.status, c.reason = WATCH, f"{c.session} dip — fills only in the regular session"
        return c
    c.status, c.confirm, c.confirm_level = confirm_entry(cfg, cal, bars, lc, now)
    c.reason = c.confirm
    if c.status == READY:
        c.score += 1
    return c


def _dip_of(sym, daily, intraday, cal, now):
    dip, _, _ = move_pct(daily.get(sym), intraday.get(sym), cal, now)
    return None if dip is None else round(dip, 2)
