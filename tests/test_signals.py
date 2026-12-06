import datetime as dt

from htmw_trader.config import contest
from htmw_trader.news import entries_blocked, flatten_reason
from htmw_trader.scanner import make_plan, scan
from htmw_trader.sessions import ET
from htmw_trader.sizing import position_size


def at(day, hh, mm):
    return dt.datetime.combine(day, dt.time(hh, mm), tzinfo=ET)


def test_gap_down_waits_then_confirms(cfg, cal, market):
    day, daily, intra = market
    c = contest(cfg, "lwhs")
    early = {x.symbol: x for x in scan(cfg, c, cal, None, at(day, 9, 40), daily, intra)}["NVDA"]
    assert early.status == "watch" and "gap-down" in early.reason
    later = {x.symbol: x for x in scan(cfg, c, cal, None, at(day, 10, 27), daily, intra)}["NVDA"]
    assert later.status == "ready", later.reason
    assert later.with_market and later.sector == "SMH"
    assert -6 <= later.dip_pct <= -3


def test_plan_sizes_and_exits(cfg, cal, market):
    day, daily, intra = market
    c = contest(cfg, "lwhs")
    cand = {x.symbol: x for x in scan(cfg, c, cal, None, at(day, 10, 27), daily, intra)}["NVDA"]
    plan, why = make_plan(cfg, c, cal, cand, at(day, 10, 27), 100_000, 100_000, 0)
    assert plan, why
    cost = plan.shares * plan.limit_price
    assert 5000 <= cost <= 10000
    assert plan.target > plan.limit_price > plan.stop
    assert plan.target_shares + plan.stop_shares == plan.shares
    assert plan.time_stop == dt.date(2026, 12, 22)


def test_own_earnings_skip_and_small_miss(cfg, cal, market):
    from htmw_trader.signals import evaluate
    day, daily, intra = market
    c = contest(cfg, "lwhs")
    now = at(day, 10, 27)
    big = evaluate(cfg, c, cal, "NVDA", now, daily, intra, earnings=[{"date": day, "surprise_pct": -20.0}])
    assert big.status == "skip" and "own earnings" in big.reason
    small = evaluate(cfg, c, cal, "NVDA", now, daily, intra, earnings=[{"date": day, "surprise_pct": -2.0}])
    assert small.status == "ready" and "overreaction" in small.earnings_note
    soon = evaluate(cfg, c, cal, "NVDA", now, daily, intra,
                    earnings=[{"date": cal.next_trading_day(day), "surprise_pct": None}])
    assert soon.status == "skip"


def test_manual_flag(cfg, cal, market):
    from htmw_trader.signals import evaluate
    day, daily, intra = market
    cfg["news_flags"] = [{"symbol": "NVDA", "from": day, "until": day, "reason": "test"}]
    c = evaluate(cfg, contest(cfg, "lwhs"), cal, "NVDA", at(day, 10, 27), daily, intra, earnings=[])
    assert c.status == "skip" and "own news" in c.reason


def test_sizing_caps(cfg):
    c = contest(cfg, "lwhs")
    assert position_size(cfg, c, 100_000, 100_000, 0, 100, 4)[0] == 75
    assert position_size(cfg, c, 100_000, 100_000, 46_000, 100, 4)[0] == 0   # 50% exposure cap
    assert position_size(cfg, c, 300_000, 300_000, 0, 100, 4)[0] == 100       # $10K max


def test_event_flatten(cfg, cal):
    # FOMC 2026-12-09 -> flatten on 12-08 after 15:30, entries blocked 12-08 and 12-09
    assert flatten_reason(cfg, cal, at(dt.date(2026, 12, 8), 15, 35)) is not None
    assert flatten_reason(cfg, cal, at(dt.date(2026, 12, 8), 11, 0)) is None
    assert entries_blocked(cfg, cal, at(dt.date(2026, 12, 8), 10, 0))
    assert flatten_reason(cfg, cal, at(dt.date(2026, 12, 15), 15, 45)) is None
    # Christmas: flatten on the early close day 12-24 before 12:30
    assert flatten_reason(cfg, cal, at(dt.date(2026, 12, 24), 12, 35))
