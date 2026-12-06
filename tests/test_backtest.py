import datetime as dt

import numpy as np

from htmw_trader.backtest import run_backtest
from htmw_trader.config import contest, reference_symbols

from .conftest import make_daily


def test_backtest_runs_and_reports(cfg, cal, tmp_path):
    end = dt.date(2026, 11, 30)
    daily = {}
    for i, s in enumerate(sorted(set(cfg["universe"]["symbols"]) | set(reference_symbols(cfg)))):
        df = make_daily(cal, end, n=200, seed=i)
        rng = np.random.default_rng(100 + i)
        # inject sector-wide dip days so trades happen
        for k in range(40, 200, 25):
            df.iloc[k, df.columns.get_loc("low")] = df["close"].iloc[k - 1] * 0.955
            df.iloc[k, df.columns.get_loc("close")] = df["close"].iloc[k - 1] * (0.975 + rng.normal(0, 0.005))
        daily[s] = df
    start = daily["SPY"].index[30]
    res = run_backtest(cfg, contest(cfg, "lwhs"), daily, start, end, tmp_path)
    s = res["stats"]
    assert s["trades"] > 0
    assert 0 <= s["win_rate_pct"] <= 100 and s["max_drawdown_pct"] <= 0
    assert "spy_return_pct" in s
    for f in ("trades.csv", "equity.csv", "equity.png", "summary.md"):
        assert (tmp_path / f).exists()
