import datetime as dt

from htmw_trader.sessions import AFTERHOURS, CLOSED, ET, OVERNIGHT, PREMARKET, REGULAR


def t(y, m, d, hh, mm=0):
    return dt.datetime(y, m, d, hh, mm, tzinfo=ET)


def test_sessions_23_5(cal):
    assert cal.session_of(t(2026, 12, 6, 20, 30)) == CLOSED          # Sunday before launch
    assert cal.session_of(t(2026, 12, 6, 21, 30)) == OVERNIGHT       # first 23/5 overnight
    assert cal.session_of(t(2026, 12, 7, 3, 59)) == OVERNIGHT
    assert cal.session_of(t(2026, 12, 7, 4, 0)) == PREMARKET
    assert cal.session_of(t(2026, 12, 7, 9, 30)) == REGULAR
    assert cal.session_of(t(2026, 12, 7, 16, 0)) == AFTERHOURS
    assert cal.session_of(t(2026, 12, 7, 20, 15)) == CLOSED          # daily break
    assert cal.session_of(t(2026, 12, 11, 20, 30)) == CLOSED         # Friday night
    assert cal.session_of(t(2026, 12, 12, 12)) == CLOSED             # Saturday
    assert cal.session_of(t(2026, 12, 25, 11)) == CLOSED             # Christmas
    assert cal.session_of(t(2026, 12, 24, 13, 30)) == AFTERHOURS     # early close


def test_trading_day_8pm_to_8pm(cal):
    assert cal.trading_day_of(t(2026, 12, 7, 21)) == dt.date(2026, 12, 8)
    assert cal.trading_day_of(t(2026, 12, 11, 21)) == dt.date(2026, 12, 14)
    assert cal.last_close_day(t(2026, 12, 8, 2)) == dt.date(2026, 12, 7)
    assert cal.last_close_day(t(2026, 12, 8, 10)) == dt.date(2026, 12, 7)
    assert cal.last_close_day(t(2026, 12, 8, 17)) == dt.date(2026, 12, 8)


def test_trading_day_math(cal):
    assert cal.add_trading_days(dt.date(2026, 12, 22), 5) == dt.date(2026, 12, 30)  # skips Christmas
    assert cal.trading_days_between(dt.date(2026, 12, 21), dt.date(2026, 12, 28)) == 4
