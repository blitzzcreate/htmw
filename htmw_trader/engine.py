"""Autonomous loop for one contest: reconcile -> forced exits -> new entries -> report."""
from __future__ import annotations

import datetime as dt
import logging

from . import news
from .broker.base import Account, Broker, Order
from .config import parse_hhmm
from .report import plan_text, scanner_table
from .scanner import load_market, make_plan, scan
from .sessions import REGULAR, Calendar, to_et
from .signals import READY
from .state import State

log = logging.getLogger(__name__)


class Engine:
    def __init__(self, cfg: dict, contest: dict, broker: Broker, provider, state: State, now=None):
        self.cfg, self.contest, self.broker, self.provider, self.st = cfg, contest, broker, provider, state
        self.cal = Calendar.from_config(cfg)
        self.now = to_et(now) if now else to_et(dt.datetime.now(dt.timezone.utc))
        self.today = self.cal.trading_day_of(self.now)
        self.session = self.cal.session_of(self.now)
        self.actions: list[str] = []
        self.dry = getattr(broker, "dry_run", False)

    # --- helpers -----------------------------------------------------------------------
    def act(self, msg: str):
        log.info(msg)
        self.actions.append(("[dry-run] " if self.dry else "") + msg)

    def can_trade(self) -> bool:
        return self.session == REGULAR or self.cfg["execution"]["htmw_night_fills"]

    def order(self, o: Order) -> bool:
        if self.st.data["orders_placed"] >= self.contest.get("max_trades", 10**9) - 5:
            self.act(f"SKIPPED {o.side} {o.symbol}: contest trade limit reached")
            return False
        ok = self.broker.place_order(o)
        if ok and not self.dry:
            self.st.count_order()
        px = f" @ {o.price:.2f}" if o.price else ""
        self.act(f"{'placed' if ok else 'FAILED'}: {o.side} {o.qty} {o.symbol} {o.type}{px} {o.duration.upper()}")
        return ok

    def place_exit_legs(self, sym: str, p: dict, shares: int):
        split = self.cfg["execution"]["exit_split"]
        t_sh = round(shares * split) if shares > 1 else 0
        if t_sh:
            self.order(Order(sym, "sell", t_sh, "limit", p["target"], "gtc"))
        self.order(Order(sym, "sell", shares - t_sh, "stop", p["stop"], "gtc"))
        p["legs_placed"] = not self.dry
        p["leg_shares"] = shares

    def sell_all(self, sym: str, shares: int, reason: str):
        self.broker.cancel_orders(sym)
        self.order(Order(sym, "sell", shares, "market"))
        if not self.dry:
            self.st.positions[sym]["status"] = "closing"
        self.act(f"exit {sym}: {reason}")

    # --- main ---------------------------------------------------------------------------
    def run(self) -> str:
        c = self.contest
        if not (c["start"] <= self.today <= c["end"]):
            return f"## {c['name']}\nContest not active on {self.today}.\n"
        acct = self.broker.account()
        orders = self.broker.open_orders()
        daily, intraday = load_market(self.cfg, self.provider,
                                      list(self.cfg["universe"]["symbols"]) + list(self.st.positions))
        self.reconcile(acct, orders)
        if self.can_trade():
            self.forced_exits(acct)
        cands = scan(self.cfg, c, self.cal, self.provider, self.now, daily, intraday)
        plans = self.entries(acct, cands) if self.can_trade() else []
        if not self.can_trade():
            self.act(f"market session is '{self.session}': HTMW fills only in the regular session — monitoring only")
        return self.render(acct, cands, plans)

    def reconcile(self, acct: Account, orders: list[Order]):
        held = acct.positions
        for sym, p in list(self.st.positions.items()):
            h = held.get(sym)
            shares = h.shares if h else 0
            if p["status"] == "pending":
                if shares > 0:
                    p.update(status="open", shares=shares, entry_price=h.avg_cost or p["limit_price"],
                             entry_day=str(self.today))
                    self.act(f"entry filled: {sym} {shares} sh @ {p['entry_price']:.2f}")
                    if self.can_trade():
                        self.place_exit_legs(sym, p, shares)
                elif not any(o.symbol == sym and o.side == "buy" for o in orders):
                    self.act(f"entry for {sym} not filled — dropped")
                    self.st.positions.pop(sym)
                continue
            if shares == 0:
                self.broker.cancel_orders(sym)
                self.st.close(sym, p.get("status_reason", "exit leg filled"), None, self.now)
                self.act(f"{sym} closed")
                continue
            if not self.can_trade():
                continue
            if p["status"] == "closing":
                if not any(o.symbol == sym for o in orders):
                    self.sell_all(sym, shares, "retry close")
                continue
            if not p.get("legs_placed"):
                self.place_exit_legs(sym, p, shares)
            elif shares < p.get("leg_shares", shares) and self.cfg["execution"]["sync_legs"]:
                self.sell_all(sym, shares, "one exit leg filled — closing the rest")

    def forced_exits(self, acct: Account):
        hold = self.cfg["exits"]["hold_days"]
        for sym, p in list(self.st.positions.items()):
            if p["status"] != "open" or sym not in acct.positions:
                continue
            days = self.cal.trading_days_between(dt.date.fromisoformat(p["entry_day"]), self.today)
            earn = news.next_earnings(self.provider.earnings(sym), self.today) \
                if self.cfg["exits"]["flatten_before_earnings"] else None
            reason = (f"time stop ({days} trading days)" if days >= hold else
                      news.flatten_reason(self.cfg, self.cal, self.now, earn))
            if reason:
                p["status_reason"] = reason
                self.sell_all(sym, acct.positions[sym].shares, reason)

    def entries(self, acct: Account, cands) -> list:
        blocked = news.entries_blocked(self.cfg, self.cal, self.now)
        cutoff = parse_hhmm(self.cfg["entry_timing"]["no_new_entries_after"])
        if blocked:
            self.act(f"no new entries: {blocked}")
        elif self.now.time() >= cutoff:
            self.act(f"no new entries after {cutoff:%H:%M}")
        if self.contest.get("end") and self.today >= self.contest["end"]:
            blocked = "contest ends today"
        plans = []
        exposure = acct.exposure + sum(p["shares"] * p["limit_price"] for p in self.st.positions.values()
                                       if p["status"] == "pending")
        cash = acct.cash
        for c in cands:
            if c.status != READY:
                continue
            plan, why = make_plan(self.cfg, self.contest, self.cal, c, self.now, acct.equity, cash, exposure)
            if plan is None:
                self.act(f"{c.symbol} ready but not sized: {why}")
                continue
            plans.append(plan)
            if blocked or self.now.time() >= cutoff:
                continue
            if c.symbol in acct.positions or c.symbol in self.st.positions:
                self.act(f"{c.symbol}: already held — never add to a position")
                continue
            if c.symbol in self.exited_today():
                self.act(f"{c.symbol}: exited earlier today — no same-day re-entry")
                continue
            if self.order(Order(c.symbol, "buy", plan.shares, "limit", plan.limit_price, "day")):
                exposure += plan.shares * plan.limit_price
                cash -= plan.shares * plan.limit_price
                if not self.dry:
                    self.st.positions[c.symbol] = {
                        "symbol": c.symbol, "status": "pending", "shares": plan.shares, "limit_price": plan.limit_price,
                        "target": plan.target, "stop": plan.stop, "time_stop": str(plan.time_stop),
                        "opened": self.now.isoformat(), "dip_pct": plan.dip_pct, "notes": plan.notes}
        return plans

    def exited_today(self) -> set[str]:
        return {h.get("symbol") for h in self.st.data["history"]
                if str(h.get("closed", ""))[:10] == str(self.now.date())}

    def render(self, acct: Account, cands, plans) -> str:
        c = self.contest
        lines = [f"## {c['name']}",
                 f"_{self.now:%Y-%m-%d %H:%M} ET · session **{self.session}** · trading day {self.today}_",
                 "",
                 f"Equity **${acct.equity:,.2f}** · cash ${acct.cash:,.2f} · exposure ${acct.exposure:,.0f} "
                 f"({acct.exposure / acct.equity * 100 if acct.equity else 0:.0f}% of equity, cap "
                 f"{self.cfg['sizing']['max_total_exposure_pct'] * 100:.0f}%) · orders placed {self.st.data['orders_placed']}"
                 f"/{c.get('max_trades')}", ""]
        if self.st.positions:
            lines += ["**Bot positions**", "", "| Symbol | Status | Shares | Entry | Target | Stop | Time stop |",
                      "|---|---|---|---|---|---|---|"]
            for s, p in self.st.positions.items():
                lines.append(f"| {s} | {p['status']} | {p['shares']} | {p.get('entry_price', p['limit_price']):.2f} "
                             f"| {p['target']:.2f} | {p['stop']:.2f} | {p['time_stop']} |")
            lines.append("")
        lines += ["**Actions**", ""] + [f"- {a}" for a in self.actions or ["none"]] + ["", "**Scanner**", "",
                                                                                     scanner_table(cands), ""]
        if plans:
            lines += ["**Trade plans**", ""] + [plan_text(p) + "\n" for p in plans]
        return "\n".join(lines)
