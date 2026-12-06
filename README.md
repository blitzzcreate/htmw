# HTMW dip trader

An autonomous short-term buy-the-dip bot for two HowTheMarketWorks (HTMW) contests:

| Contest | Runs | Commission | Shorts / margin |
|---|---|---|---|
| LWHS Investment Club 2027 | 2026-10-08 → 2027-06-08 | $10 | no / no |
| Shoda's 5th period AP Econ 2026 | 2026-11-19 → 2027-01-22 | $1 | yes / yes (bot uses neither) |

It runs on GitHub Actions every 20 minutes from 9:00 to 16:05 New York time on weekdays. Prices come from
Yahoo Finance (`yfinance`). Orders go into HTMW through the website, using a headless browser
(Playwright), because HTMW has no API.

> Check with your teacher and club that automated trading is allowed before you turn on live mode.

## Setup (one time)

1. **Add your HTMW login as repository secrets.** Go to *Settings → Secrets and variables → Actions →
   New repository secret* and add `HTMW_USERNAME` and `HTMW_PASSWORD`.
2. **Run the `diagnose` workflow** (*Actions → diagnose → Run workflow*). It logs in, opens the balances,
   positions, orders and trade pages, and saves screenshots plus a list of every form field
   (artifact `htmw-diagnose`). The job summary shows the equity and cash it read. If something wasn't
   found, update `config/htmw_selectors.yaml`.
3. **Watch dry runs.** Scheduled runs are **dry runs** by default. The bot logs in, reads both portfolios,
   scans, and fills in and *previews* orders, but never clicks the final confirm button. Check each
   run's summary and the preview screenshots in the `debug-*` artifact.
4. **Go live.** Under *Settings → Secrets and variables → Actions → Variables*, add `LIVE_TRADING` = `true`.
   To stop trading, set it to `false` or disable the `trade` workflow.

## What the bot does each run

1. **Reconcile.** Reads cash, equity, positions and open orders from HTMW. For any position it opened:
   - When an entry fills, it places the two exit orders, both Good Till Cancelled: a sell limit at
     the target on half the shares and a sell stop on the other half.
   - When one exit leg fills, it cancels the other and sells the rest at market.
2. **Forced exits.** Sells at market after 5 trading days (time stop). It also flattens by 15:30 on the
   trading day before an FOMC, CPI, GDP or PCE release, a market holiday or the stock's own earnings, and
   30 minutes before an early close.
3. **Scan and enter.** Ranks dip candidates (see below). For each *ready* signal it sizes the trade and
   places a Day limit buy slightly above the last price. It never adds to a position it already holds
   and never re-enters a stock it exited the same day.
4. **Report.** Writes the job summary (account, actions, scanner table, hand-enterable trade plans) and
   commits state and reports to the `bot-state` branch.

Positions you open yourself on HTMW are left alone.

## Strategy (all thresholds in `config/config.yaml`)

- **Universe:** large, liquid stocks and ETFs (`universe.symbols`). Skips anything under $5, under
  1M average daily volume or with less than 20 days of history.
- **Dip:** current price (from any session) is 3–6% below the last 4pm close. Every bar is tagged
  overnight, pre-market, regular or after-hours on the 23/5 schedule. A trading day runs from 8pm to
  8pm ET.
- **Liquidity:** each session has its own minimum volume and maximum spread. Extended sessions are
  stricter and need a bid/ask quote.
- **Context:** prefers dips where the sector ETF or SPY is also down at least 35% as much. Skips
  drops of 5% or more when the sector and market are flat.
- **News:** skips stocks with their own big earnings miss, or with earnings within 2 trading days.
  Allows small misses (EPS surprise ≥ −5%) as overreactions. Manual flags go in
  `config/news_flags.yaml`.
- **Timing:** on gap-down days, waits 20 minutes after the open. Buys only after a higher low or a
  reclaim of the 15-minute opening-range low.
- **Size:** 7.5% of equity, clamped to $5–10K. Stays under 50% total exposure and under the contest's
  25% position limit. Skips trades whose target profit is less than 3× the commissions.
- **Exits:** target +4% and stop −3%. Volatile names get a wider stop (1.5 × ATR%, at most 6%) and a
  +5% target. Time stop is 5 trading days.
- **HTMW execution:** orders are sent only during the regular session. Overnight prices are used for
  signals only (`execution.htmw_night_fills: false`). Flip that flag if HTMW adds night fills.

Keep `config/events.yaml` up to date: holidays, early closes, and FOMC/CPI/GDP/PCE dates.

## Commands

```bash
pip install -r requirements.txt && python -m playwright install chromium
python -m htmw_trader scan                       # ranked dips + trade plans you can enter by hand
python -m htmw_trader scan --all                 # also list skipped symbols and why
python -m htmw_trader trade --mode paper         # simulated broker, no HTMW
python -m htmw_trader trade --mode dry-run       # HTMW, preview only (needs HTMW_USERNAME/PASSWORD)
python -m htmw_trader backtest --start 2025-01-01 --end 2026-12-04
python -m pytest -q
```

The **backtest** workflow (*Actions → backtest*) runs the backtester on Yahoo daily data. It reports
win rate, average win and loss, profit factor, max drawdown and an equity curve against SPY. It uses
daily bars, so intraday entry timing is approximated: entry is the day's low + 0.5%, and if the stop and
target are both hit on the same day, the stop is assumed. Data before 2026-12-06 has no overnight session.

## Layout

```
config/                 config.yaml, events.yaml, news_flags.yaml, htmw_selectors.yaml
htmw_trader/
  sessions.py           23/5 session model + trading-day calendar
  data/                 swappable data layer (yfinance, csv; register more with @register_provider)
  signals.py            dip, liquidity, sector, news and entry-confirmation rules
  scanner.py report.py  ranking + trade plans
  sizing.py news.py     size/exit levels, event and earnings rules
  engine.py             the autonomous loop
  broker/               htmw.py (Playwright), paper.py (simulator)
  backtest.py
.github/workflows/      trade (scheduled), diagnose, backtest, tests
```

## Known limits

- The HTMW automation depends on HTMW's page layout. If HTMW changes its site, runs fail with a
  screenshot in the `debug-*` artifact. Re-run `diagnose` and fix `config/htmw_selectors.yaml`.
- GitHub can start scheduled runs several minutes late, so the bot reacts within about 20–30 minutes,
  not instantly. HTMW's own limit and stop orders handle exits between runs.
- Yahoo data is unofficial and may not include 23/5 overnight bars. Add another provider for those
  through `data.extended_hours_provider`.
- Actions minutes: about 24 runs a day comes to roughly 1,000–1,300 minutes a month, within a
  private repo's free 2,000.
