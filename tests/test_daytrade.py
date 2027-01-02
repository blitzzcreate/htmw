"""Day trading: picks before the open, buys at the open, target/stop, flat by the close."""
import datetime as dt

import pandas as pd
import pytest

from htmw_trader.broker.paper import PaperBroker
from htmw_trader.config import contest
from htmw_trader.daytrade import DayTrader, levels, rank_picks, run_daytrade_backtest
from htmw_trader.sessions import ET
from htmw_trader.state import State

from .conftest import make_daily, make_intraday
from .test_engine import FakeProvider

DAY = dt.date(2026, 12, 15)        # Tuesday


def at(hh, mm, day=DAY):
    return dt.datetime.combine(day, dt.time(hh, mm), tzinfo=ET)


@pytest.fixture
def dcfg(cfg):
    cfg["strategy"] = "day"
    cfg["universe"].update(symbols=["NVDA", "AMD", "MSFT"], etfs=[], market_symbol="SPY",
                           sectors={"SMH": ["NVDA", "AMD"], "XLK": ["MSFT"]})
    cfg["news"]["enabled"] = False
    return cfg


def _dip(df, pct):
    df = df.copy()
    df.iloc[-1, df.columns.get_loc("close")] = df["close"].iloc[-2] * (1 + pct / 100)
    df.iloc[-1, df.columns.get_loc("low")] = df["close"].iloc[-1] * 0.995
    return df


@pytest.fixture
def mkt(dcfg, cal):
    """Monday: NVDA -4% with chips -2.5%; AMD -1% (no dip); MSFT flat. Tuesday's bars from 9:30."""
    prev = cal.prev_trading_day(DAY)
    daily = {s: make_daily(cal, prev, seed=i) for i, s in enumerate(["NVDA", "AMD", "MSFT", "SPY", "SMH", "XLK"])}
    daily["NVDA"] = _dip(daily["NVDA"], -4.0)
    daily["AMD"] = _dip(daily["AMD"], -1.0)
    daily["SMH"] = _dip(daily["SMH"], -2.5)
    for s in ("MSFT", "SPY", "XLK"):
        daily[s] = _dip(daily[s], 0.0)
    intra = {s: make_intraday(DAY, float(df["close"].iloc[-1]), [1.0] * 24) for s, df in daily.items()}
    return daily, intra


def _pass(cfg, daily, intra, tmp_path, now, prices=None, desk=None):
    prices = prices or {s: float(df["close"].iloc[-1]) for s, df in intra.items()}
    intra = {s: df[df.index <= now] for s, df in intra.items()}
    b = PaperBroker(tmp_path / "b.json", prices, commission=10)
    st = State.load(tmp_path, "lwhs")
    eng = DayTrader(cfg, contest(cfg, "lwhs"), b, FakeProvider(daily, intra), st, now, newsdesk=desk)
    out = eng.run()
    st.save()
    return out, st, b


def test_rank_picks_wants_yesterdays_dip(dcfg, mkt, cal):
    daily, _ = mkt
    picks, why = rank_picks(dcfg, contest(dcfg, "lwhs"), daily, cal.prev_trading_day(DAY))
    assert [p.symbol for p in picks] == ["NVDA"]
    assert picks[0].market_driven and picks[0].dip_pct == pytest.approx(-4.0, abs=0.01)
    assert why["AMD"] == "no dip"


def test_levels_scale_with_volatility(dcfg):
    dc = dcfg["daytrade"]
    assert levels(dc, 1.0) == (dc["min_target_pct"], dc["min_stop_pct"])        # calm stock: floors
    assert levels(dc, 20.0) == (dc["max_target_pct"], dc["max_stop_pct"])       # wild stock: caps
    t, s = levels(dc, 4.0)
    assert t > s                                                                  # target wider than the stop


def test_full_day_target(dcfg, mkt, tmp_path):
    daily, intra = mkt
    # before the open: picks only, no orders
    out, st, b = _pass(dcfg, daily, intra, tmp_path, at(8, 30))
    assert "picks for today: NVDA" in out and not b.open_orders() and not b.account().positions
    # at the open: buys a large position (88% of equity / 1 pick, capped at $25K and 25% of equity)
    out, st, b = _pass(dcfg, daily, intra, tmp_path, at(9, 31))
    assert "buying NVDA" in out
    pos = b.account().positions["NVDA"]
    assert 24_000 <= pos.shares * pos.avg_cost <= 25_000
    # next pass: the fill is seen and a limit sell rests at the target
    out, st, b = _pass(dcfg, daily, intra, tmp_path, at(9, 33))
    p = st.positions["NVDA"]
    assert p["status"] == "open" and p["target"] > p["entry_price"] > p["stop"]
    legs = b.open_orders()
    assert [(o.type, o.qty, o.price) for o in legs] == [("limit", pos.shares, p["target"])]
    # price reaches the target: HTMW fills the limit, the bot books it
    prices = {s: float(df["close"].iloc[-1]) for s, df in intra.items()} | {"NVDA": p["target"] + 0.05}
    out, st, b = _pass(dcfg, daily, intra, tmp_path, at(10, 15), prices)
    assert "NVDA" not in b.account().positions and "NVDA" not in st.positions
    assert st.data["history"][-1]["exit_reason"] == "target hit"
    # a later pass doesn't buy NVDA again
    out, st, b = _pass(dcfg, daily, intra, tmp_path, at(10, 35))
    assert "buying" not in out


def test_stop_and_close_out(dcfg, mkt, tmp_path):
    daily, intra = mkt
    _pass(dcfg, daily, intra, tmp_path, at(8, 30))
    _pass(dcfg, daily, intra, tmp_path, at(9, 31))
    out, st, b = _pass(dcfg, daily, intra, tmp_path, at(9, 33))
    p = st.positions["NVDA"]
    base = {s: float(df["close"].iloc[-1]) for s, df in intra.items()}
    # slips below the stop: the bot cancels the target and sells at market
    low = dict(base, NVDA=p["stop"] - 0.1)
    intra_low = dict(intra)
    nv = intra["NVDA"].copy()
    nv["close"] = p["stop"] - 0.1
    intra_low["NVDA"] = nv
    out, st, b = _pass(dcfg, daily, intra_low, tmp_path, at(11, 0), low)
    assert "stop hit" in out and "NVDA" not in b.account().positions
    out, st, b = _pass(dcfg, daily, intra_low, tmp_path, at(11, 20), low)
    assert "NVDA" not in st.positions and "stop hit" in st.data["history"][-1]["exit_reason"]


def test_everything_sold_before_the_close(dcfg, mkt, tmp_path):
    import json
    daily, intra = mkt
    prices = {s: float(df["close"].iloc[-1]) for s, df in intra.items()}
    # something bought by hand earlier, plus the day's pick
    (tmp_path / "b.json").write_text(json.dumps({
        "cash": 90000, "positions": {"MSFT": {"shares": 20, "avg_cost": prices["MSFT"]}}, "orders": [], "next_id": 1}))
    _pass(dcfg, daily, intra, tmp_path, at(8, 30), prices)
    out, st, b = _pass(dcfg, daily, intra, tmp_path, at(9, 31), prices)
    assert "selling MSFT" in out and "MSFT" not in b.account().positions      # not today's day trade
    assert "NVDA" in b.account().positions
    out, st, b = _pass(dcfg, daily, intra, tmp_path, at(15, 35), prices)
    assert "end of day" not in out and "NVDA" in b.account().positions        # still trading at 15:35
    out, st, b = _pass(dcfg, daily, intra, tmp_path, at(15, 40), prices)      # 25 stocks: selling starts 15:40
    assert "end of day" in out
    assert not b.account().positions and not b.open_orders()
    # after the close: no orders at all
    out, st, b = _pass(dcfg, daily, intra, tmp_path, at(16, 10), prices)
    assert "placed" not in out


def test_shaky_open_waits_for_a_bounce(dcfg, mkt, tmp_path):
    daily, intra = mkt
    pc = float(daily["NVDA"]["close"].iloc[-1])
    # opens 2% lower, keeps sliding to -3% by 9:40, then a higher low and a bounce by 9:50
    intra = dict(intra, NVDA=make_intraday(DAY, pc, [0.98, 0.975, 0.97, 0.972, 0.975, 0.978, 0.98, 0.982]))
    _pass(dcfg, daily, intra, tmp_path, at(8, 30))
    out, st, b = _pass(dcfg, daily, intra, tmp_path, at(9, 31), {"NVDA": pc * 0.98})
    assert "buying" not in out and st.data["day"]["picks"][0]["when"] == "wait"
    out, st, b = _pass(dcfg, daily, intra, tmp_path, at(9, 46), {"NVDA": pc * 0.97})
    assert "buying" not in out                                        # still falling
    out, st, b = _pass(dcfg, daily, intra, tmp_path, at(9, 51), {"NVDA": pc * 0.975})
    assert "buying NVDA" in out and "higher low" in out


def test_no_picks_without_a_dip(dcfg, mkt, tmp_path):
    daily, intra = mkt
    daily = dict(daily, NVDA=_dip(daily["NVDA"], 0.5))
    out, st, b = _pass(dcfg, daily, intra, tmp_path, at(8, 30))
    assert "no trades today" in out
    out, st, b = _pass(dcfg, daily, intra, tmp_path, at(9, 31))
    assert "buying" not in out and not b.account().positions


def test_backtest_runs_on_daily_and_hourly_bars(dcfg, cal):
    import numpy as np
    days = []
    d = dt.date(2026, 6, 1)
    while len(days) < 120:
        if cal.is_trading_day(d):
            days.append(d)
        d += dt.timedelta(days=1)
    rng = np.random.default_rng(3)
    daily = {}
    for s in ["NVDA", "AMD", "MSFT", "SPY", "SMH", "XLK"]:
        c = 100 * np.cumprod(1 + rng.normal(0, 0.02, len(days)))
        o = np.r_[c[0], c[:-1]] * (1 + rng.normal(0, 0.003, len(days)))
        daily[s] = pd.DataFrame({"open": o, "high": np.maximum(o, c) * 1.01, "low": np.minimum(o, c) * 0.99,
                                 "close": c, "volume": 5e6}, index=days)
    res = run_daytrade_backtest(dcfg, contest(dcfg, "lwhs"), daily, days[30], days[-1])
    s = res["stats"]
    assert s["trades"] > 0 and set(s["exits"]) <= {"target", "stop", "close"}
    assert s["commissions"] == s["trades"] * 20
    # every trade is opened and closed the same day
    assert all(t["day"] in days for t in res["trades"])


def test_intraday_replay_buys_the_dip_and_is_flat_by_the_close(cfg, market):
    from htmw_trader.backtest_intraday import run_intraday_backtest
    day, daily, intra = market
    cfg["daydip"]["step"] = "5min"
    daily = {s: df.copy() for s, df in daily.items()}
    for s, df in intra.items():               # the day's own daily bar, for the SPY return line
        daily[s].loc[day] = [df["open"].iloc[0], df["high"].max(), df["low"].min(), df["close"].iloc[-1], 1e6]
    res = run_intraday_backtest(cfg, contest(cfg, "lwhs"), daily, intra, day, day)
    nv = [t for t in res["trades"] if t["symbol"] == "NVDA"]
    assert len(nv) == 1 and nv[0]["time"] >= "10:00"            # waited for the higher low, not the open
    assert set(nv[0]["exits"]) <= {"target", "stop", "close"} and len(nv[0]["exits"]) == 2   # two exit orders
    assert res["stats"]["days"] == 1


def test_bad_news_waits_for_a_bounce_instead_of_skipping(dcfg, mkt, tmp_path):
    from htmw_trader.headlines import CompanyVerdict

    from .test_strategy_v3 import FakeDesk
    daily, intra = mkt
    desk = FakeDesk({"NVDA": CompanyVerdict("NVDA", True, "major", reason="probe", key_headline="SEC probe")})
    out, st, b = _pass(dcfg, daily, intra, tmp_path, at(8, 30), desk=desk)
    r = st.data["day"]["picks"][0]
    assert r["symbol"] == "NVDA" and r["when"] == "wait" and "SEC probe" in r["why"]
    out, st, b = _pass(dcfg, daily, intra, tmp_path, at(9, 31), desk=desk)
    assert "buying" not in out                         # not at the open: only after it shows a bounce


def test_no_buys_after_ten(dcfg, mkt, tmp_path):
    daily, intra = mkt
    _pass(dcfg, daily, intra, tmp_path, at(9, 25))
    out, st, b = _pass(dcfg, daily, intra, tmp_path, at(10, 1))       # first pass after the open is too late
    assert "buying" not in out and "SKIPPED NVDA" in out and not b.account().positions


def test_unmanaged_positions_kept_until_the_sell_off_after_the_morning(dcfg, mkt, tmp_path):
    import json
    daily, intra = mkt
    prices = {s: float(df["close"].iloc[-1]) for s, df in intra.items()}
    (tmp_path / "b.json").write_text(json.dumps({
        "cash": 90000, "positions": {"MSFT": {"shares": 20, "avg_cost": prices["MSFT"]}}, "orders": [], "next_id": 1}))
    out, st, b = _pass(dcfg, daily, intra, tmp_path, at(13, 20), prices)
    assert "MSFT" in b.account().positions
    out, st, b = _pass(dcfg, daily, intra, tmp_path, at(15, 55), prices)
    assert "MSFT" not in b.account().positions


def test_swing_leftovers_wait_for_the_sell_off(dcfg, mkt, tmp_path):
    """Positions from the older strategy (bought today, own exit orders) aren't treated as day trades."""
    import json
    daily, intra = mkt
    prices = {s: float(df["close"].iloc[-1]) for s, df in intra.items()}
    (tmp_path / "b.json").write_text(json.dumps({
        "cash": 90000, "positions": {"MSFT": {"shares": 20, "avg_cost": prices["MSFT"]}}, "orders": [], "next_id": 1}))
    st = State.load(tmp_path, "lwhs")
    st.positions["MSFT"] = {"symbol": "MSFT", "status": "pending", "shares": 20, "limit_price": prices["MSFT"],
                            "target": 999.0, "stop": 1.0, "time_stop": "2026-12-18"}
    st.save()
    out, st, b = _pass(dcfg, daily, intra, tmp_path, at(13, 20), prices)
    assert "MSFT" in b.account().positions and "selling" not in out and st.positions["MSFT"]["status"] == "open"
    out, st, b = _pass(dcfg, daily, intra, tmp_path, at(15, 55), prices)
    assert "MSFT" not in b.account().positions and "end of day" in out


def _with_today(daily, changes):
    daily = dict(daily)
    for s, chg in changes.items():
        df = daily[s]
        pc = float(df["close"].iloc[-1])
        today = pd.DataFrame({"open": pc, "high": pc, "low": pc * (1 + chg / 100) * 0.995, "close": pc * (1 + chg / 100),
                              "volume": 5e6}, index=[DAY])
        daily[s] = pd.concat([df, today])
    return daily


def test_start_now_buys_todays_drops_at_once(dcfg, mkt, tmp_path):
    import json
    daily, intra = mkt
    daily = _with_today(daily, {"NVDA": -3.0, "AMD": -2.5, "SMH": -2.0, "MSFT": 0.0, "SPY": -0.5, "XLK": 0.0})
    pcs = {s: float(daily[s]["close"].iloc[-1]) for s in daily}
    intra = {s: make_intraday(DAY, pcs[s], [1.0] * 50) for s in daily}
    prices = {s: pcs[s] for s in daily}
    # AMD was already bought (e.g. by an earlier run): taken over, not bought again
    (tmp_path / "b.json").write_text(json.dumps({
        "cash": 80000, "positions": {"AMD": {"shares": 100, "avg_cost": pcs["AMD"]}}, "orders": [], "next_id": 1}))
    dcfg["daytrade"]["pick_from"] = "today"
    out, st, b = _pass(dcfg, daily, intra, tmp_path, at(13, 30), prices)
    assert "taking over AMD" in out and "buying NVDA" in out and "buying AMD" not in out
    assert st.positions["AMD"]["day_trade"] and [o.symbol for o in b.open_orders()] == ["AMD"]   # its target
    picks = {r["symbol"]: r["status"] for r in st.data["day"]["picks"]}
    assert picks == {"AMD": "bought", "NVDA": "bought"}
    # next run (regular settings, 20 minutes later): no new buys, the target goes on NVDA
    dcfg["daytrade"]["pick_from"] = "previous"
    out, st, b = _pass(dcfg, daily, intra, tmp_path, at(13, 50), prices)
    assert "buying" not in out and sorted(o.symbol for o in b.open_orders()) == ["AMD", "NVDA"]


def test_allocate_scales_with_confidence_and_risk():
    from htmw_trader.daytrade import allocate
    dc = {"max_per_stock_usd": 25000, "min_position_usd": 6000, "invest_pct": 0.88,
          "size_weight_low": 0.25, "size_weight_high": 0.8}
    strong, weak = {"score": 2.0, "stop_pct": 1.0}, {"score": 0.4, "stop_pct": 2.5}
    mid = {"score": 1.2, "stop_pct": 2.0}
    sizes = allocate(dc, {}, 100000, [strong, mid, weak])
    assert sizes[0] == 25000 and sizes[2] == 6000 and 6000 < sizes[1] < 25000
    # never more than invest_pct of equity in total, never below the minimum
    sizes = allocate(dc, {}, 50000, [strong, strong, strong, weak])
    assert sum(sizes) <= 50000 * 0.88 + 0.05 and min(sizes) >= 6000


def test_email_analysis(tmp_path):
    import json
    from htmw_trader.daily_summary import analysis
    day = "2026-12-07"
    hist = [
        {"symbol": "AEO", "day_trade": True, "closed": f"{day}T14:10:00-05:00", "opened": f"{day}T09:45:00-05:00",
         "entry_price": 20.18, "exit_price": 19.80, "shares": 1000, "exit_reason": "stop hit", "target_pct": 3.0},
        {"symbol": "CRWD", "day_trade": True, "closed": f"{day}T15:57:00-05:00", "opened": f"{day}T09:45:00-05:00",
         "entry_price": 247.5, "exit_price": 249.0, "shares": 80, "exit_reason": "end of day", "target_pct": 3.0},
    ]
    picks = [{"symbol": "PANW", "status": "skipped", "why": "still falling at 10:00"}]
    (tmp_path / "x.json").write_text(json.dumps({"history": hist, "day": {"date": day, "picks": picks}}))
    out = " ".join(analysis(tmp_path, "x", __import__("datetime").date(2026, 12, 7), 1.0, {"AEO": (-380.0, -1.9)}))
    assert "2 day trades, 1 up and 1 down" in out and "AEO hit the stop" in out
    assert "CRWD never reached either and was sold at the close" in out and "PANW (still falling at 10:00)" in out


def test_smallest_size_is_not_skipped_by_rounding():
    import math
    from htmw_trader.daytrade import allocate
    dc = {"max_per_stock_usd": 25000, "min_position_usd": 6000, "invest_pct": 0.88}
    size = allocate(dc, {}, 98000, [{"score": 2.0, "stop_pct": 1.0}, {"score": -0.4, "stop_pct": 1.35}])[1]
    px = 447.0
    assert size == 6000 and math.floor(size / px) * px < 6000      # this used to be "SKIPPED: not enough cash"
    assert math.ceil(6000 / px) * px >= 6000
