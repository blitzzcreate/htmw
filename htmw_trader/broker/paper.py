"""Local simulated broker for testing the engine without HTMW."""
from __future__ import annotations

import json
from pathlib import Path

from .base import Account, Broker, Order, Position


class PaperBroker(Broker):
    def __init__(self, path: str | Path, prices: dict[str, float], start_cash: float = 100_000,
                 commission: float = 0.0):
        self.path, self.prices, self.commission = Path(path), prices, commission
        if self.path.exists():
            d = json.loads(self.path.read_text())
        else:
            d = {"cash": start_cash, "positions": {}, "orders": [], "next_id": 1}
        self.d = d
        self._process()

    def _save(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(json.dumps(self.d, indent=2))

    def _fill(self, o: dict, px: float):
        pos = self.d["positions"].setdefault(o["symbol"], {"shares": 0, "avg_cost": 0.0})
        if o["side"] == "buy":
            cost = pos["shares"] * pos["avg_cost"] + o["qty"] * px
            pos["shares"] += o["qty"]
            pos["avg_cost"] = cost / pos["shares"]
            self.d["cash"] -= o["qty"] * px + self.commission
        else:
            q = min(o["qty"], pos["shares"])
            pos["shares"] -= q
            self.d["cash"] += q * px - self.commission
            if pos["shares"] == 0:
                del self.d["positions"][o["symbol"]]

    def _process(self):
        keep = []
        for o in self.d["orders"]:
            px = self.prices.get(o["symbol"])
            if px is None:
                keep.append(o)
                continue
            hit = (o["type"] == "market" or
                   (o["type"] == "limit" and ((o["side"] == "buy" and px <= o["price"]) or (o["side"] == "sell" and px >= o["price"]))) or
                   (o["type"] == "stop" and o["side"] == "sell" and px <= o["price"]))
            if hit and (o["side"] == "buy" or o["symbol"] in self.d["positions"]):
                self._fill(o, px if o["type"] != "limit" else o["price"])
            elif not (hit and o["side"] == "sell"):
                keep.append(o)
        self.d["orders"] = keep
        self._save()

    def account(self):
        pos = {s: Position(s, p["shares"], p["avg_cost"], p["shares"] * self.prices.get(s, p["avg_cost"]))
               for s, p in self.d["positions"].items()}
        acct = Account(0, self.d["cash"], pos)
        acct.equity = self.d["cash"] + acct.exposure
        return acct

    def open_orders(self):
        return [Order(o["symbol"], o["side"], o["qty"], o["type"], o.get("price"), o["duration"], str(o["id"]))
                for o in self.d["orders"]]

    def place_order(self, order: Order) -> bool:
        o = dict(order.__dict__, id=self.d["next_id"])
        self.d["next_id"] += 1
        self.d["orders"].append(o)
        self._process()
        return True

    def cancel_orders(self, symbol: str) -> int:
        n = len([o for o in self.d["orders"] if o["symbol"] == symbol])
        self.d["orders"] = [o for o in self.d["orders"] if o["symbol"] != symbol]
        self._save()
        return n
