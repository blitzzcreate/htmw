"""Exercises the Playwright HTMW broker against a local mock of the site's pages."""
import functools
import http.server
import threading
from pathlib import Path

import pytest
import yaml

from htmw_trader.broker.base import Order
from htmw_trader.config import CONFIG_DIR

pw = pytest.importorskip("playwright.sync_api")
SITE = Path(__file__).parent / "mock_site"


class Handler(http.server.SimpleHTTPRequestHandler):
    def guess_type(self, path):
        return "text/html"

    def log_message(self, *a):
        pass


@pytest.fixture(scope="module")
def site():
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), functools.partial(Handler, directory=str(SITE)))
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{srv.server_address[1]}"
    srv.shutdown()


def broker(site, tmp_path, dry):
    from htmw_trader.broker.htmw import HTMWBroker
    sel = yaml.safe_load((CONFIG_DIR / "htmw_selectors.yaml").read_text())
    sel["base_url"] = site
    sel["urls"]["login"] = "/login/index.html"
    sel["urls"]["orders"] = "/trading/orderhistory"
    sel["urls"]["order_history"] = "/trading/orderhistory"
    try:
        return HTMWBroker("u", "p", "Shoda's 5th period AP Econ 2026", dry_run=dry, debug_dir=tmp_path,
                          selectors=sel).__enter__()
    except Exception as e:  # browser not installed
        pytest.skip(f"browser unavailable: {e}")


def test_reads_and_orders(site, tmp_path):
    b = broker(site, tmp_path, dry=False)
    try:
        acct = b.account()
        assert acct.equity == 101234.50 and acct.cash == 91000.0
        assert b.page.locator("#ddlTournaments").input_value() == "2"   # contest switched
        assert acct.positions["NVDA"].shares == 75
        orders = b.open_orders()
        assert orders[0].symbol == "NVDA" and orders[0].side == "sell" and orders[0].type == "limit"
        assert len(orders) == 1
        fills = b.filled_orders()
        assert [(f.symbol, f.side, f.qty, f.price, f.id) for f in fills] == [("MU", "sell", 40, 105.10, "123400")]
        assert fills[0].when.startswith("12/7/2026 10:25")
        assert b.place_order(Order("NVDA", "sell", 37, "stop", 128.0, "gtc"))
        assert b.page.locator("#ddlOrderExpiration").input_value() == "2"
        assert b.page.locator("#ddlOrderType").input_value() == "3"
        assert b.cancel_orders("NVDA") == 1
    finally:
        b.__exit__(None, None, None)


def test_dry_run_never_confirms(site, tmp_path):
    b = broker(site, tmp_path, dry=True)
    try:
        assert b.place_order(Order("MU", "buy", 50, "limit", 101.5, "day"))
        assert "Order Placed" not in b.page.inner_text("body")
        assert b.page.locator("#ddlOrderSide").input_value() == "1"
    finally:
        b.__exit__(None, None, None)


def test_rejected_at_preview_returns_false(site, tmp_path):
    """If HTMW shows no confirm button after preview (validation error), the order is not placed."""
    b = broker(site, tmp_path, dry=False)
    try:
        b.sel["trade"]["confirm"] = ["css:#does-not-exist"]
        assert b.place_order(Order("NVDA", "buy", 1, "limit", 1.0, "day")) is False
    finally:
        b.__exit__(None, None, None)
