"""End-of-day summary: what the bot did today in each contest, read from the bot-state reports,
and optionally emailed (e.g. to an Outlook address) over SMTP."""
from __future__ import annotations

import datetime as dt
import json
import os
import re
import smtplib
import ssl
from dataclasses import dataclass, field
from email.message import EmailMessage
from pathlib import Path

# actions worth reporting; everything else ("no new entries", "monitoring only", ...) is noise
KEEP = re.compile(r"^(sold:|bought:|placed|picks for today|passed on|no trades today|buying|selling|FAILED|exit |entry filled|entry for|taking over|second half|second-half|"
                  r"\S+ closed|SKIPPED|cancelled)", re.I)
HEAD = re.compile(r"^## (.+)$")
WHEN = re.compile(r"^_(\d{4}-\d{2}-\d{2}) (\d{2}:\d{2}) ET")
EQUITY = re.compile(r"^Equity \*\*\$([\d,.]+)\*\* · cash \$([\d,.]+)")


@dataclass
class ContestDay:
    name: str
    first_equity: float | None = None
    last_equity: float | None = None
    last_cash: float | None = None
    runs: int = 0
    actions: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)


def _num(s: str) -> float:
    return float(s.replace(",", ""))


def parse_report(text: str, day: dt.date | None = None) -> dict[str, ContestDay]:
    """Per contest: equity at the first and last run, the actions worth reporting and any errors.
    Runs stamped with another date (test runs with a simulated time) are left out."""
    days: dict[str, ContestDay] = {}
    blocks = re.split(r"(?m)^(?=## )", text)
    for block in blocks:
        lines = block.splitlines()
        if not lines or not (m := HEAD.match(lines[0])):
            continue
        when = next((w for w in map(WHEN.match, lines) if w), None)
        if day and when and when.group(1) != str(day):
            continue
        t = when.group(2) if when else ""
        name = m.group(1).strip()
        cur = days.setdefault(name, ContestDay(name))
        cur.runs += 1
        in_actions = False
        for line in lines[1:]:
            if m := EQUITY.match(line):
                eq = _num(m.group(1))
                cur.first_equity = cur.first_equity if cur.first_equity is not None else eq
                cur.last_equity, cur.last_cash = eq, _num(m.group(2))
            elif line.startswith("**ERROR:**"):
                cur.errors.append(f"{t} {line.replace('**ERROR:**', '').strip()}".strip())
            elif line.startswith("**Actions**"):
                in_actions = True
            elif line.startswith("**"):
                in_actions = False
            elif in_actions and line.startswith("- "):
                a = line[2:].replace("[dry-run] ", "").strip()
                if KEEP.match(a):
                    cur.actions.append(f"{t}  {a}")
    return days


def _positions(state_dir: Path, key: str) -> list[str]:
    p = state_dir / f"{key}.json"
    if not p.exists():
        return []
    data = json.loads(p.read_text())
    out = []
    for sym, x in data.get("positions", {}).items():
        entry = x.get("entry_price") or x.get("limit_price") or 0
        out.append(f"{sym}: {x.get('shares', 0)} sh @ {entry:.2f} ({x.get('status')}), target {x.get('target', 0):.2f}, "
                   f"stop {x.get('stop', 0):.2f}, sell by {x.get('time_stop')}")
    return out


def build(cfg: dict, reports_dir: str | Path, state_dir: str | Path, day: dt.date) -> tuple[str, str] | None:
    """Returns (subject, body), or None when there is no report for `day`."""
    reports_dir, state_dir = Path(reports_dir), Path(state_dir)
    mode = "live"
    path = reports_dir / f"{day}-live.md"
    if not path.exists():
        mode, path = "dry run", reports_dir / f"{day}-dry-run.md"
    if not path.exists():
        return None
    days = parse_report(path.read_text(), day)
    lines, heads = [], []
    for c in cfg["contests"]:
        if not c.get("enabled", True):
            continue
        d = days.get(c["name"])
        short = "LWHS" if c["key"] == "lwhs" else "AP Econ" if c["key"] == "apecon" else c["key"]
        lines += [c["name"], "=" * len(c["name"])]
        if d is None:
            lines += ["No runs today.", ""]
            continue
        if d.last_equity is not None:
            chg = d.last_equity - (d.first_equity or d.last_equity)
            pct = chg / d.first_equity * 100 if d.first_equity else 0.0
            lines.append(f"Equity ${d.last_equity:,.2f} ({chg:+,.2f}, {pct:+.2f}% today) · cash ${d.last_cash:,.2f}")
            heads.append(f"{short} ${d.last_equity:,.0f} ({pct:+.1f}%)")
        sold = [a for a in d.actions if "sold:" in a]
        bought = [a for a in d.actions if "bought:" in a]
        pnl = [float(x.replace(",", "")) for a in sold for x in re.findall(r"P&L ([+-][\d,.]+)", a)]
        lines += ["", f"Sold today ({len(sold)})" + (f", total P&L {sum(pnl):+,.2f}" if pnl else "") + ":"]
        lines += [f"  {a.split('sold: ', 1)[1]}" for a in sold] or ["  nothing"]
        lines += ["", f"Bought today ({len(bought)}):"]
        lines += [f"  {a.split('bought: ', 1)[1]}" for a in bought] or ["  nothing"]
        other = [a for a in d.actions if "sold:" not in a and "bought:" not in a]
        lines += ["", "Orders and other actions (New York time):"] + ([f"  {a}" for a in other] or ["  none"])
        pos = _positions(state_dir, c["key"])
        lines += ["", "Bot-managed positions now:"] + [f"  {p}" for p in pos or ["none"]]
        if d.errors:
            lines += ["", "Problems:"] + [f"  {e}" for e in d.errors[-5:]]
        lines += ["", f"({d.runs} runs today)", ""]
    subject = f"HTMW bot {day:%a %b %-d}{' [dry run]' if mode != 'live' else ''}: " + \
              (" · ".join(heads) if heads else "no account data")
    body = "\n".join([f"Daily trading summary for {day:%A, %B %-d, %Y} ({mode}).", ""] + lines +
                     ["Full reports: bot-state branch, reports/ folder. To stop trading, set LIVE_TRADING to false."])
    return subject, body


def send(subject: str, body: str) -> None:
    user, pw, to = (os.environ.get(k) for k in ("EMAIL_USERNAME", "EMAIL_APP_PASSWORD", "EMAIL_TO"))
    missing = [k for k, v in (("EMAIL_USERNAME", user), ("EMAIL_APP_PASSWORD", pw), ("EMAIL_TO", to)) if not v]
    if missing:
        raise SystemExit(f"cannot email the summary: missing repository secret(s) {', '.join(missing)}")
    host = os.environ.get("SMTP_HOST") or "smtp.gmail.com"
    port = int(os.environ.get("SMTP_PORT") or 465)
    msg = EmailMessage()
    msg["Subject"], msg["From"], msg["To"] = subject, user, to
    msg.set_content(body)
    if port == 465:
        with smtplib.SMTP_SSL(host, port, context=ssl.create_default_context(), timeout=30) as s:
            s.login(user, pw)
            s.send_message(msg)
    else:
        with smtplib.SMTP(host, port, timeout=30) as s:
            s.starttls(context=ssl.create_default_context())
            s.login(user, pw)
            s.send_message(msg)
