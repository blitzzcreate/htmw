"""Exit mode 'bot' with a backup stop, break-even stops, keeping winners through Fed/CPI, GDP skipped,
contest overrides (LWHS: bigger positions)."""
import datetime as dt

from htmw_trader import news
from htmw_trader.broker.base import Account, Broker, Order, Position
from htmw_trader.config import contest, for_contest, load_config
from htmw_trader.engine import Engine
from htmw_trader.sessions import ET
from htmw_trader.sizing import position_size
from htmw_trader.state import State


class Rec(Broker):
    dry_run = False

    def __init__(self, positions, orders=None):
        self.pos, self.orders, self.placed, self.cancelled = positions, list(orders or []), [], []

    def account(self):
        a = Account(0, 50_000, self.pos)
        a.equity = 50_000 + a.exposure
        return a

    def open_orders(self):
        return self.orders

    def place_order(self, o):
        self.placed.append(o)
        self.orders.append(o)
        return True

    def cancel_orders(self, symbol):
        self.cancelled.append(symbol)
        self.orders = [o for o in self.orders if o.symbol != symbol]
        return 1


def at(d, h, m=0):
    return dt.datetime(d.year, d.month, d.day, h, m, tzinfo=ET)


def open_pos(entry=100.0, stop=97.0, target=104.0, shares=100, mode="bot"):
    return {"symbol": "AMD", "status": "open", "shares": shares, "entry_price": entry, "limit_price": entry,
            "target": target, "stop": stop, "entry_day": "2026-12-14", "time_stop": "2026-12-21",
            "legs_placed": True, "leg_shares": shares, "exit_mode": mode, "opened": "2026-12-14T10:00:00-05:00"}


def engine(cfg, key, broker, st, now, price):
    e = Engine(cfg, contest(cfg, key), broker, None, st, now)
    e.prices = {"AMD": price}
    return e


def test_lwhs_overrides_apply():
    cfg = load_config()
    lw = for_contest(cfg, contest(cfg, "lwhs"))
    assert lw["execution"]["exit_mode"] == "bot" and lw["sizing"]["min_usd"] == 10_000
    assert for_contest(cfg, contest(cfg, "apecon"))["execution"]["exit_mode"] == "split"
    assert cfg["execution"]["exit_mode"] == "split"                       # base config untouched
    shares, _ = position_size(lw, contest(cfg, "lwhs"), 100_000, 100_000, 0, 100, 4, 3)
    assert shares * 100 >= 10_000


def test_bot_mode_places_only_a_backup_stop(cfg, tmp_path):
    cfg["execution"]["exit_mode"] = "bot"
    b = Rec({"AMD": Position("AMD", 100, 100.0, 10_000)})
    st = State.load(tmp_path, "lwhs")
    e = engine(cfg, "lwhs", b, st, at(dt.date(2026, 12, 15), 10), 100.0)
    p = open_pos(stop=97.0)
    e.place_exit_legs("AMD", p, 100)
    assert [(o.type, o.qty, o.price) for o in b.placed] == [("stop", 100, 94.09)]   # 97 x (1 - 3%)


def test_bot_sells_at_target_and_stop(cfg, tmp_path):
    cfg["execution"]["exit_mode"] = "bot"
    for price, why in ((104.5, "target hit"), (96.5, "stop hit")):
        b = Rec({"AMD": Position("AMD", 100, 100.0, price * 100)}, [Order("AMD", "sell", 100, "stop", 94.09)])
        st = State.load(tmp_path / why, "lwhs")
        st.positions["AMD"] = open_pos()
        e = engine(cfg, "lwhs", b, st, at(dt.date(2026, 12, 15), 10), price)
        e.watch_exits(b.account())
        assert b.cancelled == ["AMD"] and [(o.type, o.qty) for o in b.placed] == [("market", 100)]
        assert st.positions["AMD"]["status_reason"] == why


def test_breakeven_stop(cfg, tmp_path):
    cfg["execution"]["exit_mode"] = "bot"
    b = Rec({"AMD": Position("AMD", 100, 100.0, 10_250)})
    st = State.load(tmp_path, "lwhs")
    st.positions["AMD"] = open_pos()
    e = engine(cfg, "lwhs", b, st, at(dt.date(2026, 12, 15), 10), 102.5)
    e.watch_exits(b.account())
    assert st.positions["AMD"]["stop"] == 100.2 and not b.placed           # +2.5%: stop to break-even
    e = engine(cfg, "lwhs", b, st, at(dt.date(2026, 12, 15), 10, 20), 100.1)
    e.watch_exits(b.account())
    assert st.positions["AMD"]["status_reason"] == "break-even stop hit"


def test_split_mode_breakeven_replaces_the_stop_order(cfg, tmp_path):
    b = Rec({"AMD": Position("AMD", 100, 100.0, 10_250)},
            [Order("AMD", "sell", 50, "limit", 104.0), Order("AMD", "sell", 50, "stop", 97.0)])
    st = State.load(tmp_path, "apecon")
    st.positions["AMD"] = open_pos(mode="split")
    e = engine(cfg, "apecon", b, st, at(dt.date(2026, 12, 15), 10), 102.5)
    e.watch_exits(b.account())
    assert {(o.type, o.price) for o in b.orders} == {("limit", 104.0), ("stop", 100.2)}


def test_winners_held_through_fed_losers_sold(cfg, tmp_path):
    cfg["execution"]["exit_mode"] = "bot"
    fed = at(dt.date(2026, 12, 9), 13, 30)                                  # flat-by 13:45 window
    for price, held in ((102.0, True), (100.5, False)):
        b = Rec({"AMD": Position("AMD", 100, 100.0, price * 100)})
        st = State.load(tmp_path / str(price), "lwhs")
        st.positions["AMD"] = open_pos()
        e = engine(cfg, "lwhs", b, st, fed, price)
        e.provider = type("P", (), {"earnings": staticmethod(lambda s: [])})()
        e.forced_exits(b.account())
        sold = any(o.type == "market" for o in b.placed)
        assert sold is not held
        if held:
            assert st.positions["AMD"]["stop"] == 100.2 and "holding AMD through FOMC" in " ".join(e.actions)


def test_gdp_no_longer_pauses(cfg, cal):
    names = [w[0] for w in news.event_windows(cfg, cal, dt.date(2026, 12, 21))]
    assert not any("GDP" in n for n in names) and any("market holiday" in n for n in names)
