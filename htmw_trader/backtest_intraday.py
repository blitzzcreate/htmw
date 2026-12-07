"""Replay backtest of "buy the dip during the day, sell everything by the close" (config `strategy: daydip`).

Steps through each day's intraday bars (15-minute by default). At every step it runs the live bot's own
entry check (signals.evaluate) on the bars seen so far, buys the ready dips at that price, and from the next
bar on sells at the target or the stop. Whatever is still held at the close is sold at the last price.
Nothing is held overnight.
"""
from __future__ import annotations

import datetime as dt
import math
from pathlib import Path

import pandas as pd

from .config import for_contest
from .sessions import ET, Calendar
from .signals import READY, evaluate
from .sizing import exit_levels, position_size


def run_intraday_backtest(cfg: dict, contest: dict, daily: dict, intraday: dict, start: dt.date, end: dt.date,
                          out_dir: str | Path | None = None) -> dict:
    cfg = for_contest(cfg, contest)
    dd_cfg = cfg.get("daydip", {})
    cal = Calendar.from_config(cfg)
    fee = contest.get("commission", 0.0)
    buf = cfg["entry_timing"]["entry_limit_buffer_pct"] / 100 * dd_cfg.get("entry_fill_share_of_buffer", 0.5)
    style = dd_cfg.get("exit_style", "split")           # split: half at a resting target, half at a resting stop
    #                                                    full: all at a resting target; the stop is checked each step
    split = cfg["execution"]["exit_split"]
    be_trig = cfg["exits"].get("breakeven_trigger_pct")
    be_lock = cfg["exits"].get("breakeven_lock_pct", 0.0)
    cutoff = dt.time.fromisoformat(dd_cfg.get("last_entry", "15:15"))
    max_sector = cfg["sizing"].get("max_positions_per_sector", 99)
    syms = list(cfg["universe"]["symbols"])
    # intraday bars per symbol per day (regular session only)
    by_day: dict[str, dict] = {}
    for s, df in intraday.items():
        reg = df[(df.index.time >= dt.time(9, 30)) & (df.index.time < dt.time(16, 0))]
        by_day[s] = {d: g for d, g in reg.groupby(reg.index.date)}
    mkt = cfg["universe"]["market_symbol"]
    days = sorted(d for d in by_day.get(mkt, {}) if start <= d <= end and cal.is_trading_day(d))
    if not days:
        raise SystemExit("no intraday bars in the backtest window")
    step = pd.Timedelta(dd_cfg.get("step", "15min"))
    equity = start_eq = cfg["backtest"]["start_equity"]
    curve, trades = [], []

    for day in days:
        prev_daily = {s: df[df.index < day] for s, df in daily.items()}
        today = {s: g[day] for s, g in by_day.items() if day in g}
        if mkt not in today:
            continue
        times = today[mkt].index
        steps = pd.date_range(times[0] + step, times[-1] + step, freq=step)
        cash = equity
        pos: dict[str, dict] = {}          # open today
        done: set[str] = set()             # one trade per stock per day
        for now in steps:
            seen = {s: g[g.index < now] for s, g in today.items()}
            # 1) exits on the bar that just finished
            for s, p in list(pos.items()):
                b = seen.get(s)
                if b is None or not len(b) or b.index[-1] <= p["entered"]:
                    continue
                bar = b.iloc[-1]
                lo, hi, last = float(bar["low"]), float(bar["high"]), float(bar["close"])
                for leg in p["legs"]:
                    if leg["sh"] <= 0:
                        continue
                    if leg["kind"] == "target" and hi >= p["target"]:        # resting limit: fills when touched
                        _sell(p, leg, p["target"], "target", fee)
                    elif leg["kind"] == "stop" and lo <= p["stop"]:          # resting stop: fills when touched
                        _sell(p, leg, min(float(bar["open"]), p["stop"]), "stop", fee)
                    elif leg["kind"] == "both":
                        if hi >= p["target"]:                                # resting limit for all the shares
                            _sell(p, leg, p["target"], "target", fee)
                        elif last <= p["stop"]:                              # bot checks the stop every step
                            _sell(p, leg, last, "stop", fee)
                if be_trig and hi >= p["entry"] * (1 + be_trig / 100):
                    p["stop"] = max(p["stop"], round(p["entry"] * (1 + be_lock / 100), 2))
                if all(leg["sh"] <= 0 for leg in p["legs"]):
                    cash += p["proceeds"]
                    trades.append(_closed(day, s, p))
                    pos.pop(s)
            # 2) entries, using the live entry check on what has been seen so far
            if now.time() > cutoff:
                continue
            ready = []
            for s in syms:
                if s in pos or s in done or s not in seen or not len(seen[s]):
                    continue
                pc = prev_daily.get(s)
                if pc is None or len(pc) < 2:
                    continue
                if float(seen[s]["close"].iloc[-1]) / float(pc["close"].iloc[-1]) - 1 > -cfg["signal"]["dip_min_pct"] / 100:
                    continue                                   # cheap pre-check: no dip
                c = evaluate(cfg, contest, cal, s, now, prev_daily, seen, provider=None, earnings=[])
                if c.status == READY:
                    ready.append(c)
            ready.sort(key=lambda c: -c.score)
            for c in ready:
                sec = c.sector or c.symbol
                if sum(1 for p in pos.values() if p["sector"] == sec) >= max_sector:
                    continue
                entry = c.price * (1 + buf)
                ex = exit_levels(cfg, entry, c.atr_pct, c.symbol)
                exposure = sum(p["entry"] * p["shares_left"] for p in pos.values())
                sector_exp = sum(p["entry"] * p["shares_left"] for p in pos.values() if p["sector"] == sec)
                eq_now = cash + exposure
                shares, _ = position_size(cfg, contest, eq_now, cash, exposure, entry, ex.target_pct, ex.stop_pct,
                                          sector_exp)
                if shares < 1:
                    continue
                cash -= shares * entry + fee
                if style == "split" and shares > 1:
                    t_sh = round(shares * split)
                    legs = [{"kind": "target", "sh": t_sh}, {"kind": "stop", "sh": shares - t_sh}]
                else:
                    legs = [{"kind": "both", "sh": shares}]
                pos[c.symbol] = {"entry": entry, "shares": shares, "target": ex.target, "stop": ex.stop,
                                 "legs": legs, "proceeds": 0.0, "fees": fee, "entry_fee": fee, "sector": sec, "entered": seen[c.symbol].index[-1],
                                 "time": now, "dip": c.dip_pct, "exits": []}
                done.add(c.symbol)
        # 3) the close: sell whatever is left at the last price
        for s, p in pos.items():
            last = float(today[s]["close"].iloc[-1]) if s in today else p["entry"]
            for leg in p["legs"]:
                if leg["sh"] > 0:
                    _sell(p, leg, last, "close", fee)
            cash += p["proceeds"]
            trades.append(_closed(day, s, p))
        equity = cash
        curve.append((day, equity))

    eq = pd.Series([e for _, e in curve], index=[d for d, _ in curve], dtype=float)
    ddown = float(((eq / eq.cummax()) - 1).min() * 100) if len(eq) else 0.0
    wins = [t for t in trades if t["pnl"] > 0]
    gw, gl = sum(t["pnl"] for t in wins), -sum(t["pnl"] for t in trades if t["pnl"] <= 0)
    spy = daily[mkt][(daily[mkt].index >= days[0]) & (daily[mkt].index <= days[-1])]["close"]
    exits = pd.Series([w for t in trades for w in t["exits"]]).value_counts().to_dict() if trades else {}
    stats = {"total_return_pct": round((equity / start_eq - 1) * 100, 2), "max_drawdown_pct": round(ddown, 2),
             "trades": len(trades), "win_rate_pct": round(len(wins) / len(trades) * 100, 1) if trades else 0.0,
             "profit_factor": round(gw / gl, 2) if gl else float("inf"),
             "avg_trade_pct": round(sum(t["pct"] for t in trades) / len(trades), 2) if trades else 0.0,
             "commissions": round(sum(t["fees"] for t in trades), 2), "exits": exits,
             "days": len(days), "first_day": str(days[0]), "last_day": str(days[-1]),
             "spy_return_pct": round((float(spy.iloc[-1]) / float(spy.iloc[0]) - 1) * 100, 2) if len(spy) > 1 else 0.0,
             "end_equity": round(equity, 2)}
    by_symbol: dict[str, list] = {}
    for t in trades:
        r = by_symbol.setdefault(t["symbol"], [0, 0.0, 0])
        r[0] += 1
        r[1] += t["pnl"]
        r[2] += t["pnl"] > 0
    if out_dir:
        out = Path(out_dir)
        out.mkdir(parents=True, exist_ok=True)
        eq.rename("equity").to_csv(out / "equity.csv", index_label="date")
        pd.DataFrame(trades).to_csv(out / "trades.csv", index=False)
        s = stats
        (out / "summary.md").write_text("\n".join([
            f"## Intraday dip backtest, flat every night: {s['first_day']} to {s['last_day']} ({contest['key']}, "
            f"{dd_cfg.get('step', '15min')} checks, {style} exits)", "",
            f"- Return **{s['total_return_pct']:+.2f}%** (SPY {s['spy_return_pct']:+.2f}%), max drawdown "
            f"{s['max_drawdown_pct']}%, end equity ${s['end_equity']:,.0f}",
            f"- {s['trades']} trades over {s['days']} days, win rate {s['win_rate_pct']}%, profit factor "
            f"{s['profit_factor']}, average {s['avg_trade_pct']:+.2f}% a trade",
            f"- Exits (per order): {s['exits']} · commissions ${s['commissions']:,.0f}", ""]))
    return {"stats": stats, "trades": trades, "equity": eq, "by_symbol": by_symbol}


def _sell(p: dict, leg: dict, px: float, why: str, fee: float):
    p["proceeds"] += leg["sh"] * px - fee
    p["fees"] += fee
    p["exits"].append(why)
    leg["sh"] = 0


def _closed(day, s, p) -> dict:
    cost = p["entry"] * p["shares"]
    pnl = p["proceeds"] - cost - p["entry_fee"]          # proceeds are already net of the exit commissions
    return {"day": day, "symbol": s, "time": p["time"].strftime("%H:%M"), "dip": p["dip"], "shares": p["shares"],
            "entry": round(p["entry"], 2), "pnl": round(pnl, 2), "pct": round(pnl / cost * 100, 2),
            "exits": p["exits"], "fees": p["fees"]}
