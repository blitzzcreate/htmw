"""Day trading (config `strategy: day`).

Before the open: pick the best dips (daytrade.picks, 10) from the previous session (stocks that fell for reasons that
don't last: a falling market or sector, not their own bad news). At the open: buy them in size (up to
$25K each). If the news or the open looks shaky, wait for the stock to stop falling first. During the
day: a resting limit sell at a small target, a tight stop watched by the bot. Before the close: sell
everything. Nothing is held overnight.
"""
from __future__ import annotations

import datetime as dt
import logging
import math
from dataclasses import asdict, dataclass
from pathlib import Path

import pandas as pd

from .broker.base import Account, Order
from .config import for_contest, reference_symbols
from .engine import Engine
from .report import market_news
from .sessions import ET
from .sizing import atr_pct

log = logging.getLogger(__name__)


def _t(s: str) -> dt.time:
    return dt.time.fromisoformat(str(s))


def sector_of(cfg: dict, sym: str) -> str:
    for etf, syms in cfg["universe"]["sectors"].items():
        if sym in syms:
            return etf
    return cfg["universe"]["market_symbol"]


def levels(dc: dict, atr: float) -> tuple[float, float]:
    """(target %, stop %) for a stock that usually moves `atr`% a day: a few dollars or less."""
    t = min(max(dc["target_atr_mult"] * atr, dc["min_target_pct"]), dc["max_target_pct"])
    s = min(max(dc["stop_atr_mult"] * atr, dc["min_stop_pct"]), dc["max_stop_pct"])
    return round(t, 2), round(s, 2)


def position_dollars(dc: dict, contest: dict, equity: float, n: int) -> float:
    per = equity * dc["invest_pct"] / max(n, 1)
    return min(per, dc["max_per_stock_usd"], equity * contest.get("position_limit_pct", 100) / 100)


def allocate(dc: dict, contest: dict, equity: float, picks: list[dict]) -> list[float]:
    """Dollars for each of the day's picks, scaled by confidence and risk. weight = rank score / stop %
    (a deep dip for that stock, market-driven, with a tight stop = more likely to bounce for less risk).
    The day's best pick gets up to the 25K cap (all of it once its weight reaches size_weight_high), the others
    less in proportion to their weight, down to min_position_usd (~6K); so the sizes are never all the same. If the sizes add up to more than invest_pct of equity they are scaled down together."""
    if not picks:
        return []
    hi = min(dc["max_per_stock_usd"], equity * contest.get("position_limit_pct", 100) / 100)
    lo = min(dc.get("min_position_usd", 0.0), hi)
    w_lo, w_hi = dc.get("size_weight_low", 0.25), dc.get("size_weight_high", 0.8)
    ws = [float(r.get("score") or 0.0) / max(float(r.get("stop_pct") or 1.5), 0.25) for r in picks]
    top = max(max(ws), 1e-9)
    out = []
    for w in ws:
        # how good the setup is on its own (weak days stay smaller) x how it compares with the day's best pick
        # (so the sizes differ: the best gets the most, the rest in proportion)
        f = min(max((w - w_lo) / max(w_hi - w_lo, 1e-9), 0.0), 1.0) * max(w, 0.0) / top
        out.append(lo + (hi - lo) * f)
    budget = equity * dc["invest_pct"]
    floor = min(lo, budget / len(out))
    fixed: set[int] = set()
    while sum(out) > budget + 0.01:            # too much: shrink together, never below the minimum
        free = [i for i in range(len(out)) if i not in fixed]
        k = (budget - sum(out[i] for i in fixed)) / sum(out[i] for i in free)
        low = [i for i in free if out[i] * k < floor]
        if not low:
            out = [x if i in fixed else x * k for i, x in enumerate(out)]
            break
        for i in low:
            out[i] = floor
            fixed.add(i)
    return [round(x, 2) for x in out]


@dataclass
class Pick:
    symbol: str
    prev_close: float
    dip_pct: float          # the previous session's change (negative)
    atr_pct: float
    sector: str
    sector_pct: float
    market_pct: float
    market_driven: bool
    score: float
    target_pct: float
    stop_pct: float


def _day_change(df: pd.DataFrame | None, last_day: dt.date) -> tuple[float | None, pd.DataFrame | None]:
    if df is None:
        return None, None
    d = df[df.index <= last_day]
    if len(d) < 2 or d.index[-1] != last_day:
        return None, d
    return (float(d["close"].iloc[-1]) / float(d["close"].iloc[-2]) - 1) * 100, d


def rank_picks(cfg: dict, contest: dict, daily: dict, last_day: dt.date) -> tuple[list[Pick], dict[str, str]]:
    """The previous session's (`last_day`) dips, best first, from daily bars up to `last_day` only.
    Returns (candidates, why-not for the rest)."""
    dc, u = cfg["daytrade"], cfg["universe"]
    mkt, _ = _day_change(daily.get(u["market_symbol"]), last_day)
    mkt = mkt or 0.0
    min_price = max(u["min_price"], contest.get("min_price", 0))
    picks, why = [], {}
    for sym in u["symbols"]:
        chg, d = _day_change(daily.get(sym), last_day)
        if chg is None:
            why[sym] = "no bar for the last session"
            continue
        need = max(u["min_history_days"], dc.get("trend_days", 0) + 1, 16)
        if len(d) < need:
            why[sym] = f"fewer than {need} days of history"
            continue
        close = float(d["close"].iloc[-1])
        if close < min_price:
            why[sym] = f"price ${close:.2f} under ${min_price}"
            continue
        vol = float(d["volume"].iloc[-20:].mean())   # shares, or dollars for pricey stocks (AZO, MELI, ...)
        if vol < u["min_avg_volume"] and vol * close < u.get("min_avg_dollar_volume", float("inf")):
            why[sym] = "low average volume"
            continue
        if chg > -dc["min_dip_pct"]:
            why[sym] = "no dip"
            continue
        sec = sector_of(cfg, sym)
        sec_chg, _ = _day_change(daily.get(sec), last_day)
        sec_chg = sec_chg if sec_chg is not None else mkt
        driven = min(sec_chg, mkt) <= -dc["market_driven_pct"]
        max_dip = dc["max_dip_pct_with_market"] if driven else dc["max_dip_pct"]
        if chg < -max_dip:
            why[sym] = f"fell {chg:.1f}%: deeper than {max_dip}%" + ("" if driven else " on its own")
            continue
        if dc.get("trend_days"):
            sma = float(d["close"].iloc[-dc["trend_days"]:].mean())
            if close < sma * (1 - dc.get("trend_tolerance_pct", 0) / 100):
                why[sym] = f"below its {dc['trend_days']}-day average (downtrend)"
                continue
        atr = atr_pct(d, 14) or abs(chg)
        t, s = levels(dc, atr)
        score = -chg / atr + (dc["market_driven_bonus"] if driven else 0.0) \
            + (dc.get("etf_bonus", 0.0) if sym in u.get("etfs", []) else 0.0)
        picks.append(Pick(sym, close, round(chg, 2), round(atr, 2), sec, round(sec_chg, 2), round(mkt, 2),
                          driven, round(score, 2), t, s))
    picks.sort(key=lambda p: -p.score)
    return picks, why


# --- live ------------------------------------------------------------------------------------------------

class DayTrader(Engine):
    """One pass of the day-trading loop. Safe to run any number of times a day: each pass looks at the
    clock and the account and does what is due (pick, buy, watch the stops, sell everything)."""

    def __init__(self, *a, **k):
        super().__init__(*a, **k)
        self.dc = self.cfg["daytrade"]
        self.bars: dict[str, pd.DataFrame] = {}
        self.orders: list[Order] = []

    # clock ---------------------------------------------------------------------------------------------
    def at(self, hhmm: str) -> dt.datetime:
        return dt.datetime.combine(self.today, _t(hhmm), tzinfo=ET)

    @property
    def open_dt(self) -> dt.datetime:
        return self.cal.regular_open_dt(self.today)

    @property
    def close_dt(self) -> dt.datetime:
        return self.cal.regular_close_dt(self.today)

    @property
    def flatten_dt(self) -> dt.datetime:
        return self.close_dt - dt.timedelta(minutes=self.dc["flatten_minutes_before_close"])

    # data ----------------------------------------------------------------------------------------------
    def load_prices(self, syms: list[str]):
        syms = sorted(set(syms))
        if not syms:
            return
        try:
            bars = self.provider.intraday(syms, days=2, interval=self.dc.get("bar_interval", "1m"))
        except Exception as e:  # noqa: BLE001
            log.warning("price download failed: %s", e)
            bars = {}
        for s, df in bars.items():
            df = df[df.index <= self.now]
            if len(df):
                self.bars[s] = df
                self.prices[s] = float(df["close"].iloc[-1])

    def today_regular(self, sym: str) -> pd.DataFrame:
        df = self.bars.get(sym)
        if df is None:
            return pd.DataFrame()
        return df[(df.index >= self.open_dt) & (df.index < self.close_dt)]

    # state -----------------------------------------------------------------------------------------------
    @property
    def day(self) -> dict:
        d = self.st.data.get("day")
        if not d or d.get("date") != str(self.today):
            d = {"date": str(self.today), "picked": False, "picks": [], "equity_at_open": None}
            self.st.data["day"] = d
        return d

    def pick_rec(self, sym: str) -> dict | None:
        return next((p for p in self.day["picks"] if p["symbol"] == sym), None)

    # main ------------------------------------------------------------------------------------------------
    def run(self) -> str:
        c = self.contest
        if not (c["start"] <= self.today <= c["end"]):
            return f"## {c['name']}\nContest not active on {self.today}.\n"
        acct = self.broker.account()
        self.orders = self.broker.open_orders()
        day = self.day
        self.load_prices(list(acct.positions) + list(self.st.positions) + [p["symbol"] for p in day["picks"]])
        if self.news is not None and self.news.enabled and self.now < self.flatten_dt:
            try:
                self.market_view = self.news.market()
            except Exception as e:  # noqa: BLE001
                log.warning("market news failed: %s", e)
        self.reconcile_day(acct)
        self.record_fills()
        # start now (mid-day): pick_from=today ranks today's drops; start_now=true ranks the previous session's
        start_now = self.dc.get("pick_from", "previous") == "today" or bool(self.dc.get("start_now"))
        cutoff = self.dc["start_now_cutoff"] if start_now else self.dc["buy_cutoff"]
        if start_now and day["picked"] and not any(r["status"] in ("pending", "bought") for r in day["picks"]):
            day["picked"] = False            # a mid-day start replaces a morning with no trades
        if start_now and self.open_dt <= self.now < self.flatten_dt:
            day["buy_now"] = True
            self.adopt_held(acct)
        if not day["picked"] and self.at(self.dc["pick_after"]) <= self.now < self.at(cutoff):
            self.make_picks(acct)
        if self.open_dt <= self.now < self.flatten_dt:
            self.sell_leftovers(acct)              # first, so their cash is free for today's buys
            self.buy_picks(acct)
            self.watch_stops(acct)
        elif self.flatten_dt <= self.now < self.close_dt:
            self.flatten(acct)
        elif self.now >= self.close_dt and acct.positions:
            self.act("market closed with positions still open: they will be sold first thing tomorrow")
        if self.now >= self.close_dt or self.now < self.open_dt:
            # anything still held from an earlier day (e.g. a missed close) goes at the next open
            if self.now < self.open_dt and acct.positions and not day.get("stale_noted"):
                day["stale_noted"] = True
                self.act("holding from before today: " + ", ".join(acct.positions) + " — selling at the open")
        return self.render_day(acct)

    def adopt_held(self, acct: Account):
        """Mid-day start: whatever is already in the account becomes one of today's trades (target + stop
        from the live price), so it isn't bought twice and is watched like the rest."""
        daily = None
        for sym, h in acct.positions.items():
            if h.shares <= 0 or (sym in self.st.positions and self.st.positions[sym].get("day_trade")):
                continue
            px = self.prices.get(sym)
            if not px:
                continue
            if daily is None:
                daily = self.provider.daily(sorted(acct.positions), days=40)
            t, s_ = levels(self.dc, atr_pct(daily.get(sym), 14) or 2.0)
            p = {"symbol": sym, "status": "open", "shares": h.shares, "planned_shares": h.shares, "add_shares": 0,
                 "limit_price": px, "ref_price": px, "entry_price": h.avg_cost or px,
                 "target": round(px * (1 + t / 100), 2), "stop": round(px * (1 - s_ / 100), 2),
                 "target_pct": t, "stop_pct": s_, "entry_day": str(self.today), "opened": self.now.isoformat(),
                 "time_stop": str(self.today), "day_trade": True, "legs_placed": False, "adopted": True}
            self.act(f"taking over {sym} as today's trade: {h.shares} sh, cost {h.avg_cost:.2f}, now {px:.2f} "
                     f"-> sell at {p['target']:.2f}, stop {p['stop']:.2f}")
            self.broker.cancel_orders(sym)
            self.place_target(sym, p, h.shares)
            if not self.dry:
                self.st.positions[sym] = p
            if not self.pick_rec(sym):
                self.day["picks"].append({"symbol": sym, "dip_pct": 0.0, "prev_close": px, "target_pct": t,
                                          "stop_pct": s_, "status": "bought", "when": "open", "why": "already held",
                                          "shares": h.shares})

    # picking -------------------------------------------------------------------------------------------
    def make_picks(self, acct: Account):
        dc = self.dc
        universe = list(self.cfg["universe"]["symbols"]) + reference_symbols(self.cfg)
        daily = self.provider.daily(sorted(set(universe)), days=dc.get("history_days", 120))
        intraday = dc.get("pick_from", "previous") == "today"
        # "today": a mid-day start - rank today's drops so far (today's partial daily bar) and buy each one only
        # after it bounces; the buy window for those picks is stored with the day so later runs keep it
        last = self.today if intraday else self.cal.prev_trading_day(self.today)
        if intraday or dc.get("start_now"):
            self.day.update(buy_cutoff=dc["start_now_cutoff"], wait_until=dc["start_now_cutoff"])
        cands, _ = rank_picks(self.cfg, self.contest, daily, last)
        n_look = dc.get("news_candidates", dc["picks"] * 3)   # how many of the best dips get a news check
        self.load_prices([p.symbol for p in cands[:n_look]])
        risk_off = bool(self.market_view and self.market_view.risk_off)
        # Nothing is ruled out for bad news or earnings: everything is sold by the close, so the question is
        # only whether it bounces today. Bad news lowers a dip's rank and means waiting for the bounce to show.
        held = [r for r in self.day["picks"] if r["status"] == "bought"]
        cands = [p for p in cands if p.symbol not in acct.positions and not self.pick_rec(p.symbol)]
        scored = []
        for p in cands[:n_look]:
            wait, score = [], p.score
            if self.news is not None and self.news.enabled:
                try:
                    v = self.news.company(p.symbol, {"dip_pct": p.dip_pct, "sector": p.sector,
                                                     "sector_pct": p.sector_pct, "market_pct": p.market_pct})
                except Exception as e:  # noqa: BLE001
                    log.warning("news for %s failed: %s", p.symbol, e)
                    v = None
                if v is not None and v.company_negative:
                    score -= dc["bad_news_penalty"] if v.severity == "major" else dc["bad_news_penalty"] / 2
                    wait.append(f"{v.severity} bad news ({v.key_headline or v.reason})")
                if v is not None and v.market_driven:
                    score += dc["market_driven_bonus"] / 2
            pre = self.prices.get(p.symbol)
            gap = (pre / p.prev_close - 1) * 100 if pre else None
            if gap is not None and gap <= -dc["wait_gap_pct"]:
                wait.append(f"down {gap:+.1f}% before the open")
            if risk_off:
                wait.append("market news is risk-off")
            if intraday:
                wait = []           # mid-day start: buy now, then the usual checks every few minutes
            scored.append((score, p, wait))
        scored.sort(key=lambda x: -x[0])
        chosen = [asdict(p) | {"score": round(sc, 2), "status": "pending", "when": "wait" if wait else "open",
                               "why": "; ".join(wait) or "clean dip: buy at the open"}
                  for sc, p, wait in scored[: max(dc["picks"] - len(held), 0)]]
        notes = [f"{p.symbol} {p.dip_pct:+.1f}% (rank {sc:.1f})" for sc, p, _ in scored[max(dc["picks"] - len(held), 0):]]
        chosen = held + chosen
        if len(chosen) < dc["min_picks"]:
            self.act(f"no trades today: only {len(chosen)} dip(s) from {last:%a}")
            chosen = []
        self.day.update(picked=True, picks=chosen, picked_at=self.now.isoformat())
        if chosen:
            self.act("picks for today: " + "; ".join(
                f"{r['symbol']} {r['dip_pct']:+.1f}% {last:%a} (target +{r['target_pct']}%, stop -{r['stop_pct']}%, "
                f"{'buy at the open' if r['when'] == 'open' else 'wait for a bounce: ' + r['why']})" for r in chosen))
        if notes and chosen:
            self.act("also dipped, ranked lower: " + "; ".join(notes))

    # buying --------------------------------------------------------------------------------------------
    def bounced(self, sym: str) -> tuple[bool, str]:
        """Stopped falling: a higher low on 5-minute bars and the price off the day's low."""
        df = self.today_regular(sym)
        if len(df) < 2:
            return False, "no bars yet"
        b = df.resample("5min").agg({"open": "first", "high": "max", "low": "min", "close": "last"}).dropna()
        if len(b) < 3:
            return False, "too early"
        low = float(b["low"].min())
        last, prev = b.iloc[-1], b.iloc[-2]
        px = float(df["close"].iloc[-1])
        if last["low"] > prev["low"] and last["close"] >= last["open"] and px >= low * (1 + self.dc["bounce_pct"] / 100):
            return True, f"higher low, {(px / low - 1) * 100:.1f}% off the low {low:.2f}"
        return False, "still falling"

    def buy_picks(self, acct: Account):
        day, dc = self.day, self.dc
        todo = [r for r in day["picks"] if r["status"] == "pending"]
        if not todo:
            return
        if day.get("equity_at_open") is None:
            day["equity_at_open"] = acct.equity
        fee = self.contest.get("commission", 0.0)
        cash = acct.cash
        for r in todo:
            sym = r["symbol"]
            cutoff = day.get("buy_cutoff", dc["buy_cutoff"])
            if self.now >= self.at(cutoff):
                r.update(status="skipped", why=f"no good entry by {cutoff}")
                self.act(f"SKIPPED {sym}: no good entry by {cutoff}")
                continue
            px = self.prices.get(sym)
            if not px or not len(self.today_regular(sym)):
                continue                                   # no price from today's session yet
            today = (px / r["prev_close"] - 1) * 100
            if day.get("buy_now"):
                r["when"] = "open"
            elif r["when"] == "open" and today <= -dc["wait_gap_pct"]:
                r.update(when="wait", why=f"opened {today:+.1f}% lower")
            if r["when"] == "wait":
                if self.now < self.open_dt + dt.timedelta(minutes=dc["wait_min_minutes"]):
                    continue
                ok, why = self.bounced(sym)
                if not ok:
                    until = day.get("wait_until", dc["wait_until"])
                    if self.now >= self.at(until):
                        r.update(status="skipped", why=f"{why} at {until}")
                        self.act(f"SKIPPED {sym}: {why} at {until}")
                    continue
                r["why"] += f" -> {why}"
            alloc = allocate(dc, self.contest, day["equity_at_open"], day["picks"])
            dollars = min(alloc[day["picks"].index(r)],
                          cash - fee - day["equity_at_open"] * dc.get("cash_reserve_pct", 0.0))
            shares = math.floor(dollars / px)
            room = cash - fee - day["equity_at_open"] * dc.get("cash_reserve_pct", 0.0)
            if shares * px < dc.get("min_position_usd", 1000):
                # the smallest size (6K) rounds down to a little under 6K in whole shares: round up instead
                shares = math.ceil(dc.get("min_position_usd", 1000) / px)
                if shares * px > room:
                    r.update(status="skipped", why="not enough cash")
                    self.act(f"SKIPPED {sym}: not enough cash (${room:,.0f} free)")
                    continue
            self.act(f"buying {sym}: {shares} sh (~${shares * px:,.0f}) at {px:.2f}, {today:+.1f}% today — {r['why']}")
            if self.order(Order(sym, "buy", shares, "market", None, "day")):
                cash -= shares * px + fee
                r.update(status="bought", shares=shares, ref_price=px, bought_at=self.now.isoformat())
                if not self.dry:
                    self.st.positions[sym] = {
                        "symbol": sym, "status": "pending", "shares": shares, "planned_shares": shares,
                        "add_shares": 0, "limit_price": px, "ref_price": px, "entry_price": None,
                        "target": round(px * (1 + r["target_pct"] / 100), 2),
                        "stop": round(px * (1 - r["stop_pct"] / 100), 2),
                        "target_pct": r["target_pct"], "stop_pct": r["stop_pct"],
                        "entry_day": str(self.today), "opened": self.now.isoformat(),
                        "time_stop": str(self.today), "day_trade": True, "legs_placed": False}
            else:
                r.update(status="failed")

    # exits -----------------------------------------------------------------------------------------------
    def place_target(self, sym: str, p: dict, shares: int):
        ok = self.order(Order(sym, "sell", shares, "limit", p["target"], "day"))
        p["legs_placed"] = ok and not self.dry
        p["leg_shares"] = shares

    def reconcile_day(self, acct: Account):
        held = acct.positions
        for sym, p in list(self.st.positions.items()):
            h = held.get(sym)
            shares = h.shares if h else 0
            if not p.get("day_trade"):
                # from the older swing strategy: its own exit orders stay, and it goes at the 3:55 sell-off
                if shares <= 0:
                    self.st.close(sym, p.get("status_reason") or "sold", self.prices.get(sym), self.now)
                elif p.get("status") == "pending":
                    p.update(status="open", shares=shares, entry_price=h.avg_cost or p.get("limit_price"))
                continue
            if p["status"] == "pending":
                if shares > 0:
                    e = h.avg_cost or p["limit_price"]          # what HTMW charged (for the P&L)
                    # target and stop come from the live yfinance price at the buy, not HTMW's
                    # ~15-minute-old quote
                    base = p.get("ref_price") or e
                    p.update(status="open", shares=shares, entry_price=e,
                             target=round(base * (1 + p.get("target_pct", 1.0) / 100), 2),
                             stop=round(base * (1 - p.get("stop_pct", 1.0) / 100), 2))
                    self.act(f"entry filled: {sym} {shares} sh @ {e:.2f} -> sell at {p['target']:.2f}, "
                             f"stop {p['stop']:.2f}")
                    if self.now < self.flatten_dt:
                        self.place_target(sym, p, shares)
                elif not any(o.symbol == sym and o.side == "buy" for o in self.orders):
                    self.act(f"buy for {sym} not filled — dropped")
                    self.st.positions.pop(sym)
            elif shares <= 0:
                why = p.get("status_reason") or "target hit"
                self.act(f"{sym} closed ({why})")
                self.st.close(sym, why, self.prices.get(sym), self.now)
            elif p["status"] == "open":
                if shares != p.get("leg_shares") or not p.get("legs_placed"):
                    p["shares"] = shares
                    if self.now < self.flatten_dt:
                        self.broker.cancel_orders(sym)
                        self.place_target(sym, p, shares)
            elif p["status"] == "closing" and not any(o.symbol == sym and o.side == "sell" for o in self.orders):
                if self.open_dt <= self.now < self.close_dt:
                    self.sell_all(sym, shares, p.get("status_reason") or "selling the rest")

    def watch_stops(self, acct: Account):
        for sym, p in list(self.st.positions.items()):
            if p["status"] != "open" or sym not in acct.positions or not p.get("day_trade"):
                continue
            if p.get("entry_day") != str(self.today):
                p["status_reason"] = f"held overnight from {p.get('entry_day')} by mistake: sold at the open"
                self.sell_all(sym, acct.positions[sym].shares, p["status_reason"])
                continue
            px = self.prices.get(sym)
            if px and px <= p["stop"]:
                p["status_reason"] = f"stop hit ({px:.2f} <= {p['stop']:.2f})"
                self.sell_all(sym, acct.positions[sym].shares, p["status_reason"])

    def flatten(self, acct: Account):
        """Last minutes of the session: cancel everything and sell every position, the bot's or not."""
        for r in self.day["picks"]:
            if r["status"] == "pending":
                r.update(status="skipped", why="never bought before the close")
        for sym, h in acct.positions.items():
            if h.shares <= 0:
                continue
            p = self.st.positions.get(sym)
            if p and p["status"] == "closing" and any(o.symbol == sym and o.side == "sell" and o.type == "market"
                                                      for o in self.orders):
                continue
            reason = "end of day: nothing is held overnight"
            if p is not None:
                p["status_reason"] = reason
            self.sell_all(sym, h.shares, reason) if p is not None else self._sell_other(sym, h.shares, reason)

    def sell_leftovers(self, acct: Account):
        """During the session, positions the bot doesn't manage (yours, or from a day it missed the close)
        are sold too: the account starts and ends every day in cash."""
        if not self.dc.get("sell_unmanaged", True) or self.now >= self.at(self.dc["buy_cutoff"]):
            return          # after the morning, they go with everything else at the 3:55 sell-off
        for sym, h in acct.positions.items():
            if sym in self.st.positions or h.shares <= 0:
                continue
            if any(o.symbol == sym and o.side == "sell" and o.type == "market" for o in self.orders):
                continue
            self._sell_other(sym, h.shares, "not a day trade from today: the account holds nothing overnight")

    def _sell_other(self, sym: str, shares: int, reason: str):
        self.act(f"selling {sym}: {reason}")
        self.broker.cancel_orders(sym)
        self.order(Order(sym, "sell", shares, "market", None, "day"))

    # report ----------------------------------------------------------------------------------------------
    def render_day(self, acct: Account) -> str:
        c, day = self.contest, self.day
        lines = [f"## {c['name']}",
                 f"_{self.now:%Y-%m-%d %H:%M} ET · day trading · trading day {self.today}_", "",
                 f"Equity **${acct.equity:,.2f}** · cash ${acct.cash:,.2f} · invested ${acct.exposure:,.0f} "
                 f"({acct.exposure / acct.equity * 100 if acct.equity else 0:.0f}%) · trades "
                 f"{self.st.data.get('trades_filled', 0)}/{c.get('max_trades')}", ""]
        if day["picks"]:
            lines += ["**Today's picks**", "", "| Symbol | Prev day | Target | Stop | Plan | Status |",
                      "|---|---|---|---|---|---|"]
            lines += [f"| {r['symbol']} | {r['dip_pct']:+.1f}% | +{r['target_pct']}% | -{r['stop_pct']}% | "
                      f"{'open' if r['when'] == 'open' else 'wait'}: {r['why']} | {r['status']} |" for r in day["picks"]]
            lines.append("")
        if self.st.positions:
            lines += ["**Positions**", "", "| Symbol | Status | Shares | Entry | Now | Target | Stop |",
                      "|---|---|---|---|---|---|---|"]
            for s, p in self.st.positions.items():
                e = p.get("entry_price") or p["limit_price"]
                now = self.prices.get(s)
                lines.append(f"| {s} | {p['status']} | {p['shares']} | {e:.2f} | {f'{now:.2f}' if now else '-'} "
                             f"| {p['target']:.2f} | {p['stop']:.2f} |")
            lines.append("")
        if self.market_view:
            lines += [market_news(self.market_view), ""]
        lines += ["**Actions**", ""] + [f"- {a}" for a in self.actions or ["none"]] + [""]
        return "\n".join(lines)


# --- backtest --------------------------------------------------------------------------------------------

def run_daytrade_backtest(cfg: dict, contest: dict, daily: dict, start: dt.date, end: dt.date,
                          intraday: dict | None = None, out_dir: str | Path | None = None) -> dict:
    """Buy the top picks at each day's open, sell at the target or stop, else at the close.
    With hourly bars (`intraday`) the order of target and stop within the day is known; a bar that
    touches both counts as the stop. With daily bars only, a day that touches both counts as the stop."""
    cfg = for_contest(cfg, contest)
    dc, bt = cfg["daytrade"], cfg["daytrade"].get("backtest", {})
    fee = contest.get("commission", 0.0)
    slip_in, slip_out = bt.get("entry_slippage_pct", 0.05) / 100, bt.get("stop_slippage_pct", 0.1) / 100
    mkt = daily[cfg["universe"]["market_symbol"]]
    days = [d for d in mkt.index if start <= d <= end]
    by_day: dict[str, dict] = {}
    for s, df in (intraday or {}).items():
        reg = df[(df.index.time >= dt.time(9, 30)) & (df.index.time < dt.time(16, 0))]
        by_day[s] = {d: g for d, g in reg.groupby(reg.index.date)}
    equity = start_eq = cfg["backtest"]["start_equity"]
    curve, trades = [], []
    for day in days:
        prev = mkt.index[mkt.index.get_loc(day) - 1] if mkt.index.get_loc(day) > 0 else None
        if prev is None:
            continue
        picks = rank_picks(cfg, contest, daily, prev)[0][: dc["picks"]]
        if len(picks) < dc["min_picks"]:
            picks = []
        sizes = allocate(dc, contest, equity, [{"score": p.score, "stop_pct": p.stop_pct} for p in picks])
        pnl_day = 0.0
        for p, dollars in zip(picks, sizes):
            df = daily[p.symbol]
            if day not in df.index:
                continue
            row = df.loc[day]
            entry = float(row["open"]) * (1 + slip_in)
            shares = math.floor(dollars / entry)
            if shares < 1:
                continue
            tgt, stp = entry * (1 + p.target_pct / 100), entry * (1 - p.stop_pct / 100)
            bars = by_day.get(p.symbol, {}).get(day)
            rows = [r for _, r in bars.iterrows()] if bars is not None and len(bars) else [row]
            px, why = None, "close"
            both = bt.get("both_hit", "stop")     # a bar touching target and stop: which came first
            for b in rows:
                if both == "target" and float(b["low"]) <= stp and float(b["high"]) >= tgt:
                    px, why = tgt, "target"
                    break
                if float(b["low"]) <= stp:
                    px, why = min(float(b["open"]), stp) * (1 - slip_out), "stop"
                    break
                if float(b["high"]) >= tgt:
                    px, why = max(float(b["open"]), tgt) if b is not rows[0] else tgt, "target"
                    break
            if px is None:
                px = float(row["close"]) * (1 - slip_in)
            pnl = shares * (px - entry) - 2 * fee
            pnl_day += pnl
            trades.append({"day": day, "symbol": p.symbol, "dip": p.dip_pct, "shares": shares, "entry": round(entry, 2),
                           "exit": round(px, 2), "why": why, "pnl": round(pnl, 2),
                           "pct": round((px / entry - 1) * 100, 2), "hourly": bars is not None})
        equity += pnl_day
        curve.append((day, equity))
    eq = pd.Series([e for _, e in curve], index=[d for d, _ in curve], dtype=float)
    dd = float(((eq / eq.cummax()) - 1).min() * 100) if len(eq) else 0.0
    wins = [t for t in trades if t["pnl"] > 0]
    gross_w = sum(t["pnl"] for t in wins)
    gross_l = -sum(t["pnl"] for t in trades if t["pnl"] <= 0)
    spy = mkt[(mkt.index >= start) & (mkt.index <= end)]["close"]
    reasons = pd.Series([t["why"] for t in trades]).value_counts().to_dict() if trades else {}
    stats = {"total_return_pct": round((equity / start_eq - 1) * 100, 2), "max_drawdown_pct": round(dd, 2),
             "trades": len(trades), "win_rate_pct": round(len(wins) / len(trades) * 100, 1) if trades else 0.0,
             "profit_factor": round(gross_w / gross_l, 2) if gross_l else float("inf"),
             "avg_trade_pct": round(sum(t["pct"] for t in trades) / len(trades), 2) if trades else 0.0,
             "commissions": round(len(trades) * 2 * fee, 2), "exits": reasons,
             "days_traded": len({t["day"] for t in trades}), "days": len(days),
             "hourly_share_pct": round(sum(t["hourly"] for t in trades) / len(trades) * 100) if trades else 0,
             "spy_return_pct": round((float(spy.iloc[-1]) / float(spy.iloc[0]) - 1) * 100, 2) if len(spy) > 1 else 0.0,
             "end_equity": round(equity, 2)}
    if out_dir:
        out = Path(out_dir)
        out.mkdir(parents=True, exist_ok=True)
        eq.rename("equity").to_csv(out / "equity.csv", index_label="date")
        pd.DataFrame(trades).to_csv(out / "trades.csv", index=False)
        s = stats
        (out / "summary.md").write_text("\n".join([
            f"## Day-trading backtest {start} to {end} ({contest['key']})", "",
            f"- Return **{s['total_return_pct']:+.2f}%** (SPY {s['spy_return_pct']:+.2f}%), max drawdown "
            f"{s['max_drawdown_pct']}%, end equity ${s['end_equity']:,.0f}",
            f"- {s['trades']} trades on {s['days_traded']}/{s['days']} days, win rate {s['win_rate_pct']}%, "
            f"profit factor {s['profit_factor']}, average {s['avg_trade_pct']:+.2f}% a trade",
            f"- Exits: {s['exits']} · commissions ${s['commissions']:,.0f} · "
            f"{s['hourly_share_pct']}% of trades simulated on hourly bars", ""]))
    by_symbol: dict[str, list] = {}
    for t in trades:
        r = by_symbol.setdefault(t["symbol"], [0, 0.0, 0])
        r[0] += 1
        r[1] += t["pnl"]
        r[2] += t["pnl"] > 0
    return {"stats": stats, "trades": trades, "equity": eq, "by_symbol": by_symbol}
