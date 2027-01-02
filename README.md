# HTMW dip trader

An autonomous short-term buy-the-dip bot for two HowTheMarketWorks (HTMW) contests:

| Contest | Runs | Commission | Shorts / margin |
|---|---|---|---|
| LWHS Investment Club 2027 | 2026-10-08 → 2027-06-08 | $10 | no / no |
| Shoda's 5th period AP Econ 2026 | 2026-11-19 → 2027-01-22 | $1 | yes / yes (bot uses neither) |

It runs on GitHub Actions every 20 minutes from 9:05 am to 4:05 pm New York time on weekdays (the
4:05 run, after the close, records the day's last fills). Prices come from
Yahoo Finance (`yfinance`). Orders go into HTMW through the website, using a headless browser
(Playwright), because HTMW has no API.

> Check with your teacher and club that automated trading is allowed before you turn on live mode.

## Setup (one time)

1. **Add your HTMW login as repository secrets.** Go to *Settings → Secrets and variables → Actions →
   New repository secret* and add `HTMW_USERNAME` and `HTMW_PASSWORD`.
   Optional: add `ANTHROPIC_API_KEY` too (from console.anthropic.com) so Claude reads the news
   headlines. Without it, keyword rules classify the news.
2. **Run the `diagnose` workflow** (*Actions → diagnose → Run workflow*). It logs in, opens the balances,
   positions, orders and trade pages, and saves screenshots plus a list of every form field
   (artifact `htmw-diagnose`). The job summary shows the equity and cash it read. If something wasn't
   found, update `config/htmw_selectors.yaml`.
3. **Watch dry runs.** Scheduled runs are **dry runs** by default. The bot logs in, reads both portfolios,
   scans, and fills in and *previews* orders, but never clicks the final confirm button. Check each
   run's summary and the preview screenshots in the `debug-*` artifact.
4. **Go live.** Under *Settings → Secrets and variables → Actions → Variables*, add `LIVE_TRADING` = `true`.
   To stop trading, set it to `false` or disable the `trade` workflow.

## Daily email summary (4:15 pm New York time)

The day's trades for both contests are emailed at 4:15 pm on weekdays, by the daytrade run that sold everything at
the close (the `daily-summary` workflow is the backup at 4:45 pm, and can be run by hand): equity and
the day's change, every order placed or filled, positions with their target and stop, any errors, and a
short "How the day went" analysis (what hit its target or stop, what was sold at the close, what stood out).
It sends from a Gmail account (Microsoft blocks automated sign-in for Outlook senders) to any address,
e.g. your Outlook inbox. Set up:

1. On the Gmail account that will send it, turn on 2-Step Verification, then create an app password
   at myaccount.google.com/apppasswords (16 letters).
2. Add three repository secrets: `EMAIL_USERNAME` (that Gmail address), `EMAIL_APP_PASSWORD` (the app
   password) and `EMAIL_TO` (your Outlook address).
3. Test it: *Actions → daily-summary → Run workflow*. If it lands in Junk, mark the sender as safe.

Without the secrets, the workflow still writes the summary to its run page but sends nothing.

## What the bot does each run

1. **Reconcile.** Reads cash, equity, positions and open orders from HTMW. For any position it opened:
   - When an entry fills, it places the two exit orders, both Good Till Cancelled: a sell limit at
     the target on half the shares and a sell stop on the other half.
   - When one exit leg fills, it cancels the other and sells the rest at market.
2. **Forced exits.** Sells at market after 5 trading days (time stop). Around scheduled events it is
   flat only for the event itself, then trades again:
   - Release during market hours (e.g. the Fed at 2:00 pm): flat by 1:45, no buys from 12:45, resumes at 2:15.
   - Release before the open (e.g. CPI at 8:30 am): flat by 3:50 pm the day before, resumes at the open.
   - Holidays, early closes and the stock's own earnings: flat 10 minutes before the last close.
3. **Scan and enter.** Ranks dip candidates (see below). For each *ready* signal it sizes the trade and
   places a Day limit buy slightly above the last price. It never adds to a position it already holds
   and never re-enters a stock it exited the same day.
4. **Report.** Writes the job summary (account, actions, scanner table, hand-enterable trade plans) and
   commits state and reports to the `bot-state` branch.

**Takeover of existing positions** (`execution.adopt_existing: true`): any position already in the
account that the bot didn't open (e.g. SPY, VOO, ALGT, AMD, AVGO, CRWV bought by hand) gets the same
treatment as the bot's own trades. Its old open orders are cancelled. It gets a target limit and a stop
from today's price, plus the 5-day time stop and the event flattening. Set the flag to `false` to
leave manual holdings alone.

## Day trading (`strategy: day`, the current strategy)

Settings in `config/config.yaml` under `daytrade:`. Times are New York time.

- **9:00–9:20, before the open:** ranks the previous session's dips in the S&P 500 and Nasdaq-100 (down 2–7%, or up to 10% when its sector
  or the market fell too) by how big the drop was for that stock, using its average daily move. It picks the
  top 25 (`picks`). Bad news or earnings don't rule a stock out, because everything is sold the same day. They lower
  its rank, and the bot waits for a bounce before buying it.
- **9:20–10:00, checks every minute:** buys clean dips at the open. A pick with bad news, a further drop
  before the open, or a risk-off market is bought only after it shows a higher low and a bounce off the
  day's low. No buys after 10:00.
- **Size:** scaled by confidence and risk, $6K to $25K per stock (and at most 25% of equity). Weight = the
  pick's rank score / its stop %: a deep, market-driven dip with a tight stop gets near $25K, a weak one
  with a wide stop near $6K. The day's best pick gets the most and the rest less in
  proportion, so the sizes always differ. All picks together stay within 88% of equity.
- **Exits:** a limit sell rests at HTMW at a small target (0.5 × the stock's average daily move, 1–4%).
  The bot sells at market if a stop is hit (0.35 × the average daily move, 0.75–2.5%). Target and stop
  come from the live yfinance price at the buy, because HTMW's own prices run about 15 minutes behind.
- **Between 10:00 and 3:40:** one check every 5 minutes for the stops.
- **3:40–4:02, checks every minute:** at **3:40** it cancels every order and starts selling every position (25 stocks in 2 accounts take ~12 minutes, so all are sold by ~3:55),
  including ones it didn't buy. Nothing is held overnight. Anything that is somehow still held is sold at
  the next open.
- Workflow `daytrade.yml` (the 20-minute `trade.yml` engine is idle in day mode). Set `strategy: swing`
  to go back to the older buy-the-dip strategy described below.

Backtests (hourly yfinance bars, 2025 and Dec 2025 – Dec 2026) lost money in both accounts: the bounce
after a down day mostly happens overnight and at the open. The "wait for a bounce" rule can't be backtested
on hourly bars.

## Strategy (all thresholds in `config/config.yaml`)

- **Universe:** large, liquid stocks and ETFs (`universe.symbols`). Skips anything under $5, under
  1M average daily volume or with less than 20 days of history.
- **Dip:** current price (from any session) is 3–6% below the last 4pm close. When the sector or the
  whole market is falling too, dips of up to 10% are allowed (`signal.dip_max_pct_with_market`). Every bar is tagged
  overnight, pre-market, regular or after-hours on the 23/5 schedule. A trading day runs from 8pm to
  8pm ET.
- **Liquidity:** each session has its own minimum volume and maximum spread. Extended sessions are
  stricter and need a bid/ask quote.
- **Context:** prefers dips where the sector ETF or SPY is also down at least 35% as much. Skips
  drops of 5% or more when the sector and market are flat.
- **Earnings:** skips stocks with their own big earnings miss, or with earnings within 2 trading days.
  Allows small misses (EPS surprise ≥ −5%) as overreactions. Manual flags go in
  `config/news_flags.yaml`.
- **Online news (external factors):** for each dip candidate and each held position, the bot pulls
  recent headlines from Google News and Yahoo Finance. It searches the ticker, the company name and key
  people (`news.aliases`, e.g. NVDA → Nvidia, Jensen Huang). Then it decides:
  - *Company-specific bad news* (CEO scandal like a Jensen Huang affair, probe, lawsuit, recall, outage,
    guidance cut): **skip the dip**. If the news is major and we already hold the stock, **sell it**.
  - *Market-wide drivers* (Fed, CPI, tariffs, AI/chip selloff): the dip counts as "falling with the
    market", which is what the strategy wants.
  - *Positive catalysts* (upgrade, big contract, Cyber Monday): a score bonus.
  - Market headlines are summarized in every report under **External factors**. A genuine shock (war,
    crash, emergency Fed move, bank failure) pauses new entries (`news.pause_on_risk_off`).

  Claude (`claude-opus-5-5`, low effort, structured JSON output) classifies the headlines when
  `ANTHROPIC_API_KEY` is set. Verdicts are cached per set of headlines, so unchanged news isn't
  re-sent. Otherwise, or if a call fails, a keyword lexicon decides. Check any ticker with
  `python -m htmw_trader news NVDA AMD`.
- **Timing:** on gap-down days, waits 20 minutes after the open. Buys only after a higher low or a
  reclaim of the 15-minute opening-range low.
- **Size:** 7.5% of equity, clamped to $5–10K (LWHS: 12%, clamped to $10–20K, so fewer, bigger
  trades pay the $10 commissions). Wider stops mean smaller trades: at most 0.5% of
  equity is at risk per trade, so a 10% stop (like CRWV in the log) gets $5K. Stays under 80% total
  exposure, 25% per sector, 2 positions per sector and the contest's 25% position limit. Always keeps
  2% in cash. Skips trades whose target profit is less than 3× the commissions.
- **Two-half entries** (from the log: "buy in two halves", "70 now and 70 later"): buys half first.
  It adds the second half within 2 hours, only if the position isn't losing, then re-places both exit
  orders for the full position.
  On in AP Econ ($1 commissions), off in LWHS (`scale_in: false` under the contest): at $10 a trade
  the extra buy costs more than it helps, so LWHS buys the whole position at once.
- **Preferences** (from the log): ETFs like QQQ rank first ("the cleanest dip"). Seasonal catalysts
  in `config/events.yaml` (e.g. Cyber Monday for AMZN) boost a dip's score. The universe includes the
  log's non-tech names (MPC, VLO, SFM, HRL, ONON, AEO, RKLB) for diversification.
- **Exits:** target +4% and stop −3%. Volatile names get a wider stop (1.5 × ATR%, at most 10%) and a
  +5% target. `exits.stop_overrides` pins a stop per stock (e.g. `{CRWV: 10, AMD: 6}`). Time stop is 3
  trading days. At +1.5% the stop moves to break-even (entry + 0.2%).
  `execution.exit_mode`: `split` (default) rests a limit target and a stop at HTMW; `bot` has the bot
  sell at the target or stop itself, with a backup stop at HTMW 3% below the stop.
- **Events:** flattens before FOMC, CPI and PCE (`exits.flatten_macro_pattern`), not GDP. Positions up
  at least 1.5% are kept through those events, with the stop raised to break-even. Holidays, early
  closes and a stock's own earnings still close every position. NFLX is out of the universe: it lost
  money in both the 2025 and 2026 backtests.
- **HTMW execution:** orders are sent only during the regular session. Overnight prices are used for
  signals only (`execution.htmw_night_fills: false`). Flip that flag if HTMW adds night fills.

Keep `config/events.yaml` up to date: holidays, early closes, and FOMC/CPI/GDP/PCE dates.

## Commands

```bash
pip install -r requirements.txt && python -m playwright install chromium
python -m htmw_trader scan                       # ranked dips + trade plans you can enter by hand
python -m htmw_trader scan --all                 # also list skipped symbols and why
python -m htmw_trader news NVDA AMD               # what the news check says right now
python -m htmw_trader trade --mode paper         # simulated broker, no HTMW
python -m htmw_trader trade --mode dry-run       # HTMW, preview only (needs HTMW_USERNAME/PASSWORD)
python -m htmw_trader backtest --start 2025-01-01 --end 2026-12-04
python -m htmw_trader --set signal.dip_max_pct_with_market=6 backtest --start 2025-01-01 --end 2026-12-04
python -m pytest -q
python scripts/simulate.py                       # 2 weeks of simulated markets through the whole bot
```

`scripts/simulate.py` runs the real engine every 20 minutes through two and a half weeks of simulated
5-minute markets (with a chip selloff, the Fed, CPI, a broad dip, the Christmas early close). A simulated
HTMW fills orders bar by bar. After every run it checks that each position is covered exactly by its
exit orders, that the bot is flat during event pauses, that it never oversells or buys past the cap, and
that every sale appears in the daily email. The prices are random, so use it to find bugs, not to judge
profit.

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
  headlines.py          online news: Google News / Yahoo headlines, keyword + Claude classifier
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
- The news check reads headlines only, not full articles. Keyword rules can misread unusual wording,
  and Claude is more accurate. With Claude on, expect roughly a few cents per new set of headlines.
- Actions minutes: about 24 runs a day comes to roughly 1,000–1,300 minutes a month, within a
  private repo's free 2,000.
