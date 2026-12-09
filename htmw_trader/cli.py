"""Command line: scan | trade | backtest | diagnose."""
from __future__ import annotations

import argparse
import datetime as dt
import json
import logging
import os
import sys
from pathlib import Path

from .config import ROOT, load_config, reference_symbols
from .sessions import ET, Calendar, now_et, to_et

log = logging.getLogger("htmw_trader")


def _now(arg):
    return to_et(dt.datetime.fromisoformat(arg)) if arg else now_et()


def _contests(cfg, key):
    cs = [c for c in cfg["contests"] if c.get("enabled", True)]
    return [c for c in cs if c["key"] == key] if key and key != "all" else cs


def _summary(text: str):
    print(text)
    p = os.environ.get("GITHUB_STEP_SUMMARY")
    if p:
        with open(p, "a") as f:
            f.write(text + "\n")


def _newsdesk(cfg, state_dir=None, off=False):
    from .headlines import NewsDesk
    if off or not cfg.get("news", {}).get("enabled", True):
        return None
    return NewsDesk(cfg, Path(state_dir) / "news_cache.json" if state_dir else None)


def cmd_scan(cfg, a):
    from .data import make_provider
    from .report import market_news, plan_text, scanner_table
    from .scanner import load_market, make_plan, scan
    cal, now, prov = Calendar.from_config(cfg), _now(a.now), make_provider(cfg)
    daily, intraday = load_market(cfg, prov)
    desk = _newsdesk(cfg, off=a.no_news)
    mv = desk.market() if desk else None
    for c in _contests(cfg, a.contest):
        cands = scan(cfg, c, cal, prov, now, daily, intraday, newsdesk=desk)
        out = [f"## Scan — {c['name']} — {now:%Y-%m-%d %H:%M} ET ({cal.session_of(now)})", "",
               market_news(mv), "", scanner_table(cands, show_skips=a.all), ""]
        for cand in cands:
            if cand.status in ("ready", "watch") and cand.price:
                plan, why = make_plan(cfg, c, cal, cand, now, a.equity, a.equity, 0)
                out.append(plan_text(plan) + "\n" if plan else f"_{cand.symbol}: {why}_\n")
        _summary("\n".join(out))
    return 0


def cmd_daypicks(cfg, a):
    """Read-only: the day trader's ranking for a day (default today) - the previous session's dips it
    would pick, the ones it ruled out and why, and how each pick is doing today. No HTMW login."""
    from .data import make_provider
    from .daytrade import allocate, rank_picks
    cal, prov = Calendar.from_config(cfg), make_provider(cfg)
    day = dt.date.fromisoformat(a.day) if a.day else now_et().date()
    last = cal.prev_trading_day(day)
    dc = cfg["daytrade"]
    syms = sorted(set(cfg["universe"]["symbols"]) | set(reference_symbols(cfg)))
    daily = prov.daily(syms, days=dc.get("history_days", 120))
    c = _contests(cfg, a.contest)[0]
    cands, why = rank_picks(cfg, c, daily, last)
    mkt = daily.get(cfg["universe"]["market_symbol"])
    out = [f"## Day-trading picks for {day} (from the {last} session)", ""]
    if mkt is not None and last in mkt.index:
        i = mkt.index.get_loc(last)
        out.append(f"Market ({cfg['universe']['market_symbol']}) on {last}: "
                   f"{(float(mkt['close'].iloc[i]) / float(mkt['close'].iloc[i - 1]) - 1) * 100:+.2f}%\n")
    top = cands[: dc["picks"]]
    if len(top) < dc["min_picks"]:
        out.append(f"**No picks:** fewer than {dc['min_picks']} stock(s) dipped {dc['min_dip_pct']}-{dc['max_dip_pct']}% "
                   f"(up to {dc['max_dip_pct_with_market']}% with the market).\n")
    today = {}
    try:
        intr = prov.intraday([p.symbol for p in cands[:12]], days=1, interval="5m")
        for sym, df in intr.items():
            reg = df[(df.index.time >= dt.time(9, 30)) & (df.index.time < dt.time(16, 0))] if len(df) else df
            if len(reg):
                today[sym] = (float(reg["open"].iloc[0]), float(reg["low"].min()), float(reg["high"].max()),
                              float(reg["close"].iloc[-1]))
    except Exception as e:  # noqa: BLE001
        out.append(f"_(no intraday prices: {e})_\n")
    sizes = allocate(dc, c, 100_000, [{"score": p.score, "stop_pct": p.stop_pct} for p in top])
    out += ["| # | Symbol | Dip | Market-driven | Score | Target | Stop | Size on $100K | Today open / low / high / now |",
            "|---|---|---|---|---|---|---|---|---|"]
    for i, p in enumerate(cands[:12]):
        t = today.get(p.symbol)
        tt = (f"{(t[0] / p.prev_close - 1) * 100:+.1f}% / {(t[1] / p.prev_close - 1) * 100:+.1f}% / "
              f"{(t[2] / p.prev_close - 1) * 100:+.1f}% / {(t[3] / p.prev_close - 1) * 100:+.1f}%") if t else "-"
        size = f"${sizes[i]:,.0f}" if i < len(top) else "(not picked)"
        out.append(f"| {i + 1} | {p.symbol} | {p.dip_pct:+.1f}% | {'yes' if p.market_driven else 'no'} | {p.score:.2f} | "
                   f"+{p.target_pct}% | -{p.stop_pct}% | {size} | {tt} |")
    ruled = {k: v for k, v in why.items() if v != "no dip"}
    out += ["", f"{sum(v == 'no dip' for v in why.values())} stocks didn't dip {dc['min_dip_pct']}%+."]
    if ruled:
        out += ["Ruled out:"] + [f"- {k}: {v}" for k, v in sorted(ruled.items())]
    _summary("\n".join(out))
    return 0


def cmd_trade(cfg, a):
    from .broker.paper import PaperBroker
    from .data import make_provider
    from .daytrade import DayTrader
    from .engine import Engine
    from .state import State
    Eng = DayTrader if cfg.get("strategy") == "day" else Engine
    cal, now, prov = Calendar.from_config(cfg), _now(a.now), make_provider(cfg)
    mode = a.mode
    if not cal.is_trading_day(now.date()) and mode != "paper":
        _summary(f"{now:%Y-%m-%d} is not a trading day — nothing to do.")
        return 0
    state_dir = Path(a.state_dir)
    desk = _newsdesk(cfg, state_dir, off=a.no_news)
    rc = 0
    for c in _contests(cfg, a.contest):
        st = State.load(state_dir / mode if mode == "paper" else state_dir, c["key"])
        try:
            if mode == "paper":
                from .scanner import load_market
                _, intra = load_market(cfg, prov)
                prices = {s: float(df["close"].iloc[-1]) for s, df in intra.items() if len(df)}
                broker = PaperBroker(state_dir / "paper" / f"{c['key']}-broker.json", prices,
                                     commission=c.get("commission", 0))
                _summary(Eng(cfg, c, broker, prov, st, now, newsdesk=desk).run())
            else:
                from .broker.htmw import HTMWBroker
                user, pw = os.environ.get("HTMW_USERNAME"), os.environ.get("HTMW_PASSWORD")
                if not user or not pw:
                    raise SystemExit("HTMW_USERNAME / HTMW_PASSWORD are not set")
                with HTMWBroker(user, pw, c["name"], dry_run=(mode != "live"), debug_dir=a.debug_dir) as b:
                    _summary(Eng(cfg, c, b, prov, st, now, newsdesk=desk).run())
            st.save()
        except Exception as e:  # noqa: BLE001
            # keep what the run already did (positions taken over, orders placed), so the next run doesn't redo it
            try:
                st.save()
            except Exception:  # noqa: BLE001
                log.exception("could not save state for %s", c["key"])
            log.exception("contest %s failed", c["key"])
            _summary(f"## {c['name']}\n**ERROR:** {e}\n")
            rc = 1
    if desk:
        desk.save()
    return rc


def cmd_backtest(cfg, a):
    from .backtest import run_backtest, symbols_needed
    from .config import contest
    from .data import make_provider
    prov = make_provider({**cfg, "data": {**cfg["data"], "provider": a.provider}},
                         **({"data_dir": a.csv_dir} if a.csv_dir else {}))
    start, end = dt.date.fromisoformat(a.start), dt.date.fromisoformat(a.end)
    daily = prov.daily(symbols_needed(cfg), start=start - dt.timedelta(days=180), end=end)
    c = contest(cfg, a.contest)
    hourly = None
    if cfg.get("strategy") == "daydip" or "strategy=daydip" in (a.grid or ""):
        iv = cfg.get("daydip", {}).get("interval", "15m")
        hourly = prov.intraday(symbols_needed(cfg), days=59 if iv in ("5m", "15m", "30m") else 729, interval=iv)
    elif cfg.get("strategy") == "day" or "strategy=day" in (a.grid or ""):
        hourly = _hourly(prov, cfg, start)
    if a.grid:
        return _grid(cfg, c, daily, start, end, a.grid, hourly)
    res = _run_bt(cfg, c, daily, start, end, hourly, a.out)
    _summary((Path(a.out) / "summary.md").read_text())
    if a.by_symbol:
        rows = sorted(res["by_symbol"].items(), key=lambda kv: kv[1][1])
        _summary("\n".join(["### By symbol", "", "| Symbol | Trades | Win % | P&L |", "|---|---|---|---|"] +
                           [f"| {s} | {n} | {w / n * 100:.0f} | {p:+,.0f} |" for s, (n, p, w) in rows]))
    return 0


def _hourly(prov, cfg, start):
    """Hourly bars for the day-trading backtest (Yahoo keeps about 2 years of them)."""
    if (dt.date.today() - start).days > 725:
        return None
    try:
        return prov.intraday(list(cfg["universe"]["symbols"]), days=729, interval="60m")
    except Exception as e:  # noqa: BLE001
        log.warning("no hourly bars (%s): day trades are simulated on daily bars", e)
        return None


def _run_bt(cfg, c, daily, start, end, hourly=None, out=None):
    from .backtest import run_backtest
    if cfg.get("strategy") == "daydip":
        from .backtest_intraday import run_intraday_backtest
        return run_intraday_backtest(cfg, c, daily, hourly or {}, start, end, out)
    if cfg.get("strategy") == "day":
        from .daytrade import run_daytrade_backtest
        return run_daytrade_backtest(cfg, c, daily, start, end, hourly, out)
    return run_backtest(cfg, c, daily, start, end, out)


def _grid(cfg, c, daily, start, end, spec: str, hourly=None) -> int:
    """Backtest every combination of `key=v1,v2;key2=v3,v4` and print one row per combination."""
    import copy
    import itertools
    from .backtest import run_backtest
    from .config import contest as contest_of
    axes = []
    for part in filter(None, (x.strip() for x in spec.split(";"))):
        k, _, vals = part.partition("=")
        axes.append([f"{k.strip()}={v.strip()}" for v in vals.split(",")])
    rows = []
    for combo in itertools.product(*axes):
        cc = copy.deepcopy(cfg)
        for kv in combo:
            apply_override(cc, kv)
        s = _run_bt(cc, contest_of(cc, c["key"]), daily, start, end, hourly)["stats"]
        rows.append((s["total_return_pct"], combo, s))
    rows.sort(key=lambda r: -r[0])
    out = [f"### Grid {start} to {end} ({c['key']})", "",
           "| Settings | Return % | Max DD % | Trades | Win % | Profit factor |", "|---|---|---|---|---|---|"]
    out += [f"| {' '.join(kv.split('=')[0].split('.')[-1] + '=' + kv.split('=', 1)[1] for kv in combo)} | {r:+.2f} | {s['max_drawdown_pct']} | {s['trades']} "
            f"| {s['win_rate_pct']} | {s['profit_factor']} |" for r, combo, s in rows]
    _summary("\n".join(out))
    return 0


def cmd_news(cfg, a):
    from .report import market_news
    desk = _newsdesk(cfg)
    out = ["## News check", "", market_news(desk.market()), ""]
    for sym in a.symbols:
        v = desk.company(sym.upper(), {})
        flag = f"**own bad news ({v.severity})**" if v.company_negative else "no company-specific bad news"
        out += [f"### {sym.upper()} — {flag} ({v.method})", f"- {v.reason}",
                *(f"- key: “{v.key_headline}”" for _ in [0] if v.key_headline),
                *(f"  - {h}" for h in v.headlines[:8]), ""]
    _summary("\n".join(out))
    return 0


def cmd_diagnose(cfg, a):
    from .broker.htmw import HTMWBroker
    user, pw = os.environ.get("HTMW_USERNAME"), os.environ.get("HTMW_PASSWORD")
    c = _contests(cfg, a.contest)[0]
    with HTMWBroker(user, pw, c["name"], dry_run=True, debug_dir=a.debug_dir) as b:
        rep = b.diagnose()
        try:
            acct = b.account()
            rep["parsed_account"] = {"equity": acct.equity, "cash": acct.cash,
                                     "positions": {k: v.__dict__ for k, v in acct.positions.items()}}
            rep["parsed_orders"] = [o.__dict__ for o in b.open_orders()]
        except Exception as e:  # noqa: BLE001
            rep["parse_error"] = str(e)
    Path(a.debug_dir).mkdir(parents=True, exist_ok=True)
    (Path(a.debug_dir) / "diagnose.json").write_text(json.dumps(rep, indent=2, default=str))
    for h in rep.get("menu_links", []):
        print(f"  menu link: {h}")
    for b_ in rep.get("trade_buttons", []):
        print(f"  trade button: {b_}")
    for b_ in rep.get("preview_buttons", []):
        print(f"  preview button: {b_}")
    if rep.get("preview_text"):
        print(f"  preview text: {rep['preview_text']}")
    # also print a compact version to the log (form fields and table headers; no values typed into fields)
    for key in ("balances", "positions", "orders", "trade"):
        r = rep.get(key) or {}
        print(f"=== {key}: {r.get('url') or r.get('error')}")
        for l in r.get("links", [])[:60]:
            print(f"  link: {l}")
        for t in r.get("tables", []):
            print(f"  table: {t}")
        for c in r.get("controls", []):
            opts = f" options={c['options'][:12]}" if c.get("options") else ""
            print(f"  {c['tag']} id={c['id']!r} name={c['name']!r} type={c['type']!r} label={str(c['label'])[:50]!r}{opts}")
    _summary("```json\n" + json.dumps({k: rep.get(k) for k in ("parsed_account", "parse_error")}, indent=2,
                                      default=str) + "\n```")
    return 0


def apply_override(cfg: dict, kv: str):
    import yaml
    key, _, val = kv.partition("=")
    node = cfg
    *path, last = key.strip().split(".")
    for k in path:
        node = node[k]
    if last not in node:
        raise SystemExit(f"unknown config key {key!r}")
    node[last] = yaml.safe_load(val)
    # a contest's own override of the same setting would win over this one: set it there too
    for c in cfg.get("contests", []):
        ov = c.get("overrides") or {}
        for k in path:
            ov = ov.get(k) if isinstance(ov, dict) else None
        if isinstance(ov, dict) and last in ov:
            ov[last] = node[last]


def cmd_summary(cfg, a):
    from . import daily_summary
    day = dt.date.fromisoformat(a.day) if a.day else dt.datetime.now(ET).date()
    out = daily_summary.build(cfg, a.reports_dir, a.state_dir, day)
    if out is None:
        print(f"no report for {day} (not a trading day, or the bot did not run) — nothing to send")
        return 0
    subject, body = out
    print(subject, body, sep="\n\n")
    if a.send:
        daily_summary.send(subject, body)
        print("\nemail sent")
    return 0


def cmd_daytrade_loop(cfg, a):
    """Run day-trading passes every `daytrade.poll_seconds` (both contests, browsers kept open) until
    `--minutes` have passed or the session is over. GitHub runs this in back-to-back chunks."""
    import contextlib
    import time

    from .data import make_provider
    from .daytrade import DayTrader
    from .state import State
    cal, prov = Calendar.from_config(cfg), make_provider(cfg)
    state_dir = Path(a.state_dir)
    desk = _newsdesk(cfg, state_dir, off=a.no_news)
    start = now_et()
    if not cal.is_trading_day(start.date()):
        _summary(f"{start:%Y-%m-%d} is not a trading day — nothing to do.")
        return 0
    dc, d = cfg["daytrade"], start.date()
    open_dt, close_dt = cal.regular_open_dt(d), cal.regular_close_dt(d)
    watch_open = (open_dt - dt.timedelta(minutes=dc["watch_open_from_minutes"]),
                  dt.datetime.combine(d, dt.time.fromisoformat(dc["watch_open_until"]), tzinfo=ET))
    watch_close = (close_dt - dt.timedelta(minutes=dc["watch_close_minutes"]),
                   close_dt + dt.timedelta(minutes=a.after_close_minutes))
    if a.minutes:                                   # run this long (never past the close)
        stop_at = min(start + dt.timedelta(minutes=a.minutes), watch_close[1])
    elif watch_open[0] <= start < watch_open[1]:    # around the open: watch every minute for the buys
        stop_at = watch_open[1]
    elif watch_close[0] <= start < watch_close[1]:  # last stretch: watch every minute, sell everything
        stop_at = watch_close[1]
    else:                                           # otherwise: one check (scheduled every 20 minutes)
        stop_at = start
    poll = cfg["daytrade"].get("poll_seconds", 60)
    user, pw = os.environ.get("HTMW_USERNAME"), os.environ.get("HTMW_PASSWORD")
    if a.mode != "paper" and (not user or not pw):
        raise SystemExit("HTMW_USERNAME / HTMW_PASSWORD are not set")
    from .broker.htmw import HTMWBroker
    contests = _contests(cfg, a.contest)
    brokers: dict = {}
    stack = contextlib.ExitStack()
    rc, n = 0, 0
    last_report: dict[str, float] = {}
    try:
        while True:
            now = now_et()
            final = now >= stop_at
            for c in contests:
                st = State.load(state_dir, c["key"])
                try:
                    # one browser for both contests (Playwright can't run two at once here): every HTMW page
                    # the broker opens re-selects the contest by name
                    if "htmw" not in brokers:
                        brokers["htmw"] = stack.enter_context(
                            HTMWBroker(user, pw, c["name"], dry_run=(a.mode != "live"), debug_dir=a.debug_dir))
                    brokers["htmw"].contest = c["name"]
                    eng = DayTrader(cfg, c, brokers["htmw"], prov, st, now, newsdesk=desk)
                    out = eng.run()
                    st.save()
                    # the report gets a block when something happened, every 30 minutes, and at the start/end
                    if eng.actions or n == 0 or final or time.time() - last_report.get(c["key"], 0) > 1800:
                        _summary(out)
                        last_report[c["key"]] = time.time()
                except Exception as e:  # noqa: BLE001
                    with contextlib.suppress(Exception):
                        st.save()
                    log.exception("contest %s pass failed", c["key"])
                    _summary(f"## {c['name']}\n_{now:%Y-%m-%d %H:%M} ET_\n\n**ERROR:** {e}\n")
                    rc = 1
                    b = brokers.pop("htmw", None)        # start a fresh browser next pass
                    if b is not None:
                        with contextlib.suppress(Exception):
                            b.__exit__(None, None, None)
            if desk:
                desk.save()
            n += 1
            if final:
                break
            # every minute in the watch windows (9:20-10:00, 3:40-4:02), otherwise every check_minutes (5),
            # waking up for the start of the next window
            now = now_et()
            if watch_open[0] <= now < watch_open[1] or watch_close[0] <= now < watch_close[1]:
                nxt = poll
            else:
                nxt = dc.get("check_minutes", 20) * 60
                for w in (watch_open[0], watch_close[0]):
                    if now < w:
                        nxt = min(nxt, (w - now).total_seconds())
            time.sleep(max(5, min(nxt, (stop_at - now).total_seconds())))
    finally:
        stack.close()
    return rc


def main(argv=None) -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    p = argparse.ArgumentParser(prog="htmw_trader")
    p.add_argument("--config", default=None)
    p.add_argument("--set", action="append", default=[], metavar="KEY=VALUE",
                   help="override a config value, e.g. --set signal.dip_max_pct_with_market=8")
    sub = p.add_subparsers(dest="cmd", required=True)

    s = sub.add_parser("scan", help="rank dip candidates and print trade plans")
    s.add_argument("--contest", default="all")
    s.add_argument("--now", help="ISO time (ET) to evaluate at, default now")
    s.add_argument("--equity", type=float, default=100_000)
    s.add_argument("--all", action="store_true", help="also list skipped symbols and why")
    s.add_argument("--no-news", action="store_true", help="skip the online news check")
    nw = sub.add_parser("news", help="show what the news check says about symbols and the market")
    nw.add_argument("symbols", nargs="*")

    t = sub.add_parser("trade", help="run the autonomous engine once")
    t.add_argument("--mode", choices=["dry-run", "live", "paper"], default="dry-run")
    t.add_argument("--contest", default="all")
    t.add_argument("--now")
    t.add_argument("--state-dir", default=str(ROOT / "botstate" / "state"))
    t.add_argument("--debug-dir", default=str(ROOT / "debug"))
    t.add_argument("--no-news", action="store_true", help="skip the online news check")

    dl = sub.add_parser("daytrade-loop", help="day trading: one check, or every minute around the open and close")
    dl.add_argument("--mode", choices=["dry-run", "live"], default="dry-run")
    dl.add_argument("--contest", default="all")
    dl.add_argument("--minutes", type=float, default=0,
                    help="run this long; 0 (default) = by the clock: every minute in the open/close windows, else once")
    dl.add_argument("--after-close-minutes", type=float, default=2)
    dl.add_argument("--state-dir", default=str(ROOT / "botstate" / "state"))
    dl.add_argument("--debug-dir", default=str(ROOT / "debug"))
    dl.add_argument("--no-news", action="store_true")

    b = sub.add_parser("backtest", help="daily-bar backtest vs SPY")
    b.add_argument("--start", required=True)
    b.add_argument("--end", default=str(dt.date.today()))
    b.add_argument("--contest", default="lwhs")
    b.add_argument("--provider", default="yfinance", choices=["yfinance", "csv"])
    b.add_argument("--csv-dir")
    b.add_argument("--out", default=str(ROOT / "reports" / "backtest"))
    b.add_argument("--grid", default="", help='e.g. "exits.target_pct=3,4,5;exits.stop_pct=2,3"')
    b.add_argument("--by-symbol", action="store_true", help="also list P&L per symbol")

    d = sub.add_parser("diagnose", help="log in to HTMW and dump page structure")
    d.add_argument("--contest", default="all")
    d.add_argument("--debug-dir", default=str(ROOT / "debug"))

    dp = sub.add_parser("daypicks", help="day trading: today's picks from yesterday's dips (read-only, no login)")
    dp.add_argument("--day", default=None, help="YYYY-MM-DD (default: today in New York)")
    dp.add_argument("--contest", default="lwhs")
    sm = sub.add_parser("summary", help="today's trades per contest, optionally emailed")
    sm.add_argument("--reports-dir", default="botstate/reports")
    sm.add_argument("--state-dir", default="botstate/state")
    sm.add_argument("--day", default=None, help="YYYY-MM-DD (default: today in New York)")
    sm.add_argument("--send", action="store_true", help="email it (EMAIL_USERNAME / EMAIL_APP_PASSWORD / EMAIL_TO)")

    a = p.parse_args(argv)
    cfg = load_config(a.config)
    for kv in a.set:
        apply_override(cfg, kv)
    return {"summary": cmd_summary, "daypicks": cmd_daypicks, "scan": cmd_scan, "news": cmd_news, "trade": cmd_trade, "daytrade-loop": cmd_daytrade_loop, "backtest": cmd_backtest, "diagnose": cmd_diagnose}[a.cmd](cfg, a)


if __name__ == "__main__":
    sys.exit(main())
