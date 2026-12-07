"""Rules from the Day Trading log + online-news behaviour in the engine."""
import datetime as dt

from htmw_trader.broker.paper import PaperBroker
from htmw_trader.config import contest
from htmw_trader.engine import Engine
from htmw_trader.headlines import CompanyVerdict, MarketVerdict
from htmw_trader.sessions import ET
from htmw_trader.signals import evaluate
from htmw_trader.sizing import exit_levels, position_size
from htmw_trader.state import State

from .test_engine import FakeProvider


class FakeDesk:
    enabled = True

    def __init__(self, company=None, market=None):
        self.c = company or {}
        self.m = market or MarketVerdict(summary="calm")

    def company(self, sym, ctx=None):
        return self.c.get(sym, CompanyVerdict(sym, reason="no notable company news"))

    def market(self):
        return self.m


def at(day, hh, mm):
    return dt.datetime.combine(day, dt.time(hh, mm), tzinfo=ET)


def test_wider_stop_means_smaller_position(cfg):
    c = contest(cfg, "lwhs")
    assert position_size(cfg, c, 100_000, 100_000, 0, 100, 5, stop_pct=3)[0] == 75      # 7.5% of equity
    assert position_size(cfg, c, 100_000, 100_000, 0, 100, 5, stop_pct=6)[0] == 75      # $8.3K cap > $7.5K
    assert position_size(cfg, c, 100_000, 100_000, 0, 100, 5, stop_pct=10)[0] == 50     # $5K (log: CRWV)
    assert position_size(cfg, c, 100_000, 6_000, 0, 100, 5, stop_pct=3)[0] == 0          # cash reserve


def test_stop_override(cfg):
    cfg["exits"]["stop_overrides"] = {"CRWV": 10}
    ex = exit_levels(cfg, 100.0, 2.0, "CRWV")
    assert ex.stop == 90.0 and ex.target_pct == 5.0


def test_major_company_news_skips_dip(cfg, cal, market):
    day, daily, intra = market
    desk = FakeDesk({"NVDA": CompanyVerdict("NVDA", True, "major", reason="CEO affair", method="claude",
                                            key_headline="Jensen Huang affair")})
    c = evaluate(cfg, contest(cfg, "lwhs"), cal, "NVDA", at(day, 10, 27), daily, intra, earnings=[], newsdesk=desk)
    assert c.status == "skip" and "own news" in c.reason


def test_market_driven_news_counts_as_with_market(cfg, cal, market):
    day, daily, intra = market
    intra["SMH"] = intra["SPY"]          # sector flat -> would be "stock-specific"
    desk = FakeDesk({"NVDA": CompanyVerdict("NVDA", market_driven=True, reason="tariff selloff")})
    c = evaluate(cfg, contest(cfg, "lwhs"), cal, "NVDA", at(day, 10, 27), daily, intra, earnings=[], newsdesk=desk)
    assert c.with_market and c.status == "ready"


def _run(cfg, market, tmp_path, minutes, desk, prices=None):
    day, daily, intra = market
    prices = prices or {s: float(df["close"].iloc[-1]) for s, df in intra.items()}
    if "NVDA" in prices:   # move the market data too: the engine reads live prices from the data feed
        intra = dict(intra)
        nv = intra["NVDA"].copy()
        nv.iloc[-1, nv.columns.get_loc("close")] = prices["NVDA"]
        intra["NVDA"] = nv
    b = PaperBroker(tmp_path / "b.json", prices, commission=10)
    st = State.load(tmp_path, "lwhs")
    out = Engine(cfg, contest(cfg, "lwhs"), b, FakeProvider(daily, intra), st,
                 at(day, 10, 27) + dt.timedelta(minutes=minutes), newsdesk=desk).run()
    st.save()
    return out, st, b


def test_risk_off_blocks_entries(cfg, market, tmp_path):
    out, st, _ = _run(cfg, market, tmp_path, 0, FakeDesk(market=MarketVerdict(True, ["war"], "war breaks out")))
    assert "risk-off" in out and not st.positions


def test_lwhs_buys_the_whole_position_at_once(cfg, market, tmp_path):
    assert contest(cfg, "lwhs")["scale_in"] is False                              # $10 commissions
    out, st, b = _run(cfg, market, tmp_path, 0, FakeDesk())
    p = st.positions["NVDA"]
    assert p["shares"] == p["planned_shares"] and p["add_shares"] == 0


def test_scale_in_second_half_only_when_not_losing(cfg, market, tmp_path):
    contest(cfg, "lwhs")["scale_in"] = True        # two-half buying (AP Econ's setting) on this test account
    out, st, b = _run(cfg, market, tmp_path, 0, FakeDesk())
    p = st.positions["NVDA"]
    assert p["shares"] < p["planned_shares"] and p["add_shares"] > 0          # first half only
    _run(cfg, market, tmp_path, 20, FakeDesk())                                  # fills, exit legs placed
    st = State.load(tmp_path, "lwhs")
    entry = st.positions["NVDA"]["entry_price"]
    # losing: price below entry -> no add
    day, daily, intra = market
    prices = {s: float(df["close"].iloc[-1]) for s, df in intra.items()}
    out, st, b = _run(cfg, market, tmp_path, 40, FakeDesk(), dict(prices, NVDA=entry * 0.99))
    assert not st.positions["NVDA"].get("adding")
    # not losing -> add second half, then legs re-placed for the full position
    out, st, b = _run(cfg, market, tmp_path, 60, FakeDesk(), dict(prices, NVDA=entry * 1.002))
    assert st.positions["NVDA"].get("adding") or "adding second half" in out
    out, st, b = _run(cfg, market, tmp_path, 80, FakeDesk(), dict(prices, NVDA=entry * 1.002))
    p = st.positions["NVDA"]
    assert p["shares"] == p["planned_shares"] and not p.get("adding")
    legs = [o for o in b.open_orders() if o.symbol == "NVDA"]
    assert sum(o.qty for o in legs) == p["shares"]


def test_major_news_on_held_position_exits(cfg, market, tmp_path):
    _run(cfg, market, tmp_path, 0, FakeDesk())
    _run(cfg, market, tmp_path, 20, FakeDesk())
    bad = FakeDesk({"NVDA": CompanyVerdict("NVDA", True, "major", reason="probe", key_headline="SEC probe")})
    out, st, b = _run(cfg, market, tmp_path, 40, bad)
    assert "major company news" in out and st.positions["NVDA"]["status"] == "closing"


def test_sector_position_cap(cfg, market, tmp_path):
    cfg["sizing"]["max_positions_per_sector"] = 0
    out, st, _ = _run(cfg, market, tmp_path, 0, FakeDesk())
    assert "diversifying" in out and not st.positions


def _deep_market(market, stock_pct, sector_pct):
    from .conftest import make_intraday
    day, daily, intra = market
    intra = dict(intra)
    pc = float(daily["NVDA"]["close"].iloc[-1])
    f = 1 + stock_pct / 100
    path = [f + 0.01, f + 0.005, f, f - 0.005, f - 0.002, f - 0.004, f - 0.002, f + 0.002, f + 0.004, f + 0.005, f + 0.006, f + 0.004]
    intra["NVDA"] = make_intraday(day, pc, path)
    spc = float(daily["SMH"]["close"].iloc[-1])
    intra["SMH"] = make_intraday(day, spc, [1 + sector_pct / 100] * 12)
    return day, daily, intra


def test_deep_dip_allowed_only_when_market_falls(cfg, cal, market):
    c = contest(cfg, "lwhs")
    day, daily, intra = _deep_market(market, -8.5, -5.0)     # chip selloff: sector down too
    deep = evaluate(cfg, c, cal, "NVDA", at(day, 10, 27), daily, intra, earnings=[], newsdesk=FakeDesk())
    assert deep.status == "ready", deep.reason
    assert any("deep market-driven" in n for n in deep.notes)
    day, daily, intra = _deep_market(market, -8.5, 0.0)      # stock alone
    alone = evaluate(cfg, c, cal, "NVDA", at(day, 10, 27), daily, intra, earnings=[], newsdesk=FakeDesk())
    assert alone.status == "skip" and "not market-driven" in alone.reason
    day, daily, intra = _deep_market(market, -13.0, -6.0)    # beyond 10% even with the market
    too = evaluate(cfg, c, cal, "NVDA", at(day, 10, 27), daily, intra, earnings=[], newsdesk=FakeDesk())
    assert too.status == "skip" and "max" in too.reason


def test_takes_over_existing_positions(cfg, market, tmp_path):
    import json
    day, daily, intra = market
    prices = {s: float(df["close"].iloc[-1]) for s, df in intra.items()}
    # a position the user bought by hand, with an old sell order on it
    (tmp_path / "b.json").write_text(json.dumps({
        "cash": 80000, "positions": {"AVGO": {"shares": 60, "avg_cost": prices["AVGO"] * 0.99}},
        "orders": [{"symbol": "AVGO", "side": "sell", "qty": 60, "type": "limit", "price": 9999.0,
                    "duration": "gtc", "id": 1}], "next_id": 2}))
    cfg["universe"]["symbols"] = [s for s in cfg["universe"]["symbols"] if s != "NVDA"]   # no new entries
    out, st, b = _run(cfg, market, tmp_path, 0, FakeDesk(), prices)
    p = st.positions["AVGO"]
    assert p["adopted"] and p["status"] == "open" and "taking over AVGO" in out
    legs = [o for o in b.open_orders() if o.symbol == "AVGO"]
    assert sorted(o.type for o in legs) == ["limit", "stop"] and sum(o.qty for o in legs) == 60
    assert all(o.price != 9999.0 for o in legs)                     # old order cancelled
    assert p["target"] > prices["AVGO"] > p["stop"]
    # next run: nothing new to take over, legs untouched
    out, st, b = _run(cfg, market, tmp_path, 20, FakeDesk(), prices)
    assert "taking over" not in out and len([o for o in b.open_orders() if o.symbol == "AVGO"]) == 2
