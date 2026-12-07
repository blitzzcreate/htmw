import datetime as dt

from htmw_trader.broker.base import Account, Broker, Fill
from htmw_trader.config import contest
from htmw_trader.engine import Engine
from htmw_trader.sessions import ET
from htmw_trader.state import State


class FillBroker(Broker):
    dry_run = False

    def __init__(self, fills):
        self.fills = fills

    def account(self):
        return Account(100_000, 100_000, {})

    def open_orders(self):
        return []

    def place_order(self, o):
        return True

    def cancel_orders(self, symbol):
        return 0

    def filled_orders(self):
        return self.fills


def test_fills_are_reported_once_with_profit(cfg, tmp_path):
    c = contest(cfg, "lwhs")
    st = State.load(tmp_path, "lwhs")
    st.data["history"].append({"symbol": "SPY", "entry_price": 770.11, "shares": 16, "target": 762.42,
                               "stop": 702.82})
    fills = [Fill("SPY", "sell", 16, 762.42, "12/15/2026 10:12:05 AM", "9001"),
             Fill("NVDA", "buy", 20, 180.42, "12/15/2026 10:26:40 AM", "9002"),
             Fill("AMD", "sell", 5, 400.0, "12/14/2026 3:00:00 PM", "8000")]        # yesterday: skipped
    now = dt.datetime(2026, 12, 15, 10, 45, tzinfo=ET)
    e = Engine(cfg, c, FillBroker(fills), None, st, now)
    e.record_fills()
    assert e.actions == ["sold: 16 SPY @ 762.42 at 10:12 (bought @ 770.11, P&L -133.04, -1.0%) — target hit",
                         "bought: 20 NVDA @ 180.42 at 10:26"]
    e2 = Engine(cfg, c, FillBroker(fills), None, st, now + dt.timedelta(minutes=20))
    e2.record_fills()
    assert e2.actions == []


def test_sale_reasons():
    assert Engine.sale_reason({"status_reason": "time stop (5 trading days)"}, 10) == "time stop (5 trading days)"
    assert Engine.sale_reason({"target": 100, "stop": 90}, 100.2) == "target hit"
    assert Engine.sale_reason({"target": 100, "stop": 90}, 89.9) == "stop hit"
    assert Engine.sale_reason({}, 50) == "sold outside the bot"


def test_fill_after_the_last_run_is_reported_next_morning(cfg, tmp_path):
    c = contest(cfg, "lwhs")
    st = State.load(tmp_path, "lwhs")
    st.data["history"].append({"symbol": "AMD", "entry_price": 447.26, "target": 471.0, "stop": 426.85})
    mon = dt.datetime(2026, 12, 14, 15, 45, tzinfo=ET)
    e = Engine(cfg, c, FillBroker([]), None, st, mon)
    e.record_fills()                                     # first run: nothing to report yet
    late = Fill("AMD", "sell", 19, 426.85, "12/14/2026 3:55:10 PM", "9100")
    e = Engine(cfg, c, FillBroker([late]), None, st, dt.datetime(2026, 12, 15, 9, 5, tzinfo=ET))
    e.record_fills()
    assert e.actions == ["sold: 19 AMD @ 426.85 at Mon 15:55 (bought @ 447.26, P&L -397.79, -4.6%) — stop hit"]
    assert st.data["trades_filled"] == 1


def test_first_run_does_not_report_old_history(cfg, tmp_path):
    c = contest(cfg, "lwhs")
    st = State.load(tmp_path, "lwhs")
    old = Fill("SPY", "buy", 33, 770.11, "12/11/2026 10:00:00 AM", "1")
    e = Engine(cfg, c, FillBroker([old]), None, st, dt.datetime(2026, 12, 14, 9, 45, tzinfo=ET))
    e.record_fills()
    assert e.actions == [] and st.data.get("trades_filled", 0) == 0
