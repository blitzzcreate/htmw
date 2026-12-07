"""HowTheMarketWorks broker: drives the website with Playwright (HTMW has no public API).

Selectors live in config/htmw_selectors.yaml. In dry-run mode orders are filled in and previewed but
never confirmed. Every failure saves a screenshot + HTML to the debug directory.
"""
from __future__ import annotations

import logging
import os
import re
import time
from io import StringIO
from pathlib import Path

import pandas as pd
import yaml

from ..config import CONFIG_DIR
from .base import Account, Broker, Fill, Order, Position

log = logging.getLogger(__name__)


class HTMWError(RuntimeError):
    pass


def _num(s) -> float | None:
    if s is None or (isinstance(s, float) and pd.isna(s)):
        return None
    t = str(s).replace("$", "").replace(",", "").replace("%", "").strip()
    neg = t.startswith("(") and t.endswith(")")
    t = t.strip("()")
    m = re.search(r"-?\d+(\.\d+)?", t)
    if not m:
        return None
    v = float(m.group())
    return -v if neg else v


def _col(df: pd.DataFrame, *keys) -> str | None:
    for c in df.columns:
        name = " ".join(map(str, c)) if isinstance(c, tuple) else str(c)
        if any(k in name.lower() for k in keys):
            return c
    return None


class HTMWBroker(Broker):
    def __init__(self, username: str, password: str, contest_name: str, dry_run: bool = True,
                 debug_dir: str | Path = "debug", headless: bool = True, selectors: dict | None = None):
        self.user, self.pw, self.contest = username, password, contest_name
        self.dry_run = dry_run
        self.debug = Path(debug_dir)
        self.headless = headless
        self.sel = selectors or yaml.safe_load((CONFIG_DIR / "htmw_selectors.yaml").read_text())
        self._pw = self._browser = self.page = None

    # --- lifecycle -----------------------------------------------------------------
    def __enter__(self):
        from playwright.sync_api import sync_playwright
        self._pw = sync_playwright().start()
        try:
            self._launch()
        except Exception:
            self._pw.stop()
            raise
        return self._after_launch()

    def _launch(self):
        exe = os.environ.get("CHROMIUM_PATH")
        self._browser = self._pw.chromium.launch(headless=self.headless,
                                                 **({"executable_path": exe} if exe else {}))

    def _after_launch(self):
        ctx = self._browser.new_context(viewport={"width": 1400, "height": 1000})
        self.page = ctx.new_page()
        self.page.set_default_timeout(20_000)
        self.page.on("dialog", lambda d: d.accept())
        self.login()
        return self

    def __exit__(self, *exc):
        if exc[0] is not None:
            self.snapshot("exception")
        if self._browser:
            self._browser.close()
        if self._pw:
            self._pw.stop()

    def snapshot(self, name: str):
        try:
            self.debug.mkdir(parents=True, exist_ok=True)
            stamp = time.strftime("%H%M%S")
            self.page.screenshot(path=str(self.debug / f"{stamp}-{name}.png"), full_page=True)
            (self.debug / f"{stamp}-{name}.html").write_text(self.page.content())
        except Exception as e:  # noqa: BLE001
            log.warning("snapshot failed: %s", e)

    # --- locator helpers ---------------------------------------------------------------
    def _loc(self, candidates: list[str], required=True):
        p = self.page
        for c in candidates:
            kind, _, arg = c.partition(":")
            if kind == "css":
                loc = p.locator(arg)
            elif kind == "label":
                loc = p.get_by_label(arg, exact=False)
            elif kind == "placeholder":
                loc = p.get_by_placeholder(arg)
            elif kind == "role":
                role, _, name = arg.partition(":")
                loc = p.get_by_role(role, name=name)
            elif kind == "text":
                loc = p.get_by_text(arg, exact=False)
            else:
                continue
            try:
                if loc.count() and loc.first.is_visible():
                    return loc.first
            except Exception:  # noqa: BLE001
                continue
        if required:
            self.snapshot("missing-element")
            raise HTMWError(f"none of these elements found on {p.url}: {candidates}")
        return None

    def _wait_loc(self, candidates, timeout_ms: int = 15000):
        """Like _loc, but keeps looking while the page finishes an AJAX refresh (e.g. the quote lookup)."""
        waited = 0
        while True:
            el = self._loc(candidates, required=False)
            if el is not None or waited >= timeout_ms:
                return el if el is not None else self._loc(candidates)
            self.page.wait_for_timeout(500)
            waited += 500

    def _select(self, candidates, pattern: str):
        el = self._loc(candidates)
        if not el.is_enabled():
            # HTMW locks some fields for some orders (e.g. Order Term is always Day for a market order)
            return (el.evaluate("e => e.options[e.selectedIndex] ? e.options[e.selectedIndex].text : ''") or "").strip()
        opts = el.locator("option").all()
        rx = re.compile(pattern, re.I)
        for o in opts:
            label = (o.inner_text() or "").strip()
            if rx.search(label):
                el.select_option(value=o.get_attribute("value"))
                return label
        raise HTMWError(f"no option matching /{pattern}/ in {[o.inner_text() for o in opts]}")

    def _settle(self):
        """Let a page reload / AJAX refresh triggered by the last action finish."""
        self.page.wait_for_timeout(1500)
        self.page.wait_for_load_state("networkidle")

    def _goto(self, key: str):
        self.page.goto(self.sel["base_url"] + self.sel["urls"][key])
        self.page.wait_for_load_state("networkidle")
        self.select_contest()

    # --- session ---------------------------------------------------------------------
    def login(self):
        s = self.sel["login"]
        self.page.goto(self.sel["base_url"] + self.sel["urls"]["login"])
        self._loc(s["username"]).fill(self.user)
        self._loc(s["password"]).fill(self.pw)
        self._loc(s["submit"]).click()
        self.page.wait_for_load_state("networkidle")
        self._settle()
        body = self.page.inner_text("body")
        if "/login" in self.page.url.lower() and not any(t in body for t in s["logged_in_text"]):
            self.snapshot("login-failed")
            self._describe_failure()
            raise HTMWError("login failed — check HTMW_USERNAME / HTMW_PASSWORD (see the log above for what the page said)")
        log.info("logged in to HTMW")

    def _describe_failure(self):
        """Log what the login page shows (messages and form fields, never field values)."""
        p = self.page
        log.error("login page: url=%s title=%r", p.url, p.title())
        msgs = p.evaluate("""() => [...document.querySelectorAll(
              '.validation-summary-errors, .field-validation-error, .error, .alert, [class*=error], [class*=alert], [role=alert]')]
            .map(e => e.innerText.trim()).filter(t => t && t.length < 300)""")
        log.error("messages on page: %s", sorted(set(msgs))[:10] or "none")
        controls = p.evaluate("""() => [...document.querySelectorAll('form, input, button, a[href*=login], a[href*=Login], iframe')]
            .map(e => [e.tagName, e.id, e.name || '', e.type || '', (e.action || e.href || e.src || '').slice(0, 120),
                       (e.innerText || e.value && e.type !== 'password' && e.type !== 'text' && e.type !== 'email' ? (e.innerText || e.value) : '').trim().slice(0, 40),
                       e.offsetParent !== null])""")
        for c in controls[:40]:
            log.error("element: %s", c)
        text = re.sub(r"\s+", " ", p.inner_text("body"))[:800]
        log.error("visible text: %s", text.replace(self.user, "<username>") if self.user else text)

    def select_contest(self):
        el = self._loc(self.sel["contest_select"])
        for o in el.locator("option").all():
            if o.inner_text().strip().lower() == self.contest.strip().lower():
                if o.get_attribute("value") != el.input_value():
                    el.select_option(value=o.get_attribute("value"))
                    self._settle()
                return
        raise HTMWError(f"contest {self.contest!r} not in the contest dropdown")

    # --- reads -------------------------------------------------------------------------
    def _tables(self) -> list[pd.DataFrame]:
        html = self.page.content()
        for flavor in ("lxml", "bs4"):
            try:
                return pd.read_html(StringIO(html), flavor=flavor)
            except ValueError:          # no <table> on the page
                return []
            except ImportError:
                continue
        return []

    def account(self) -> Account:
        self._goto("balances")
        body = self.page.inner_text("body")
        equity = self._labelled(body, self.sel["balances"]["equity_labels"])
        cash = self._labelled(body, self.sel["balances"]["cash_labels"])
        if equity is None or cash is None:
            self.snapshot("balances")
            raise HTMWError(f"could not read equity/cash (equity={equity}, cash={cash})")
        self._goto("positions")
        positions = {}
        for t in self._tables():
            sym, qty = _col(t, "symbol"), _col(t, "qty", "quantity", "shares")
            if sym is None or qty is None:
                continue
            cost, val = _col(t, "price paid", "cost", "avg"), _col(t, "market value", "value")
            for _, r in t.iterrows():
                s = str(r[sym]).strip().split()[0].upper() if pd.notna(r[sym]) else ""
                q = _num(r[qty])
                if s and q and re.fullmatch(r"[A-Z.\-]{1,6}", s):
                    positions[s] = Position(s, int(abs(q)), _num(r[cost]) or 0.0 if cost else 0.0,
                                            _num(r[val]) or 0.0 if val else 0.0)
        return Account(equity, cash, positions)

    @staticmethod
    def _labelled(body: str, labels: list[str]) -> float | None:
        for lab in labels:
            m = re.search(re.escape(lab) + r"[:\s]*\(?\$?\s*(-?[\d,]+\.?\d*)", body, re.I)
            if m:
                return _num(m.group(1))
        return None

    def open_orders(self) -> list[Order]:
        """Order history filtered to Open. Columns: Date, Order (Buy/Sell...), Symbol, Quantity,
        Order Price, Trade Price, Type (Market/Limit/Stop...), Currency, Order #, Status."""
        self._goto("orders")
        out = []
        for t in self._tables():
            sym, qty = _col(t, "symbol"), _col(t, "quantity", "qty")
            if sym is None or qty is None:
                continue
            side = next((c for c in t.columns if str(c).strip().lower() in ("order", "action", "transaction")), None)
            otype = next((c for c in t.columns if str(c).strip().lower() in ("type", "order type", "price type")), None)
            price, oid, status = _col(t, "order price", "limit", "stop"), _col(t, "order #", "order id"), _col(t, "status")
            for _, r in t.iterrows():
                s = str(r[sym]).strip().split()[0].upper() if pd.notna(r[sym]) else ""
                if not re.fullmatch(r"[A-Z.\-]{1,6}", s):
                    continue
                st = str(r[status]).lower() if status is not None else "open"
                if any(x in st for x in ("cancel", "fill", "expire", "reject", "execut")):
                    continue                # anything not finished (Open, Pending, ...) is still working
                sd = str(r[side]).lower() if side is not None else ""
                ot = str(r[otype]).lower() if otype is not None else ""
                out.append(Order(s, "sell" if "sell" in sd else "buy", int(abs(_num(r[qty]) or 0)),
                                 "stop" if "stop" in ot else "limit" if "limit" in ot else "market",
                                 _num(r[price]) if price is not None else None,
                                 id=str(r[oid]) if oid is not None else ""))
        return out

    def filled_orders(self) -> list[Fill]:
        """Executed orders from the order history (first page = the most recent ones): rows with a
        trade price that are not open or cancelled."""
        self.page.goto(self.sel["base_url"] + self.sel["urls"]["order_history"])
        self.page.wait_for_load_state("networkidle")
        self.select_contest()
        out, statuses = [], set()
        for t in self._tables():
            sym, qty, tp = _col(t, "symbol"), _col(t, "quantity", "qty"), _col(t, "trade price")
            if sym is None or qty is None or tp is None:
                continue
            side = next((c for c in t.columns if str(c).strip().lower() in ("order", "action", "transaction")), None)
            date, oid, status = _col(t, "date"), _col(t, "order #", "order id"), _col(t, "status")
            for _, r in t.iterrows():
                s = str(r[sym]).strip().split()[0].upper() if pd.notna(r[sym]) else ""
                st = str(r[status]).strip().lower() if status is not None else ""
                statuses.add(st)
                px = _num(r[tp])
                if not re.fullmatch(r"[A-Z.\-]{1,6}", s) or not px or any(x in st for x in ("open", "cancel", "reject", "expire")):
                    continue
                sd = str(r[side]).lower() if side is not None else ""
                out.append(Fill(s, "sell" if "sell" in sd else "buy", int(abs(_num(r[qty]) or 0)), px,
                                str(r[date]).strip() if date is not None else "",
                                str(r[oid]).strip() if oid is not None else ""))
        log.info("order history: %d fills (statuses seen: %s)", len(out), ", ".join(sorted(statuses)) or "none")
        return out

    # --- writes ------------------------------------------------------------------------
    def cancel_orders(self, symbol: str) -> int:
        if self.dry_run:
            log.info("[dry-run] would cancel open orders for %s", symbol)
            return 0
        self._goto("orders")
        n = 0
        for _ in range(10):
            rx = re.compile(rf"(^|\s){re.escape(symbol)}(\s|$)")
            all_rows = self.page.locator("tr")
            rows = [all_rows.nth(i) for i in range(all_rows.count()) if rx.search(all_rows.nth(i).inner_text())]
            btn = None
            for i in range(len(rows)):
                for c in self.sel["orders"]["cancel"]:
                    kind, _, arg = c.partition(":")
                    loc = rows[i].get_by_text(arg) if kind == "text" else rows[i].locator(arg)
                    if loc.count():
                        btn = loc.first
                        break
                if btn:
                    break
            if not btn:
                break
            btn.click()
            self._settle()
            n += 1
        log.info("cancelled %d orders for %s", n, symbol)
        return n

    def place_order(self, o: Order) -> bool:
        desc = f"{o.side} {o.qty} {o.symbol} {o.type}{' @ %.2f' % o.price if o.price else ''} {o.duration}"
        for attempt in (1, 2):
            try:
                return self._place_order(o, desc)
            except Exception as e:  # noqa: BLE001  (HTMW errors and browser timeouts: one bad order mustn't stop the run)
                self.snapshot(f"order-error-{o.symbol}")
                log.error("could not enter %s (attempt %d): %s | page says: %s | buttons: %s", desc, attempt, e,
                          self._page_messages(), self._visible_buttons())
        return False

    def _visible_buttons(self) -> list[str]:
        try:
            return self.page.evaluate("""() => [...document.querySelectorAll('a[id^=btn], button, input[type=submit]')]
                .filter(e => e.offsetParent !== null).map(e => (e.id ? '#' + e.id + ' ' : '') + (e.innerText || e.value || '').trim())
                .slice(0, 15)""")
        except Exception:  # noqa: BLE001
            return []

    def _place_order(self, o: Order, desc: str) -> bool:
        t = self.sel["trade"]
        opt = t["options"]
        self._goto("trade")
        self._select(t["action"], opt[o.side])
        self._loc(t["symbol"]).fill(o.symbol)
        self.page.keyboard.press("Tab")
        self._settle()                      # HTMW looks up the quote and redraws the form
        self._wait_loc(t["quantity"]).fill(str(o.qty))
        self._select(t["order_type"], opt[o.type])
        if o.type in ("limit", "stop"):
            self._wait_loc(t["price"]).fill(f"{o.price:.2f}")
        self._select(t["duration"], opt["gtc" if o.duration == "gtc" else "day"])
        self._wait_loc(t["preview"]).click()
        self._settle()
        confirm = self._loc(t["confirm"], required=False)
        if confirm is None:
            # HTMW rejected the order at preview (e.g. "Fill price must not be below minimum $5.00")
            self.snapshot(f"rejected-{o.symbol}")
            log.error("HTMW rejected %s at preview: %s", desc, self._page_messages())
            return False
        if self.dry_run:
            self.snapshot(f"preview-{o.symbol}-{o.side}-{o.type}")
            log.info("[dry-run] previewed %s (not confirmed)", desc)
            return True
        confirm.click()
        self._settle()
        body = self.page.inner_text("body")
        if any(x.lower() in body.lower() for x in t["success_text"]) or self._order_in_history(o):
            log.info("placed %s", desc)
            return True
        self.snapshot(f"order-failed-{o.symbol}")
        log.error("order not found after confirming %s: %s", desc, self._page_messages())
        return False

    def _page_messages(self) -> list[str]:
        try:
            msgs = self.page.evaluate("""() => [...document.querySelectorAll(
                  '.validation-summary-errors, .field-validation-error, .error, .alert, [class*=error], [class*=alert], [role=alert], .callout')]
                .filter(e => e.offsetParent !== null).map(e => e.innerText.trim()).filter(t => t && t.length < 300)""")
            return sorted(set(msgs))[:5]
        except Exception:  # noqa: BLE001
            return []

    def _order_in_history(self, o: Order) -> bool:
        """After confirming, look for the order (open or filled) in HTMW's order history."""
        self.page.goto(self.sel["base_url"] + self.sel["urls"]["order_history"])
        self.page.wait_for_load_state("networkidle")
        self.select_contest()
        for tbl in self._tables():
            sym, qty = _col(tbl, "symbol"), _col(tbl, "quantity", "qty")
            side = next((c for c in tbl.columns if str(c).strip().lower() == "order"), None)
            if sym is None or qty is None:
                continue
            for _, r in tbl.head(10).iterrows():
                if (str(r[sym]).strip().split()[:1] == [o.symbol] and int(abs(_num(r[qty]) or 0)) == o.qty
                        and (side is None or o.side in str(r[side]).lower())):
                    return True
        return False

    # --- diagnostics -----------------------------------------------------------------------
    def diagnose(self) -> dict:
        """Visit each page, save screenshots/HTML and describe form controls."""
        report = {}
        for key in ("balances", "positions", "orders", "trade"):
            try:
                self._goto(key)
            except Exception as e:  # noqa: BLE001
                report[key] = {"error": str(e)}
                self.snapshot(f"diag-{key}-error")
                continue
            self.snapshot(f"diag-{key}")
            controls = self.page.evaluate("""() => [...document.querySelectorAll('input,select,button,textarea')]
                .filter(e => e.offsetParent !== null).map(e => ({
                  tag: e.tagName, id: e.id, name: e.name, type: e.type,
                  label: (e.labels && e.labels[0] ? e.labels[0].innerText : '') || e.placeholder || e.innerText || e.value,
                  options: e.tagName === 'SELECT' ? [...e.options].map(o => o.text) : undefined }))""")
            links = self.page.evaluate("""() => [...document.querySelectorAll('a[href], button, input[type=submit], input[type=button]')]
                .filter(e => e.offsetParent !== null)
                .map(e => [e.tagName, e.id, (e.innerText || e.value || '').trim().slice(0, 40), (e.getAttribute('href') || '').slice(0, 100)])
                .filter(x => /order|trade|preview|place|confirm|cancel|account|portfolio|history/i.test(x.join(' ')))""")
            report[key] = {"url": self.page.url, "controls": controls, "links": links,
                           "tables": [list(map(str, t.columns)) for t in self._tables()]}
        # all menu links (hidden ones too), to find pages such as open orders / order history
        try:
            self._goto("positions")
            report["menu_links"] = sorted({h for h in self.page.evaluate(
                "() => [...document.querySelectorAll('a[href]')].map(a => a.getAttribute('href'))")
                if h and re.search(r"accounting|order|history|trading", h, re.I)})
        except Exception as e:  # noqa: BLE001
            report["menu_links"] = [f"error: {e}"]
        # fill (never submit) a sample order to reveal the buttons the trade form shows
        try:
            t = self.sel["trade"]
            self._goto("trade")
            self._select(t["action"], t["options"]["buy"])
            self._loc(t["symbol"]).fill("AAPL")
            self.page.keyboard.press("Tab")
            self._settle()
            self._loc(t["quantity"]).fill("1")
            self._select(t["order_type"], t["options"]["limit"])
            self._loc(t["price"]).fill("5.00")
            report["trade_buttons"] = self.page.evaluate("""() => [...document.querySelectorAll('body *')]
                .filter(e => /preview|review|place|submit|confirm/i.test((e.innerText || e.value || '').trim().slice(0, 30))
                             && (e.innerText || e.value || '').trim().length < 30)
                .map(e => [e.tagName, e.id, (e.className || '').toString().slice(0, 50), e.getAttribute('type') || '',
                           (e.innerText || e.value || '').trim(), e.offsetParent !== null])""")
            self.snapshot("diag-trade-filled")
            # click PREVIEW only (it never places an order) and list what the confirmation step shows
            self._loc(t["preview"]).click()
            self._settle()
            report["preview_buttons"] = self.page.evaluate("""() => [...document.querySelectorAll('body *')]
                .filter(e => /place|confirm|submit|cancel|edit|change/i.test((e.innerText || e.value || '').trim().slice(0, 30))
                             && (e.innerText || e.value || '').trim().length < 30 && e.offsetParent !== null)
                .map(e => [e.tagName, e.id, (e.className || '').toString().slice(0, 50), (e.innerText || e.value || '').trim()])""")
            report["preview_text"] = re.sub(r"\s+", " ", self.page.inner_text("body"))[:1500]
            self.snapshot("diag-preview")
            
        except Exception as e:  # noqa: BLE001
            report["trade_buttons"] = [f"error: {e}"]
        return report
