"""Markdown output: scanner table and hand-enterable HTMW trade plans."""
from __future__ import annotations

from .scanner import TradePlan
from .signals import Candidate


def scanner_table(cands: list[Candidate], show_skips: bool = False) -> str:
    rows = ["| # | Symbol | Status | Session | Dip vs 4pm close | Price | Sector / Mkt | Score | Why |",
            "|---|---|---|---|---|---|---|---|---|"]
    n = 0
    for c in cands:
        if c.reason == "no dip" or (c.status == "skip" and not show_skips):
            continue
        n += 1
        ctx = f"{c.sector or '-'} {_p(c.sector_dip)} / {_p(c.market_dip)}"
        extra = " — ".join(x for x in [c.earnings_note, c.news_headline and f"“{c.news_headline}”", *c.notes] if x)
        rows.append(f"| {n} | {c.symbol} | {c.status} | {c.session} | {c.dip_pct:+.2f}% | {c.price:.2f} "
                    f"| {ctx} | {c.score:.1f} | {c.reason}{' — ' + extra if extra else ''} |")
    if n == 0:
        rows.append("| | _no dips in the universe right now_ | | | | | | | |")
    return "\n".join(rows)


def _p(x):
    return "n/a" if x is None else f"{x:+.1f}%"


def plan_text(p: TradePlan) -> str:
    legs = []
    # exit legs are for the full position; before the second half is added, split what you hold
    if p.target_shares:
        legs.append(f"  2. **Sell {p.target_shares} {p.symbol} — Limit ${p.target:.2f} — Good Till Cancelled** (target +{p.target_pct:.1f}%)")
    legs.append(f"  {len(legs) + 2}. **Sell {p.stop_shares} {p.symbol} — Stop ${p.stop:.2f} — Good Till Cancelled** (stop -{p.stop_pct:.1f}%)")
    return "\n".join([
        f"### {p.symbol} — {p.status.upper()} — dip {p.dip_pct:+.2f}% ({p.session})",
        f"- Entry zone: **${p.entry_low:.2f} – ${p.entry_high:.2f}**",
        f"- Shares: **{p.shares}** (≈ ${p.shares * p.limit_price:,.0f})",
        f"- Target: **${p.target:.2f}** (+{p.target_pct:.1f}%) · Stop: **${p.stop:.2f}** (-{p.stop_pct:.1f}%, regular-session only)",
        f"- Time stop: exit by the close on **{p.time_stop}** at the latest",
        f"- Notes: {p.notes}",
        "- HTMW order entry:",
        (f"  1. **Buy {p.first_shares} {p.symbol} — Limit ${p.limit_price:.2f} — Day** (first half; add the other "
         f"{p.shares - p.first_shares} later only if it is not losing)" if p.first_shares < p.shares else
         f"  1. **Buy {p.shares} {p.symbol} — Limit ${p.limit_price:.2f} — Day**"),
        *legs[:1], *legs[1:],
        "  If one sell leg fills, cancel the other and sell the rest at market.",
    ])


def market_news(v) -> str:
    if v is None:
        return ""
    lines = [f"**External factors ({v.method})**: {v.summary}" + (" — **RISK-OFF: no new entries**" if v.risk_off else "")]
    lines += [f"- {h}" for h in v.headlines[:6]]
    return "\n".join(lines)


def movers_table(cands, n: int = 8) -> str:
    """The biggest drops vs the last close, whatever the bot decided, with the reason."""
    moved = sorted((c for c in cands if c.price), key=lambda c: c.dip_pct)[:n]
    if not moved:
        return "_no price data_"
    rows = ["| Symbol | vs 4pm close | Session | Decision |", "|---|---|---|---|"]
    rows += [f"| {c.symbol} | {c.dip_pct:+.2f}% | {c.session or '-'} | {c.status}: {c.reason} |" for c in moved]
    return "\n".join(rows)
