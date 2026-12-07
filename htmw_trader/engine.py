"""Autonomous loop for one contest: reconcile -> forced exits -> new entries -> report."""
from __future__ import annotations

import datetime as dt
import logging

import pandas as pd

from . import news
from .broker.base import Account, Broker, Order
from .config import for_contest, parse_hhmm, scale_in_enabled
from .report import market_news, movers_table, plan_text, scanner_table
from .scanner import load_market, make_plan, scan
from .sessions import REGULAR, Calendar, to_et
from .signals import READY
from .state import State

log = logging.getLogger(__name__)


class Engine:
    def __init__(self, cfg: dict, contest: dict, broker: Broker, provider, state: State, now=None, newsdesk=None):
        cfg = for_contest(cfg, contest)        # the contest's own settings (e.g. LWHS: bigger positions)
        self.cfg, self.contest, self.broker, self.provider, self.st = cfg, contest, broker, provider, state
        self.news = newsdesk
        self.market_view = None
        self.prices: dict[str, float] = {}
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

    def night(self) -> dict:
        return self.cfg["execution"].get("night", {})

    def order(self, o: Order) -> bool:
        # the contest limit counts executed trades (fills), not orders that were later cancelled
        if self.st.data.get("trades_filled", 0) >= self.contest.get("max_trades", 10**9) - 5:
            self.act(f"SKIPPED {o.side} {o.symbol}: contest trade limit reached")
            return False
        if o.type == "market" and self.session != REGULAR and self.prices.get(o.symbol):
            # thin night markets: never send a market order, use a limit just through the last price
            off = self.night().get("limit_offset_pct", 0.5) / 100
            px = self.prices[o.symbol] * (1 - off if o.side == "sell" else 1 + off)
            o = Order(o.symbol, o.side, o.qty, "limit", round(px, 2), "day")
        ok = self.broker.place_order(o)
        if ok and not self.dry:
            self.st.count_order()
        px = f" @ {o.price:.2f}" if o.price else ""
        self.act(f"{'placed' if ok else 'FAILED'}: {o.side} {o.qty} {o.symbol} {o.type}{px} {o.duration.upper()}")
        return ok

    def bot_exits(self) -> bool:
        """exit_mode 'bot': the bot sells at the target and the stop itself (one sale = one commission);
        HTMW holds only a backup stop further down, in case the price collapses between runs."""
        return self.cfg["execution"].get("exit_mode", "split") == "bot"

    def place_exit_legs(self, sym: str, p: dict, shares: int):
        if self.bot_exits():
            backup = round(p["stop"] * (1 - self.cfg["execution"].get("backup_stop_extra_pct", 3.0) / 100), 2)
            ok = self.order(Order(sym, "sell", shares, "stop", backup, "gtc"))
            p.update(legs_placed=ok and not self.dry, leg_shares=shares, backup_stop=backup, exit_mode="bot")
            return ok
        split = self.cfg["execution"]["exit_split"]
        t_sh = round(shares * split) if shares > 1 else 0
        ok = True
        if t_sh:
            ok = self.order(Order(sym, "sell", t_sh, "limit", p["target"], "gtc"))
        ok = self.order(Order(sym, "sell", shares - t_sh, "stop", p["stop"], "gtc")) and ok
        # if a leg failed, the next run cancels whatever did go in and places both legs again
        p["legs_placed"] = ok and not self.dry
        p["leg_shares"] = shares
        return ok

    def sell_all(self, sym: str, shares: int, reason: str):
        self.act(f"selling {sym}: {reason}")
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
                                      list(self.cfg["universe"]["symbols"]) + list(self.st.positions)
                                      + list(acct.positions))
        self.daily = daily
        self.prices = {s: float(df[df.index <= self.now]["close"].iloc[-1])
                       for s, df in intraday.items() if len(df[df.index <= self.now])}
        if self.news is not None and self.news.enabled:
            self.market_view = self.news.market()
        self.reconcile(acct, orders)
        self.record_fills()
        if self.can_trade() and self.cfg["execution"].get("adopt_existing"):
            self.adopt(acct, orders)
        if self.can_trade():
            self.forced_exits(acct)
            self.watch_exits(acct)
            self.scale_in(acct, orders)
        cands = scan(self.cfg, c, self.cal, self.provider, self.now, daily, intraday, newsdesk=self.news)
        plans = self.entries(acct, cands) if self.can_trade() else []
        if not self.can_trade():
            self.act(f"market session is '{self.session}': no HTMW fills now — monitoring only")
        return self.render(acct, cands, plans)

    def record_fills(self):
        """Report orders HTMW executed (target/stop legs, entries, your own trades): what was bought or
        sold, at what price, and for sales the profit against the buy price. Each fill is reported once,
        including fills after the last run of a day (reported the next run, with their day)."""
        try:
            fills = self.broker.filled_orders()
        except Exception as e:  # noqa: BLE001 - reporting must never stop trading
            log.warning("could not read filled orders: %s", e)
            return
        first_time = "seen_fills" not in self.st.data
        seen = self.st.data.setdefault("seen_fills", [])
        fee = self.contest.get("commission", 0.0)
        since = self.cal.prev_trading_day(self.today)
        dated = [(pd.to_datetime(f.when, errors="coerce"), f) for f in fills]
        for when, f in sorted((x for x in dated if not pd.isna(x[0])), key=lambda x: x[0]):   # oldest first
            if f.key in seen:
                continue
            if when.date() < since or (first_time and when.date() < self.now.date()):
                if not self.dry:
                    seen.append(f.key)                 # older history: don't report, don't count
                continue
            if not self.dry:
                self.st.data["trades_filled"] = self.st.data.get("trades_filled", 0) + 1
            day = "" if when.date() == self.now.date() else f"{when:%a} "
            t = f" at {day}{when:%H:%M}" if when.hour or when.minute else (f" on {day.strip()}" if day else "")
            if f.side == "sell":
                rec = self.record_of(f.symbol)
                entry = rec.get("entry_price")
                pnl = f" (bought @ {entry:.2f}, P&L {(f.price - entry) * f.qty - fee:+,.2f}, " \
                      f"{(f.price / entry - 1) * 100:+.1f}%)" if entry else ""
                why = self.sale_reason(rec, f.price)
                self.act(f"sold: {f.qty} {f.symbol} @ {f.price:.2f}{t}{pnl}{' — ' + why if why else ''}")
            else:
                self.act(f"bought: {f.qty} {f.symbol} @ {f.price:.2f}{t}")
            if not self.dry:
                seen.append(f.key)
        del seen[:-500]

    def record_of(self, sym: str) -> dict:
        """The bot's record of a position: open, or the most recently closed one."""
        p = self.st.positions.get(sym)
        if p is None:
            p = next((h for h in reversed(self.st.data["history"]) if h.get("symbol", "") == sym), None)
        return p or {}

    def entry_price_of(self, sym: str) -> float | None:
        return self.record_of(sym).get("entry_price") or None

    @staticmethod
    def sale_reason(rec: dict, price: float) -> str:
        """Why a position was sold: the bot's own reason (time stop, event, news), else which exit leg."""
        if rec.get("status_reason"):
            return rec["status_reason"]
        if rec.get("target") and price >= rec["target"] * 0.995:
            return "target hit"
        if rec.get("stop") and price <= rec["stop"] * 1.005:
            return "stop hit"
        if rec.get("status") == "closing" or rec.get("exit_reason"):
            return "rest of the position after an exit order filled"
        return "sold outside the bot" if not rec else ""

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
                elif self.cfg["execution"].get("htmw_night_fills") and self.can_trade() and p.get("opened") and \
                        self.now - dt.datetime.fromisoformat(p["opened"]) > \
                        dt.timedelta(minutes=self.night().get("entry_ttl_minutes", 60)):
                    self.broker.cancel_orders(sym)
                    self.act(f"entry for {sym} unfilled after {self.night().get('entry_ttl_minutes', 60)}m — cancelled")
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
                if any(o.symbol == sym for o in orders):
                    self.broker.cancel_orders(sym)
                self.place_exit_legs(sym, p, shares)
            elif p.get("adding") and shares > p.get("leg_shares", shares):
                # second half filled: re-place both exit legs for the whole position
                self.broker.cancel_orders(sym)
                p.update(adding=0, add_shares=0, shares=shares, entry_price=h.avg_cost or p["entry_price"])
                self.act(f"second half filled: {sym} now {shares} sh @ {p['entry_price']:.2f}")
                self.place_exit_legs(sym, p, shares)
            elif p.get("adding") and not any(o.symbol == sym and o.side == "buy" for o in orders):
                p.update(adding=0, add_shares=0)
                self.act(f"{sym}: second-half order expired unfilled")
            elif shares < p.get("leg_shares", shares) and self.cfg["execution"]["sync_legs"]:
                self.sell_all(sym, shares, "one exit leg filled — closing the rest")

    def adopt(self, acct: Account, orders: list[Order]):
        """Take over positions the bot didn't open: cancel any old sell orders on them and give them
        the strategy's 50/50 target/stop orders, sized from the current price."""
        from .sizing import atr_pct, exit_levels
        for sym, h in acct.positions.items():
            if sym in self.st.positions or h.shares <= 0:
                continue
            px = self.prices.get(sym) or (h.market_value / h.shares if h.market_value else h.avg_cost)
            if not px:
                continue
            ex = exit_levels(self.cfg, px, atr_pct(getattr(self, "daily", {}).get(sym),
                                                    self.cfg["exits"]["atr_days"]), sym)
            p = {"symbol": sym, "status": "open", "shares": h.shares, "planned_shares": h.shares,
                 "add_shares": 0, "limit_price": px, "entry_price": h.avg_cost or px, "ref_price": px,
                 "target": ex.target, "stop": ex.stop, "entry_day": str(self.today), "opened": self.now.isoformat(),
                 "time_stop": str(self.cal.add_trading_days(self.today, self.cfg["exits"]["hold_days"])),
                 "adopted": True, "notes": "taken over from an existing position"}
            pnl = (px / h.avg_cost - 1) * 100 if h.avg_cost else 0.0
            self.act(f"taking over {sym}: {h.shares} sh, cost {h.avg_cost:.2f}, now {px:.2f} ({pnl:+.1f}%) "
                     f"-> target {ex.target:.2f} / stop {ex.stop:.2f}, time stop {p['time_stop']}")
            # always clear old sell orders first: HTMW refuses new ones while they cover the shares
            self.broker.cancel_orders(sym)
            self.place_exit_legs(sym, p, h.shares)
            if not self.dry:
                self.st.positions[sym] = p

    def forced_exits(self, acct: Account):
        hold = self.cfg["exits"]["hold_days"]
        for sym, p in list(self.st.positions.items()):
            if p["status"] != "open" or sym not in acct.positions:
                continue
            days = self.cal.trading_days_between(dt.date.fromisoformat(p["entry_day"]), self.today)
            earn = news.next_earnings_event(self.provider.earnings(sym), self.today) \
                if self.cfg["exits"]["flatten_before_earnings"] else None
            reason = f"time stop ({days} trading days)" if days >= hold else None
            if not reason and (w := news.flatten_event(self.cfg, self.cal, self.now, earn)):
                reason = f"{w[0]}: flat by {w[1]:%a %H:%M}, resume {w[2]:%a %H:%M}"
                if self.keep_through(sym, p, w[0], acct):
                    reason = None
            if not reason and self.news is not None and self.news.enabled and \
                    self.cfg.get("news", {}).get("exit_on_major_news", True):
                v = self.news.company(sym, {})
                if v.company_negative and v.severity == "major":
                    reason = f"major company news ({v.method}): {v.key_headline or v.reason}"
            if reason:
                p["status_reason"] = reason
                self.sell_all(sym, acct.positions[sym].shares, reason)

    def price_of(self, sym: str, acct: Account) -> float | None:
        """Latest price: the data feed, or HTMW's own positions page if the feed has nothing."""
        px = self.prices.get(sym)
        h = acct.positions.get(sym)
        if not px and h and h.shares and h.market_value:
            px = h.market_value / h.shares
        return px

    def gain_pct(self, sym: str, p: dict, acct: Account) -> float | None:
        px, entry = self.price_of(sym, acct), p.get("entry_price")
        return (px / entry - 1) * 100 if px and entry else None

    def keep_through(self, sym: str, p: dict, event: str, acct: Account) -> bool:
        """Hold a winner through a Fed/CPI-type release instead of selling it (and paying two commissions
        to get back in). Holidays, early closes and the stock's own earnings still mean selling."""
        keep = self.cfg["exits"].get("event_keep_winners_min_gain_pct")
        if keep is None or event in news.NON_MACRO_EVENTS:
            return False
        g = self.gain_pct(sym, p, acct)
        if g is None or g < keep:
            return False
        if p.get("kept_through") != event:
            p["kept_through"] = event
            be = round(p["entry_price"] * 1.002, 2)
            note = ""
            if p["stop"] < be:                      # lock in at least break-even while holding through it
                p["stop"] = be
                note = f", stop raised to break-even {be:.2f}"
                if not self.bot_exits():
                    self.broker.cancel_orders(sym)
                    self.place_exit_legs(sym, p, acct.positions[sym].shares)
            self.act(f"holding {sym} through {event} ({g:+.1f}%){note}")
        return True

    def watch_exits(self, acct: Account):
        """Move stops to break-even on winners; in exit_mode 'bot', sell at the target or the stop.
        Runs only when HTMW fills (regular session), so stops use regular-session prices."""
        ex = self.cfg["exits"]
        trig, lock = ex.get("breakeven_trigger_pct"), ex.get("breakeven_lock_pct", 0.2)
        for sym, p in list(self.st.positions.items()):
            if p["status"] != "open" or sym not in acct.positions or not p.get("legs_placed"):
                continue
            px, entry = self.price_of(sym, acct), p.get("entry_price")
            if not px or not entry:
                continue
            be = round(entry * (1 + lock / 100), 2)
            if trig is not None and px >= entry * (1 + trig / 100) and p["stop"] < be:
                p["stop"] = be
                self.act(f"{sym} up {(px / entry - 1) * 100:+.1f}%: stop raised to break-even {be:.2f}")
                if not self.bot_exits():
                    self.broker.cancel_orders(sym)
                    self.place_exit_legs(sym, p, acct.positions[sym].shares)
            if not self.bot_exits():
                continue
            reason = ("target hit" if px >= p["target"] else
                      ("break-even stop hit" if p["stop"] >= entry else "stop hit") if px <= p["stop"] else None)
            if reason:
                p["status_reason"] = reason
                self.sell_all(sym, acct.positions[sym].shares, f"{reason} @ {px:.2f}")

    def scale_in(self, acct: Account, orders: list[Order]):
        """Add the second half of a position, only while it is not losing and within the add window."""
        si = self.cfg["sizing"].get("scale_in", {})
        if not scale_in_enabled(self.cfg, self.contest):
            return
        for sym, p in self.st.positions.items():
            if p["status"] != "open" or not p.get("add_shares") or p.get("adding") or not p.get("legs_placed"):
                continue
            opened = dt.datetime.fromisoformat(p["opened"])
            px = self.prices.get(sym)
            if self.now > opened + dt.timedelta(minutes=si.get("window_minutes", 120)):
                p["add_shares"] = 0
                self.act(f"{sym}: add window passed — staying at {p['shares']} sh")
                continue
            if px is None or px < p["entry_price"] * (1 + si.get("min_gain_pct", 0.0) / 100):
                continue   # never add to a losing position
            if news.entries_blocked(self.cfg, self.cal, self.now) or (self.market_view and self.market_view.risk_off):
                continue
            limit = round(px * (1 + self.cfg["entry_timing"]["entry_limit_buffer_pct"] / 100), 2)
            if limit * p["add_shares"] > acct.cash - acct.equity * self.cfg["sizing"].get("cash_reserve_pct", 0):
                p["add_shares"] = 0
                continue
            if self.order(Order(sym, "buy", p["add_shares"], "limit", limit, "day")) and not self.dry:
                p["adding"] = p["add_shares"]
                self.act(f"{sym}: adding second half ({p['add_shares']} sh) — position is not losing")

    def sector_exposure(self, acct: Account) -> tuple[dict, dict]:
        sec_of = self.cfg["universe"]["sector_of"]
        dollars, count = {}, {}
        held = {s: (p.market_value or p.shares * p.avg_cost) for s, p in acct.positions.items()}
        for s, p in self.st.positions.items():
            if p["status"] == "pending":
                held[s] = held.get(s, 0) + p["shares"] * p["limit_price"]
            held[s] = max(held.get(s, 0), p.get("planned_shares", p["shares"]) * p.get("entry_price", p["limit_price"]))
        for s, v in held.items():
            sec = sec_of.get(s, s)
            dollars[sec] = dollars.get(sec, 0) + v
            count[sec] = count.get(sec, 0) + 1
        return dollars, count

    def entry_cutoff(self) -> str | None:
        """Too late to open a new position? Regular hours only: 15:30. Night trading: shortly before
        the next session break (8pm ET, Friday 8pm), since a break is when gaps happen."""
        if not self.cfg["execution"].get("htmw_night_fills"):
            cutoff = parse_hhmm(self.cfg["entry_timing"]["no_new_entries_after"])
            return f"no new entries after {cutoff:%H:%M}" if self.now.time() >= cutoff else None
        mins = self.night().get("entry_cutoff_minutes_before_break", 30)
        brk = self.cal.next_break(self.now)
        if brk - self.now < dt.timedelta(minutes=mins):
            return f"no new entries within {mins}m of the session break at {brk:%a %H:%M}"
        return None

    def entries(self, acct: Account, cands) -> list:
        blocked = news.entries_blocked(self.cfg, self.cal, self.now)
        if not blocked and self.market_view and self.market_view.risk_off and \
                self.cfg.get("news", {}).get("pause_on_risk_off", True):
            blocked = f"risk-off market news: {self.market_view.summary}"
        late = self.entry_cutoff()
        if blocked:
            self.act(f"no new entries: {blocked}")
        elif late:
            self.act(late)
        if self.contest.get("end") and self.today >= self.contest["end"]:
            blocked = "contest ends today"
        plans = []
        # count what is held, pending entries, and room reserved for second halves not yet added
        exposure = acct.exposure + sum(
            (p["shares"] if p["status"] == "pending" else 0) * p["limit_price"]
            + (p.get("add_shares", 0) or 0) * p.get("entry_price", p["limit_price"])
            for p in self.st.positions.values())
        cash = acct.cash
        sec_dollars, sec_count = self.sector_exposure(acct)
        sec_of = self.cfg["universe"]["sector_of"]
        for c in cands:
            if c.status != READY:
                continue
            sec = sec_of.get(c.symbol, c.symbol)
            if sec_count.get(sec, 0) >= self.cfg["sizing"].get("max_positions_per_sector", 99) and \
                    c.symbol not in acct.positions:
                self.act(f"{c.symbol} ready but {sec} already has {sec_count.get(sec, 0)} positions — diversifying")
                continue
            plan, why = make_plan(self.cfg, self.contest, self.cal, c, self.now, acct.equity, cash, exposure,
                                  sec_dollars.get(sec, 0.0))
            if plan is None:
                self.act(f"{c.symbol} ready but not sized: {why}")
                continue
            plans.append(plan)
            if blocked or late:
                continue
            if c.symbol in acct.positions or c.symbol in self.st.positions:
                self.act(f"{c.symbol}: already held — never add to a position")
                continue
            if c.symbol in self.exited_today():
                self.act(f"{c.symbol}: exited earlier today — no same-day re-entry")
                continue
            if self.order(Order(c.symbol, "buy", plan.first_shares, "limit", plan.limit_price, "day")):
                exposure += plan.shares * plan.limit_price
                cash -= plan.first_shares * plan.limit_price
                sec_dollars[sec] = sec_dollars.get(sec, 0) + plan.shares * plan.limit_price
                sec_count[sec] = sec_count.get(sec, 0) + 1
                if not self.dry:
                    self.st.positions[c.symbol] = {
                        "planned_shares": plan.shares, "add_shares": plan.shares - plan.first_shares,
                        "symbol": c.symbol, "status": "pending", "shares": plan.first_shares,
                        "limit_price": plan.limit_price,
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
                 f"{self.cfg['sizing']['max_total_exposure_pct'] * 100:.0f}%) · trades {self.st.data.get('trades_filled', 0)}"
                 f"/{c.get('max_trades')}", ""]
        if self.st.positions:
            lines += ["**Bot positions**", "", "| Symbol | Status | Shares | Entry | Target | Stop | Time stop |",
                      "|---|---|---|---|---|---|---|"]
            for s, p in self.st.positions.items():
                lines.append(f"| {s} | {p['status']} | {p['shares']} | {p.get('entry_price', p['limit_price']):.2f} "
                             f"| {p['target']:.2f} | {p['stop']:.2f} | {p['time_stop']} |")
            lines.append("")
        if self.market_view:
            lines += [market_news(self.market_view), ""]
        lines += ["**Actions**", ""] + [f"- {a}" for a in self.actions or ["none"]] + ["", "**Scanner**", "",
                                                                                     scanner_table(cands), "",
                                                                                     "**Biggest movers**", "",
                                                                                     movers_table(cands), ""]
        if plans:
            lines += ["**Trade plans**", ""] + [plan_text(p) + "\n" for p in plans]
        return "\n".join(lines)
