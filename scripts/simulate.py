"""End-to-end simulation of the trading bot: synthetic 5-minute markets, an HTMW-like paper broker that
fills orders bar by bar, the real Engine run on the real schedule (every 20 min with GitHub-style delays),
both contests, the real daily summary, and invariant checks after every run.

Usage: python scripts/simulate.py [--start 2026-12-07] [--end 2026-12-24] [--seed 1] [--set key=value]
The simulated prices are random walks with a few scripted events: use this to find bugs, not to judge
profitability (that is what the backtest is for).
"""
from __future__ import annotations

import argparse
import copy
import datetime as dt
import json
import logging
import random
import sys
import traceback
from collections import defaultdict
from pathlib import Path

import numpy as np
import pandas as pd

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))

from htmw_trader import daily_summary, news
from htmw_trader.broker.base import Account, Broker, Fill, Order, Position
from htmw_trader.config import contest as get_contest, load_config, reference_symbols
from htmw_trader.engine import Engine
from htmw_trader.sessions import CLOSED, ET, REGULAR, Calendar
from htmw_trader.state import State

log = logging.getLogger("sim")

PRICES = {"SPY": 726.0, "QQQ": 620.0, "IWM": 240.0, "AVGO": 314.7, "AMD": 448.8, "CRWV": 47.5, "NVDA": 182.0,
          "MU": 260.0, "AAPL": 280.0, "MSFT": 480.0, "AMZN": 230.0, "GOOGL": 310.0, "META": 650.0,
          "TSLA": 430.0, "NFLX": 105.0, "ORCL": 200.0, "PLTR": 180.0, "COIN": 260.0, "HOOD": 130.0, "INTC": 40.0}
VOL = {"CRWV": 0.05, "COIN": 0.04, "HOOD": 0.04, "PLTR": 0.035, "TSLA": 0.035, "RKLB": 0.045, "AMD": 0.03,
       "MU": 0.03, "NVDA": 0.028, "AVGO": 0.028, "SMH": 0.022}


# ---------------------------------------------------------------------------------- market
class Market:
    def __init__(self, cfg, cal: Calendar, start: dt.date, end: dt.date, seed: int):
        self.cfg, self.cal = cfg, cal
        rng = np.random.default_rng(seed)
        self.syms = sorted(set(cfg["universe"]["symbols"]) | set(reference_symbols(cfg)))
        sec_of = cfg["universe"]["sector_of"]
        sectors = sorted({v for v in sec_of.values()})
        # ---- daily history before the simulation
        hist_days, d = [], cal.prev_trading_day(start)
        while len(hist_days) < 80:
            hist_days.append(d)
            d = cal.prev_trading_day(d)
        hist_days.reverse()
        self.hist = {}
        for s in self.syms:
            p_end = PRICES.get(s, float(rng.uniform(40, 400)))
            vol = VOL.get(s, 0.015 if s in sectors or s in ("SPY", "QQQ", "IWM") else 0.022)
            rets = rng.normal(0.0004, vol, len(hist_days))
            closes = p_end / np.exp(np.cumsum(rets[::-1]))[::-1] * np.exp(rets[-1])
            closes[-1] = p_end
            opens = np.r_[closes[0], closes[:-1]] * (1 + rng.normal(0, vol / 3, len(hist_days)))
            highs = np.maximum(opens, closes) * (1 + np.abs(rng.normal(0, vol / 2, len(hist_days))))
            lows = np.minimum(opens, closes) * (1 - np.abs(rng.normal(0, vol / 2, len(hist_days))))
            self.hist[s] = pd.DataFrame({"open": opens, "high": highs, "low": lows, "close": closes,
                                         "volume": rng.integers(3_000_000, 40_000_000, len(hist_days))},
                                        index=hist_days)
        # ---- 5-minute bars for the simulation (pre-market, regular, after-hours)
        days = []
        d = start
        while d <= end:
            if cal.is_trading_day(d):
                days.append(d)
            d += dt.timedelta(days=1)
        self.days = days
        stamps = []
        for d in days:
            t = dt.datetime.combine(d, dt.time(4, 0), tzinfo=ET)
            while t < dt.datetime.combine(d, dt.time(20, 0), tzinfo=ET):
                if cal.session_of(t) != CLOSED:
                    stamps.append(t)
                t += dt.timedelta(minutes=5)
        idx = pd.DatetimeIndex(stamps)
        n = len(idx)
        sess = np.array([cal.session_of(t) for t in idx])
        reg = sess == REGULAR
        bar_vol = np.where(reg, 1.0, 0.35)                                 # extended hours: calmer, thinner
        mkt = rng.normal(0, 0.0011, n) * bar_vol
        sec_moves = {sx: rng.normal(0, 0.0012, n) * bar_vol for sx in sectors}
        shocks = self.scenario(idx, sectors)
        self.notes = shocks.pop("_notes")
        self.bars = {}
        for s in self.syms:
            beta = 1.0 if s in ("SPY",) else float(rng.uniform(0.8, 1.6))
            sx = sec_of.get(s)
            vol = (0.003 if s in ("SPY", "QQQ", "IWM") or s in sectors else VOL.get(s, 0.02)) / 8
            r = beta * mkt + (sec_moves[sx] if sx else 0) + rng.normal(0, vol, n) * bar_vol
            if s in sectors:
                r = mkt * 1.1 + sec_moves[s]
            r = r + shocks.get(s, 0) + (shocks.get(sx, 0) if sx else 0) + (beta * shocks.get("_market", 0)
                                                                         if s not in sectors else shocks.get("_market", 0))
            close = self.hist[s]["close"].iloc[-1] * np.exp(np.cumsum(r))
            opn = np.r_[self.hist[s]["close"].iloc[-1], close[:-1]]
            spread = np.abs(rng.normal(0, vol, n)) + 0.0004
            high = np.maximum(opn, close) * (1 + spread)
            low = np.minimum(opn, close) * (1 - spread)
            v = np.where(reg, rng.integers(150_000, 900_000, n), rng.integers(20_000, 120_000, n))
            self.bars[s] = pd.DataFrame({"open": opn, "high": high, "low": low, "close": close, "volume": v},
                                        index=idx)
        # completed-day OHLCV from regular bars
        self.day_bars = {}
        for s, b in self.bars.items():
            rb = b[reg]
            g = rb.groupby(rb.index.date)
            self.day_bars[s] = pd.DataFrame({"open": g["open"].first(), "high": g["high"].max(), "low": g["low"].min(),
                                             "close": g["close"].last(), "volume": g["volume"].sum()})
        self.reg_mask = pd.Series(reg, index=idx)

    def scenario(self, idx, sectors):
        """Scripted moves on top of the noise so the strategy has real work to do."""
        n = len(idx)
        out: dict = defaultdict(lambda: np.zeros(n))
        notes = []

        def ramp(key, day, t0, t1, total, label):
            m = (idx >= dt.datetime.combine(day, t0, tzinfo=ET)) & (idx < dt.datetime.combine(day, t1, tzinfo=ET))
            k = m.sum()
            if k:
                out[key] = out[key] + np.where(m, np.log(1 + total) / k, 0)
                notes.append(f"{day} {t0:%H:%M}-{t1:%H:%M} {key} {total:+.1%} ({label})")

        D = self.days
        if len(D) > 1:   # Tue: chip selloff then partial rebound
            ramp("SMH", D[1], dt.time(9, 30), dt.time(10, 30), -0.045, "chip selloff")
            ramp("SMH", D[1], dt.time(11, 0), dt.time(15, 30), 0.025, "chip rebound")
        if len(D) > 2:   # Wed: Fed at 2pm, whipsaw
            ramp("_market", D[2], dt.time(14, 0), dt.time(14, 10), -0.012, "Fed knee-jerk")
            ramp("_market", D[2], dt.time(14, 10), dt.time(15, 0), 0.018, "Fed rally")
        if len(D) > 3:   # Thu: CPI hot pre-market, rebound in regular hours
            ramp("_market", D[3], dt.time(8, 30), dt.time(8, 45), -0.015, "hot CPI")
            ramp("_market", D[3], dt.time(10, 0), dt.time(15, 0), 0.012, "CPI rebound")
        if len(D) > 5:   # Mon: one stock collapses on its own (should be skipped)
            ramp("NFLX", D[5], dt.time(9, 30), dt.time(9, 45), -0.08, "company-specific drop")
        if len(D) > 6:   # Tue: broad market dip, deep in high-beta names, then recovery over two days
            ramp("_market", D[6], dt.time(9, 30), dt.time(11, 0), -0.025, "broad dip")
            ramp("_market", D[6], dt.time(13, 0), dt.time(16, 0), 0.01, "afternoon bounce")
        if len(D) > 7:
            ramp("_market", D[7], dt.time(9, 30), dt.time(16, 0), 0.015, "follow-through")
        if len(D) > 9:   # a dip that keeps falling (stops should fire)
            ramp("IGV", D[9], dt.time(9, 30), dt.time(11, 0), -0.035, "software slide")
            ramp("IGV", D[9], dt.time(11, 30), dt.time(15, 30), -0.035, "software slide continues")
        out["_notes"] = notes
        return dict(out)

    def price_at(self, s, now) -> float | None:
        b = self.bars[s]
        b = b[b.index <= now]
        return float(b["close"].iloc[-1]) if len(b) else float(self.hist[s]["close"].iloc[-1])


class SimProvider:
    """Behaves like the yfinance provider at a moving `now`."""

    def __init__(self, m: Market):
        self.m, self.now = m, None

    def daily(self, symbols, days=90, **k):
        out = {}
        today = self.m.cal.trading_day_of(self.now)
        for s in symbols:
            if s not in self.m.hist:
                continue
            done = self.m.day_bars[s][self.m.day_bars[s].index < today]
            parts = [self.m.hist[s], done]
            b = self.m.bars[s]
            b = b[(b.index <= self.now) & (b.index.date == today) & self.m.reg_mask.reindex(b.index).values]
            if len(b):   # today's partial bar, like yfinance during the session
                parts.append(pd.DataFrame({"open": [b["open"].iloc[0]], "high": [b["high"].max()],
                                           "low": [b["low"].min()], "close": [b["close"].iloc[-1]],
                                           "volume": [b["volume"].sum()]}, index=[today]))
            out[s] = pd.concat(parts).tail(days)
        return out

    def intraday(self, symbols, days=5, interval="5m", **k):
        out = {}
        start = self.now - dt.timedelta(days=days + 2)
        for s in symbols:
            if s in self.m.bars:
                b = self.m.bars[s]
                out[s] = b[(b.index <= self.now) & (b.index > start)].copy()
        return out

    def quote(self, s):
        p = self.m.price_at(s, self.now)
        return {"bid": p * 0.9998, "ask": p * 1.0002, "last": p}

    def earnings(self, s):
        return []


# ---------------------------------------------------------------------------------- broker
class SimBroker(Broker):
    """HTMW-like: fills only in the regular session, bar by bar; GTC/Day orders; commissions;
    refuses overselling, buying without cash, and stop orders above the market."""
    dry_run = False

    def __init__(self, m: Market, key: str, cash: float, holdings: dict, commission: float, allow_margin: bool):
        self.m, self.key, self.cash, self.comm, self.margin = m, key, cash, commission, allow_margin
        self.pos = {s: {"shares": q, "avg": c} for s, (q, c) in holdings.items()}
        self.orders: list[dict] = []
        self.fills: list[Fill] = []
        self.next_id, self.now = 1000, None
        self.violations: list[str] = []
        self.n_cancel = 0

    def _px(self, s):
        return self.m.price_at(s, self.now)

    def account(self):
        pos = {s: Position(s, p["shares"], p["avg"], p["shares"] * self._px(s)) for s, p in self.pos.items()}
        a = Account(0, self.cash, pos)
        a.equity = self.cash + a.exposure
        return a

    def open_orders(self):
        return [Order(o["symbol"], o["side"], o["qty"], o["type"], o["price"], o["duration"], str(o["id"]))
                for o in self.orders]

    def filled_orders(self):
        return list(reversed(self.fills[-50:]))     # newest first, one page

    def place_order(self, o: Order) -> bool:
        reg = self.m.cal.session_of(self.now) == REGULAR
        px = self._px(o.symbol)
        if o.side == "sell":
            held = self.pos.get(o.symbol, {}).get("shares", 0)
            committed = sum(x["qty"] for x in self.orders if x["symbol"] == o.symbol and x["side"] == "sell")
            if o.qty > held - committed:
                self.violations.append(f"{self.now:%m-%d %H:%M} {self.key}: sell {o.qty} {o.symbol} but only "
                                       f"{held} held with {committed} already in open sell orders")
                return False
            if o.type == "stop" and o.price >= px:
                self.violations.append(f"{self.now:%m-%d %H:%M} {self.key}: stop {o.symbol} @ {o.price:.2f} "
                                       f"is above the market {px:.2f} (HTMW would reject or fill at once)")
                return False
        if o.side == "buy" and o.qty * (o.price or px) + self.comm > self.cash and not self.margin:
            self.violations.append(f"{self.now:%m-%d %H:%M} {self.key}: buy {o.qty} {o.symbol} costs more than cash")
            return False
        if o.price is not None and o.price < 5:
            return False
        d = dict(symbol=o.symbol, side=o.side, qty=o.qty, type=o.type, price=o.price, duration=o.duration,
                 id=self.next_id, placed=self.now)
        self.next_id += 1
        self.orders.append(d)
        if reg:   # marketable orders fill right away at the current price
            if d["type"] == "market" or (d["type"] == "limit" and (
                    (d["side"] == "buy" and px <= d["price"]) or (d["side"] == "sell" and px >= d["price"]))):
                self._fill(d, px)
        return True

    def cancel_orders(self, symbol):
        n = len([o for o in self.orders if o["symbol"] == symbol])
        self.orders = [o for o in self.orders if o["symbol"] != symbol]
        self.n_cancel += n
        return n

    def _fill(self, o, px):
        s = o["symbol"]
        if o["side"] == "buy":
            p = self.pos.setdefault(s, {"shares": 0, "avg": 0.0})
            p["avg"] = (p["shares"] * p["avg"] + o["qty"] * px) / (p["shares"] + o["qty"])
            p["shares"] += o["qty"]
            self.cash -= o["qty"] * px + self.comm
        else:
            p = self.pos.get(s)
            q = min(o["qty"], p["shares"] if p else 0)
            if q < o["qty"]:
                self.violations.append(f"{self.now:%m-%d %H:%M} {self.key}: {o['type']} sell {o['qty']} {s} "
                                       f"filled only {q} (oversold)")
            if q == 0:
                self.orders.remove(o)
                return
            p["shares"] -= q
            self.cash += q * px - self.comm
            if p["shares"] == 0:
                del self.pos[s]
        t = self.now
        self.fills.append(Fill(s, o["side"], o["qty"], round(px, 2),
                               f"{t.month}/{t.day}/{t.year} {t:%I:%M:%S %p}".replace(" 0", " "), str(o["id"])))
        self.orders.remove(o)

    def advance(self, until):
        """Process every bar between the last run and `until` (the market moves between runs)."""
        bars = {s: b[(b.index > self.now) & (b.index <= until)] for s, b in self.m.bars.items()
                if any(o["symbol"] == s for o in self.orders)}
        stamps = sorted({t for b in bars.values() for t in b.index})
        for t in stamps:
            self.now = t
            if self.m.cal.session_of(t) != REGULAR:
                if t.time() >= dt.time(16, 0) or (t.date() in self.m.cal.early_closes and t.time() >= dt.time(13)):
                    self.orders = [o for o in self.orders if o["duration"] == "gtc"]   # Day orders expire
                continue
            for o in list(self.orders):
                b = bars.get(o["symbol"])
                if b is None or t not in b.index:
                    continue
                r = b.loc[t]
                if o["type"] == "market":
                    self._fill(o, float(r["open"]))
                elif o["type"] == "limit" and o["side"] == "buy" and r["low"] <= o["price"]:
                    self._fill(o, min(o["price"], float(r["open"])))
                elif o["type"] == "limit" and o["side"] == "sell" and r["high"] >= o["price"]:
                    self._fill(o, max(o["price"], float(r["open"])))
                elif o["type"] == "stop" and o["side"] == "sell" and r["low"] <= o["price"]:
                    self._fill(o, min(o["price"], float(r["open"])))
        self.now = until
        if self.m.cal.session_of(until) != REGULAR and until.time() >= dt.time(16, 0):
            self.orders = [o for o in self.orders if o["duration"] == "gtc"]


# ---------------------------------------------------------------------------------- checks
def check(cfg, cal, eng: Engine, b: SimBroker, st: State, now, out: list[str]):
    tag = f"{now:%m-%d %H:%M} {b.key}"
    acct = b.account()
    # 1. every managed open position has exit orders that cover it exactly
    for s, p in st.positions.items():
        if p["status"] != "open":
            continue
        held = acct.positions.get(s)
        legs = [o for o in b.orders if o["symbol"] == s and o["side"] == "sell"]
        q = sum(o["qty"] for o in legs)
        if held and p.get("legs_placed") and q != held.shares and not p.get("adding"):
            out.append(f"{tag}: {s} holds {held.shares} but exit orders cover {q} ({[(o['type'], o['qty']) for o in legs]})")
        if held and eng.can_trade() and not legs and not any(o["symbol"] == s for o in b.orders):
            out.append(f"{tag}: {s} open with no exit orders")
    # 2. held positions the bot doesn't know about (adoption should cover them)
    for s in acct.positions:
        if s not in st.positions and eng.can_trade():
            out.append(f"{tag}: {s} held but not managed by the bot")
    # 3. flat during event pauses
    for name, deadline, resume in news.event_windows(cfg, cal, now.date()):
        held = [s for s in acct.positions if st.positions.get(s, {}).get("kept_through") != name]
        if deadline <= now < resume and held and name != "own earnings":
            out.append(f"{tag}: still holding {sorted(held)} during '{name}' pause "
                       f"({deadline:%a %H:%M}-{resume:%a %H:%M})")
    # 4. exposure cap (only check right after entries)
    cap = cfg["sizing"]["max_total_exposure_pct"]
    if acct.equity and acct.exposure / acct.equity > cap + 0.08 and any(
            a.startswith("placed: buy") for a in eng.actions):
        out.append(f"{tag}: bought while exposure {acct.exposure / acct.equity:.0%} > cap {cap:.0%}")
    if acct.cash < -1:
        out.append(f"{tag}: negative cash {acct.cash:,.2f}")


# ---------------------------------------------------------------------------------- driver
def run(start: dt.date, end: dt.date, seed: int, out_dir: Path, night: bool = False, sets=()):
    cfg = load_config()
    from htmw_trader.cli import apply_override
    for kv in sets:
        apply_override(cfg, kv)
    cfg["execution"]["htmw_night_fills"] = night
    cfg["news"]["enabled"] = False
    cal = Calendar.from_config(cfg)
    m = Market(cfg, cal, start, end, seed)
    prov = SimProvider(m)
    rnd = random.Random(seed)
    accounts = {
        "lwhs": SimBroker(m, "lwhs", 35_474.09, {"SPY": (33, 770.11), "AVGO": (60, 315.49), "AMD": (38, 447.26),
                                                 "CRWV": (100, 48.05)}, 10.0, False),
        "apecon": SimBroker(m, "apecon", 59_919.06, {"AMD": (38, 447.67), "AVGO": (60, 315.49),
                                                     "CRWV": (100, 47.99)}, 1.0, True),
    }
    state_dir, rep_dir = out_dir / "state", out_dir / "reports"
    for d in (state_dir, rep_dir):
        d.mkdir(parents=True, exist_ok=True)
    problems, errors, summaries = [], [], []
    eq_curve = []
    first = dt.datetime.combine(m.days[0], dt.time(4), tzinfo=ET)
    for b in accounts.values():
        b.now = first
    # schedule: cron :05/:25/:45, gate 9:00-16:05 (or the night window), GitHub start delay 0-8 min
    from importlib.util import module_from_spec, spec_from_file_location
    spec = spec_from_file_location("gate", REPO / "scripts" / "gate.py")
    gate = module_from_spec(spec)
    spec.loader.exec_module(gate)
    times = []
    t = dt.datetime.combine(m.days[0], dt.time(0, 5), tzinfo=ET)
    end_t = dt.datetime.combine(m.days[-1], dt.time(20, 0), tzinfo=ET)
    while t <= end_t:
        if gate.in_window(t, night) and cal.is_trading_day(t.date() if t.hour < 20 else cal.trading_day_of(t)):
            times.append(t + dt.timedelta(minutes=rnd.choice([0, 1, 2, 3, 5, 8])))
        t += dt.timedelta(minutes=20)
    n_runs = 0
    for now in times:
        prov.now = now
        for key, b in accounts.items():
            b.advance(now)
            c = get_contest(cfg, key)
            st = State.load(state_dir, key)
            eng = Engine(cfg, c, b, prov, st, now, newsdesk=None)
            try:
                report = eng.run()
                st.save()
            except Exception as e:  # noqa: BLE001
                errors.append(f"{now:%m-%d %H:%M} {key}: {type(e).__name__}: {e}\n{traceback.format_exc()}")
                report = f"## {c['name']}\n**ERROR:** {e}\n"
            with open(rep_dir / f"{now:%Y-%m-%d}-live.md", "a") as f:
                f.write(report + "\n")
            check(cfg, cal, eng, b, st, now, problems)
            n_runs += 1
        if now.time() >= dt.time(15, 40) and now.time() < dt.time(16, 0) or now == times[-1]:
            eq_curve.append((now, {k: round(b.account().equity, 2) for k, b in accounts.items()}))
    # daily summaries
    for d in m.days:
        r = daily_summary.build(cfg, rep_dir, state_dir, d)
        if r is None:
            problems.append(f"{d}: no summary")
            continue
        subject, body = r
        sells = sum(1 for b in accounts.values() for f in b.fills if f.side == "sell"
                    and f.when.startswith(f"{d.month}/{d.day}/{d.year} "))
        listed = body.count("\n  ") and sum(1 for line in body.splitlines()
                                            if line.startswith("  ") and " @ " in line and "bought @" in line)
        summaries.append((d, subject, sells, listed))
        (out_dir / f"summary-{d}.txt").write_text(subject + "\n\n" + body)
    return dict(m=m, accounts=accounts, problems=problems, errors=errors, summaries=summaries, runs=n_runs,
                eq=eq_curve, state_dir=state_dir)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--start", default="2026-12-07")
    ap.add_argument("--end", default="2026-12-24")
    ap.add_argument("--seed", type=int, default=1)
    ap.add_argument("--night", action="store_true")
    ap.add_argument("--out", default=str(REPO / "reports" / "simulation"))
    ap.add_argument("--set", action="append", default=[])
    a = ap.parse_args()
    logging.basicConfig(level=logging.WARNING)
    out = Path(a.out)
    if out.exists():
        import shutil
        shutil.rmtree(out)
    r = run(dt.date.fromisoformat(a.start), dt.date.fromisoformat(a.end), a.seed, out, a.night, a.set)
    print(f"runs: {r['runs']}  scenario:")
    for n in r["m"].notes:
        print("  ", n)
    for k, b in r["accounts"].items():
        acct = b.account()
        buys = sum(1 for f in b.fills if f.side == "buy")
        sells = sum(1 for f in b.fills if f.side == "sell")
        st = json.loads((r["state_dir"] / f"{k}.json").read_text())
        reasons = defaultdict(int)
        for h in st["history"]:
            reasons[h.get("exit_reason", "?")] += 1
        print(f"\n[{k}] commissions {len(b.fills) * b.comm:,.0f} equity {acct.equity:,.2f} cash {acct.cash:,.2f} fills: {buys} buys / {sells} sells, "
              f"cancels {b.n_cancel}, orders counted {st['orders_placed']}, holding {sorted(acct.positions)}")
        print("   closed:", dict(reasons))
        for v in b.violations[:15]:
            print("   BROKER:", v)
        if len(b.violations) > 15:
            print(f"   ... {len(b.violations) - 15} more broker violations")
    print(f"\nengine errors: {len(r['errors'])}")
    for e in r["errors"][:3]:
        print(e)
    print(f"invariant problems: {len(r['problems'])}")
    for p in r["problems"][:40]:
        print("  ", p)
    print("\nsummaries (day, subject, sell fills, sold lines):")
    for d, s, n, listed in r["summaries"]:
        print(f"  {s}   sells={n} listed={listed}")
    return 0 if not r["errors"] else 1


if __name__ == "__main__":
    sys.exit(main())
