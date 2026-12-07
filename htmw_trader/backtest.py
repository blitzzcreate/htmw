"""Daily-bar backtester for the dip strategy.

Model (daily OHLCV, so intraday order of events is approximated conservatively):
- Dip day t: low_t <= prev_close * (1 - dip_min). "Stopped falling" proxy: entry = low_t * (1 + bounce),
  which must still be a dip within [dip_min, dip_max] and must have traded (<= high_t).
- With-market filter: sector or market ETF closed down at least with_market_ratio x the stock's dip
  (idiosyncratic drops deeper than idiosyncratic_skip_dip_pct are skipped, as live).
- Exits from day t+1: stop first if both stop and target trade in one bar (conservative), gaps fill at
  the open, time stop at the close of hold_days, flat at the close before macro events / holidays.
- Commissions: one buy + two exit legs per trade. Sizing, sector caps and cash reserve as live; the
  two-half scale-in and the online-news filter are not modelled (no historical headlines).
Data before Dec 6, 2026 has no overnight session; this model uses regular-session daily bars only.
"""
from __future__ import annotations

import datetime as dt
from dataclasses import dataclass
from pathlib import Path

import numpy as np
import pandas as pd

from .config import for_contest, reference_symbols
from .sessions import Calendar
from .signals import universe_ok
from .sizing import atr_pct, exit_levels, position_size


@dataclass
class BTTrade:
    symbol: str
    entry_day: dt.date
    entry: float
    shares: int
    target: float
    stop: float
    backup: float = 0.0
    exit_day: dt.date | None = None
    exit: float | None = None
    reason: str = ""

    @property
    def pnl(self) -> float:
        return (self.exit - self.entry) * self.shares if self.exit is not None else 0.0


def run_backtest(cfg: dict, contest: dict, daily: dict[str, pd.DataFrame], start: dt.date, end: dt.date,
                 out_dir: str | Path | None = None) -> dict:
    import re
    cfg = for_contest(cfg, contest)
    cal = Calendar.from_config(cfg)
    sig, bt, exc, exs = cfg["signal"], cfg["backtest"], cfg["execution"], cfg["exits"]
    commission = contest.get("commission", 0.0)
    bot = exc.get("exit_mode", "split") == "bot"
    legs = 2 if bot or exc["exit_split"] in (0, 1) else 3
    slip = bt.get("bot_stop_slippage_pct", 0.5) / 100     # the bot sees a stop only at its next run
    backup_pct = exc.get("backup_stop_extra_pct", 3.0) / 100
    be_trig, be_lock = exs.get("breakeven_trigger_pct"), exs.get("breakeven_lock_pct", 0.2) / 100
    keep_min = exs.get("event_keep_winners_min_gain_pct")
    u = cfg["universe"]
    days = sorted({d for df in daily.values() for d in df.index if start <= d <= end})
    cash = float(bt["start_equity"])
    open_t: dict[str, BTTrade] = {}
    closed: list[BTTrade] = []
    curve = []
    pat = re.compile(exs.get("flatten_macro_pattern") or ".", re.I)
    macro = {e["date"] for e in cfg["events"]["macro"] if pat.search(e["name"])}
    holidays = set(cfg["events"]["holidays"])

    def bar(sym, d):
        df = daily.get(sym)
        return df.loc[d] if df is not None and d in df.index else None

    def prev_close(sym, d):
        df = daily.get(sym)
        if df is None:
            return None
        p = df[df.index < d]
        return float(p["close"].iloc[-1]) if len(p) else None

    def day_ret(sym, d):
        b, pc = bar(sym, d), prev_close(sym, d)
        return None if b is None or pc is None else (float(b["close"]) / pc - 1) * 100

    for i, d in enumerate(days):
        nxt = days[i + 1] if i + 1 < len(days) else None
        macro_next = nxt is not None and any(d < m <= nxt for m in macro)
        holiday_next = nxt is not None and any(d < m <= nxt for m in holidays)
        flatten_today = macro_next or holiday_next
        # --- exits
        for sym, t in list(open_t.items()):
            b = bar(sym, d)
            if b is None:
                continue
            o, h, l, c = (float(b[k]) for k in ("open", "high", "low", "close"))
            exit_px = reason = None
            if l <= t.stop:
                exit_px = min(o, t.stop)
                if bot:   # sold at the next run, a little lower; the backup stop at HTMW caps the damage
                    exit_px = max(exit_px * (1 - slip), min(o, t.backup))
                reason = "break-even stop" if t.stop >= t.entry else "stop"
            elif h >= t.target:
                exit_px, reason = max(o, t.target), "target"
            elif cal.trading_days_between(t.entry_day, d) >= exs["hold_days"]:
                exit_px, reason = c, "time stop"
            elif flatten_today:
                winner = keep_min is not None and (c / t.entry - 1) * 100 >= keep_min
                if holiday_next or not winner:
                    exit_px, reason = c, "event flatten"
                else:                                   # hold the winner through it, stop at break-even
                    t.stop = max(t.stop, t.entry * (1 + be_lock))
            if exit_px is None and be_trig is not None and h >= t.entry * (1 + be_trig / 100):
                t.stop = max(t.stop, t.entry * (1 + be_lock))
            if exit_px is not None:
                t.exit_day, t.exit, t.reason = d, exit_px, reason
                cash += exit_px * t.shares - commission * (legs - 1)
                closed.append(open_t.pop(sym))
        # --- mark to market (pre-entry, for sizing)
        exposure = sum(float(bar(s, d)["close"] if bar(s, d) is not None else t.entry) * t.shares
                       for s, t in open_t.items())
        equity = cash + exposure
        # --- entries
        if not flatten_today:
            cands = []
            for sym in u["symbols"]:
                if sym in open_t:
                    continue
                hist = daily.get(sym)
                hist = hist[hist.index < d] if hist is not None else None
                if universe_ok(cfg, contest, hist):
                    continue
                b, pc = bar(sym, d), prev_close(sym, d)
                if b is None or pc is None:
                    continue
                low, high = float(b["low"]), float(b["high"])
                if low > pc * (1 - sig["dip_min_pct"] / 100):
                    continue
                entry = low * (1 + bt["confirm_bounce_pct"] / 100)
                dip = (entry / pc - 1) * 100
                max_wm = sig.get("dip_max_pct_with_market", sig["dip_max_pct"])
                if entry > high or not (-max_wm <= dip <= -sig["dip_min_pct"]):
                    continue
                refs = [day_ret(x, d) for x in (u["sector_of"].get(sym), u["market_symbol"]) if x]
                with_mkt = any(r is not None and r <= dip * sig["with_market_ratio"] for r in refs)
                if dip < -sig["dip_max_pct"] and not with_mkt:
                    continue
                if not with_mkt and dip <= -sig["idiosyncratic_skip_dip_pct"]:
                    continue
                cands.append((with_mkt, -dip, sym, entry, hist))
            for with_mkt, _, sym, entry, hist in sorted(cands, reverse=True):
                ex = exit_levels(cfg, entry, atr_pct(hist, cfg["exits"]["atr_days"]), sym)
                sec = u["sector_of"].get(sym, sym)
                sec_exp = sum(t.entry * t.shares for s2, t in open_t.items() if u["sector_of"].get(s2, s2) == sec)
                n_sec = sum(1 for s2 in open_t if u["sector_of"].get(s2, s2) == sec)
                if n_sec >= cfg["sizing"].get("max_positions_per_sector", 99):
                    continue
                shares, _ = position_size(cfg, contest, equity, cash, exposure, entry, ex.target_pct, ex.stop_pct,
                                          sec_exp)
                if shares == 0:
                    continue
                cash -= entry * shares + commission
                exposure += entry * shares
                open_t[sym] = BTTrade(sym, d, entry, shares, ex.target, ex.stop, ex.stop * (1 - backup_pct))
        mtm = sum(float(bar(s, d)["close"] if bar(s, d) is not None else t.entry) * t.shares
                  for s, t in open_t.items())
        curve.append((d, cash + mtm))

    for sym, t in open_t.items():  # close leftovers at last close
        df = daily[sym]
        t.exit_day, t.exit, t.reason = df.index[-1], float(df["close"].iloc[-1]), "end of test"
        closed.append(t)

    eq = pd.Series({d: v for d, v in curve}, name="strategy")
    spy = daily.get(u["market_symbol"])
    bench = None
    if spy is not None and len(eq):
        s = spy["close"].reindex(eq.index).ffill()
        bench = s / s.dropna().iloc[0] * bt["start_equity"]
    stats = _stats(closed, eq, bench, commission, legs)
    by_sym = {}
    for t in closed:
        s = by_sym.setdefault(t.symbol, [0, 0.0, 0])
        s[0] += 1
        s[1] += t.pnl - commission * legs
        s[2] += (t.pnl - commission * legs) > 0
    if out_dir:
        _write(out_dir, closed, eq, bench, stats)
    return {"stats": stats, "trades": closed, "equity": eq, "benchmark": bench, "by_symbol": by_sym}


def _stats(trades, eq, bench, commission, legs) -> dict:
    pnl = np.array([t.pnl - commission * legs for t in trades]) if trades else np.array([])
    wins, losses = pnl[pnl > 0], pnl[pnl <= 0]
    dd = (eq / eq.cummax() - 1).min() * 100 if len(eq) else 0.0
    out = {
        "trades": len(trades),
        "win_rate_pct": round(len(wins) / len(pnl) * 100, 1) if len(pnl) else 0.0,
        "avg_win": round(float(wins.mean()), 2) if len(wins) else 0.0,
        "avg_loss": round(float(losses.mean()), 2) if len(losses) else 0.0,
        "profit_factor": round(float(wins.sum() / -losses.sum()), 2) if len(losses) and losses.sum() else None,
        "total_return_pct": round((eq.iloc[-1] / eq.iloc[0] - 1) * 100, 2) if len(eq) else 0.0,
        "max_drawdown_pct": round(float(dd), 2),
        "exit_reasons": pd.Series([t.reason for t in trades]).value_counts().to_dict() if trades else {},
    }
    if bench is not None and len(bench.dropna()):
        b = bench.dropna()
        out["spy_return_pct"] = round((b.iloc[-1] / b.iloc[0] - 1) * 100, 2)
        out["spy_max_drawdown_pct"] = round(float((b / b.cummax() - 1).min() * 100), 2)
    return out


def _write(out_dir, trades, eq, bench, stats):
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    pd.DataFrame([{**t.__dict__, "pnl": round(t.pnl, 2)} for t in trades]).to_csv(out / "trades.csv", index=False)
    frame = pd.DataFrame({"strategy": eq})
    if bench is not None:
        frame["SPY"] = bench
    frame.to_csv(out / "equity.csv")
    try:
        import matplotlib
        matplotlib.use("Agg")
        import matplotlib.pyplot as plt
        fig, ax = plt.subplots(figsize=(10, 5))
        ax.plot(pd.to_datetime(frame.index), frame["strategy"], label="Dip strategy", color="#2a6fdb", lw=2)
        if "SPY" in frame:
            ax.plot(pd.to_datetime(frame.index), frame["SPY"], label="SPY buy & hold", color="#9aa0a6", lw=1.5)
        ax.set_title("Equity curve vs SPY")
        ax.set_ylabel("Equity ($)")
        ax.grid(alpha=0.3)
        ax.legend(frameon=False)
        for s in ("top", "right"):
            ax.spines[s].set_visible(False)
        fig.tight_layout()
        fig.savefig(out / "equity.png", dpi=120)
        plt.close(fig)
    except Exception:  # noqa: BLE001
        pass
    lines = ["# Backtest", "", "Daily-bar model; data before 2026-12-06 has no overnight session.", "",
             "| Metric | Value |", "|---|---|"] + [f"| {k} | {v} |" for k, v in stats.items()]
    (out / "summary.md").write_text("\n".join(lines) + "\n")


def symbols_needed(cfg) -> list[str]:
    return sorted(set(cfg["universe"]["symbols"]) | set(reference_symbols(cfg)))
