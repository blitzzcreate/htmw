"""Night trading (23/5) code paths: only active when execution.htmw_night_fills is true."""
import copy
import datetime as dt
import importlib.util
from pathlib import Path

import pytest

from htmw_trader import news
from htmw_trader.broker.base import Account, Broker, Order
from htmw_trader.config import contest, load_config
from htmw_trader.engine import Engine
from htmw_trader.sessions import ET, tag_sessions
from htmw_trader.signals import READY, WATCH, confirm_entry
from htmw_trader.state import State

from .conftest import make_intraday

spec = importlib.util.spec_from_file_location("gate", Path(__file__).parent.parent / "scripts" / "gate.py")
gate = importlib.util.module_from_spec(spec)
spec.loader.exec_module(gate)


@pytest.fixture
def night_cfg(cfg):
    c = copy.deepcopy(cfg)
    c["execution"]["htmw_night_fills"] = True
    return c


@pytest.fixture
def day_cfg(cfg):
    c = copy.deepcopy(cfg)
    c["execution"]["htmw_night_fills"] = False
    return c


def at(y, m, d, h, mi=0):
    return dt.datetime(y, m, d, h, mi, tzinfo=ET)


def test_gate_reads_the_config_flag():
    assert gate.night_enabled() is load_config()["execution"]["htmw_night_fills"]


def test_gate_windows():
    assert gate.in_window(at(2026, 12, 15, 10), night=False)
    assert not gate.in_window(at(2026, 12, 15, 22), night=False)
    assert gate.in_window(at(2026, 12, 15, 16, 9), night=False)        # after-close run (late GitHub start)
    assert not gate.in_window(at(2026, 12, 15, 16, 25), night=False)
    assert gate.in_window(at(2026, 12, 15, 22), night=True)            # Tue overnight
    assert gate.in_window(at(2026, 12, 15, 5), night=True)             # pre-market
    assert not gate.in_window(at(2026, 12, 15, 20, 30), night=True)    # daily break
    assert not gate.in_window(at(2026, 12, 19, 12), night=True)        # Saturday
    assert not gate.in_window(at(2026, 12, 20, 18), night=True)        # Sunday before the open
    assert gate.in_window(at(2026, 12, 20, 21, 15), night=True)        # Sunday night open
    assert not gate.in_window(at(2026, 12, 18, 20, 30), night=True)    # Friday after 8pm


def test_next_break(cal):
    assert cal.next_break(at(2026, 12, 15, 15, 2)) == at(2026, 12, 15, 20)
    assert cal.next_break(at(2026, 12, 15, 22)) == at(2026, 12, 16, 20)


def test_cpi_pauses_briefly_when_trading_at_night(day_cfg, night_cfg, cal):
    day = dt.date(2026, 12, 9)
    off = [w for w in news.event_windows(day_cfg, cal, day) if w[0].startswith("CPI")][0]
    on = [w for w in news.event_windows(night_cfg, cal, day) if w[0].startswith("CPI")][0]
    assert off[1] == at(2026, 12, 9, 15, 50) and off[2] == at(2026, 12, 10, 9, 30)
    assert on[1] == at(2026, 12, 10, 8, 15) and on[2] == at(2026, 12, 10, 8, 45)
    # a company's own pre-market earnings still means flat from the prior close
    earn = {"date": dt.date(2026, 12, 16), "time": None}
    w = [w for w in news.event_windows(night_cfg, cal, day, earn) if w[0] == "own earnings"][0]
    assert w[1] == at(2026, 12, 15, 15, 50)


def test_overnight_entry_needs_a_higher_low(day_cfg, night_cfg, cal):
    bars = tag_sessions(make_intraday(dt.date(2026, 12, 14), 100.0,
                                      [0.97, 0.965, 0.96, 0.955, 0.958, 0.956, 0.958, 0.962, 0.964, 0.966],
                                      start="21:30"), cal)
    now = at(2026, 12, 14, 22, 20)
    assert confirm_entry(night_cfg, cal, bars, 100.0, now)[0] == READY
    assert confirm_entry(day_cfg, cal, bars, 100.0, now)[0] == WATCH           # flag off: waits for 9:30
    early = at(2026, 12, 14, 21, 50)
    assert confirm_entry(night_cfg, cal, bars, 100.0, early)[0] == WATCH


class RecBroker(Broker):
    dry_run = False

    def __init__(self):
        self.placed = []

    def account(self):
        return Account(100_000, 100_000, {})

    def open_orders(self):
        return []

    def place_order(self, o):
        self.placed.append(o)
        return True

    def cancel_orders(self, symbol):
        return 0


def test_night_market_orders_become_limits_and_entry_cutoff(night_cfg, tmp_path):
    c = contest(night_cfg, "apecon")
    b = RecBroker()
    e = Engine(night_cfg, c, b, None, State.load(tmp_path, "apecon"), at(2026, 12, 15, 22))
    e.prices = {"NVDA": 100.0}
    e.order(Order("NVDA", "sell", 10, "market"))
    o = b.placed[-1]
    assert (o.type, o.price) == ("limit", 99.5)
    assert e.entry_cutoff() is None
    late = Engine(night_cfg, c, b, None, State.load(tmp_path, "apecon"), at(2026, 12, 15, 19, 45))
    assert "session break" in late.entry_cutoff()
