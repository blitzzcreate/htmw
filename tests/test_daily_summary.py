import datetime as dt
import json

from htmw_trader import daily_summary

REPORT = """## LWHS Investment Club 2027
_2026-12-04 15:20 ET · session **regular** · trading day 2026-12-04_

Equity **$99,000.00** · cash $30,000.00 · exposure $1 (1% of equity, cap 50%) · orders placed 0/2500

**Actions**

- placed: sell 1 OLD limit @ 1.00 GTC

## LWHS Investment Club 2027
_2026-12-07 09:05 ET · session **premarket** · trading day 2026-12-07_

Equity **$100,000.00** · cash $35,000.00 · exposure $1 (1% of equity, cap 50%) · orders placed 0/2500

**Actions**

- market session is 'premarket': no HTMW fills now — monitoring only

## LWHS Investment Club 2027
_2026-12-07 10:25 ET · session **regular** · trading day 2026-12-07_

Equity **$101,000.00** · cash $25,000.00 · exposure $1 (1% of equity, cap 50%) · orders placed 3/2500

**Actions**

- placed: buy 20 NVDA limit @ 180.50 DAY
- sold: 16 SPY @ 762.42 at 10:12 (bought @ 770.11, P&L -133.04)
- sold: 30 AVGO @ 330.44 at 10:20 (bought @ 315.49, P&L +438.50)
- bought: 20 NVDA @ 180.42 at 10:26
- no new entries after 15:30
- NVDA ready but SMH already has 2 positions — diversifying

**Scanner**

| x |
## Shoda's 5th period AP Econ 2026
**ERROR:** login failed
"""


def test_summary_lists_todays_trades_only(cfg, tmp_path):
    (tmp_path / "r").mkdir()
    (tmp_path / "r" / "2026-12-07-live.md").write_text(REPORT)
    (tmp_path / "s").mkdir()
    (tmp_path / "s" / "lwhs.json").write_text(json.dumps({"positions": {"NVDA": {
        "shares": 20, "entry_price": 180.5, "status": "open", "target": 187.7, "stop": 175.1, "time_stop": "2026-12-14"}}}))
    subject, body = daily_summary.build(cfg, tmp_path / "r", tmp_path / "s", dt.date(2026, 12, 7))
    assert "LWHS $101,000 (+1.0%)" in subject and "[dry run]" not in subject
    assert "10:25  placed: buy 20 NVDA" in body
    assert "Sold today (2), total P&L +305.46:" in body
    assert "  16 SPY @ 762.42 at 10:12 (bought @ 770.11, P&L -133.04)" in body
    assert "Bought today (1):\n  20 NVDA @ 180.42 at 10:26" in body
    assert "OLD" not in body and "monitoring only" not in body and "diversifying" not in body
    assert "NVDA: 20 sh @ 180.50" in body
    assert "login failed" in body


def test_no_report_means_nothing_to_send(cfg, tmp_path):
    assert daily_summary.build(cfg, tmp_path, tmp_path, dt.date(2026, 12, 7)) is None


def test_send_uses_secrets_from_env(monkeypatch):
    sent = {}

    class FakeSMTP:
        def __init__(self, host, port, **k):
            sent["server"] = (host, port)

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def login(self, user, pw):
            sent["login"] = user

        def send_message(self, msg):
            sent["to"], sent["subject"] = msg["To"], msg["Subject"]

    monkeypatch.setattr(daily_summary.smtplib, "SMTP_SSL", FakeSMTP)
    monkeypatch.setenv("EMAIL_USERNAME", "bot@example.com")
    monkeypatch.setenv("EMAIL_APP_PASSWORD", "x")
    monkeypatch.setenv("EMAIL_TO", "me@example.com")
    daily_summary.send("subj", "body")
    assert sent == {"server": ("smtp.gmail.com", 465), "login": "bot@example.com", "to": "me@example.com",
                    "subject": "subj"}
