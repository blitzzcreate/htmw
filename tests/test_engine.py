import datetime as dt

from htmw_trader.broker.paper import PaperBroker
from htmw_trader.config import contest
from htmw_trader.engine import Engine
from htmw_trader.sessions import ET
from htmw_trader.state import State


class FakeProvider:
    def __init__(self, daily, intra):
        self.d, self.i = daily, intra

    def daily(self, symbols, **k):
        return {s: self.d[s] for s in symbols if s in self.d}

    def intraday(self, symbols, **k):
        return {s: self.i[s] for s in symbols if s in self.i}

    def quote(self, s):
        return {"bid": None, "ask": None}

    def earnings(self, s):
        return []


def test_engine_buys_then_places_split_exits(cfg, cal, market, tmp_path):
    day, daily, intra = market
    c = contest(cfg, "lwhs")
    prov = FakeProvider(daily, intra)
    now = dt.datetime.combine(day, dt.time(10, 27), tzinfo=ET)
    prices = {s: float(df["close"].iloc[-1]) for s, df in intra.items()}
    broker = PaperBroker(tmp_path / "b.json", prices, commission=10)
    st = State.load(tmp_path, "lwhs")
    out = Engine(cfg, c, broker, prov, st, now).run()
    assert "placed: buy" in out and "NVDA" in st.positions
    assert st.positions["NVDA"]["status"] == "pending"
    # next run: limit filled (price <= limit) -> engine places the two GTC legs
    broker = PaperBroker(tmp_path / "b.json", prices, commission=10)
    out = Engine(cfg, c, broker, prov, st, now + dt.timedelta(minutes=20)).run()
    legs = [o for o in broker.open_orders() if o.symbol == "NVDA"]
    assert {o.type for o in legs} == {"limit", "stop"}
    assert all(o.duration == "gtc" for o in legs)
    assert sum(o.qty for o in legs) == st.positions["NVDA"]["shares"]
    # stop leg fills -> engine sells the rest at market and the position closes
    p = st.positions["NVDA"]
    low = dict(prices, NVDA=p["stop"] - 1)
    broker = PaperBroker(tmp_path / "b.json", low, commission=10)
    Engine(cfg, c, broker, prov, st, now + dt.timedelta(minutes=40)).run()
    broker = PaperBroker(tmp_path / "b.json", low, commission=10)
    Engine(cfg, c, broker, prov, st, now + dt.timedelta(minutes=60)).run()
    assert "NVDA" not in st.positions and st.data["history"]


def test_engine_monitors_only_outside_regular(cfg, cal, market, tmp_path):
    day, daily, intra = market
    prov = FakeProvider(daily, intra)
    now = dt.datetime.combine(day, dt.time(7, 0), tzinfo=ET)
    broker = PaperBroker(tmp_path / "b.json", {}, commission=1)
    st = State.load(tmp_path, "apecon")
    out = Engine(cfg, contest(cfg, "apecon"), broker, prov, st, now).run()
    assert "monitoring only" in out and not broker.open_orders()
